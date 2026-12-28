"""Config flow, zone/room subentry flows and options flow for Heating Manager.

- Add Integration: name the first zone; creates the entry and that zone.
- Zones and rooms are subentries: added, reconfigured and deleted from the
  integration page, each with a single form. Changes apply immediately.
- Configure (options): Settings (one form in sections) and Import from YAML file.
"""
from __future__ import annotations

import copy
import os
from typing import Any

import voluptuous as vol
import yaml

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .const import (
    CONF_DAYS,
    DAY_KEYS,
    CONF_MINIMUM_TEMP,
    DEFAULT_MINIMUM_TEMP,
    CONF_HEAT_SOURCE,
    CONF_HEATING_DEMAND_MODE,
    CONF_MONITORING_ONLY,
    CONF_ROOMS,
    CONF_SCHEDULE,
    CONF_SENSORS,
    CONF_START,
    CONF_TEMPERATURE,
    CONF_TEMPERATURE_OFFSET,
    CONF_TRVS,
    CONF_WEEKDAY,
    CONF_WEEKEND,
    DOMAIN,
)
from .entry_data import (
    CONF_ROOM_ID,
    CONF_WEEKEND_SAME,
    CONF_ZONE_ID,
    default_schedule,
    HEATING_DEMAND_MODES,
    OPT_SETTINGS,
    OPT_ZONES,
    SETTINGS_BY_KEY,
    clean_sensor,
    setting_problem,
    SUBENTRY_ZONE,
    SettingSpec,
    all_room_ids,
    coerce_setting,
    dedupe_trvs,
    default_settings,
    drop_own_entities,
    entry_to_runtime,
    is_own_entity,
    match_room_ids,
    room_label_for,
    schedule_overlaps,
    unique_id_for,
    zone_title,
    yaml_to_options,
    zone_subentry,
    zones_to_subentries,
)
from .schedule_manager import ScheduleManager, format_time, parse_time

TITLE = "Heating Manager"
GLOBAL = "global"

CONF_NAME = "name"
CONF_ZONE = "zone"
CONF_PERIODS = "periods"
CONF_SAME = "same_as_weekdays"
CONF_ADVANCED = "advanced"
CONF_LAST_SEEN = "last_seen"
CONF_CONFIRM = "confirm"
CONF_PATH = "path"
CONF_IMPORT_SETTINGS = "import_settings"
DEFAULT_IMPORT_PATH = "heating_manager.yaml"

# Settings form: (section, setting keys, collapsed)
SETTINGS_SECTIONS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("temperatures", ("minimum_temp", "frost_protection_temp"), False),
    ("heating_demand", ("heating_demand_mode", "heating_deadband"), False),
    ("boiler", ("min_boiler_on_time", "min_boiler_off_time", "max_heating_duration"), False),
    ("sensors", ("fallback_mode", "sensor_timeout", "failsafe_minutes", "outdoor_temperature"), False),
    ("boost", ("boost_duration",), False),
    ("trv_control", (
        "trv_overshoot_enabled", "trv_overshoot_max", "trv_overshoot_threshold",
        "trv_cooldown_offset", "trv_offset_ema_alpha",
    ), True),
    ("analytics", (
        "analytics_enabled", "analytics_min_samples",
        "derivative_smoothing_factor",
    ), True),
    ("updates", ("update_interval",), True),
)


def _setting_selector(spec: SettingSpec) -> selector.Selector:
    if spec.kind == "entity":
        # The outdoor temperature: a temperature sensor or a weather entity
        return selector.EntitySelector(
            selector.EntitySelectorConfig(
                filter=[{"domain": "sensor", "device_class": "temperature"}, {"domain": "weather"}]
            )
        )
    if spec.kind == "bool":
        return selector.BooleanSelector()
    if spec.kind == "select":
        return selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(spec.options),
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key=spec.key,
            )
        )
    config = selector.NumberSelectorConfig(
        min=spec.minimum, max=spec.maximum, step=spec.step, mode=selector.NumberSelectorMode.BOX
    )
    if spec.unit:
        config["unit_of_measurement"] = spec.unit
    return selector.NumberSelector(config)


# A day's schedule: an editable list of temperature changes (from a time, until the next),
# each edited in its own dialog
PERIODS_SELECTOR = selector.ObjectSelector(
    selector.ObjectSelectorConfig(
        multiple=True,
        label_field=CONF_START,
        description_field=CONF_TEMPERATURE,
        translation_key="schedule_period",
        fields={
            CONF_START: {"required": True, "selector": {"time": {}}},
            CONF_TEMPERATURE: {
                "required": True,
                "selector": {"number": {
                    "min": 5, "max": 30, "step": 0.5, "unit_of_measurement": "°C", "mode": "box",
                }},
            },
        },
    )
)

# Optional: an entity that's on while the boiler (or other heat source) heats the zone
HEAT_SOURCE_SELECTOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["binary_sensor", "switch", "input_boolean", "climate"])
)

# A zone's rooms: an editable list, each room edited in its own dialog
ROOMS_SELECTOR = selector.ObjectSelector(
    selector.ObjectSelectorConfig(
        multiple=True,
        label_field=CONF_NAME,
        description_field=CONF_SENSORS,
        translation_key="zone_room",
        fields={
            CONF_NAME: {"required": True, "selector": {"text": {}}},
            CONF_TRVS: {"required": False, "selector": {"entity": {"domain": "climate", "multiple": True}}},
            CONF_SENSORS: {"required": False, "selector": {"entity": {
                "domain": "sensor", "device_class": "temperature", "multiple": True,
            }}},
            CONF_TEMPERATURE_OFFSET: {"required": False, "selector": {"number": {
                "min": -5, "max": 5, "step": 0.5, "unit_of_measurement": "°C", "mode": "box",
            }}},
        },
    )
)

LAST_SEEN_SELECTOR = selector.ObjectSelector(
    selector.ObjectSelectorConfig(
        multiple=True,
        label_field="temperature",
        description_field=CONF_LAST_SEEN,
        translation_key="last_seen_sensor",
        fields={
            "temperature": {"required": True, "selector": {"entity": {"domain": "sensor"}}},
            CONF_LAST_SEEN: {"required": True, "selector": {"entity": {"domain": "sensor"}}},
        },
    )
)


def _periods_for_form(changes: list[dict]) -> list[dict]:
    """Stored changes for the form, as "HH:MM" so the list shows 06:00, not 06:00:00
    (the time selector reads it fine; a change added or edited in the form comes back
    with seconds, which are dropped on saving)."""
    return [{CONF_START: c[CONF_START], CONF_TEMPERATURE: c[CONF_TEMPERATURE]} for c in changes]


# The zone form's second page: the schedule
SCHEDULE_SECTIONS = (CONF_WEEKDAY, CONF_WEEKEND, CONF_DAYS)
# Errors that belong on the schedule page
SCHEDULE_ERRORS = ("duplicate_time", "invalid_time")
_DAY_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def week_summary(schedule: dict, outside_temp: float) -> str:
    """A zone's week as a Markdown table, as the heating works it out: each day's own
    schedule if it has one, else its weekday or weekend one. Days alike are grouped."""
    manager = ScheduleManager(minimum_temp=outside_temp)
    zone = {CONF_SCHEDULE: schedule or {}}
    rows: list[tuple[list[int], str, bool]] = []
    for day in range(7):
        changes = manager.day_changes(zone, day)
        text = " · ".join(f"{format_time(minute)} {temperature:g}°" for minute, temperature in changes)
        text = text or f"{outside_temp:g}° all day (temperature outside schedule)"
        own = bool((schedule or {}).get(DAY_KEYS[day]))
        for days, row_text, row_own in rows:
            if (row_text, row_own) == (text, own):
                days.append(day)
                break
        else:
            rows.append(([day], text, own))
    lines = ["| Days | Temperature changes |", "|---|---|"]
    for days, text, own in rows:
        label = ", ".join(_DAY_SHORT[day] for day in days) + (" *(own schedule)*" if own else "")
        lines.append(f"| {label} | {text} |")
    return "\n".join(lines)


def _periods_from_form(items: list[dict] | None) -> tuple[list[dict] | None, str | None]:
    """A day's changes from the form, sorted by time.

    Returns (changes, None), (None, "HH:MM") if two changes share a time, or
    (None, None) if a time or temperature is invalid.
    """
    changes: dict[int, float] = {}
    for item in items or []:
        start = parse_time(item.get(CONF_START))
        try:
            temperature = float(item.get(CONF_TEMPERATURE))
        except (TypeError, ValueError):
            return None, None
        if start is None:
            return None, None
        start %= 1440
        if start in changes:
            return None, format_time(start)
        changes[start] = temperature
    return [
        {CONF_START: format_time(minute), CONF_TEMPERATURE: temperature}
        for minute, temperature in sorted(changes.items())
    ], None


def _subentries(entry: ConfigEntry, subentry_type: str) -> list[ConfigSubentry]:
    return [s for s in entry.subentries.values() if s.subentry_type == subentry_type]


# ---------------------------------------------------------------------------
# Add Integration (and YAML import)
# ---------------------------------------------------------------------------

class HeatingManagerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add Integration wizard and YAML import."""

    VERSION = 4

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HeatingManagerOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_ZONE: ZoneSubentryFlow}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            if not name:
                errors[CONF_NAME] = "name_required"
            else:
                zone_id = unique_id_for(name, set(), "zone_1")
                zone = {"name": name, CONF_SCHEDULE: {
                    CONF_WEEKDAY: default_schedule(), CONF_WEEKEND: default_schedule(),
                }}
                return self.async_create_entry(
                    title=TITLE,
                    data={},
                    options={OPT_SETTINGS: default_settings()},
                    subentries=[zone_subentry(zone_id, zone)],
                )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_NAME, default="Home"): str}),
            errors=errors,
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry from heating_manager.yaml (converted by yaml_to_options)."""
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title=TITLE,
            data={},
            options={OPT_SETTINGS: import_data.get(OPT_SETTINGS, {})},
            subentries=zones_to_subentries(
                import_data.get(OPT_ZONES, {}),
                outside_temp=(import_data.get(OPT_SETTINGS) or {}).get(CONF_MINIMUM_TEMP, DEFAULT_MINIMUM_TEMP),
            ),
        )


# ---------------------------------------------------------------------------
# Zones (with their rooms)
# ---------------------------------------------------------------------------

def _room_values(room: dict) -> dict:
    """A stored room as an item of the form's Rooms list (the form can't carry ids)."""
    values: dict[str, Any] = {
        CONF_NAME: room.get(CONF_NAME, ""),
        CONF_TRVS: list(room.get(CONF_TRVS) or []),
        CONF_SENSORS: [s["temperature"] for s in room.get(CONF_SENSORS) or []],
    }
    if room.get(CONF_TEMPERATURE_OFFSET):
        values[CONF_TEMPERATURE_OFFSET] = room[CONF_TEMPERATURE_OFFSET]
    return values


def _zone_form_values(data: dict) -> dict:
    """Stored zone data as form values."""
    schedule = data.get(CONF_SCHEDULE) or {}
    same = data.get(CONF_WEEKEND_SAME, True)
    rooms = data.get(CONF_ROOMS) or []
    return {
        CONF_NAME: data.get(CONF_NAME, ""),
        CONF_ROOMS: [_room_values(room) for room in rooms],
        CONF_HEATING_DEMAND_MODE: data.get(CONF_HEATING_DEMAND_MODE, GLOBAL),
        CONF_MONITORING_ONLY: data.get(CONF_MONITORING_ONLY, False),
        CONF_WEEKDAY: {CONF_PERIODS: _periods_for_form(schedule.get(CONF_WEEKDAY, []))},
        CONF_WEEKEND: {
            CONF_SAME: same,
            CONF_PERIODS: [] if same else _periods_for_form(schedule.get(CONF_WEEKEND, [])),
        },
        CONF_DAYS: {day: _periods_for_form(schedule.get(day) or []) for day in DAY_KEYS},
        CONF_ADVANCED: {
            **({CONF_HEAT_SOURCE: data[CONF_HEAT_SOURCE]} if data.get(CONF_HEAT_SOURCE) else {}),
            CONF_LAST_SEEN: [
                {"temperature": sensor["temperature"], CONF_LAST_SEEN: sensor[CONF_LAST_SEEN]}
                for room in rooms
                for sensor in map(clean_sensor, room.get(CONF_SENSORS) or [])
                if sensor.get(CONF_LAST_SEEN)
            ],
        },
    }


class ZoneSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure a zone, on two pages: the zone (rooms, demand mode, monitoring,
    advanced), then its schedule, with a summary of the week at the top."""

    _zone_input: dict[str, Any]

    def _outside_temperature(self) -> float:
        """The temperature outside schedule (Settings), for a new zone's default schedule."""
        settings = self._get_entry().options.get(OPT_SETTINGS) or {}
        return coerce_setting(SETTINGS_BY_KEY[CONF_MINIMUM_TEMP], settings.get(CONF_MINIMUM_TEMP, DEFAULT_MINIMUM_TEMP))

    def _zone_schema(self, values: dict) -> vol.Schema:
        """Page 1: the zone."""
        return vol.Schema({
            key: value for key, value in self._schema(values).schema.items() if str(key) not in SCHEDULE_SECTIONS
        })

    def _schedule_schema(self, values: dict) -> vol.Schema:
        """Page 2: the schedule."""
        return vol.Schema({
            key: value for key, value in self._schema(values).schema.items() if str(key) in SCHEDULE_SECTIONS
        })

    def _schema(self, values: dict) -> vol.Schema:
        weekday = values.get(CONF_WEEKDAY) or {}
        weekend = values.get(CONF_WEEKEND) or {}
        advanced = values.get(CONF_ADVANCED) or {}
        days = values.get(CONF_DAYS) or {}
        same = weekend.get(CONF_SAME, True)
        return vol.Schema({
            vol.Required(CONF_NAME, default=values.get(CONF_NAME, "")): str,
            vol.Optional(CONF_ROOMS, default=list(values.get(CONF_ROOMS) or [])): ROOMS_SELECTOR,
            vol.Required(
                CONF_HEATING_DEMAND_MODE, default=values.get(CONF_HEATING_DEMAND_MODE, GLOBAL)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[GLOBAL, *HEATING_DEMAND_MODES],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key="zone_heating_demand_mode",
                )
            ),
            vol.Required(CONF_MONITORING_ONLY, default=values.get(CONF_MONITORING_ONLY, False)): bool,
            vol.Required(CONF_WEEKDAY): section(
                vol.Schema({
                    vol.Optional(CONF_PERIODS, default=list(weekday.get(CONF_PERIODS) or [])): PERIODS_SELECTOR,
                }),
                {"collapsed": False},
            ),
            vol.Required(CONF_WEEKEND): section(
                vol.Schema({
                    vol.Required(CONF_SAME, default=same): bool,
                    vol.Optional(CONF_PERIODS, default=list(weekend.get(CONF_PERIODS) or [])): PERIODS_SELECTOR,
                }),
                {"collapsed": same},
            ),
            # Optional: a day with changes here uses them instead of its weekday or weekend schedule
            vol.Optional(CONF_DAYS): section(
                vol.Schema({
                    vol.Optional(day, default=list(days.get(day) or [])): PERIODS_SELECTOR
                    for day in DAY_KEYS
                }),
                {"collapsed": not any(days.get(day) for day in DAY_KEYS)},
            ),
            vol.Required(CONF_ADVANCED): section(
                vol.Schema({
                    vol.Optional(
                        CONF_HEAT_SOURCE,
                        description={"suggested_value": advanced.get(CONF_HEAT_SOURCE)},
                    ): HEAT_SOURCE_SELECTOR,
                    vol.Optional(CONF_LAST_SEEN, default=list(advanced.get(CONF_LAST_SEEN) or [])): LAST_SEEN_SELECTOR,
                }),
                {"collapsed": not (advanced.get(CONF_LAST_SEEN) or advanced.get(CONF_HEAT_SOURCE))},
            ),
        })

    def _validate(
        self, user_input: dict, zone_id: str, old_rooms: list[dict]
    ) -> tuple[dict | None, dict[str, str], dict[str, str]]:
        """Return (zone data, errors, error placeholders)."""
        entry = self._get_entry()
        other_zones = [sub for sub in _subentries(entry, SUBENTRY_ZONE) if sub.data.get(CONF_ZONE_ID) != zone_id]
        errors: dict[str, str] = {}
        placeholders = {"duplicate": "", "room": "", "trv_conflict": "", "own_entities": ""}

        name = user_input.get(CONF_NAME, "").strip()
        if not name:
            errors[CONF_NAME] = "name_required"
        elif any(sub.data.get(CONF_NAME, "").casefold() == name.casefold() for sub in other_zones):
            errors[CONF_NAME] = "name_in_use"

        rooms = [
            {**item, CONF_NAME: str(item.get(CONF_NAME, "")).strip()} for item in user_input.get(CONF_ROOMS) or []
        ]
        seen_names: set[str] = set()
        for room in rooms:
            if not room[CONF_NAME]:
                errors["base"], placeholders["room"] = "room_name_required", ""
            elif room[CONF_NAME].casefold() in seen_names:
                errors["base"], placeholders["room"] = "room_name_in_use", room[CONF_NAME]
            elif not room.get(CONF_TRVS) and not room.get(CONF_SENSORS):
                errors["base"], placeholders["room"] = "room_empty", room[CONF_NAME]
            seen_names.add(room[CONF_NAME].casefold())
            if "base" in errors:
                break

        if "base" not in errors:
            owners: dict[str, str] = {}
            for sub in other_zones:
                for other in sub.data.get(CONF_ROOMS) or []:
                    for trv in other.get(CONF_TRVS) or []:
                        owners.setdefault(trv, room_label_for(other.get(CONF_NAME, ""), sub.data.get(CONF_NAME, "")))
            conflicts = []
            for room in rooms:
                for trv in room.get(CONF_TRVS) or []:
                    if trv in owners:
                        conflicts.append(f"{trv} ({owners[trv]})")
                    owners[trv] = room_label_for(room[CONF_NAME], name)
            if conflicts:
                errors["base"] = "trv_in_use"
                placeholders["trv_conflict"] = ", ".join(conflicts)

        heat_source = (user_input.get(CONF_ADVANCED) or {}).get(CONF_HEAT_SOURCE)
        if "base" not in errors:
            used = [e for room in rooms for key in (CONF_TRVS, CONF_SENSORS) for e in room.get(key) or []]
            if own := [e for e in dict.fromkeys([*used, heat_source]) if is_own_entity(self.hass, e)]:
                errors["base"] = "own_entity"
                placeholders["own_entities"] = ", ".join(own)

        weekday_in = user_input.get(CONF_WEEKDAY) or {}
        weekend_in = user_input.get(CONF_WEEKEND) or {}
        same = bool(weekend_in.get(CONF_SAME, True))
        weekday, weekday_duplicate = _periods_from_form(weekday_in.get(CONF_PERIODS))
        weekend, weekend_duplicate = ([], None) if same else _periods_from_form(weekend_in.get(CONF_PERIODS))
        days_in = user_input.get(CONF_DAYS) or {}
        days = {day: _periods_from_form(days_in.get(day)) for day in DAY_KEYS}
        if "base" not in errors:
            duplicates = [
                (label, duplicate)
                for label, (_, duplicate) in (
                    ("Weekdays", (weekday, weekday_duplicate)), ("Weekends", (weekend, weekend_duplicate)),
                    *((day.capitalize(), result) for day, result in days.items()),
                )
                if duplicate
            ]
            if duplicates:
                errors["base"] = "duplicate_time"
                placeholders["duplicate"] = f"{duplicates[0][0]}: {duplicates[0][1]}"
            elif weekday is None or weekend is None or any(changes is None for changes, _ in days.values()):
                errors["base"] = "invalid_time"
        if errors:
            return None, errors, placeholders

        last_seen = {
            item.get("temperature"): item.get(CONF_LAST_SEEN)
            for item in (user_input.get(CONF_ADVANCED) or {}).get(CONF_LAST_SEEN) or []
        }
        for room in rooms:
            room[CONF_SENSORS] = [
                {"temperature": sid, **({CONF_LAST_SEEN: last_seen[sid]} if last_seen.get(sid) else {})}
                for sid in room.get(CONF_SENSORS) or []
            ]
            room[CONF_TEMPERATURE_OFFSET] = float(room.get(CONF_TEMPERATURE_OFFSET) or 0.0)
        data: dict[str, Any] = {
            CONF_ZONE_ID: zone_id,
            CONF_NAME: name,
            CONF_SCHEDULE: {
                CONF_WEEKDAY: weekday, CONF_WEEKEND: weekday if same else weekend,
                **{day: changes for day, (changes, _) in days.items() if changes},
            },
            CONF_WEEKEND_SAME: same,
            CONF_ROOMS: match_room_ids(rooms, old_rooms, all_room_ids(entry, exclude_zone=zone_id)),
        }
        if user_input.get(CONF_HEATING_DEMAND_MODE) in HEATING_DEMAND_MODES:
            data[CONF_HEATING_DEMAND_MODE] = user_input[CONF_HEATING_DEMAND_MODE]
        if heat_source:
            data[CONF_HEAT_SOURCE] = heat_source
        if user_input.get(CONF_MONITORING_ONLY):
            data[CONF_MONITORING_ONLY] = True
        return data, errors, placeholders

    def _stored(self) -> dict:
        """The zone as stored (reconfigure), or a new zone's defaults."""
        if self.source == "reconfigure":
            return dict(self._get_reconfigure_subentry().data)
        default = default_schedule(self._outside_temperature())
        return {CONF_SCHEDULE: {CONF_WEEKDAY: default, CONF_WEEKEND: default}}

    def _zone_id_and_rooms(self, name: str) -> tuple[str, list[dict]]:
        if self.source == "reconfigure":
            data = self._get_reconfigure_subentry().data
            return data[CONF_ZONE_ID], list(data.get(CONF_ROOMS) or [])
        taken = {sub.data.get(CONF_ZONE_ID) for sub in _subentries(self._get_entry(), SUBENTRY_ZONE)}
        return unique_id_for(name.strip(), taken, "zone"), []

    async def _zone_page(self, step_id: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        """Page 1. Checked with the stored (or default) schedule; on to the schedule page."""
        values = _zone_form_values(self._stored())
        errors: dict[str, str] = {}
        placeholders = {"duplicate": "", "room": "", "trv_conflict": "", "own_entities": ""}
        if user_input is not None:
            schedule_values = {key: values[key] for key in SCHEDULE_SECTIONS}
            zone_id, old_rooms = self._zone_id_and_rooms(user_input.get(CONF_NAME, ""))
            _, errors, placeholders = self._validate({**user_input, **schedule_values}, zone_id, old_rooms)
            if errors.get("base") in SCHEDULE_ERRORS:
                errors = {}
            if not errors:
                self._zone_input = user_input
                return await self.async_step_schedule()
            values = {**values, **user_input}
        return self.async_show_form(
            step_id=step_id, data_schema=self._zone_schema(values), errors=errors,
            description_placeholders=placeholders, last_step=False,
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._zone_page("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._zone_page("reconfigure", user_input)

    async def async_step_schedule(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Page 2: the schedule, with the week (as saved, or a new zone's default) on top."""
        stored = self._stored()
        values = _zone_form_values(stored)
        errors: dict[str, str] = {}
        placeholders = {"duplicate": "", "room": "", "trv_conflict": "", "own_entities": ""}
        if user_input is not None:
            zone_id, old_rooms = self._zone_id_and_rooms(self._zone_input.get(CONF_NAME, ""))
            data, errors, placeholders = self._validate({**self._zone_input, **user_input}, zone_id, old_rooms)
            if data is not None:
                if self.source == "reconfigure":
                    return self.async_update_and_abort(
                        self._get_entry(), self._get_reconfigure_subentry(), title=zone_title(data), data=data,
                    )
                return self.async_create_entry(title=zone_title(data), data=data, unique_id=zone_id)
            values = {**values, **user_input}
        week = week_summary(stored.get(CONF_SCHEDULE) or {}, self._outside_temperature())
        return self.async_show_form(
            step_id="schedule", data_schema=self._schedule_schema(values), errors=errors,
            description_placeholders={
                **placeholders,
                "week": week,
                "week_title": "The week as saved:" if self.source == "reconfigure" else "A new zone starts with:",
            },
        )


# ---------------------------------------------------------------------------
# Configure: settings and import
# ---------------------------------------------------------------------------

class HeatingManagerOptionsFlow(OptionsFlow):
    """Settings (one form in sections) and Import from YAML file."""

    def __init__(self) -> None:
        self._pending_import: dict[str, Any] | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["settings", "import_yaml"])

    def _current_settings(self) -> dict[str, Any]:
        settings = default_settings()
        settings.update(self.config_entry.options.get(OPT_SETTINGS) or {})
        return settings

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = self._current_settings()
        if user_input is not None:
            for section_key, keys, _ in SETTINGS_SECTIONS:
                section_input = user_input.get(section_key) or {}
                for key in keys:
                    if key in section_input:
                        current[key] = coerce_setting(SETTINGS_BY_KEY[key], section_input[key])
                    elif SETTINGS_BY_KEY[key].kind == "entity" and section_key in user_input:
                        current[key] = ""        # an optional entity left empty: cleared
            return self.async_create_entry(data={**self.config_entry.options, OPT_SETTINGS: current})
        schema = {
            vol.Required(section_key): section(
                vol.Schema({
                    (
                        # Optional and empty unless set: an entity can't default to ""
                        vol.Optional(key, description={"suggested_value": current[key] or None})
                        if SETTINGS_BY_KEY[key].kind == "entity"
                        else vol.Required(key, default=current[key])
                    ): _setting_selector(SETTINGS_BY_KEY[key])
                    for key in keys
                }),
                {"collapsed": collapsed},
            )
            for section_key, keys, collapsed in SETTINGS_SECTIONS
        }
        return self.async_show_form(step_id="settings", data_schema=vol.Schema(schema))

    # -- import from YAML ------------------------------------------------------

    def _load_yaml(self, path: str) -> tuple[dict | None, str | None, str]:
        """Read a heating_manager.yaml style file. Returns (content, error, full path)."""
        config_dir = os.path.realpath(self.hass.config.config_dir)
        full_path = os.path.realpath(
            path if os.path.isabs(path) else os.path.join(config_dir, path)
        )
        # Any file name is fine (e.g. a dated backup like heating_manager.yaml.20261008):
        # it must be inside the config folder and parse as a heating config.
        if os.path.commonpath([config_dir, full_path]) != config_dir:
            return None, "path_outside_config", full_path
        try:
            with open(full_path, encoding="utf-8") as file:
                content = yaml.safe_load(file)
        except FileNotFoundError:
            return None, "file_not_found", full_path
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return None, "invalid_yaml", full_path
        if not isinstance(content, dict):
            return None, "invalid_yaml", full_path
        return content, None, full_path

    async def async_step_import_yaml(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Read zones (and optionally settings) from a YAML file."""
        errors: dict[str, str] = {}
        placeholders = {"keys": "", "path": ""}
        defaults = {CONF_PATH: DEFAULT_IMPORT_PATH, CONF_IMPORT_SETTINGS: True}
        if user_input is not None:
            defaults = user_input
            content, error, full_path = await self.hass.async_add_executor_job(
                self._load_yaml, user_input[CONF_PATH].strip()
            )
            placeholders["path"] = full_path
            if error:
                errors["base"] = error
            else:
                problems: list[str] = []
                imported = yaml_to_options(content, problems=problems)
                problems += [
                    f"{own} is Heating Manager's own, so it isn't used"
                    for own in drop_own_entities(self.hass, imported[OPT_ZONES])
                ]
                if not imported[OPT_ZONES]:
                    errors["base"] = "no_zones"
                    placeholders["keys"] = ", ".join(map(str, content)) or "(none)"
                else:
                    settings = {
                        key: value
                        for key, value in imported[OPT_SETTINGS].items()
                        if key in content and key in SETTINGS_BY_KEY
                        # Out of range or the like: listed as a problem; leave it as it is
                        and not setting_problem(SETTINGS_BY_KEY[key], content[key])
                    } if user_input.get(CONF_IMPORT_SETTINGS) else {}
                    self._pending_import = {
                        OPT_ZONES: imported[OPT_ZONES],
                        OPT_SETTINGS: settings,
                        CONF_PATH: full_path,
                        "problems": problems,
                    }
                    return await self.async_step_import_yaml_confirm()
        return self.async_show_form(
            step_id="import_yaml",
            data_schema=vol.Schema({
                vol.Required(CONF_PATH, default=defaults[CONF_PATH]): str,
                vol.Optional(CONF_IMPORT_SETTINGS, default=defaults.get(CONF_IMPORT_SETTINGS, True)): bool,
            }),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_import_yaml_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        pending = self._pending_import
        existing_zones = entry_to_runtime(entry)[0]["zones"]

        if user_input is not None:
            self._pending_import = None
            if not user_input.get(CONF_CONFIRM):
                return await self.async_step_init()
            settings = {**self._current_settings(), **pending[OPT_SETTINGS]}
            # Periods in the file are converted with the temperature outside schedule they'll run with
            self._apply_import(pending[OPT_ZONES], settings[CONF_MINIMUM_TEMP])
            return self.async_create_entry(data={**entry.options, OPT_SETTINGS: settings})

        zone_lines = []
        for zone_id, zone in pending[OPT_ZONES].items():
            rooms = len(zone.get(CONF_ROOMS, {}))
            periods = sum(len(p) for p in zone.get(CONF_SCHEDULE, {}).values())
            replaces = " (replaces the existing zone)" if zone_id in existing_zones else ""
            zone_lines.append(
                f"- {zone.get(CONF_NAME, zone_id)}: {rooms} room(s), "
                f"{periods} schedule period(s){replaces}"
            )
        merged = copy.deepcopy(existing_zones)
        merged.update(copy.deepcopy(pending[OPT_ZONES]))
        duplicates = dedupe_trvs(merged)
        warning_blocks = []
        if pending["problems"]:
            warning_blocks.append(
                "Not imported as written:\n" + "\n".join(f"- {problem}" for problem in pending["problems"])
            )
        if duplicates:
            warning_blocks.append(
                "TRVs in more than one room (each will only control the first):\n"
                + "\n".join(f"- {d}" for d in duplicates)
            )
        overlaps = [
            problem
            for zone_id, zone in pending[OPT_ZONES].items()
            for problem in schedule_overlaps(zone.get(CONF_NAME, zone_id), zone.get(CONF_SCHEDULE, {}))
        ]
        if overlaps:
            warning_blocks.append(
                "Schedule periods that overlap (where they do, the earlier one is used):\n"
                + "\n".join(f"- {o}" for o in overlaps)
            )
        warnings = "\n\n".join(warning_blocks)
        return self.async_show_form(
            step_id="import_yaml_confirm",
            data_schema=vol.Schema({vol.Required(CONF_CONFIRM, default=True): bool}),
            description_placeholders={
                "path": pending[CONF_PATH],
                "zones": "\n".join(zone_lines),
                "settings": str(len(pending[OPT_SETTINGS])),
                "warnings": warnings,
            },
        )

    def _apply_import(self, zones: dict[str, dict], outside_temp: float) -> None:
        """Add the imported zones; a zone with the same id is replaced, keeping matching rooms' entities."""
        entry = self.config_entry
        config_entries = self.hass.config_entries
        existing = {sub.data.get(CONF_ZONE_ID): sub for sub in _subentries(entry, SUBENTRY_ZONE)}
        new_zones = {}
        for zone_id, zone in zones.items():
            sub = existing.get(zone_id)
            if sub is None:
                new_zones[zone_id] = zone
                continue
            rooms = [{**room, CONF_ROOM_ID: room_id} for room_id, room in (zone.get(CONF_ROOMS) or {}).items()]
            data = zone_subentry(zone_id, zone, outside_temp=outside_temp)["data"]
            data[CONF_ROOMS] = match_room_ids(
                rooms, list(sub.data.get(CONF_ROOMS) or []), all_room_ids(entry, exclude_zone=zone_id)
            )
            config_entries.async_update_subentry(entry, sub, data=data, title=zone_title(data))
        for data in zones_to_subentries(
            new_zones, taken_room_ids=all_room_ids(entry), outside_temp=outside_temp
        ):
            config_entries.async_add_subentry(entry, ConfigSubentry(**data))

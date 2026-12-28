"""Config entry data model for Heating Manager.

Everything the integration needs is stored in the config entry's options:

    {
        "settings": {<setting key>: value, ...},
        "zones": {
            zone_id: {
                "name": str,
                "heating_demand_mode": str,          # optional per-zone override
                "monitoring_only": bool,             # optional: report only, never heat
                "schedule": {"weekday": [period, ...], "weekend": [period, ...]},
                "rooms": {
                    room_id: {
                        "name": str,
                        "trvs": [climate entity_id, ...],
                        "sensors": [{"temperature": entity_id, "last_seen": entity_id?}, ...],
                        "temperature_offset": float,  # optional
                    },
                },
            },
        },
    }

where a period is {"start": "HH:MM", "end": "HH:MM", "temperature": float}.
Zone and room ids are kept stable (they form the entities' unique ids).
"""
from __future__ import annotations

import copy
from collections.abc import Iterable
from dataclasses import dataclass
import difflib
import logging
import math
from typing import Any

from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .const import (
    CONF_ANALYTICS_ENABLED,
    CONF_ANALYTICS_HISTORY_SIZE,
    CONF_ANALYTICS_MIN_SAMPLES,
    CONF_BOOST_DURATION,
    CONF_CONFIG_FILE,
    CONF_DERIVATIVE_SMOOTHING,
    CONF_END,
    CONF_FALLBACK_MODE,
    CONF_FAILSAFE_MINUTES,
    CONF_SENSOR_TIMEOUT,
    CONF_FROST_PROTECTION_TEMP,
    CONF_HEATING_DEADBAND,
    CONF_HEATING_DEMAND_MODE,
    CONF_MIN_BOILER_OFF_TIME,
    CONF_MAX_HEATING_DURATION,
    CONF_MIN_BOILER_ON_TIME,
    CONF_MINIMUM_TEMP,
    CONF_HEAT_SOURCE,
    CONF_MONITORING_ONLY,
    CONF_OUTDOOR_TEMPERATURE,
    CONF_ROOMS,
    CONF_SCHEDULE,
    CONF_SENSORS,
    CONF_START,
    CONF_TEMPERATURE,
    CONF_TEMPERATURE_OFFSET,
    CONF_TRV_COOLDOWN_OFFSET,
    CONF_TRV_OFFSET_EMA_ALPHA,
    CONF_TRV_OVERSHOOT_ENABLED,
    CONF_TRV_OVERSHOOT_MAX,
    CONF_TRV_OVERSHOOT_THRESHOLD,
    CONF_TRVS,
    CONF_UPDATE_INTERVAL,
    CONF_WEEKDAY,
    CONF_WEEKEND,
    DAY_KEYS,
    CONF_ZONES,
    DEFAULT_ANALYTICS_ENABLED,
    DEFAULT_ANALYTICS_MIN_SAMPLES,
    DEFAULT_BOOST_DURATION,
    DEFAULT_DERIVATIVE_SMOOTHING,
    DEFAULT_FALLBACK_MODE,
    DEFAULT_FROST_PROTECTION_TEMP,
    DEFAULT_HEATING_DEADBAND,
    DEFAULT_HEATING_DEMAND_MODE,
    DEFAULT_MIN_BOILER_OFF_TIME,
    DEFAULT_MAX_HEATING_DURATION,
    DEFAULT_MIN_BOILER_ON_TIME,
    DEFAULT_MINIMUM_TEMP,
    DEFAULT_TRV_COOLDOWN_OFFSET,
    DEFAULT_TRV_OFFSET_EMA_ALPHA,
    DEFAULT_TRV_OVERSHOOT_ENABLED,
    DEFAULT_TRV_OVERSHOOT_MAX,
    DEFAULT_TRV_OVERSHOOT_THRESHOLD,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_FAILSAFE_MINUTES,
    DEFAULT_SENSOR_TIMEOUT,
    DOMAIN,
    MAX_ROOM_OFFSET,
    MAX_TARGET_TEMP,
    MIN_TARGET_TEMP,
    FALLBACK_MODE_LAST_KNOWN,
    FALLBACK_MODE_TRV,
    FALLBACK_MODE_ZONE_AVERAGE,
    HEATING_DEMAND_MODE_ANY_ROOM,
    HEATING_DEMAND_MODE_ZONE_AVERAGE,
)
from .schedule_manager import convert_legacy_schedule, format_time, is_legacy_schedule, parse_time

_LOGGER = logging.getLogger(__name__)

OPT_SETTINGS = "settings"
OPT_ZONES = CONF_ZONES

DAY_TYPES = (CONF_WEEKDAY, CONF_WEEKEND)

HEATING_DEMAND_MODES = [HEATING_DEMAND_MODE_ANY_ROOM, HEATING_DEMAND_MODE_ZONE_AVERAGE]
FALLBACK_MODES = [FALLBACK_MODE_ZONE_AVERAGE, FALLBACK_MODE_TRV, FALLBACK_MODE_LAST_KNOWN]


@dataclass(frozen=True)
class SettingSpec:
    """A global setting: its key, default, kind and allowed range."""

    key: str
    default: Any
    kind: str                      # "float", "int", "bool", "select" or "entity" ("" = none)
    advanced: bool = False
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    unit: str | None = None
    options: tuple[str, ...] = ()


SETTINGS: tuple[SettingSpec, ...] = (
    # Basic
    SettingSpec(CONF_MINIMUM_TEMP, DEFAULT_MINIMUM_TEMP, "float", minimum=5, maximum=30, step=0.5, unit="°C"),
    SettingSpec(CONF_FROST_PROTECTION_TEMP, DEFAULT_FROST_PROTECTION_TEMP, "float", minimum=1, maximum=15, step=0.5, unit="°C"),
    SettingSpec(CONF_HEATING_DEMAND_MODE, DEFAULT_HEATING_DEMAND_MODE, "select", options=tuple(HEATING_DEMAND_MODES)),
    SettingSpec(CONF_FALLBACK_MODE, DEFAULT_FALLBACK_MODE, "select", options=tuple(FALLBACK_MODES)),
    SettingSpec(CONF_SENSOR_TIMEOUT, DEFAULT_SENSOR_TIMEOUT, "int", minimum=10, maximum=720, step=5, unit="min"),
    SettingSpec(CONF_FAILSAFE_MINUTES, DEFAULT_FAILSAFE_MINUTES, "int", minimum=0, maximum=60, step=5, unit="min"),
    SettingSpec(CONF_OUTDOOR_TEMPERATURE, "", "entity"),
    SettingSpec(CONF_HEATING_DEADBAND, DEFAULT_HEATING_DEADBAND, "float", minimum=0.1, maximum=5, step=0.1, unit="°C"),
    SettingSpec(CONF_BOOST_DURATION, DEFAULT_BOOST_DURATION, "int", minimum=1, maximum=480, step=1, unit="min"),
    # Advanced
    SettingSpec(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL, "int", True, 10, 600, 1, "s"),
    SettingSpec(CONF_MIN_BOILER_ON_TIME, DEFAULT_MIN_BOILER_ON_TIME, "int", True, 0, 30, 1, "min"),
    SettingSpec(CONF_MIN_BOILER_OFF_TIME, DEFAULT_MIN_BOILER_OFF_TIME, "int", True, 0, 30, 1, "min"),
    SettingSpec(CONF_MAX_HEATING_DURATION, DEFAULT_MAX_HEATING_DURATION, "int", True, 0, 1440, 15, "min"),
    SettingSpec(CONF_TRV_OVERSHOOT_ENABLED, DEFAULT_TRV_OVERSHOOT_ENABLED, "bool", True),
    SettingSpec(CONF_TRV_OVERSHOOT_MAX, DEFAULT_TRV_OVERSHOOT_MAX, "float", True, 0, 10, 0.5, "°C"),
    SettingSpec(CONF_TRV_OVERSHOOT_THRESHOLD, DEFAULT_TRV_OVERSHOOT_THRESHOLD, "float", True, 0, 3, 0.1, "°C"),
    SettingSpec(CONF_TRV_COOLDOWN_OFFSET, DEFAULT_TRV_COOLDOWN_OFFSET, "float", True, 0, 5, 0.5, "°C"),
    SettingSpec(CONF_TRV_OFFSET_EMA_ALPHA, DEFAULT_TRV_OFFSET_EMA_ALPHA, "float", True, 0.01, 1, 0.01),
    SettingSpec(CONF_ANALYTICS_ENABLED, DEFAULT_ANALYTICS_ENABLED, "bool", True),
    SettingSpec(CONF_ANALYTICS_MIN_SAMPLES, DEFAULT_ANALYTICS_MIN_SAMPLES, "int", True, 2, 50, 1),
    SettingSpec(CONF_DERIVATIVE_SMOOTHING, DEFAULT_DERIVATIVE_SMOOTHING, "float", True, 0.01, 1, 0.01),
)
SETTINGS_BY_KEY = {spec.key: spec for spec in SETTINGS}

def default_schedule(outside_temp: float = DEFAULT_MINIMUM_TEMP) -> list[dict]:
    """A new zone's day: 19 °C from 06:30, back to the temperature outside schedule at 22:00."""
    return [
        {CONF_START: "06:30", CONF_TEMPERATURE: 19.0},
        {CONF_START: "22:00", CONF_TEMPERATURE: float(outside_temp)},
    ]


def _clean_changes(entries: Any) -> list[dict]:
    """A day's valid changes ({start, temperature}), sorted, one per time."""
    changes: dict[int, float] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        start = parse_time(entry.get(CONF_START))
        try:
            temperature = float(entry.get(CONF_TEMPERATURE))
        except (TypeError, ValueError):
            continue
        if start is not None:
            changes.setdefault(start % (24 * 60), temperature)
    return [
        {CONF_START: format_time(minute), CONF_TEMPERATURE: temperature}
        for minute, temperature in sorted(changes.items())
    ]


def schedule_changes(schedule: Any, outside_temp: float) -> dict[str, list[dict]]:
    """A schedule as temperature changes ({start, temperature}, sorted, one per time).

    Pre-3.7 periods (with an end) are converted, keeping exactly the same
    temperature at every time of the week. Days with their own schedule
    (monday ... sunday) are kept when they have changes.
    """
    if not isinstance(schedule, dict):
        return {day: [] for day in DAY_TYPES}
    if is_legacy_schedule(schedule):
        result = convert_legacy_schedule(schedule, outside_temp)
    else:
        result = {day: _clean_changes(schedule.get(day)) for day in DAY_TYPES}
    for day in DAY_KEYS:
        if changes := _clean_changes(schedule.get(day)):
            result[day] = changes
    return result


def default_settings() -> dict[str, Any]:
    return {spec.key: spec.default for spec in SETTINGS}


def coerce_setting(spec: SettingSpec, value: Any) -> Any:
    """Coerce and range-check one setting; fall back to its default if invalid."""
    try:
        if spec.kind == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if spec.kind == "select":
            return value if value in spec.options else spec.default
        if spec.kind == "entity":
            return value if isinstance(value, str) and (value == "" or "." in value) else spec.default
        number = int(value) if spec.kind == "int" else float(value)
        if not math.isfinite(number):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        _LOGGER.warning("Invalid value %r for %s, using default %r", value, spec.key, spec.default)
        return spec.default
    if (spec.minimum is not None and number < spec.minimum) or (
        spec.maximum is not None and number > spec.maximum
    ):
        _LOGGER.warning(
            "%s=%s is outside %s-%s, using default %r",
            spec.key, number, spec.minimum, spec.maximum, spec.default,
        )
        return spec.default
    return number


def setting_problem(spec: SettingSpec, value: Any) -> str | None:
    """What's wrong with a setting in a file, or None. coerce_setting would quietly use the
    default instead, so on an import it's reported and left as it was."""
    if spec.kind == "bool":
        allowed = "true or false"
        ok = isinstance(value, bool) or str(value).strip().lower() in ("0", "1", "true", "false", "yes", "no", "on", "off")
    elif spec.kind == "select":
        allowed = " or ".join(spec.options)
        ok = value in spec.options
    elif spec.kind == "entity":
        allowed = "an entity"
        ok = value in (None, "") or (isinstance(value, str) and valid_entity_id(value))
    else:
        allowed = f"a number from {spec.minimum:g} to {spec.maximum:g}"
        try:
            ok = not isinstance(value, bool) and spec.minimum <= float(value) <= spec.maximum
        except (TypeError, ValueError):
            ok = False
    return None if ok else f"{spec.key}: {value!r} isn't {allowed}, so this setting isn't imported"


def unique_id_for(name: str, existing: set[str] | dict, fallback: str) -> str:
    """Slugify a display name into an id not already in existing."""
    base = slugify(name)
    # slugify() returns "unknown" when nothing usable is left (e.g. "!!!")
    if not base or (base == "unknown" and "unknown" not in name.lower()):
        base = fallback
    candidate, n = base, 2
    while candidate in existing:
        candidate, n = f"{base}_{n}", n + 1
    return candidate


def new_zone(name: str) -> dict[str, Any]:
    return {
        "name": name,
        CONF_SCHEDULE: {day: default_schedule() for day in DAY_TYPES},
        CONF_ROOMS: {},
    }


def period_minutes(period: dict) -> set[int]:
    """Minutes of the day a period covers (handles midnight wrap and all-day)."""
    start, end = parse_time(period.get(CONF_START)), parse_time(period.get(CONF_END))
    if start is None or end is None:
        return set()
    start, end = start % (24 * 60), end % (24 * 60)
    if start == end:
        return set(range(24 * 60))
    if start < end:
        return set(range(start, end))
    return set(range(start, 24 * 60)) | set(range(0, end))


def sort_periods(periods: list[dict]) -> list[dict]:
    return sorted(periods, key=lambda p: parse_time(p.get(CONF_START)) or 0)


def first_overlap(periods: list[dict]) -> str | None:
    """"HH:MM–HH:MM and HH:MM–HH:MM" for the first two periods that overlap, else None."""
    for i, first in enumerate(periods):
        for second in periods[i + 1:]:
            if period_minutes(first) & period_minutes(second):
                return f"{first[CONF_START]}–{first[CONF_END]} and {second[CONF_START]}–{second[CONF_END]}"
    return None


def schedule_overlaps(zone_name: str, schedule: dict) -> list[str]:
    """Describe overlapping periods in a zone's schedule, one line per day type."""
    problems = []
    for day, label in ((CONF_WEEKDAY, "weekdays"), (CONF_WEEKEND, "weekends")):
        if overlap := first_overlap((schedule or {}).get(day) or []):
            problems.append(f"{zone_name} {label}: {overlap}")
    return problems


# ---------------------------------------------------------------------------
# TRVs shared between rooms
# ---------------------------------------------------------------------------
# A TRV in two rooms gets two conflicting setpoints every update and flips
# between them, so each TRV belongs to the first room (in config order) only.

def room_label(zones: dict, zone_id: str, room_id: str) -> str:
    zone = zones.get(zone_id, {})
    room = zone.get(CONF_ROOMS, {}).get(room_id, {})
    return f"{zone.get('name', zone_id)} / {room.get('name', room_id)}"


def dedupe_trvs(zones: dict) -> list[str]:
    """Remove TRVs already used by an earlier room (mutates zones). Returns descriptions."""
    seen: dict[str, tuple[str, str]] = {}
    removed = []
    for zone_id, zone in zones.items():
        rooms = zone.get(CONF_ROOMS) if isinstance(zone, dict) else None
        if not isinstance(rooms, dict):
            continue
        for room_id, room in rooms.items():
            if not isinstance(room, dict):
                continue
            kept = []
            for trv_id in room.get(CONF_TRVS) or []:
                if trv_id in seen:
                    removed.append(
                        f"{trv_id} is already in {room_label(zones, *seen[trv_id])}; "
                        f"not used for {room_label(zones, zone_id, room_id)}"
                    )
                else:
                    seen[trv_id] = (zone_id, room_id)
                    kept.append(trv_id)
            if CONF_TRVS in room:
                room[CONF_TRVS] = kept
    return removed


# ---------------------------------------------------------------------------
# Entity unique ids
# ---------------------------------------------------------------------------
# Prefixed and ':'-separated so ids can't run together. Room ids are unique
# across all zones, so a room keeps its entity when it moves to another zone.

GLOBAL_UNIQUE_ID = "heating_manager:global"


def zone_unique_id(zone_id: str) -> str:
    return f"heating_manager:zone:{zone_id}"


def room_unique_id(room_id: str) -> str:
    return f"heating_manager:room:{room_id}"


def legacy_unique_id_map(zones: dict) -> dict[str, str]:
    """Map older unique ids to current ones, from runtime zones (entry_to_runtime).

    Covers 2.0/2.1 ("heating_manager_{zone}_{room}", which could collide; the
    first room in config order wins, as that's the entity that was created)
    and 2.2 ("heating_manager:room:{zone}:{room}").
    """
    mapping = {"heating_manager_global": GLOBAL_UNIQUE_ID}
    for zone_id, zone in zones.items():
        for room_id, room in (zone.get(CONF_ROOMS) or {}).items():
            old_room_id = room.get("previous_room_id") or room_id
            old_zone_id = room.get("previous_zone_id") or zone_id
            mapping.setdefault(f"heating_manager_{old_zone_id}_{old_room_id}", room_unique_id(room_id))
            mapping.setdefault(f"heating_manager:room:{old_zone_id}:{old_room_id}", room_unique_id(room_id))
        mapping.setdefault(f"heating_manager_{zone_id}_zone", zone_unique_id(zone_id))
    return mapping


# ---------------------------------------------------------------------------
# Subentries: one per zone, holding its rooms
# ---------------------------------------------------------------------------
# Each zone is a subentry whose data includes its rooms, so the integration
# page shows every zone as one card with its room devices inside it.

SUBENTRY_ZONE = "zone"
SUBENTRY_ROOM = "room"          # 3.0/3.1 only: rooms were subentries of their own
CONF_ZONE_ID = "zone_id"
CONF_ROOM_ID = "room_id"
CONF_WEEKEND_SAME = "weekend_same_as_weekday"
# Kept on a room after a migration so its old unique ids still map to it
ROOM_HISTORY_KEYS = ("previous_room_id", "previous_zone_id")


def _count(number: int, singular: str, plural: str) -> str:
    return f"{number} {singular if number == 1 else plural}"


def room_label_for(room_name: str, zone_name: str) -> str:
    """"Downstairs › Lounge": names a room in messages."""
    return f"{zone_name} › {room_name}"


def zone_title(zone: dict) -> str:
    """"Downstairs · 3 rooms" (plus "monitoring only")."""
    rooms = len(zone.get(CONF_ROOMS) or [])
    parts = [zone.get("name", ""), _count(rooms, "room", "rooms") if rooms else "no rooms"]
    if zone.get(CONF_MONITORING_ONLY):
        parts.append("monitoring only")
    return " · ".join(parts)


def clean_sensor(sensor: Any) -> Any:
    """A stored sensor, without a last seen that isn't an entity (3.15 imported `last_seen: true`)."""
    if not isinstance(sensor, dict):
        return sensor
    last_seen = sensor.get("last_seen")
    if last_seen is None or (isinstance(last_seen, str) and valid_entity_id(last_seen)):
        return dict(sensor)
    return {key: value for key, value in sensor.items() if key != "last_seen"}


def stored_room(room_id: str, room: dict, **extra) -> dict[str, Any]:
    """A room as stored in its zone's subentry data."""
    data: dict[str, Any] = {
        CONF_ROOM_ID: room_id,
        "name": room.get("name", room_id),
        CONF_TRVS: list(room.get(CONF_TRVS) or []),
        CONF_SENSORS: [clean_sensor(s) for s in room.get(CONF_SENSORS) or []],
    }
    if room.get(CONF_TEMPERATURE_OFFSET):
        data[CONF_TEMPERATURE_OFFSET] = float(room[CONF_TEMPERATURE_OFFSET])
    for key in ROOM_HISTORY_KEYS:
        if value := extra.get(key, room.get(key)):
            data[key] = value
    return data


def zone_subentry(
    zone_id: str, zone: dict, rooms: list[dict] | None = None, outside_temp: float = DEFAULT_MINIMUM_TEMP
) -> dict[str, Any]:
    """ConfigSubentryData for a zone (from the options/YAML zone structure).

    outside_temp: the temperature outside schedule, for converting pre-3.7 periods.
    """
    schedule = schedule_changes(zone.get(CONF_SCHEDULE) or {}, outside_temp)
    weekday = schedule[CONF_WEEKDAY]
    weekend = schedule[CONF_WEEKEND]
    data: dict[str, Any] = {
        CONF_ZONE_ID: zone_id,
        "name": zone.get("name", zone_id),
        CONF_SCHEDULE: schedule,        # with any days that have their own
        CONF_WEEKEND_SAME: weekday == weekend,
        CONF_ROOMS: list(rooms or []),
    }
    if zone.get(CONF_HEATING_DEMAND_MODE) in HEATING_DEMAND_MODES:
        data[CONF_HEATING_DEMAND_MODE] = zone[CONF_HEATING_DEMAND_MODE]
    if zone.get(CONF_MONITORING_ONLY):
        data[CONF_MONITORING_ONLY] = True
    if zone.get(CONF_HEAT_SOURCE):
        data[CONF_HEAT_SOURCE] = zone[CONF_HEAT_SOURCE]
    return {"subentry_type": SUBENTRY_ZONE, "title": zone_title(data), "unique_id": zone_id, "data": data}


def zones_to_subentries(
    zones: dict, taken_room_ids: set[str] | None = None, outside_temp: float = DEFAULT_MINIMUM_TEMP
) -> list[dict[str, Any]]:
    """Convert the options/YAML zones structure to zone subentry data.

    Room ids must be unique across zones; a clash (e.g. "bathroom" in two
    zones) gets a zone-prefixed id, remembering the old one so its entity
    keeps its entity id. TRVs listed in more than one room stay in the first.
    """
    zones = copy.deepcopy(zones)
    for problem in dedupe_trvs(zones):
        _LOGGER.warning("TRV listed in more than one room: %s", problem)
    taken = set(taken_room_ids or ())
    result = []
    for zone_id, zone in zones.items():
        if not isinstance(zone, dict):
            continue
        rooms = []
        for room_id, room in (zone.get(CONF_ROOMS) or {}).items():
            new_id = room_id
            if new_id in taken:
                new_id = unique_id_for(f"{zone_id}_{room_id}", taken, "room")
            taken.add(new_id)
            rooms.append(stored_room(
                new_id, room,
                previous_room_id=room_id if new_id != room_id else None,
                previous_zone_id=zone_id,
            ))
        result.append(zone_subentry(zone_id, zone, rooms, outside_temp))
    return result


def entry_to_runtime(entry: Any) -> tuple[dict, dict]:
    """Return (config, settings) for the coordinator from a config entry.

    config has the structure the coordinator and climate platform read:
    {"zones": {zone_id: {..., "rooms": {room_id: {...}}}}, "heating_demand_mode": ...}.
    Each zone carries its "subentry_id".
    """
    settings = default_settings()
    for key, value in (entry.options.get(OPT_SETTINGS) or {}).items():
        if key in SETTINGS_BY_KEY:
            settings[key] = coerce_setting(SETTINGS_BY_KEY[key], value)

    zones: dict[str, dict] = {}
    for sub in entry.subentries.values():
        if sub.subentry_type != SUBENTRY_ZONE:
            continue
        data = copy.deepcopy(dict(sub.data))
        stored = dict(data.get(CONF_SCHEDULE) or {})
        if data.get(CONF_WEEKEND_SAME):
            stored[CONF_WEEKEND] = stored.get(CONF_WEEKDAY) or []
        schedule = schedule_changes(stored, settings[CONF_MINIMUM_TEMP])
        if data.get(CONF_WEEKEND_SAME):
            schedule[CONF_WEEKEND] = copy.deepcopy(schedule.get(CONF_WEEKDAY, []))
        zone = {
            "name": data.get("name", sub.title),
            CONF_SCHEDULE: schedule,
            CONF_ROOMS: {},
            "subentry_id": sub.subentry_id,
        }
        for key in (CONF_HEATING_DEMAND_MODE, CONF_MONITORING_ONLY, CONF_HEAT_SOURCE):
            if data.get(key):
                zone[key] = data[key]
        for room in data.get(CONF_ROOMS) or []:
            room = dict(room)
            room[CONF_SENSORS] = [clean_sensor(s) for s in room.get(CONF_SENSORS) or []]
            zone[CONF_ROOMS][room.pop(CONF_ROOM_ID)] = room
        zones[data[CONF_ZONE_ID]] = zone
    for problem in dedupe_trvs(zones):
        _LOGGER.warning("TRV assigned to more than one room: %s", problem)
    return {CONF_ZONES: zones, CONF_HEATING_DEMAND_MODE: settings[CONF_HEATING_DEMAND_MODE]}, settings


def all_room_ids(entry: Any, exclude_zone: str | None = None) -> set[str]:
    """Room ids in use (room ids are unique across zones)."""
    return {
        room.get(CONF_ROOM_ID)
        for sub in entry.subentries.values()
        if sub.subentry_type == SUBENTRY_ZONE and sub.data.get(CONF_ZONE_ID) != exclude_zone
        for room in sub.data.get(CONF_ROOMS) or []
    }


def match_room_ids(new_rooms: list[dict], old_rooms: list[dict], taken: set[str]) -> list[dict]:
    """Give each room from the zone form the id (and history) of the room it was.

    The form can't carry ids, so a room keeps its id, and so its entity, if
    it has the same id (YAML import), else the same name, else the same TRVs
    and sensors (it was renamed), else the same position in an
    unchanged-length list with some of the same devices (or none before and
    after). Otherwise it's new: it mustn't take over another room's state,
    such as being switched off.
    """
    unused = list(old_rooms)
    taken = set(taken)

    def take(predicate) -> dict | None:
        for old in unused:
            if predicate(old):
                unused.remove(old)
                return old
        return None

    def devices(room: dict) -> tuple:
        sensors = [s["temperature"] if isinstance(s, dict) else s for s in room.get(CONF_SENSORS) or []]
        return (sorted(room.get(CONF_TRVS) or []), sorted(sensors))

    def related(room: dict, old: dict) -> bool:
        new_ids, old_ids = ({e for ids in devices(r) for e in ids} for r in (room, old))
        return bool(new_ids & old_ids) or not (new_ids or old_ids)

    matched: list[dict | None] = [
        take(lambda old, room_id=room.get(CONF_ROOM_ID): old[CONF_ROOM_ID] == room_id) if room.get(CONF_ROOM_ID) else None
        for room in new_rooms
    ]
    for index, room in enumerate(new_rooms):
        if matched[index] is None:
            name = room["name"].casefold()
            matched[index] = take(lambda old, name=name: old["name"].casefold() == name)
    for index, room in enumerate(new_rooms):
        if matched[index] is None and any(devices(room)):
            matched[index] = take(lambda old, room=room: devices(old) == devices(room))
    if len(new_rooms) == len(old_rooms):
        for index in range(len(new_rooms)):
            if matched[index] is None and old_rooms[index] in unused and related(new_rooms[index], old_rooms[index]):
                unused.remove(old_rooms[index])
                matched[index] = old_rooms[index]

    taken.update(old[CONF_ROOM_ID] for old in old_rooms)
    result = []
    for room, old in zip(new_rooms, matched):
        if old is not None:
            result.append(stored_room(old[CONF_ROOM_ID], {**room, **{k: old[k] for k in ROOM_HISTORY_KEYS if k in old}}))
        else:
            room_id = unique_id_for(room.get(CONF_ROOM_ID) or room["name"], taken, "room")
            taken.add(room_id)
            result.append(stored_room(room_id, room))
    return result


# ---------------------------------------------------------------------------
# YAML import
# ---------------------------------------------------------------------------

ZONE_YAML_KEYS = (
    "name", CONF_SCHEDULE, CONF_ROOMS, CONF_HEATING_DEMAND_MODE, CONF_MONITORING_ONLY, CONF_HEAT_SOURCE,
)
ROOM_YAML_KEYS = ("name", CONF_TRVS, CONF_SENSORS, CONF_TEMPERATURE_OFFSET)
# Fine in the file, but not settings (any more)
OTHER_YAML_KEYS = (CONF_ZONES, CONF_CONFIG_FILE, CONF_ANALYTICS_HISTORY_SIZE)


def _import_temperature(where: str, entry: dict, problems: list[str]) -> float | None:
    """A schedule entry's temperature. One that can't be right isn't imported; one that's
    only too low is raised: leaving out a night-time change would heat all night."""
    value = entry.get(CONF_TEMPERATURE)
    try:
        temperature = float(value)
    except (TypeError, ValueError):
        temperature = math.nan
    if not temperature <= MAX_TARGET_TEMP:      # also when it's not a number
        problems.append(
            f"{where}: {value} isn't a temperature from {MIN_TARGET_TEMP:g} to {MAX_TARGET_TEMP:g} °C; "
            "that schedule entry is left out"
        )
        return None
    if temperature < MIN_TARGET_TEMP:
        problems.append(f"{where}: {value} °C raised to the lowest possible, {MIN_TARGET_TEMP:g} °C")
        return MIN_TARGET_TEMP
    return temperature


def _check_keys(where: str, data: dict, known: Iterable[str], problems: list[str]) -> None:
    """Report keys that mean nothing here: a typo would otherwise silently lose what's in it."""
    known = list(known)
    for key in data:
        if key not in known:
            close = difflib.get_close_matches(str(key), known, 1)
            hint = f" (did you mean {close[0]!r}?)" if close else ""
            problems.append(f"{where}: {str(key)!r} isn't known here, so it's ignored{hint}")


def _check_time(where: str, entry: dict, problems: list[str]) -> None:
    """Unquoted times reach us as numbers: 6:30 as its minutes (390), but 6 as 00:06."""
    start = entry.get(CONF_START)
    if isinstance(start, int) and not isinstance(start, bool) and 0 < start < 60:
        problems.append(f"{where}: start {start} was read as {format_time(start)}; write times like \"06:00\"")


def _normalise_schedule(zone_name: str, schedule: Any, problems: list[str]) -> dict[str, list[dict]]:
    """A YAML schedule, cleaned up: pre-3.7 periods (start, end) or changes (start only).

    Periods are kept as periods here (the import screen reports their overlaps);
    they're converted to changes when the zone is created.
    """
    result: dict[str, list[dict]] = {day: [] for day in DAY_TYPES}
    if schedule is not None and not isinstance(schedule, dict):
        problems.append(f"{zone_name}: the schedule must have weekday and weekend lists in it, so it's left out")
    if not isinstance(schedule, dict):
        return result
    _check_keys(f"{zone_name}, schedule", schedule, (*DAY_TYPES, *DAY_KEYS), problems)
    legacy = is_legacy_schedule(schedule)
    for day in DAY_TYPES:
        for period in _as_list(schedule.get(day)):
            if not isinstance(period, dict):
                problems.append(f"{zone_name}, {day}: {period!r} isn't a schedule entry")
                continue
            start, end = parse_time(period.get(CONF_START)), parse_time(period.get(CONF_END))
            if start is None or (legacy and end is None):
                problems.append(f"{zone_name}, {day}: no valid time in {period}; that schedule entry is left out")
                continue
            where = f"{zone_name}, {day} {format_time(start)}"
            _check_keys(where, period, (CONF_START, CONF_END, CONF_TEMPERATURE), problems)
            _check_time(where, period, problems)
            temperature = _import_temperature(where, period, problems)
            if temperature is None:
                continue
            entry = {CONF_START: format_time(start % (24 * 60)), CONF_TEMPERATURE: temperature}
            if legacy:
                # "24:00" becomes "00:00": an end of midnight (00:00-24:00 is all day either way)
                entry[CONF_END] = format_time(end % (24 * 60))
            result[day].append(entry)
        result[day] = sort_periods(result[day])
    # Days with their own schedule: changes (start, temperature) only
    for day in DAY_KEYS:
        entries = []
        for entry in _as_list(schedule.get(day)):
            start = parse_time(entry.get(CONF_START)) if isinstance(entry, dict) else None
            if start is None:
                problems.append(f"{zone_name}, {day}: no valid time in {entry}; that schedule entry is left out")
                continue
            where = f"{zone_name}, {day} {format_time(start)}"
            _check_keys(where, entry, (CONF_START, CONF_END, CONF_TEMPERATURE), problems)
            _check_time(where, entry, problems)
            if CONF_END in entry:
                problems.append(
                    f"{where}: a single day's entries have no end, so it lasts until the next one: "
                    "add an entry for when it should change back"
                )
            temperature = _import_temperature(where, entry, problems)
            if temperature is not None:
                entries.append({CONF_START: format_time(start % (24 * 60)), CONF_TEMPERATURE: temperature})
        if changes := _clean_changes(entries):
            result[day] = changes
    return result


def _as_list(value: Any) -> list:
    """A YAML list, or a single item written without one."""
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def _normalise_trvs(where: str, trvs: Any, problems: list[str]) -> list[str]:
    result = []
    for item in _as_list(trvs):
        # "climate.a, climate.b" is a common way to write a list of entities
        for trv in item.split(",") if isinstance(item, str) else [item]:
            trv = trv.strip() if isinstance(trv, str) else trv
            if isinstance(trv, str) and trv.startswith("climate.") and valid_entity_id(trv):
                result.append(trv)
            elif trv != "":
                problems.append(f"{where}: {trv!r} isn't a climate entity, so it isn't used as a TRV")
    return result


def _normalise_sensors(where: str, sensors: Any, problems: list[str]) -> list[dict]:
    result = []
    for item in _as_list(sensors):
        for sensor in item.split(",") if isinstance(item, str) else [item]:
            entry = sensor if isinstance(sensor, dict) else {"temperature": sensor}
            _check_keys(f"{where}, sensor", entry, ("temperature", "last_seen"), problems)
            entity_id = entry.get("temperature")
            entity_id = entity_id.strip() if isinstance(entity_id, str) else entity_id
            if entity_id == "":
                continue
            if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
                problems.append(f"{where}: {entity_id!r} isn't an entity, so it isn't used as a sensor")
                continue
            last_seen = entry.get("last_seen") or None
            if last_seen is not None and not (isinstance(last_seen, str) and valid_entity_id(last_seen)):
                problems.append(
                    f"{where}: last_seen of {entity_id} must be an entity, not {last_seen!r}, so it isn't used"
                )
                last_seen = None
            result.append({"temperature": entity_id, **({"last_seen": last_seen} if last_seen else {})})
    return result


def drop_own_entities(hass: HomeAssistant, zones: dict[str, dict]) -> list[str]:
    """Take Heating Manager's own entities out of these zones (runtime layout), saying which.

    A room that uses its own (or another room's) climate entity as a TRV sets its own
    target, which then climbs to the maximum by itself.
    """
    problems = []
    for zone_id, zone in zones.items():
        name = zone.get("name", zone_id)
        if is_own_entity(hass, zone.get(CONF_HEAT_SOURCE)):
            problems.append(f"{zone.pop(CONF_HEAT_SOURCE)} (heat source of {name})")
        for room_id, room in (zone.get(CONF_ROOMS) or {}).items():
            where = f"{name} / {room.get('name', room_id)}"
            for key, kind in ((CONF_TRVS, "TRV"), (CONF_SENSORS, "temperature sensor")):
                kept = []
                for item in room.get(key) or []:
                    entity_id = item.get("temperature") if isinstance(item, dict) else item
                    if is_own_entity(hass, entity_id):
                        problems.append(f"{entity_id} ({kind} in {where})")
                    else:
                        kept.append(item)
                if key in room:
                    room[key] = kept
    return problems


def is_own_entity(hass: HomeAssistant, entity_id: str | None) -> bool:
    entity = er.async_get(hass).async_get(entity_id) if entity_id else None
    return entity is not None and entity.platform == DOMAIN


def yaml_to_options(
    heating_config: dict, conf: dict | None = None, problems: list[str] | None = None
) -> dict[str, Any]:
    """Convert heating_manager.yaml (plus configuration.yaml overrides) to entry options.

    Settings precedence matches the old YAML setup: heating_manager.yaml, then
    configuration.yaml, then defaults. Anything that can't be imported as written is
    logged, and added to problems.
    """
    problems = [] if problems is None else problems
    conf = conf or {}
    heating_config = heating_config if isinstance(heating_config, dict) else {}

    settings = {}
    for spec in SETTINGS:
        value = heating_config.get(spec.key, conf.get(spec.key, spec.default))
        if problem := setting_problem(spec, value):
            problems.append(problem)
        settings[spec.key] = coerce_setting(spec, value)

    _check_keys("The file", heating_config, (*SETTINGS_BY_KEY, *OTHER_YAML_KEYS), problems)

    zones: dict[str, dict] = {}
    yaml_zones = heating_config.get(CONF_ZONES) or {}
    if not isinstance(yaml_zones, dict):
        problems.append("zones: must be a mapping of zone names, not a list")
        yaml_zones = {}
    for zone_id, zone in yaml_zones.items():
        if not isinstance(zone, dict):
            problems.append(f"Zone {zone_id} isn't a mapping, so it's left out")
            continue
        zone_id = str(zone_id)
        name = str(zone.get("name") or zone_id)
        _check_keys(name, zone, ZONE_YAML_KEYS, problems)
        zone_options: dict[str, Any] = {
            "name": name,
            CONF_SCHEDULE: _normalise_schedule(name, zone.get(CONF_SCHEDULE), problems),
            CONF_ROOMS: {},
        }
        if zone.get(CONF_HEATING_DEMAND_MODE) in HEATING_DEMAND_MODES:
            zone_options[CONF_HEATING_DEMAND_MODE] = zone[CONF_HEATING_DEMAND_MODE]
        elif zone.get(CONF_HEATING_DEMAND_MODE):
            problems.append(
                f"{name}: heating_demand_mode {zone[CONF_HEATING_DEMAND_MODE]!r} isn't "
                f"{' or '.join(HEATING_DEMAND_MODES)}; it uses the default"
            )
        monitoring_only = zone.get(CONF_MONITORING_ONLY) or False
        if str(monitoring_only).strip().lower() in ("true", "yes", "on", "1"):
            zone_options[CONF_MONITORING_ONLY] = True
        elif str(monitoring_only).strip().lower() not in ("false", "no", "off", "0"):
            problems.append(f"{name}: monitoring_only {monitoring_only!r} isn't true or false, so the zone is heated")
        if heat_source := zone.get(CONF_HEAT_SOURCE):
            if isinstance(heat_source, str) and valid_entity_id(heat_source):
                zone_options[CONF_HEAT_SOURCE] = heat_source
            else:
                problems.append(f"{name}: heat_source {heat_source!r} isn't an entity, so it isn't used")
        if not any(zone_options[CONF_SCHEDULE].values()):
            problems.append(
                f"{name}: no schedule, so it stays at the temperature outside schedule "
                f"({settings[CONF_MINIMUM_TEMP]:g} °C) all day; add one in the zone's form"
            )
        rooms = zone.get(CONF_ROOMS) or {}
        if not isinstance(rooms, dict):
            problems.append(f"{name}: rooms must be a mapping of room names, not a list, so none are imported")
        elif not rooms:
            problems.append(f"{name}: no rooms")
        if isinstance(rooms, dict):
            for room_id, room in rooms.items():
                if not isinstance(room, dict):
                    problems.append(f"Room {name} / {room_id} isn't a mapping, so it's left out")
                    continue
                where = f"{name} / {room.get('name') or room_id}"
                _check_keys(where, room, ROOM_YAML_KEYS, problems)
                room_options: dict[str, Any] = {
                    "name": str(room.get("name") or room_id),
                    CONF_TRVS: _normalise_trvs(where, room.get(CONF_TRVS), problems),
                    CONF_SENSORS: _normalise_sensors(where, room.get(CONF_SENSORS), problems),
                }
                if not room_options[CONF_TRVS] and not zone_options.get(CONF_MONITORING_ONLY):
                    problems.append(f"{where}: no TRVs, so its temperature counts but nothing heats it")
                try:
                    offset = float(room.get(CONF_TEMPERATURE_OFFSET) or 0.0)
                except (TypeError, ValueError):
                    offset = math.nan
                if not abs(offset) <= MAX_ROOM_OFFSET:
                    problems.append(
                        f"{where}: temperature_offset {room[CONF_TEMPERATURE_OFFSET]} isn't from "
                        f"-{MAX_ROOM_OFFSET:g} to {MAX_ROOM_OFFSET:g} °C; imported without an offset"
                    )
                    offset = 0.0
                if offset:
                    room_options[CONF_TEMPERATURE_OFFSET] = offset
                zone_options[CONF_ROOMS][str(room_id)] = room_options
        zones[zone_id] = zone_options

    for problem in problems:
        _LOGGER.warning("Importing: %s", problem)
    for problem in dedupe_trvs(zones):
        _LOGGER.warning("Importing: TRV listed in more than one room: %s", problem)
    for zone in zones.values():
        for problem in schedule_overlaps(zone["name"], zone[CONF_SCHEDULE]):
            _LOGGER.warning("Importing: schedule periods overlap (%s); fix them in the zone's form", problem)
    return {OPT_SETTINGS: settings, OPT_ZONES: zones}


# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------

"""Climate platform for Heating Manager."""
from __future__ import annotations

import functools
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback, async_get_current_platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_BOOST_DURATION,
    ATTR_BOOST_TEMP,
    DOMAIN,
    MAX_BOOST_DURATION,
    MAX_BOOST_TEMP,
    MIN_BOOST_DURATION,
    SERVICE_CLEAR_BOOST,
    SERVICE_SET_BOOST,
    SERVICE_SKIP_TO_NEXT,
)
from .coordinator import HeatingManagerCoordinator
from .entry_data import GLOBAL_UNIQUE_ID, room_unique_id, zone_unique_id
from .units import from_celsius, system_unit, to_celsius

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up climate entities from a config entry."""
    coordinator: HeatingManagerCoordinator = entry.runtime_data

    # Zone and room entities belong to their zone's subentry, so HA lists each
    # zone with its rooms and removes them when the zone is deleted. The global
    # entity belongs to the entry itself.
    global_entity = GlobalClimate(coordinator)
    by_subentry: list[tuple[str | None, ClimateEntity]] = []
    for zone_id, zone_data in coordinator.config.get("zones", {}).items():
        if not isinstance(zone_data, dict):
            continue
        by_subentry.append((zone_data.get("subentry_id"), ZoneClimate(coordinator, zone_id, zone_data)))
        for room_id, room_config in zone_data.get("rooms", {}).items():
            by_subentry.append(
                (zone_data.get("subentry_id"), RoomClimate(coordinator, zone_id, room_id, room_config))
            )

    _async_remove_stale_entities(
        hass, entry, {global_entity.unique_id, *(e.unique_id for _, e in by_subentry)}
    )
    async_add_entities([global_entity])
    for subentry_id, entity in by_subentry:
        async_add_entities([entity], config_subentry_id=subentry_id)

    # Register entity services
    platform = async_get_current_platform()

    platform.async_register_entity_service(
        SERVICE_SET_BOOST,
        {
            vol.Optional(ATTR_BOOST_DURATION): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_BOOST_DURATION, max=MAX_BOOST_DURATION)
            ),
            # In Home Assistant's unit system (°C or °F); range-checked after conversion
            vol.Optional(ATTR_BOOST_TEMP): vol.Coerce(float),
        },
        "async_set_boost_service",
    )

    platform.async_register_entity_service(
        SERVICE_CLEAR_BOOST,
        {},
        "async_clear_boost_service",
    )
    platform.async_register_entity_service(
        SERVICE_SKIP_TO_NEXT,
        {},
        "async_skip_to_next_service",
    )


@callback
def _async_remove_stale_entities(
    hass: HomeAssistant, entry: ConfigEntry, unique_ids: set[str | None]
) -> None:
    """Remove climate entities and devices for zones/rooms deleted in the Configure menu.

    The other platforms remove their own entities (see entity.py).
    """
    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity.domain == "climate" and entity.unique_id not in unique_ids:
            ent_reg.async_remove(entity.entity_id)

    dev_reg = dr.async_get(hass)
    zones = entry.runtime_data.config.get("zones", {})
    keep = {GLOBAL_DEVICE_ID}
    for zone_id, zone in zones.items():
        keep.add(_zone_device_id(zone_id))
        keep.update(_room_device_id(room_id) for room_id in zone.get("rooms", {}))
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        identifiers = {ident for domain, ident in device.identifiers if domain == DOMAIN}
        if identifiers and not identifiers & keep:
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


GLOBAL_DEVICE_ID = "global"


def _zone_device_id(zone_id: str) -> str:
    return f"zone_{zone_id}"


def _zone_device_info(coordinator: HeatingManagerCoordinator, zone_id: str) -> DeviceInfo:
    zone = coordinator.config.get("zones", {}).get(zone_id, {})
    return DeviceInfo(
        identifiers={(DOMAIN, _zone_device_id(zone_id))},
        name=zone.get("name", zone_id),
        manufacturer="Heating Manager",
        model="Heating zone",
    )


def _room_device_id(room_id: str) -> str:
    return f"room_{room_id}"


def _room_device_info(coordinator: HeatingManagerCoordinator, zone_id: str, room_id: str) -> DeviceInfo:
    """Each room is its own device, linked to its zone's device by async_link_room_devices."""
    zone = coordinator.config.get("zones", {}).get(zone_id, {})
    room = zone.get("rooms", {}).get(room_id, {})
    return DeviceInfo(
        identifiers={(DOMAIN, _room_device_id(room_id))},
        name=f"{zone.get('name', zone_id)} {room.get('name', room_id)}",
        manufacturer="Heating Manager",
        model="Heating room",
    )


@callback
def async_link_room_devices(hass: HomeAssistant, entry: ConfigEntry, zones: dict) -> None:
    """Show each room's device as connected via its zone's device.

    Done in the registry once both exist: DeviceInfo's via_device is
    deprecated, and its replacement (via_device_id) isn't in older HA.
    """
    dev_reg = dr.async_get(hass)
    by_identifier = {
        ident: device
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
        for domain, ident in device.identifiers
        if domain == DOMAIN
    }
    for zone_id, zone in zones.items():
        zone_device = by_identifier.get(_zone_device_id(zone_id))
        if zone_device is None:
            continue
        for room_id in zone.get("rooms", {}):
            room_device = by_identifier.get(_room_device_id(room_id))
            if room_device is not None and room_device.via_device_id != zone_device.id:
                dev_reg.async_update_device(room_device.id, via_device_id=zone_device.id)


def _global_device_info() -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, GLOBAL_DEVICE_ID)},
        name="Heating Manager",
        manufacturer="Heating Manager",
        model="Heating controller",
    )


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def _boost_temperature(hass: HomeAssistant, temperature: float | None) -> float | None:
    """A set_boost temperature (in the system unit) in °C, checked against the boost range."""
    if temperature is None:
        return None
    unit = system_unit(hass)
    celsius = to_celsius(temperature, unit)
    if not 5.0 <= celsius <= MAX_BOOST_TEMP:
        raise ServiceValidationError(
            f"Boost temperature must be between {from_celsius(5.0, unit):g} and "
            f"{from_celsius(MAX_BOOST_TEMP, unit):g} {unit}"
        )
    return celsius


def _public_override(override: dict | None) -> dict[str, Any]:
    """A manual override as shown in attributes."""
    override = override or {}
    return {
        "active": bool(override.get("active")),
        "temperature": override.get("temperature"),
        "skipped": bool(override.get("skipped")),
        # When its temperature next changes (None if never)
        "until": override.get("until"),
        "until_tomorrow": bool(override.get("until_tomorrow")),
        "until_timestamp": override.get("until_timestamp"),
    }


def _room_override(zone_data: dict, room_data: dict) -> dict[str, Any]:
    """The override a room is under: its own, else its zone's (from_zone), at the room's
    actual target (offset included). None if it follows the schedule by choice."""
    own = room_data.get("manual_room_override") or {}
    if own.get("active") or own.get("follows_schedule"):
        return {**_public_override(own), "from_zone": False}
    zone = zone_data.get("manual_zone_override") or {}
    if zone.get("active") and not room_data.get("off") and not room_data.get("boost"):
        return {
            **_public_override(zone),
            "temperature": room_data.get("target_temperature"),
            "from_zone": True,
        }
    return {**_public_override(None), "from_zone": False}


# Details that change at every update. Kept out of the database: they'd add tens of MB a day.
UNRECORDED_ATTRIBUTES = frozenset({"boost", "heating_analytics", "schedule", "sensors", "trv_control"})


def _one_change(method):
    """Treat everything an action changes as one change (see batch_changes)."""
    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        async with self.coordinator.batch_changes():
            return await method(self, *args, **kwargs)
    return wrapper


async def _async_boost_rooms(
    coordinator: HeatingManagerCoordinator,
    zone_ids: list[str],
    place: str,
    duration: int | None,
    temperature: float | None,
) -> None:
    """set_boost on a zone or the whole house: boost each of its rooms that can be boosted."""
    rooms = [
        (zone_id, room_id)
        for zone_id in zone_ids
        for room_id, room_config in coordinator.config.get("zones", {}).get(zone_id, {}).get("rooms", {}).items()
        if room_config.get("sensors")
    ]
    if not rooms:
        raise ServiceValidationError(f"{place} has no rooms that can be boosted (boosting needs temperature sensors)")
    for zone_id, room_id in rooms:
        await coordinator.set_boost(zone_id, room_id, duration, temperature)


async def _async_clear_boost_rooms(coordinator: HeatingManagerCoordinator, zone_ids: list[str]) -> None:
    """clear_boost on a zone or the whole house: end every room's boost."""
    for zone_id in zone_ids:
        for room_id in coordinator.config.get("zones", {}).get(zone_id, {}).get("rooms", {}):
            await coordinator.clear_boost(zone_id, room_id)


class RoomClimate(CoordinatorEntity, ClimateEntity):
    """Climate entity representing a heating room."""

    _unrecorded_attributes = UNRECORDED_ATTRIBUTES

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )
    # "manual": a temperature set on the room itself, until the schedule changes
    _attr_preset_modes = ["schedule", "manual", "away", "boost", "skip_to_next"]
    _attr_translation_key = "room"

    def __init__(
        self,
        coordinator: HeatingManagerCoordinator,
        zone_id: str,
        room_id: str,
        room_config: dict,
    ) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator)

        self._zone_id = zone_id
        self._room_id = room_id
        self._room_config = room_config
        # The room device's main entity, named like "Downstairs Lounge"
        self._attr_has_entity_name = True
        self._attr_name = None
        self._attr_unique_id = room_unique_id(room_id)
        self._attr_device_info = _room_device_info(coordinator, zone_id, room_id)

    @property
    def current_temperature(self) -> float | None:
        """Return the current temperature."""
        if not self.coordinator.data:
            return None

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})
        room_data = rooms.get(self._room_id, {})

        return room_data.get("temperature")

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature."""
        if not self.coordinator.data:
            return None

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})
        room_data = rooms.get(self._room_id, {})

        return room_data.get("target_temperature")

    @property
    def hvac_mode(self) -> HVACMode:
        """Return the current HVAC mode."""
        if self.coordinator.is_room_off(self._zone_id, self._room_id):
            return HVACMode.OFF
        return HVACMode.HEAT

    @property
    def hvac_action(self) -> HVACAction:
        """Return the current HVAC action."""
        zone_data = (self.coordinator.data or {}).get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})
        room_data = rooms.get(self._room_id, {})

        # An off room is only ever heated to keep it from freezing
        if self.hvac_mode == HVACMode.OFF and not room_data.get("frost_protection"):
            return HVACAction.OFF

        # Check if this room needs heating
        if room_data.get("needs_heating", False):
            return HVACAction.HEATING

        return HVACAction.IDLE

    @property
    def preset_mode(self) -> str:
        """Return the current preset mode."""
        if self.coordinator.away_mode:
            return "away"

        # Check if this room has an active boost
        if not self.coordinator.data:
            return "schedule"

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})
        room_data = rooms.get(self._room_id, {})

        if room_data.get("boost"):
            return "boost"

        # Reported so choosing "schedule" (e.g. in the more-info dialog) can clear it.
        # Without an override of its own, the room follows its zone's.
        override = _room_override(zone_data, room_data)
        if override["skipped"]:
            return "skip_to_next"
        if override["active"]:
            return "manual"

        return "schedule"

    @property
    def min_temp(self) -> float:
        """Return the minimum temperature."""
        return 5.0

    @property
    def max_temp(self) -> float:
        """Return the maximum temperature."""
        return 30.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        if not self.coordinator.data:
            return {}

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})
        room_data = rooms.get(self._room_id, {})

        boost = room_data.get("boost")

        attrs = {
            # Identification
            "zone_id": self._zone_id,
            "zone_name": zone_data.get("name"),
            "room_id": self._room_id,

            # Heating status
            "needs_heating": room_data.get("needs_heating", False),
            # Wants heat and the zone's heat source is on (what the heating rate learns from)
            "heated": room_data.get("heated", False),
            # Its sensor is faulty, so it's heated by its TRVs' own temperature: sensors_stale
            # or sensor_stuck
            "watchdog": room_data.get("watchdog"),
            # Being heated because it's close to freezing
            "frost_protection": room_data.get("frost_protection", False),
            "away_mode": self.coordinator.away_mode,

            # Boost information (grouped)
            "boost": {
                "temperature": boost.get("temperature") if boost else None,
                "end_time": boost.get("end_time").isoformat() if boost and boost.get("end_time") else None,
                "duration_minutes": boost.get("duration") if boost else None,
                "time_remaining_minutes": self._calculate_time_remaining(boost) if boost else None,
            },

            # Manual override information
            "manual_override": _room_override(
                self.coordinator.data.get(self._zone_id, {}), room_data
            ),

            # Sensor information
            "sensors": room_data.get("sensors_status", []),
        }

        # Add TRV offset information for monitoring intelligent control
        trv_offset_info = room_data.get("trv_offset_info", {})
        if trv_offset_info:
            trv_list = []
            for trv_id, data in trv_offset_info.items():
                trv_entry = {
                    "entity_id": trv_id,
                    "internal_temp": round(data["trv_internal_temp"], 1) if data["trv_internal_temp"] is not None else None,
                    "current_offset": round(data["current_offset"], 1) if data["current_offset"] is not None else None,
                    "learned_offset": round(data["average_offset"], 1) if data["average_offset"] is not None else None,
                    "setpoint": round(data["trv_setpoint"], 1) if data["trv_setpoint"] is not None else None,
                    # A raise held back while no heat can reach the room
                    "held": data.get("held", False),
                }
                trv_list.append(trv_entry)

            attrs["trv_control"] = {
                "enabled": self.coordinator.trv_controller.enabled,
                "trvs": trv_list,
            }

        # Add heating analytics if available
        analytics = room_data.get("heating_analytics")
        if analytics:
            attrs["heating_analytics"] = {
                # Learned from whole heated stretches: warm-up, then rate once warming
                "heating": {
                    "rate_per_hour": _round(analytics.get("heating_rate")),
                    "warm_up_minutes": analytics.get("warm_up_minutes"),
                    "stretches": analytics.get("heating_stretches", 0),
                    "logged": analytics.get("logged_stretches", 0),
                    # The radiators' own rate before losses to outside, and the rate it
                    # gives at today's outdoor temperature (needs heat loss)
                    "power_per_hour": _round(analytics.get("heating_power")),
                    "expected_rate_per_hour": _round(analytics.get("expected_heating_rate")),
                },
                # Learned from stretches without heat; heat loss needs an outdoor temperature
                "cooling": {
                    "rate_per_hour": _round(analytics.get("cooling_rate")),
                    "heat_loss_per_degree": _round(analytics.get("heat_loss_per_degree"), 3),
                    "stretches": analytics.get("cooling_stretches", 0),
                },
                # After heating stops: how far the room keeps rising, and how long until it peaks
                "overrun": {
                    "rise": _round(analytics.get("overrun_rise")),
                    "minutes": analytics.get("overrun_minutes"),
                    "stretches": analytics.get("overrun_stretches", 0),
                },
                "current": {
                    "state": analytics.get("current_state"),
                    "minutes": analytics.get("current_minutes"),
                    "rate_per_hour": _round(analytics.get("rate_so_far")),
                    "trend": analytics.get("trend"),
                    # Still warming from radiators after heating stopped
                    "overrun": analytics.get("current_overrun"),
                },
                "estimated_time_to_target": {
                    "minutes": analytics.get("eta_minutes"),
                    "timestamp": analytics.get("eta_timestamp"),
                    "confidence_percent": round(analytics.get("confidence", 0) * 100),
                    # warming, cooling, or why there's no estimate: still_warming,
                    # not_cooling, not_reaching, not_before_target_changes
                    "status": analytics.get("eta_status"),
                    "expected_peak": _round(analytics.get("expected_peak")),
                    "expected_peak_minutes": analytics.get("expected_peak_minutes"),
                },
            }

        return attrs

    def _calculate_time_remaining(self, boost: dict) -> int | None:
        """Calculate minutes remaining in boost."""

        if not boost or "end_time" not in boost:
            return None

        end_time = boost["end_time"]
        current_time = dt_util.now()

        if end_time > current_time:
            delta = end_time - current_time
            return int(delta.total_seconds() / 60)

        return 0

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Switch the room off (TRVs held at minimum, heated only against frost) or back on."""
        await self.coordinator.set_room_off(
            self._zone_id, self._room_id, hvac_mode == HVACMode.OFF
        )
        self.async_write_ha_state()

    @_one_change
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature.

        Behaviour depends on whether boost is active:

        With boost active:
          - temp == schedule  → clear boost + manual override (revert to schedule)
          - temp < schedule   → clear boost, set manual override at lower temp
          - temp > schedule   → keep boost but update its target temperature

        Without boost:
          - temp == schedule  → clear manual override (revert to schedule)
          - any other temp    → set manual override

        "schedule" here is the room's default target: the schedule (or zone
        override) with the room's temperature_offset applied.
        """
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        current_time = dt_util.now()
        # What the room targets without a room-level override: schedule (or zone
        # override) plus the room's temperature_offset, as shown in the UI.
        scheduled_temp = self.coordinator.get_room_default_temperature(
            self._zone_id, self._room_id, current_time
        )

        # Check boost_manager directly — it's updated synchronously before the
        # coordinator refresh, so coordinator.data may still reflect the old state.
        boost_info = self.coordinator.boost_manager.get_boost_info(
            self._zone_id, self._room_id, current_time
        )

        _TEMP_TOLERANCE = 0.05  # °C — treat as "equal to schedule" within this margin

        if boost_info:
            if abs(temperature - scheduled_temp) <= _TEMP_TOLERANCE:
                await self.coordinator.clear_boost(self._zone_id, self._room_id)
                await self.coordinator.clear_manual_room_temperature(self._zone_id, self._room_id)
            elif temperature < scheduled_temp:
                await self.coordinator.clear_boost(self._zone_id, self._room_id)
                await self.coordinator.set_manual_room_temperature(self._zone_id, self._room_id, temperature)
            else:
                # Above schedule: keep boost running, just update the temperature
                await self.coordinator.update_boost_temperature(self._zone_id, self._room_id, temperature)
            return

        if abs(temperature - scheduled_temp) <= _TEMP_TOLERANCE:
            await self.coordinator.clear_manual_room_temperature(self._zone_id, self._room_id)
        else:
            await self.coordinator.set_manual_room_temperature(self._zone_id, self._room_id, temperature)

    @_one_change
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""
        if preset_mode == "away":
            await self.coordinator.set_away_mode(True)
        elif preset_mode == "boost":
            await self.coordinator.set_boost(
                self._zone_id,
                self._room_id,
                temperature=None,  # Uses default: current room temp + boost increase
            )
        elif preset_mode == "manual":
            # Hold the room's current target until the schedule changes (ending any boost)
            target = self.target_temperature
            if target is None or self.preset_mode == "manual":
                return
            await self.coordinator.clear_boost(self._zone_id, self._room_id)
            await self.coordinator.set_manual_room_temperature(self._zone_id, self._room_id, target)
        elif preset_mode == "skip_to_next":
            if self.preset_mode != "skip_to_next":
                await self.coordinator.skip_to_next(self._zone_id, self._room_id)
        elif preset_mode == "schedule":
            if self.coordinator.away_mode:
                await self.coordinator.set_away_mode(False)
            await self.coordinator.clear_boost(self._zone_id, self._room_id)
            # Back on the schedule, even while its zone has an override
            await self.coordinator.follow_schedule(self._zone_id, self._room_id)
        # Coordinator refresh triggered by the above calls will update state

    @_one_change
    async def async_set_boost_service(
        self, duration: int | None = None, temperature: float | None = None
    ) -> None:
        """Service call to set boost for this room."""
        await self.coordinator.set_boost(
            self._zone_id, self._room_id, duration, _boost_temperature(self.hass, temperature)
        )

    @_one_change
    async def async_clear_boost_service(self) -> None:
        """Service call to clear boost for this room."""
        await self.coordinator.clear_boost(self._zone_id, self._room_id)

    @_one_change
    async def async_skip_to_next_service(self) -> None:
        """Service call: go to the room's next scheduled temperature now."""
        await self.coordinator.skip_to_next(self._zone_id, self._room_id)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


class ZoneClimate(CoordinatorEntity, ClimateEntity):
    """Climate entity representing a zone's heating demand with temperature control."""

    _unrecorded_attributes = UNRECORDED_ATTRIBUTES

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )
    # "manual": a temperature set on the zone, until the schedule changes
    _attr_preset_modes = ["schedule", "manual", "away", "boost", "skip_to_next"]
    _attr_translation_key = "zone"

    def __init__(
        self,
        coordinator: HeatingManagerCoordinator,
        zone_id: str,
        zone_config: dict,
    ) -> None:
        """Initialize the zone climate entity."""
        super().__init__(coordinator)

        self._zone_id = zone_id
        self._zone_config = zone_config
        # The zone's main entity: takes the zone device's name (e.g. "Downstairs")
        self._attr_has_entity_name = True
        self._attr_name = None
        self._attr_unique_id = zone_unique_id(zone_id)
        self._attr_device_info = _zone_device_info(coordinator, zone_id)

    @property
    def current_temperature(self) -> float | None:
        """Return the average temperature across all rooms in the zone."""
        if not self.coordinator.data:
            return None

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})

        temps = []
        for room_data in rooms.values():
            room_temp = room_data.get("temperature")
            if room_temp is not None:
                temps.append(room_temp)

        if temps:
            return sum(temps) / len(temps)

        return None

    @property
    def target_temperature(self) -> float | None:
        """Return the average target temperature across all rooms in the zone."""
        if not self.coordinator.data:
            _LOGGER.debug(
                "Zone %s: No coordinator data available for target temperature",
                self._zone_id,
            )
            return self.coordinator.minimum_temp if self.coordinator else None

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})

        targets = []
        for room_data in rooms.values():
            target = room_data.get("target_temperature")
            if target is not None:
                targets.append(target)

        if targets:
            return sum(targets) / len(targets)

        # Fallback: if no targets available, return minimum temp
        _LOGGER.warning(
            "Zone %s: No target temperatures available for any room, using minimum_temp as fallback",
            self._zone_id,
        )
        return self.coordinator.minimum_temp

    @property
    def hvac_mode(self) -> HVACMode:
        """Return HEAT mode (always on for monitoring)."""
        return HVACMode.HEAT

    @property
    def hvac_action(self) -> HVACAction:
        """Return HEATING if zone has heating demand, otherwise IDLE."""
        if not self.coordinator.data:
            return HVACAction.IDLE

        zone_data = self.coordinator.data.get(self._zone_id, {})
        if zone_data.get("heating_demand", False):
            return HVACAction.HEATING

        return HVACAction.IDLE

    @property
    def min_temp(self) -> float:
        """Return the minimum temperature."""
        return 5.0

    @property
    def max_temp(self) -> float:
        """Return the maximum temperature."""
        return 30.0

    @property
    def preset_mode(self) -> str:
        """Return the current preset mode."""
        if self.coordinator.away_mode:
            return "away"

        if not self.coordinator.data:
            return "schedule"

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})

        for room_data in rooms.values():
            if room_data.get("boost"):
                return "boost"

        if zone_data.get("manual_zone_override", {}).get("skipped"):
            return "skip_to_next"
        if zone_data.get("manual_zone_override", {}).get("active"):
            return "manual"

        return "schedule"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        if not self.coordinator.data:
            return {}

        zone_data = self.coordinator.data.get(self._zone_id, {})
        rooms = zone_data.get("rooms", {})

        rooms_needing_heat = []
        boosted_rooms = []

        for room_id, room_data in rooms.items():
            if room_data.get("needs_heating"):
                rooms_needing_heat.append(room_id)
            if room_data.get("boost"):
                boosted_rooms.append(room_id)

        attrs = {
            # Identification
            "zone_id": self._zone_id,

            # Heating status
            "heating_demand": zone_data.get("heating_demand", False),
            "heating_demand_requested": zone_data.get("heating_demand_requested", False),
            "demand_hold": zone_data.get("demand_hold"),
            # Heating for part of each hour because nothing in the zone has a temperature
            "failsafe": zone_data.get("failsafe", False),
            # Whether the heat source is heating: from the zone's heat source entity if
            # set and known ("heat_source"), else from its own call for heat ("zone_demand")
            "heat_source": zone_data.get("heat_source"),
            "heat_flowing": zone_data.get("heat_flowing", False),
            "heat_flowing_basis": zone_data.get("heat_flowing_basis"),
            "heating_demand_mode": zone_data.get("heating_demand_mode", "any_room"),
            "monitoring_only": zone_data.get("monitoring_only", False),
            "away_mode": self.coordinator.away_mode,
            "rooms_needing_heat": rooms_needing_heat,

            # Boost information (grouped)
            "boost": {
                "active": len(boosted_rooms) > 0,
                "room_ids": boosted_rooms,
            },

            # Zone-level manual override
            "manual_override": _public_override(zone_data.get("manual_zone_override")),
        }

        # Schedule info is pre-computed by the coordinator update cycle;
        # reading it here avoids recomputing on every HA state query.
        attrs["schedule"] = zone_data.get("schedule_info", {})

        # Add aggregated TRV offset summary for zone monitoring
        zone_trv_summary = []
        for room_id, room_data in rooms.items():
            trv_offset_info = room_data.get("trv_offset_info", {})
            for trv_id, data in trv_offset_info.items():
                zone_trv_summary.append({
                    "room_id": room_id,
                    "entity_id": trv_id,
                    "internal_temp": round(data["trv_internal_temp"], 1) if data["trv_internal_temp"] is not None else None,
                    "current_offset": round(data["current_offset"], 1) if data["current_offset"] is not None else None,
                    "learned_offset": round(data["average_offset"], 1) if data["average_offset"] is not None else None,
                    "setpoint": round(data["trv_setpoint"], 1) if data["trv_setpoint"] is not None else None,
                })

        if zone_trv_summary:
            attrs["trv_control"] = {
                "enabled": self.coordinator.trv_controller.enabled,
                "trvs": zone_trv_summary,
            }

        return attrs

    @_one_change
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature as a manual zone override.

        Clears any per-room manual overrides in the zone (boosts are preserved).
        Equal to schedule → clear zone manual override, revert to schedule.
        Any other value → set manual zone override (persists until schedule changes).
        Boost is only triggered via the boost preset or set_boost service.
        """
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        current_time = dt_util.now()
        zone_config = self.coordinator.config.get("zones", {}).get(self._zone_id, {})
        scheduled_temp = self.coordinator.schedule_manager.get_scheduled_temperature(zone_config, current_time)
        rooms = zone_config.get("rooms", {})

        _TEMP_TOLERANCE = 0.05

        for room_id in rooms:
            await self.coordinator.clear_manual_room_temperature(self._zone_id, room_id)
        if abs(temperature - scheduled_temp) <= _TEMP_TOLERANCE:
            await self.coordinator.clear_manual_zone_temperature(self._zone_id)
        else:
            await self.coordinator.set_manual_zone_temperature(self._zone_id, temperature)

    @_one_change
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode for the zone."""
        if preset_mode == "away":
            await self.coordinator.set_away_mode(True)
        elif preset_mode == "boost":
            zone_config = self.coordinator.config.get("zones", {}).get(self._zone_id, {})
            rooms = zone_config.get("rooms", {})
            for room_id, room_config in rooms.items():
                if room_config.get("sensors"):
                    await self.coordinator.set_boost(self._zone_id, room_id, temperature=None)
        elif preset_mode == "manual":
            # Hold the zone at its current schedule temperature until the schedule changes.
            # Not the zone's displayed target: that averages its rooms with their offsets,
            # which are added again on top of a zone temperature.
            if self.preset_mode == "manual":
                return
            zone_config = self.coordinator.config.get("zones", {}).get(self._zone_id, {})
            scheduled = self.coordinator.schedule_manager.get_scheduled_temperature(zone_config, dt_util.now())
            await self.coordinator.set_manual_zone_temperature(self._zone_id, scheduled)
        elif preset_mode == "skip_to_next":
            if self.preset_mode != "skip_to_next":
                await self.coordinator.skip_to_next(self._zone_id)
        elif preset_mode == "schedule":
            if self.coordinator.away_mode:
                await self.coordinator.set_away_mode(False)
            zone_config = self.coordinator.config.get("zones", {}).get(self._zone_id, {})
            rooms = zone_config.get("rooms", {})
            for room_id in rooms:
                await self.coordinator.clear_boost(self._zone_id, room_id)
                await self.coordinator.clear_manual_room_temperature(self._zone_id, room_id)
            await self.coordinator.clear_manual_zone_temperature(self._zone_id)

    @_one_change
    async def async_set_boost_service(
        self, duration: int | None = None, temperature: float | None = None
    ) -> None:
        """Service call to boost every room in this zone that can be boosted."""
        await _async_boost_rooms(
            self.coordinator, [self._zone_id], self._zone_config.get("name", self._zone_id),
            duration, _boost_temperature(self.hass, temperature),
        )

    @_one_change
    async def async_clear_boost_service(self) -> None:
        """Service call to end the boost in every room in this zone."""
        await _async_clear_boost_rooms(self.coordinator, [self._zone_id])

    @_one_change
    async def async_skip_to_next_service(self) -> None:
        """Service call: go to the zone's next scheduled temperature now."""
        await self.coordinator.skip_to_next(self._zone_id)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()


class GlobalClimate(CoordinatorEntity, ClimateEntity):
    """Climate entity representing global heating demand across all zones with temperature control."""

    _unrecorded_attributes = UNRECORDED_ATTRIBUTES

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )
    _attr_preset_modes = ["schedule", "away", "boost", "skip_to_next"]
    _attr_translation_key = "global"

    def __init__(
        self,
        coordinator: HeatingManagerCoordinator,
    ) -> None:
        """Initialize the global climate entity."""
        super().__init__(coordinator)

        # Takes the "Heating Manager" device name
        self._attr_has_entity_name = True
        self._attr_name = None
        self._attr_unique_id = GLOBAL_UNIQUE_ID
        self._attr_device_info = _global_device_info()

    @property
    def current_temperature(self) -> float | None:
        """Return the average temperature across all heated (not monitoring-only) zones."""
        if not self.coordinator.data:
            return None

        all_temps = []
        for zone_data in self.coordinator.data.values():
            if zone_data.get("monitoring_only"):
                continue
            rooms = zone_data.get("rooms", {})
            for room_data in rooms.values():
                room_temp = room_data.get("temperature")
                if room_temp is not None:
                    all_temps.append(room_temp)

        if all_temps:
            return sum(all_temps) / len(all_temps)

        return None

    @property
    def target_temperature(self) -> float | None:
        """Return the average target temperature across all zones."""
        if not self.coordinator.data:
            _LOGGER.debug("Global: No coordinator data available for target temperature")
            return self.coordinator.minimum_temp if self.coordinator else None

        zone_configs = self.coordinator.config.get("zones", {})
        all_targets = []
        for zone_id, zone_data in self.coordinator.data.items():
            # Skip zones without a schedule — their target is just minimum_temp
            zone_config = zone_configs.get(zone_id, {})
            if not zone_config.get("schedule") or zone_data.get("monitoring_only"):
                continue
            rooms = zone_data.get("rooms", {})
            for room_data in rooms.values():
                target = room_data.get("target_temperature")
                if target is not None:
                    all_targets.append(target)

        if all_targets:
            return sum(all_targets) / len(all_targets)

        # Fallback: if no targets available, return minimum temp
        _LOGGER.warning(
            "Global: No target temperatures available for any scheduled zone, using minimum_temp as fallback"
        )
        return self.coordinator.minimum_temp

    @property
    def hvac_mode(self) -> HVACMode:
        """Return HEAT mode (always on for monitoring)."""
        return HVACMode.HEAT

    @property
    def hvac_action(self) -> HVACAction:
        """Return HEATING if ANY zone has heating demand, otherwise IDLE."""
        if not self.coordinator.data:
            return HVACAction.IDLE

        # Any zone demanding heat, after the minimum boiler on/off times
        if self.coordinator.global_heating_demand:
            return HVACAction.HEATING

        return HVACAction.IDLE

    @property
    def min_temp(self) -> float:
        """Return the minimum temperature."""
        return 5.0

    @property
    def max_temp(self) -> float:
        """Return the maximum temperature."""
        return 30.0

    @property
    def preset_mode(self) -> str:
        """Return the current preset mode."""
        if self.coordinator.away_mode:
            return "away"

        if not self.coordinator.data:
            return "schedule"

        # If any room in any zone has an active boost, return "boost"
        for zone_data in self.coordinator.data.values():
            rooms = zone_data.get("rooms", {})
            for room_data in rooms.values():
                if room_data.get("boost"):
                    return "boost"

        if any(zone_data.get("manual_zone_override", {}).get("skipped") for zone_data in self.coordinator.data.values()):
            return "skip_to_next"

        return "schedule"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        if not self.coordinator.data:
            return {}

        zones_needing_heat = []
        all_rooms_needing_heat = []
        all_boosted_rooms = []

        for zone_id, zone_data in self.coordinator.data.items():
            if zone_data.get("heating_demand", False):
                zones_needing_heat.append(zone_id)

            rooms = zone_data.get("rooms", {})
            for room_id, room_data in rooms.items():
                if room_data.get("needs_heating"):
                    all_rooms_needing_heat.append(f"{zone_id}/{room_id}")
                if room_data.get("boost"):
                    all_boosted_rooms.append(f"{zone_id}/{room_id}")

        attrs = {
            # System status
            "away_mode": self.coordinator.away_mode,
            "total_zones": len(self.coordinator.data),
            "demand_hold": self.coordinator.global_demand_hold,
            "outdoor_temperature": self.coordinator.outdoor_temperature,
            "zones_demanding_heat": len(zones_needing_heat),

            # Heating demand
            "heating": {
                "zones_needing_heat": zones_needing_heat,
                "rooms_needing_heat": all_rooms_needing_heat,
            },

            # Boost information (grouped)
            "boost": {
                "active": len(all_boosted_rooms) > 0,
                "room_ids": all_boosted_rooms,
            },

            # Manual override summary
            "manual_override": {
                "active": any(
                    zone_data.get("manual_zone_override", {}).get("active", False)
                    for zone_data in self.coordinator.data.values()
                ),
                "zones": [
                    zone_id
                    for zone_id, zone_data in self.coordinator.data.items()
                    if zone_data.get("manual_zone_override", {}).get("active", False)
                ],
            },
        }

        # Add system-wide TRV offset statistics
        all_trv_data = []
        total_trvs = 0
        current_offsets = []
        learned_offsets = []

        for zone_id, zone_data in self.coordinator.data.items():
            rooms = zone_data.get("rooms", {})
            for room_id, room_data in rooms.items():
                trv_offset_info = room_data.get("trv_offset_info", {})
                for trv_id, data in trv_offset_info.items():
                    total_trvs += 1
                    all_trv_data.append({
                        "zone_id": zone_id,
                        "room_id": room_id,
                        "entity_id": trv_id,
                        "internal_temp": round(data["trv_internal_temp"], 1) if data["trv_internal_temp"] is not None else None,
                        "current_offset": round(data["current_offset"], 1) if data["current_offset"] is not None else None,
                        "learned_offset": round(data["average_offset"], 1) if data["average_offset"] is not None else None,
                        "setpoint": round(data["trv_setpoint"], 1) if data["trv_setpoint"] is not None else None,
                    })

                    # Collect offsets for averaging
                    if data["current_offset"] is not None:
                        current_offsets.append(data["current_offset"])
                    if data["average_offset"] is not None:
                        learned_offsets.append(data["average_offset"])

        # Calculate average offsets
        if all_trv_data:
            attrs["trv_control"] = {
                "enabled": self.coordinator.trv_controller.enabled,
                "total_trvs": total_trvs,
                "avg_current_offset": round(sum(current_offsets) / len(current_offsets), 1) if current_offsets else None,
                "avg_learned_offset": round(sum(learned_offsets) / len(learned_offsets), 1) if learned_offsets else None,
                "trvs": all_trv_data,
            }

        return attrs

    @_one_change
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature as a manual zone override across all zones.

        Clears any per-room manual overrides in all zones (boosts are preserved).
        Equal to a zone's scheduled temp → clear that zone's manual override.
        Any other value → set manual zone override (persists until schedule changes).
        Boost is only triggered via the boost preset or set_boost service.
        """
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        current_time = dt_util.now()
        zones = self.coordinator.config.get("zones", {})

        _TEMP_TOLERANCE = 0.05

        for zone_id, zone_config in zones.items():
            scheduled_temp = self.coordinator.schedule_manager.get_scheduled_temperature(zone_config, current_time)
            rooms = zone_config.get("rooms", {})
            for room_id in rooms:
                await self.coordinator.clear_manual_room_temperature(zone_id, room_id)
            if abs(temperature - scheduled_temp) <= _TEMP_TOLERANCE:
                await self.coordinator.clear_manual_zone_temperature(zone_id)
            else:
                await self.coordinator.set_manual_zone_temperature(zone_id, temperature)

    @_one_change
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode for all zones."""
        if preset_mode == "away":
            await self.coordinator.set_away_mode(True)
        elif preset_mode == "skip_to_next":
            await self._skip_all_zones()
        elif preset_mode == "boost":
            zones = self.coordinator.config.get("zones", {})
            for zone_id, zone_config in zones.items():
                rooms = zone_config.get("rooms", {})
                for room_id, room_config in rooms.items():
                    if room_config.get("sensors"):
                        await self.coordinator.set_boost(zone_id, room_id, temperature=None)
        elif preset_mode == "schedule":
            if self.coordinator.away_mode:
                await self.coordinator.set_away_mode(False)
            zones = self.coordinator.config.get("zones", {})
            for zone_id, zone_config in zones.items():
                rooms = zone_config.get("rooms", {})
                for room_id in rooms:
                    await self.coordinator.clear_boost(zone_id, room_id)
                    await self.coordinator.clear_manual_room_temperature(zone_id, room_id)
                await self.coordinator.clear_manual_zone_temperature(zone_id)

    @_one_change
    async def async_set_boost_service(
        self, duration: int | None = None, temperature: float | None = None
    ) -> None:
        """Service call to boost every room in the house that can be boosted."""
        await _async_boost_rooms(
            self.coordinator, list(self.coordinator.config.get("zones", {})), "The house",
            duration, _boost_temperature(self.hass, temperature),
        )

    @_one_change
    async def async_clear_boost_service(self) -> None:
        """Service call to end every room's boost."""
        await _async_clear_boost_rooms(self.coordinator, list(self.coordinator.config.get("zones", {})))

    @_one_change
    async def async_skip_to_next_service(self) -> None:
        """Service call: every zone goes to its next scheduled temperature now."""
        await self._skip_all_zones()

    async def _skip_all_zones(self) -> None:
        """Skip each zone that has a change to skip to (zones without one are left)."""
        if self.coordinator.away_mode:
            raise ServiceValidationError("Away mode is on: turn it off to skip to the next scheduled temperature")
        now = dt_util.now()
        zone_ids = [
            zone_id for zone_id, zone_config in self.coordinator.config.get("zones", {}).items()
            if isinstance(zone_config, dict) and self.coordinator.schedule_manager.upcoming_changes(zone_config, now, 1)
        ]
        if not zone_ids:
            raise ServiceValidationError("No zone has a schedule change to skip to")
        for zone_id in zone_ids:
            await self.coordinator.skip_to_next(zone_id)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self.async_write_ha_state()

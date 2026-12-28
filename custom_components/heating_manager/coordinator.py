"""Data coordinator for Heating Manager."""
import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_HEAT_SOURCE,
    CONF_HEATING_DEMAND_MODE,
    CONF_MONITORING_ONLY,
    CONF_ROOMS,
    CONF_SCHEDULE,
    CONF_TEMPERATURE_OFFSET,
    DEFAULT_BOOST_TEMP_INCREASE,
    DEFAULT_HEATING_DEMAND_MODE,
    DEFAULT_MAX_HEATING_DURATION,
    DEFAULT_SENSOR_TIMEOUT,
    DOMAIN,
    MAX_BOOST_DURATION,
    MAX_BOOST_TEMP,
    MIN_BOOST_DURATION,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .boost_manager import BoostManager
from .heating_analytics import HeatingAnalytics
from .heating_logic import HeatingLogic
from .schedule_manager import ScheduleManager
from .stored_state import as_dict, as_number, clean_override, clean_rooms
from .temperature_manager import TemperatureManager
from .trv_controller import TRVController
from .trv_manager import TRVManager
from .units import sensor_celsius, to_celsius

_LOGGER = logging.getLogger(__name__)

STATE_SAVE_DELAY = 300  # seconds; learned state is written at most this often
# The log of heated stretches is its own file, written only after a stretch is
# logged and at most this often (and when Home Assistant stops)
LOG_STORAGE_KEY = f"{DOMAIN}.analytics_log"
LOG_STORAGE_VERSION = 1
LOG_SAVE_DELAY = 1800  # seconds
MISSING_ENTITY_GRACE = timedelta(minutes=10)  # allow integrations to load after a restart
# Watchdog: a heated room whose reading hasn't changed at all for this long has a stuck sensor
STUCK_SENSOR_TIME = timedelta(hours=2)
# ...or for this long while it's only calling: a heat source entity may say "off" wrongly
STUCK_SENSOR_CALLING_TIME = timedelta(hours=6)
# A coarse sensor in a room holding steady on a cold day looks stuck. If holding the room
# makes the reading move, the sensor works, and isn't doubted again for this long.
SENSOR_PROVEN_TIME = timedelta(hours=12)
# Time between two updates counts as heating for at most this long
MAX_UPDATE_GAP = timedelta(minutes=15)
# ...and it's working again once its reading moves this far
SENSOR_MOVED = 0.1
MISSING_ENTITIES_ISSUE = "missing_entities"
# A room without a working sensor for this long gets a repair notice
SENSOR_PROBLEM_GRACE = timedelta(minutes=10)
SENSOR_PROBLEMS_ISSUE = "sensor_problems"
# A TRV that's unavailable, or whose commands fail, for this long gets a repair notice
TRV_PROBLEM_GRACE = timedelta(minutes=30)
TRV_PROBLEMS_ISSUE = "trv_problems"
NEVER = dt_util.utc_from_timestamp(0)
ISSUES = (MISSING_ENTITIES_ISSUE, SENSOR_PROBLEMS_ISSUE, TRV_PROBLEMS_ISSUE)


class _HeatingManagerStore(Store):
    """Store subclass that provides v1->v2 migration without requiring the
    migration_func constructor parameter added in newer HA versions."""

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict,
    ) -> dict:
        if old_major_version == 1:
            _LOGGER.info("Migrating heating_manager storage from v1 to v2")
            # v1->v2: room_heating_state format changed from flat dict to nested.
            # HeatingLogic.restore_state handles the old format transparently.
            return old_data
        raise NotImplementedError(
            f"Cannot migrate heating_manager storage from version {old_major_version}"
        )


class DemandHold:
    """Minimum on/off time for a heat demand signal, to stop the boiler short-cycling.

    Once demand switches on it stays on for at least min_on; once off, it stays
    off for at least min_off. The first reading after startup isn't held off.
    """

    def __init__(self) -> None:
        self.state: bool | None = None
        self.changed_at: datetime | None = None

    def apply(
        self, requested: bool, now: datetime, min_on: timedelta, min_off: timedelta
    ) -> tuple[bool, str | None]:
        """Return (demand to use, "min_on"/"min_off" if being held, else None)."""
        if self.state is None:
            self.state = requested
            self.changed_at = now if requested else None
            return requested, None
        # changed_at in the future: the clock has been put back, so how long is unknown
        if requested != self.state and self.changed_at is not None and now >= self.changed_at:
            held_for = now - self.changed_at
            if self.state and held_for < min_on:
                return True, "min_on"
            if not self.state and held_for < min_off:
                return False, "min_off"
        if requested != self.state:
            self.state = requested
            self.changed_at = now
        return self.state, None


class HeatingManagerCoordinator(DataUpdateCoordinator):
    """Coordinator to manage heating logic and state."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: dict,
        update_interval: int,
        minimum_temp: float,
        frost_protection_temp: float,
        fallback_mode: str,
        boost_duration: int,
        heating_deadband: float,
        trv_overshoot_enabled: bool,
        trv_overshoot_max: float,
        trv_overshoot_threshold: float,
        trv_cooldown_offset: float,
        trv_offset_ema_alpha: float,
        analytics_enabled: bool,
        analytics_min_samples: int,
        derivative_smoothing: float,
        min_boiler_on_time: int = 0,
        min_boiler_off_time: int = 0,
        config_entry: ConfigEntry | None = None,
        outdoor_temperature_entity: str | None = None,
        max_heating_duration: int = DEFAULT_MAX_HEATING_DURATION,
        sensor_timeout: int = DEFAULT_SENSOR_TIMEOUT,
        ignored_entities: list[str] | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=update_interval),
        )

        self.config = config
        self.minimum_temp = minimum_temp
        self.frost_protection_temp = frost_protection_temp
        self.fallback_mode = fallback_mode
        self.boost_duration = boost_duration
        self.heating_deadband = heating_deadband
        self.heating_demand_mode = config.get(CONF_HEATING_DEMAND_MODE, DEFAULT_HEATING_DEMAND_MODE)
        self._store = _HeatingManagerStore(hass, STORAGE_VERSION, STORAGE_KEY)
        self._log_store: Store = Store(hass, LOG_STORAGE_VERSION, LOG_STORAGE_KEY)
        self._log_saved_version = 0
        # A delayed save is waiting to be written. async_delay_save restarts its delay on
        # every call, so calling it at each update would never write anything.
        self._state_save_pending = False
        self._log_save_pending = False

        # One update at a time: an older, slower one mustn't overwrite a newer one's result
        # (Home Assistant only makes sure of this itself in later versions)
        self._update_lock = asyncio.Lock()
        # See batch_changes
        self._batch_depth = 0
        self._batch_changed = False
        # Lines for the repair notice: entities in the configuration that can't be used
        self.ignored_entities = ignored_entities or []

        # Runtime state
        self.away_mode = False
        self.manual_zone_temp: dict[str, dict] = {}  # zone_id -> {temperature, last_scheduled_temp}
        self.manual_room_temp: dict[str, dict[str, dict]] = {}  # zone_id -> room_id -> {temperature, last_scheduled_temp}
        self._loaded_state = False
        self._zone_heating_start: dict[str, Any] = {}  # zone_id -> datetime when demand started
        self.rooms_off: dict[str, list[str]] = {}  # zone_id -> room_ids switched off by the user
        # zone_id -> when its heat started flowing (None: already flowing at startup, not known)
        self._heat_flow_since: dict[str, datetime | None] = {}
        self._heat_flow_seen: set[str] = set()
        # zone_id -> room_id -> boost minutes, set on the room's boost duration entity
        self.boost_durations: dict[str, dict[str, int]] = {}
        self._missing_since: dict[str, datetime] = {}  # entity_id -> first seen missing (UTC)
        # Boiler protection: minimum on/off times for zone and global heat demand
        self.min_boiler_on_time = timedelta(minutes=min_boiler_on_time)
        self.min_boiler_off_time = timedelta(minutes=min_boiler_off_time)
        # 0: watchdog off
        self.max_heating_duration = timedelta(minutes=max_heating_duration) if max_heating_duration else None
        # (zone_id, room_id) -> {"value", "heated", "calling", "checked"}: the reading a room
        # wanting heat has held, and for how long it has been heated and calling meanwhile
        self._room_reading_held: dict[tuple[str, str], dict[str, Any]] = {}
        # (zone_id, room_id) -> {"reason", "value"}: rooms the watchdog holds at minimum
        self.watchdog_faults: dict[tuple[str, str], dict[str, Any]] = {}
        # (zone_id, room_id) -> when a doubted sensor turned out to work
        self._sensor_proven: dict[tuple[str, str], datetime] = {}
        self._analytics_failed = False
        self._zone_demand_holds: dict[str, DemandHold] = {}
        self._global_demand_hold = DemandHold()
        self.global_heating_demand = False
        self.global_demand_hold: str | None = None
        self._active_issues: set[str] = set()
        self._trv_problem_since: dict[str, datetime] = {}
        # (zone_id, room_id) -> first seen without a working sensor (UTC)
        self._sensor_problem_since: dict[tuple[str, str], datetime] = {}

        # Initialize manager components
        self.temperature_manager = TemperatureManager(
            hass, fallback_mode, timedelta(minutes=sensor_timeout)
        )
        self.schedule_manager = ScheduleManager(minimum_temp)
        self.heating_logic = HeatingLogic(heating_deadband)
        self.boost_manager = BoostManager(hass, boost_duration)

        # Initialize TRV controller and manager
        self.trv_controller = TRVController(
            hass=hass,
            enabled=trv_overshoot_enabled,
            max_boost=trv_overshoot_max,
            overshoot_threshold=trv_overshoot_threshold,
            cooldown_offset=trv_cooldown_offset,
            ema_alpha=trv_offset_ema_alpha,
        )
        self.trv_manager = TRVManager(self.trv_controller)

        # Initialize heating analytics
        if analytics_enabled:
            self.heating_analytics = HeatingAnalytics(
                min_stretches=analytics_min_samples,
                learning_rate=derivative_smoothing,
            )
        else:
            self.heating_analytics = None
        # Shared by every room: lets analytics learn heat loss to the outside
        self.outdoor_temperature_entity = outdoor_temperature_entity
        self.outdoor_temperature: float | None = None

    async def _async_update_data(self) -> dict:
        """Fetch data from sensors and update heating logic."""
        async with self._update_lock:
            return await self._async_update()

    async def _async_update(self) -> dict:
        try:
            if not self._loaded_state:
                self._loaded_state = True
                await self._load_state()

            self.trv_controller.start_update()
            zones = self.config.get("zones", {})
            current_time = dt_util.now()
            self.outdoor_temperature = self._read_outdoor_temperature()
            _state_changed = False  # Track whether any override was auto-expired

            result = {}

            for zone_id, zone_config in zones.items():
                if not isinstance(zone_config, dict):
                    _LOGGER.error(
                        "Zone '%s' config must be a mapping, got %s — skipping",
                        zone_id, type(zone_config).__name__,
                    )
                    continue

                zone_data = {
                    "rooms": {},
                    "schedule": zone_config.get(CONF_SCHEDULE, {}),
                    "name": zone_config.get("name", zone_id),
                    "heating_demand": False,
                    "monitoring_only": bool(zone_config.get(CONF_MONITORING_ONLY, False)),
                }

                rooms = zone_config.get(CONF_ROOMS, {})
                if not isinstance(rooms, dict):
                    _LOGGER.error(
                        "Zone '%s': 'rooms' must be a mapping, got %s — skipping zone",
                        zone_id, type(rooms).__name__,
                    )
                    result[zone_id] = zone_data
                    continue

                if self._expire_overrides(zone_id, zone_config, current_time):
                    _state_changed = True

                trv_commands: list[dict[str, Any]] = []
                for room_id, room_config in rooms.items():
                    if not isinstance(room_config, dict):
                        _LOGGER.error(
                            "Zone '%s', room '%s' config must be a mapping, got %s — skipping",
                            zone_id, room_id, type(room_config).__name__,
                        )
                        continue

                    # Get room temperature from sensors with metadata
                    room_temp, temp_metadata = await self.temperature_manager.get_room_temperature(
                        zone_id, room_id, room_config, zones
                    )

                    # Check for boost
                    boost_info = self.boost_manager.get_boost_info(zone_id, room_id, current_time)

                    # Get target temperature - priority: away > boost > manual room > manual zone > schedule.
                    # The room's temperature_offset only adjusts targets the room inherits
                    # (schedule, zone override); away, boost and a room's own manual
                    # temperature are used exactly as set.
                    if self.away_mode:
                        target_temp = self.frost_protection_temp
                        _LOGGER.debug(
                            "Zone %s / Room %s: Using away mode temp: %.1f°C",
                            zone_id,
                            room_id,
                            target_temp,
                        )
                    elif boost_info:
                        target_temp = boost_info["temperature"]
                        _LOGGER.debug(
                            "Zone %s / Room %s: Using boost temp: %.1f°C",
                            zone_id,
                            room_id,
                            target_temp,
                        )
                    elif room_id in self.manual_room_temp.get(zone_id, {}):
                        target_temp = self.manual_room_temp[zone_id][room_id]["temperature"]
                        _LOGGER.debug(
                            "Zone %s / Room %s: Using room manual temp: %.1f°C",
                            zone_id,
                            room_id,
                            target_temp,
                        )
                    else:
                        target_temp = self._room_default_temperature(
                            zone_id, room_id, zone_config, room_config, current_time
                        )

                    # Safety check: ensure target_temp is never None
                    if target_temp is None:
                        _LOGGER.error(
                            "CRITICAL: target_temp is None for Zone %s / Room %s. "
                            "This should not happen. Using minimum_temp as fallback.",
                            zone_id,
                            room_id,
                        )
                        target_temp = self.minimum_temp

                    room_off = self.is_room_off(zone_id, room_id)
                    watchdog = self._watchdog_fault(zone_id, room_id, room_temp, temp_metadata["source"])

                    # Without its own sensors working, a room could be freezing unseen behind
                    # its zone's average: go by its TRVs too, whichever is colder. A stuck
                    # reading says nothing, so then go by the TRVs alone if they have one.
                    coldest_known = room_temp
                    if watchdog or temp_metadata["source"] != "local_sensors":
                        trv_temp = self.temperature_manager.trv_temperature(room_config)
                        if trv_temp is not None and (
                            room_temp is None or watchdog == "sensor_stuck" or trv_temp < room_temp
                        ):
                            coldest_known = trv_temp

                    # Determine if room needs heating using smart deadband logic. A room
                    # switched off, or held by the watchdog, is only kept from freezing.
                    if room_off or watchdog:
                        frost_target = (
                            self.frost_protection_temp if room_off
                            else min(self.frost_protection_temp, target_temp)
                        )
                        needs_heating = frost_protection = self.heating_logic.calculate_heating_need(
                            zone_id, room_id, coldest_known, frost_target
                        )
                        if frost_protection and not zone_data["monitoring_only"]:
                            target_temp = frost_target
                    else:
                        needs_heating = self.heating_logic.calculate_heating_need(
                            zone_id, room_id, room_temp, target_temp
                        )
                        frost_protection = self.heating_logic.needs_frost_protection(
                            zone_id, room_id, coldest_known, min(self.frost_protection_temp, target_temp)
                        )
                        needs_heating = needs_heating or frost_protection

                    if zone_data["monitoring_only"]:
                        # Monitoring-only zone: report temperatures, never heat or touch TRVs
                        needs_heating = frost_protection = False
                    elif (room_off or watchdog) and not frost_protection:
                        # Switched off by the user (and not freezing), or held by the
                        # watchdog (a faulty sensor): hold TRVs at minimum, no demand
                        needs_heating = False
                        for trv_id in room_config.get("trvs", []):
                            await self.trv_controller.set_trv_setpoint(trv_id, self.minimum_temp)
                    else:
                        # TRV setpoints are sent once the zone's demand is known
                        trv_commands.append(dict(
                            room_id=room_id, room_config=room_config, target_temp=target_temp,
                            room_temp=coldest_known if frost_protection else room_temp,
                            needs_heating=needs_heating,
                            # Only learn TRV offsets against the room's own sensors
                            learn_offset=temp_metadata["source"] == "local_sensors",
                        ))

                    # Extract sensor entity IDs for backwards compatibility in attributes
                    sensor_entity_ids = self.temperature_manager.get_sensor_entity_ids(room_config)

                    zone_data["rooms"][room_id] = {
                        "name": room_config.get("name", room_id),
                        "temperature": room_temp,
                        "target_temperature": target_temp,
                        "boost": boost_info,
                        "needs_heating": needs_heating,
                        "off": room_off,
                        "watchdog": watchdog,
                        "frost_protection": frost_protection,
                        "trvs": room_config.get("trvs", []),
                        "sensors": sensor_entity_ids,
                        "temperature_source": temp_metadata["source"],
                        "sensors_status": temp_metadata["sensors_status"],
                        "temperature_last_seen": temp_metadata["last_seen"],
                        "trv_offset_info": {},  # filled in once TRV setpoints are sent
                        "heating_analytics": None,  # filled in once the zone's demand is known
                        "manual_room_override": self._override_info(
                            self.manual_room_temp.get(zone_id, {}).get(room_id)
                        ),
                    }

                # Calculate zone heating demand based on configured mode
                zone_demand_mode = zone_config.get(
                    CONF_HEATING_DEMAND_MODE, self.heating_demand_mode
                )
                if zone_data["monitoring_only"]:
                    zone_data["heating_demand"] = False
                    zone_data["heating_demand_requested"] = False
                    zone_data["demand_hold"] = None
                else:
                    requested = self.heating_logic.calculate_zone_heating_demand(
                        zone_data["rooms"], zone_demand_mode, zone_id=zone_id
                    )
                    hold = self._zone_demand_holds.setdefault(zone_id, DemandHold())
                    zone_data["heating_demand_requested"] = requested
                    zone_data["heating_demand"], zone_data["demand_hold"] = hold.apply(
                        requested, dt_util.utcnow(),
                        self.min_boiler_on_time, self.min_boiler_off_time,
                    )
                zone_data["heating_demand_mode"] = zone_demand_mode
                self._update_heat_flow(zone_id, zone_config, zone_data, current_time)
                await self._send_trv_setpoints(zone_id, zone_data, trv_commands)
                zone_data["manual_zone_override"] = self._override_info(self.manual_zone_temp.get(zone_id))
                # When each override's temperature ends: the next schedule change, or
                # for a skip the change after the one skipped to
                upcoming = self.schedule_manager.upcoming_changes(zone_config, current_time, 2)
                for info in (
                    zone_data["manual_zone_override"],
                    *(room["manual_room_override"] for room in zone_data["rooms"].values()),
                ):
                    info.update(self._until(info, upcoming, current_time))

                # Pre-compute schedule period info once per update so
                # ZoneClimate.extra_state_attributes can read cached data
                # rather than recomputing on every HA state query.
                _current_period, _next_period = self.schedule_manager.get_period_info(
                    zone_config, current_time
                )
                zone_data["schedule_info"] = {
                    "current_temperature": self.schedule_manager.get_scheduled_temperature(
                        zone_config, current_time
                    ),
                    "current_period": _current_period,
                    "next_period": _next_period,
                }

                await self._run_watchdog(zone_id, zone_config, zone_data)

                result[zone_id] = zone_data

            try:
                self._record_analytics(result, current_time)
            except Exception:
                # Only figures to look at: heating mustn't stop for them
                if not self._analytics_failed:
                    _LOGGER.exception("Heating analytics failed; heating carries on without them")
                self._analytics_failed = True
            else:
                self._analytics_failed = False
            if self.heating_analytics is not None and self.heating_analytics.log_version != self._log_saved_version:
                if not self._log_save_pending:
                    self._log_save_pending = True
                    self._log_store.async_delay_save(self._log_data, LOG_SAVE_DELAY)
            self._async_check_missing_entities(zones)
            self._async_check_sensor_problems(result)
            self._async_check_trv_problems(result)

            # Global demand (any zone), with the same minimum on/off times, so zones
            # taking turns can't short-cycle a boiler shared between them
            self.global_heating_demand, self.global_demand_hold = self._global_demand_hold.apply(
                any(zone.get("heating_demand") for zone in result.values()),
                dt_util.utcnow(),
                self.min_boiler_on_time,
                self.min_boiler_off_time,
            )

            if _state_changed:
                await self._save_state()
            elif not self._state_save_pending:
                # Learned TRV offsets, heating state and analytics change every
                # update; persist them periodically (and on shutdown) so they
                # survive restarts and power cuts.
                self._state_save_pending = True
                self._store.async_delay_save(self._state_data, STATE_SAVE_DELAY)

            return result

        except Exception as err:
            _LOGGER.exception("Error updating heating manager data: %s", err)
            raise UpdateFailed(f"Error updating data: {err}")

    @callback
    def _expire_overrides(self, zone_id: str, zone_config: dict, current_time: datetime) -> bool:
        """End the zone's and its rooms' overrides at the next change of the schedule.

        That's when the scheduled temperature is no longer what it was, or the time of the
        change has passed: after an outage or a day off, the same temperature may be back.
        Checked at every update, also while away mode or a boost hides them: otherwise one
        set before going away would come back days later. Returns whether any ended.
        """
        scheduled = self.schedule_manager.get_scheduled_temperature(zone_config, current_time)
        now = dt_util.as_utc(current_time)
        next_change = self._next_change(zone_config, current_time)

        def is_over(override: dict) -> bool:
            ends = override.get("ends")
            if override.get("last_scheduled_temp") != scheduled or (ends and now.timestamp() >= ends):
                return True
            # Kept up to date in case the schedule has been edited
            override["ends"] = next_change
            return False

        expired = False
        zone_override = self.manual_zone_temp.get(zone_id)
        if zone_override is not None and is_over(zone_override):
            del self.manual_zone_temp[zone_id]
            expired = True
            _LOGGER.debug("Zone %s: Schedule changed, cleared zone manual override", zone_id)
        rooms = self.manual_room_temp.get(zone_id, {})
        for room_id in [r for r, override in rooms.items() if is_over(override)]:
            del rooms[room_id]
            expired = True
            _LOGGER.debug("Zone %s / Room %s: Schedule changed, cleared room manual override", zone_id, room_id)
        if not rooms:
            self.manual_room_temp.pop(zone_id, None)
        return expired

    def _next_change(self, zone_config: dict, current_time: datetime) -> float | None:
        """When the zone's schedule next changes temperature, as a timestamp (UTC seconds)."""
        upcoming = self.schedule_manager.upcoming_changes(zone_config, current_time, 1)
        if not upcoming:
            return None
        when = upcoming[0][0]
        now = current_time.timestamp()
        if when.timestamp() <= now:
            when = when.replace(fold=1)     # the hour that comes twice when clocks go back
        return when.timestamp() if when.timestamp() > now else None

    def _override(self, zone_config: dict, temperature: float, **extra: Any) -> dict[str, Any]:
        """A manual temperature that lasts until the schedule's next change."""
        now = dt_util.now()
        return {
            "temperature": temperature,
            "last_scheduled_temp": self.schedule_manager.get_scheduled_temperature(zone_config, now),
            "ends": self._next_change(zone_config, now),
            **extra,
        }

    def _apply_room_offset(
        self, zone_id: str, room_id: str, room_config: dict, temperature: float
    ) -> float:
        """Apply a room's temperature_offset, clamped to safe bounds."""
        temperature_offset = room_config.get(CONF_TEMPERATURE_OFFSET, 0.0)
        if not temperature_offset:
            return temperature
        if abs(temperature_offset) > 5.0:
            _LOGGER.warning(
                "Zone %s / Room %s: temperature_offset %.1f°C is unusually large. "
                "Check configuration — the result will be clamped to safe bounds.",
                zone_id, room_id, temperature_offset,
            )
        adjusted = temperature + temperature_offset
        # Clamp: never below frost_protection_temp, never above MAX_BOOST_TEMP
        adjusted = max(self.frost_protection_temp, min(adjusted, MAX_BOOST_TEMP))
        _LOGGER.debug(
            "Zone %s / Room %s: Applied temperature offset %.1f°C (%.1f°C -> %.1f°C)",
            zone_id, room_id, temperature_offset, temperature, adjusted,
        )
        return adjusted

    def _room_default_temperature(
        self,
        zone_id: str,
        room_id: str,
        zone_config: dict,
        room_config: dict,
        current_time: datetime,
    ) -> float:
        """Target a room inherits: the zone override (if still valid) or the schedule, plus offset.

        A zone override whose schedule period has ended is not used.
        """
        scheduled_temp = self.schedule_manager.get_scheduled_temperature(
            zone_config, current_time
        )
        base = scheduled_temp
        manual_info = self.manual_zone_temp.get(zone_id)
        if manual_info is not None:
            if scheduled_temp == manual_info.get("last_scheduled_temp"):
                base = manual_info["temperature"]
                _LOGGER.debug(
                    "Zone %s / Room %s: Using zone manual temp: %.1f°C", zone_id, room_id, base
                )
        return self._apply_room_offset(zone_id, room_id, room_config, base)

    def get_room_default_temperature(
        self, zone_id: str, room_id: str, current_time: datetime | None = None
    ) -> float | None:
        """Public: the room's target with no room-level override (schedule or zone override + offset)."""
        zone_config = self.config.get("zones", {}).get(zone_id)
        if not isinstance(zone_config, dict):
            return None
        room_config = zone_config.get(CONF_ROOMS, {}).get(room_id)
        if not isinstance(room_config, dict):
            return None
        return self._room_default_temperature(
            zone_id, room_id, zone_config, room_config, current_time or dt_util.now()
        )

    async def _default_boost_temperature(self, zone_id: str, room_id: str) -> float | None:
        """Default boost: the room's current target, or its temperature if higher, + 2°C."""
        base = self.get_room_default_temperature(zone_id, room_id)
        if base is None:
            return None
        manual = self.manual_room_temp.get(zone_id, {}).get(room_id, {}).get("temperature")
        if manual is not None:
            base = max(base, manual)
        zones = self.config.get("zones", {})
        room_temp, _ = await self.temperature_manager.get_room_temperature(
            zone_id, room_id, zones[zone_id][CONF_ROOMS][room_id], zones
        )
        if room_temp is not None:
            base = max(base, room_temp)
        return base + DEFAULT_BOOST_TEMP_INCREASE

    def _read_outdoor_temperature(self) -> float | None:
        """The outdoor temperature in °C from the configured sensor or weather entity."""
        entity_id = self.outdoor_temperature_entity
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        try:
            if entity_id.startswith("weather."):
                value = state.attributes.get("temperature")
                if value is None:
                    return None
                return to_celsius(float(value), state.attributes.get("temperature_unit"))
            return sensor_celsius(state)
        except (TypeError, ValueError):
            return None

    def heat_source_state(self, entity_id: str | None) -> bool | None:
        """Whether a zone's heat source entity says it's heating; None if unknown.

        On/off entities (switch, binary_sensor, input_boolean) are heating when
        on; a climate entity when its hvac_action is heating.
        """
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return None
        if entity_id.startswith("climate."):
            action = state.attributes.get("hvac_action")
            if action is None:
                return None
            return action in ("heating", "preheating")
        return state.state == "on"

    def _update_heat_flow(self, zone_id: str, zone_config: dict, zone_data: dict, current_time) -> None:
        """Work out whether heat is going into each room.

        Heat flows to a room when it wants heat and the zone's heat source is on:
        the configured heat source entity, else the zone's own (held) call for heat.
        """
        heat_source = zone_config.get(CONF_HEAT_SOURCE)
        source_state = self.heat_source_state(heat_source)
        if source_state is None:
            heat_flowing = bool(zone_data["heating_demand"])
            basis = "zone_demand"
        else:
            heat_flowing = source_state
            basis = "heat_source"
        zone_data["heat_source"] = heat_source
        zone_data["heat_flowing"] = heat_flowing
        zone_data["heat_flowing_basis"] = basis

        if not heat_flowing:
            self._heat_flow_since.pop(zone_id, None)
        elif zone_id not in self._heat_flow_since:
            # Flowing at the first update after a start: when it began isn't known
            self._heat_flow_since[zone_id] = (
                dt_util.as_utc(current_time) if zone_id in self._heat_flow_seen else None
            )
        self._heat_flow_seen.add(zone_id)

        for room_id, room_data in zone_data["rooms"].items():
            heated = bool(room_data["needs_heating"]) and heat_flowing
            room_data["heated"] = heated

    def _watchdog_fault(self, zone_id: str, room_id: str, room_temp: float | None, source: str) -> str | None:
        """The reason the watchdog holds this room, or None. A held room is released once
        its sensors work again: back on its own sensors, or a stuck reading has moved."""
        fault = self.watchdog_faults.get((zone_id, room_id))
        if fault is None:
            return None
        if fault["reason"] == "sensors_stale":
            recovered = source == "local_sensors"
        else:
            recovered = room_temp is None or abs(room_temp - fault["value"]) >= SENSOR_MOVED - 1e-9
        if recovered:
            _LOGGER.warning("Zone %s / room %s: sensor working again, heating resumes", zone_id, room_id)
            del self.watchdog_faults[(zone_id, room_id)]
            if fault["reason"] == "sensor_stuck" and room_temp is not None:
                self._sensor_proven[(zone_id, room_id)] = dt_util.utcnow()
            self._room_reading_held.pop((zone_id, room_id), None)
            return None
        return fault["reason"]

    async def _run_watchdog(self, zone_id: str, zone_config: dict, zone_data: dict) -> None:
        """After a zone has called for heat continuously for max_heating_duration, look for
        rooms keeping it calling because of a faulty sensor, and hold them at minimum.

        A room that's warming slowly, or holding steady below target on a cold day, isn't
        a fault: it keeps heating. Faults are a calling room whose sensors are stale (on a
        fallback temperature), or whose reading hasn't changed at all for STUCK_SENSOR_TIME
        of being heated, in one go or not. Overrides (boost, manual temperatures) are left
        alone, and a held room is still heated against frost.
        """
        now = dt_util.utcnow()  # UTC: wall-clock subtraction is off by an hour across DST
        for room_id, room_data in zone_data["rooms"].items():
            key = (zone_id, room_id)
            held = self._room_reading_held.get(key)
            if not room_data["needs_heating"] or room_data["temperature"] is None:
                self._room_reading_held.pop(key, None)
            elif held is None or abs(room_data["temperature"] - held["value"]) > 1e-9:
                self._room_reading_held[key] = {
                    "value": room_data["temperature"], "checked": now,
                    "heated": timedelta(0), "calling": timedelta(0),
                }
            else:
                # Pauses (a boiler cycling, the minimum off time) don't count, but don't
                # start the count again either
                passed = max(timedelta(0), min(now - held["checked"], MAX_UPDATE_GAP))
                held["checked"] = now
                if room_data.get("heated"):
                    held["heated"] += passed
                if zone_data["heating_demand"]:
                    held["calling"] += passed

        if not zone_data["heating_demand"]:
            self._zone_heating_start.pop(zone_id, None)
            return
        started = self._zone_heating_start.setdefault(zone_id, now)
        if started > now:       # the clock has been put back
            started = self._zone_heating_start[zone_id] = now
        if self.max_heating_duration is None or now - started <= self.max_heating_duration:
            return

        rooms_config = zone_config.get(CONF_ROOMS, {})
        for room_id, room_data in zone_data["rooms"].items():
            # A room already held only calls because it's freezing
            if not room_data["needs_heating"] or room_data["watchdog"]:
                continue
            key = (zone_id, room_id)
            source = room_data["temperature_source"]
            held = self._room_reading_held.get(key)
            if rooms_config.get(room_id, {}).get("sensors") and source not in ("local_sensors", "restored"):
                reason = "sensors_stale"
            elif (
                held is not None
                and (held["heated"] >= STUCK_SENSOR_TIME or held["calling"] >= STUCK_SENSOR_CALLING_TIME)
                and not timedelta(0) <= now - self._sensor_proven.get(key, NEVER) < SENSOR_PROVEN_TIME
            ):
                reason = "sensor_stuck"
            else:
                continue
            _LOGGER.error(
                "Zone %s / room %s: calling for heat for over %d minutes with %s; holding "
                "its TRVs at minimum (except against frost) until its sensor works again",
                zone_id, room_id, self.max_heating_duration.total_seconds() // 60,
                "stale sensors" if reason == "sensors_stale" else "a reading that hasn't changed",
            )
            self.watchdog_faults[key] = {"reason": reason, "value": room_data["temperature"]}
            room_data["watchdog"] = reason
            if room_data["frost_protection"]:
                continue        # freezing: from the next update it's heated only against that
            room_data["needs_heating"] = False
            for trv_id in room_data.get("trvs", []):
                await self.trv_controller.set_trv_setpoint(trv_id, self.minimum_temp)
        if any(key[0] == zone_id for key in self.watchdog_faults):
            # Look again after another full period if the zone keeps calling
            self._zone_heating_start[zone_id] = now

    async def _send_trv_setpoints(self, zone_id: str, zone_data: dict, trv_commands: list[dict]) -> None:
        """Send the zone's TRV setpoints, then read back what each TRV shows.

        While the zone isn't calling for heat and its heat source is off, no heat can
        reach its rooms: raising a TRV's setpoint (opening its valve) would only cost
        battery, so raises are held back. Lowering one is always sent, in case heat
        arrives that Heating Manager doesn't know about (a boiler shared with another
        zone). While the zone is calling, setpoints are sent even if the heat source
        is still off: a boiler automation may wait for the TRVs to ask for heat.
        """
        allow_raise = bool(zone_data["heating_demand"] or zone_data.get("heat_flowing"))
        for command in trv_commands:
            await self.trv_manager.set_trv_temperatures(
                zone_id, allow_raise=allow_raise, **command,
            )
        rooms = self.config.get("zones", {}).get(zone_id, {}).get(CONF_ROOMS, {})
        for room_id, room_data in zone_data["rooms"].items():
            room_data["trv_offset_info"] = await self.trv_manager.get_trv_offset_info(
                self.hass, zone_id, room_id, rooms.get(room_id, {}), room_data["temperature"]
            )

    def _target_changes_at(self, zone_id: str, room_id: str, room_data: dict, current_time) -> datetime | None:
        """When the room's target next changes: its boost ends, else the zone's next
        schedule change, or the one after when skipped to the next already (None in
        away mode, or if nothing changes)."""
        if self.away_mode:
            return None
        boost = room_data.get("boost")
        if boost and boost.get("end_time"):
            return boost["end_time"]
        zone_config = self.config.get("zones", {}).get(zone_id)
        if not isinstance(zone_config, dict):
            return None
        upcoming = self.schedule_manager.upcoming_changes(zone_config, dt_util.as_local(current_time), 2)
        index = 1 if self.is_skipped(zone_id, room_id) else 0
        return upcoming[index][0] if len(upcoming) > index else None

    def _heat_minutes(self, zone_ids, now) -> float | None:
        """Minutes heat has been flowing in any of these zones (0: none is; None: not known)."""
        flowing = [self._heat_flow_since[zone_id] for zone_id in zone_ids if zone_id in self._heat_flow_since]
        if not flowing:
            return 0.0
        if None in flowing:
            return None
        return round((now - min(flowing)).total_seconds() / 60, 1)

    def _record_analytics(self, result: dict, current_time) -> None:
        """Record every room's reading, with what the whole house is doing for the log."""
        if self.heating_analytics is None:
            return
        now = dt_util.as_utc(current_time)
        trvs_heating = sum(
            len(room_data.get("trvs", []))
            for zone_data in result.values()
            for room_data in zone_data["rooms"].values()
            if room_data.get("heated")
        )
        house_heat_minutes = self._heat_minutes(result, now)
        for zone_id, zone_data in result.items():
            zone_heat_minutes = self._heat_minutes([zone_id], now)
            for room_id, room_data in zone_data["rooms"].items():
                room_temp = room_data["temperature"]
                if room_temp is None:
                    self.heating_analytics.skip_reading(zone_id, room_id)
                    continue
                self.heating_analytics.record_temperature(
                    zone_id, room_id, room_temp, room_data["needs_heating"], current_time,
                    heat_flowing=zone_data["heat_flowing"],
                    # Fallback temperatures (zone average, TRV) aren't learned from
                    own_sensors=room_data["temperature_source"] == "local_sensors",
                    outdoor_temp=self.outdoor_temperature,
                    context={
                        "target": room_data["target_temperature"],
                        "trvs_heating": trvs_heating,
                        "zone_heat_minutes": zone_heat_minutes,
                        "house_heat_minutes": house_heat_minutes,
                    },
                )
                room_data["heating_analytics"] = self.heating_analytics.get_analytics(
                    zone_id, room_id, room_temp, room_data["target_temperature"], room_data["needs_heating"],
                    outdoor_temp=self.outdoor_temperature, now=current_time,
                    target_changes_at=self._target_changes_at(zone_id, room_id, room_data, current_time),
                ).to_dict()

    @callback
    def _async_check_missing_entities(self, zones: dict) -> None:
        """Raise a repair issue for configured TRVs/sensors that don't exist or are disabled.

        An entity counts as missing once it has had no state and no registry entry
        (or been disabled) for MISSING_ENTITY_GRACE, so integrations that load
        slowly after a restart don't trigger it. The issue clears automatically.
        """
        now = dt_util.utcnow()
        ent_reg = er.async_get(self.hass)
        references: dict[str, str] = {}
        for zone_id, zone in zones.items():
            if isinstance(zone, dict) and zone.get(CONF_HEAT_SOURCE):
                references.setdefault(zone[CONF_HEAT_SOURCE], f"heat source of {zone.get('name', zone_id)}")
            rooms = zone.get(CONF_ROOMS) if isinstance(zone, dict) else None
            if not isinstance(rooms, dict):
                continue
            for room_id, room in rooms.items():
                if not isinstance(room, dict):
                    continue
                where = f"{zone.get('name', zone_id)} / {room.get('name', room_id)}"
                for trv_id in room.get("trvs") or []:
                    references.setdefault(trv_id, f"TRV in {where}")
                for sensor in room.get("sensors") or []:
                    if isinstance(sensor, str):
                        sensor = {"temperature": sensor}
                    if not isinstance(sensor, dict):
                        continue
                    if sensor.get("temperature"):
                        references.setdefault(sensor["temperature"], f"temperature sensor in {where}")
                    if sensor.get("last_seen"):
                        references.setdefault(sensor["last_seen"], f"last seen sensor in {where}")

        problems = list(self.ignored_entities)
        for entity_id, label in references.items():
            registry_entry = ent_reg.async_get(entity_id)
            if registry_entry is not None and registry_entry.disabled:
                reason = "disabled"
            elif self.hass.states.get(entity_id) is None and registry_entry is None:
                reason = "not found"
            else:
                self._missing_since.pop(entity_id, None)
                continue
            since = self._missing_since.setdefault(entity_id, now)
            if now - since >= MISSING_ENTITY_GRACE:
                problems.append(f"- {entity_id} ({label}): {reason}")
        for entity_id in set(self._missing_since) - set(references):
            del self._missing_since[entity_id]

        self._update_issue(MISSING_ENTITIES_ISSUE, "entities", problems)

    @callback
    def _update_issue(self, issue_id: str, placeholder: str, problems: list[str]) -> None:
        """Raise (or update) a repair issue listing these problems, or clear it if there are none."""
        if problems:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=issue_id,
                translation_placeholders={placeholder: "\n".join(sorted(problems))},
            )
            self._active_issues.add(issue_id)
        elif issue_id in self._active_issues:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._active_issues.discard(issue_id)

    @callback
    def _async_check_trv_problems(self, result: dict) -> None:
        """Raise a repair issue for TRVs that are offline or don't take their commands.

        Nothing else would say so: the room just gets colder while the boiler runs.
        """
        now = dt_util.utcnow()
        problems = []
        seen = set()
        for zone_data in result.values():
            if zone_data["monitoring_only"]:
                continue
            for room_data in zone_data["rooms"].values():
                for trv_id in room_data["trvs"]:
                    state = self.hass.states.get(trv_id)
                    if state is not None and state.state == "unavailable":
                        reason = "unavailable"
                    elif trv_id in self.trv_controller.undelivered:
                        reason = "not taking commands"
                    else:
                        continue
                    seen.add(trv_id)
                    if now - self._trv_problem_since.setdefault(trv_id, now) >= TRV_PROBLEM_GRACE:
                        problems.append(f"- {trv_id} ({zone_data['name']} / {room_data['name']}): {reason}")
        for trv_id in set(self._trv_problem_since) - seen:
            del self._trv_problem_since[trv_id]
        self._update_issue(TRV_PROBLEMS_ISSUE, "trvs", problems)

    @callback
    def _async_check_sensor_problems(self, result: dict) -> None:
        """Raise a repair issue for heated rooms without a working temperature sensor.

        They heat on a fallback temperature, can't call for heat at all (no temperature),
        or are held by the watchdog: easy to miss until the room is cold. The issue
        clears once the sensors work again.
        """
        now = dt_util.utcnow()
        problems = []
        seen = set()
        for zone_id, zone_data in result.items():
            if zone_data["monitoring_only"]:
                continue
            for room_id, room_data in zone_data["rooms"].items():
                source = room_data["temperature_source"]
                if room_data["watchdog"]:
                    reason = "sensor stale or stuck, so its TRVs are held at minimum (except against frost)"
                elif room_data["temperature"] is None:
                    reason = "no temperature, so it can't call for heat"
                elif room_data["sensors"] and source not in ("local_sensors", "restored"):
                    reason = {
                        "zone_average": "no recent reading, using the zone's average",
                        "trv": "no recent reading, using its TRVs' own temperature",
                    }.get(source, "no recent reading, using its last known one")
                else:
                    continue
                key = (zone_id, room_id)
                seen.add(key)
                since = self._sensor_problem_since.setdefault(key, now)
                if now - since >= SENSOR_PROBLEM_GRACE:
                    problems.append(f"- {zone_data['name']} / {room_data['name']}: {reason}")
        for key in set(self._sensor_problem_since) - seen:
            del self._sensor_problem_since[key]

        self._update_issue(SENSOR_PROBLEMS_ISSUE, "rooms", problems)

    @asynccontextmanager
    async def batch_changes(self) -> AsyncIterator[None]:
        """Make several changes as one: saved and acted on once, when they're all made.

        Acting on each would show the boiler states nobody asked for, such as a warm
        room's old target between the end of a boost and the new temperature.
        """
        self._batch_depth += 1
        try:
            yield
        finally:
            self._batch_depth -= 1
            if not self._batch_depth and self._batch_changed:
                self._batch_changed = False
                await self._changed()

    async def _changed(self) -> None:
        """Something was changed by the user: save it and act on it."""
        if self._batch_depth:
            self._batch_changed = True
            return
        await self._save_state()
        await self.async_request_refresh()

    def is_room_off(self, zone_id: str, room_id: str) -> bool:
        """Whether the user has switched this room off."""
        return room_id in self.rooms_off.get(zone_id, [])

    async def set_room_off(self, zone_id: str, room_id: str, off: bool) -> None:
        """Switch a room off (TRVs held at minimum, heated only against frost) or back on."""
        rooms = self.rooms_off.setdefault(zone_id, [])
        if off and room_id not in rooms:
            rooms.append(room_id)
            # An off room doesn't heat, so a boost would only linger and show
            self.boost_manager.clear_boost(zone_id, room_id)
        elif not off and room_id in rooms:
            rooms.remove(room_id)
        if not rooms:
            self.rooms_off.pop(zone_id, None)
        _LOGGER.info("Room %s/%s switched %s", zone_id, room_id, "off" if off else "on")
        await self._changed()

    async def set_boost(
        self,
        zone_id: str,
        room_id: str,
        duration: int | None = None,
        temperature: float | None = None,
    ) -> None:
        """Set boost mode for a room (for its boost duration unless one is given)."""
        if duration is None:
            duration = self.get_boost_duration(zone_id, room_id)
        if temperature is None:
            temperature = await self._default_boost_temperature(zone_id, room_id)
        success = await self.boost_manager.set_boost(
            zone_id,
            room_id,
            self.config,
            duration,
            temperature,
            get_room_temp_callback=self.temperature_manager.get_room_temperature,
        )
        if not success:
            raise HomeAssistantError(
                f"Failed to set boost for {zone_id}/{room_id}: "
                "room not found, has no sensors, or room temperature is unavailable"
            )
        # Boosting is an explicit request for heat, so it switches an off room back on
        if self.is_room_off(zone_id, room_id):
            self.rooms_off[zone_id].remove(room_id)
            if not self.rooms_off[zone_id]:
                del self.rooms_off[zone_id]
        # Clear any manual room override so it doesn't linger while boost is active
        if zone_id in self.manual_room_temp and room_id in self.manual_room_temp[zone_id]:
            del self.manual_room_temp[zone_id][room_id]
            if not self.manual_room_temp[zone_id]:
                del self.manual_room_temp[zone_id]
        await self._changed()

    def get_boost_duration(self, zone_id: str, room_id: str) -> int:
        """The room's boost duration in minutes: its own, else the integration's."""
        return self.boost_durations.get(zone_id, {}).get(room_id, self.boost_manager.boost_duration)

    async def set_room_boost_duration(self, zone_id: str, room_id: str, minutes: int) -> None:
        """Set how long this room's boosts last when no duration is given."""
        self.boost_durations.setdefault(zone_id, {})[room_id] = minutes
        _LOGGER.info("Room %s/%s boost duration set to %d min", zone_id, room_id, minutes)
        await self._save_state()
        self.async_update_listeners()

    async def update_boost_temperature(
        self, zone_id: str, room_id: str, temperature: float
    ) -> None:
        """Update the target temperature of an active boost without changing its end time."""
        if self.boost_manager.update_temperature(zone_id, room_id, temperature):
            await self._changed()

    async def clear_boost(self, zone_id: str, room_id: str) -> None:
        """Clear boost mode for a room."""
        if self.boost_manager.clear_boost(zone_id, room_id):
            await self._changed()

    async def set_away_mode(self, enabled: bool) -> None:
        """Set away mode."""
        self.away_mode = enabled
        _LOGGER.info("Away mode %s", "enabled" if enabled else "disabled")
        await self._changed()

    async def clear_manual_zone_temperature(self, zone_id: str) -> None:
        """Clear manual temperature override for a zone, reverting to schedule."""
        if zone_id in self.manual_zone_temp:
            del self.manual_zone_temp[zone_id]
            _LOGGER.info("Manual temperature cleared for zone %s", zone_id)
            await self._changed()

    async def set_manual_room_temperature(
        self, zone_id: str, room_id: str, temperature: float
    ) -> None:
        """Set manual temperature for a specific room until next schedule change."""
        zones = self.config.get("zones", {})
        if zone_id not in zones:
            _LOGGER.error("Zone %s not found", zone_id)
            return
        if room_id not in zones[zone_id].get(CONF_ROOMS, {}):
            _LOGGER.error("Room %s not found in zone %s", room_id, zone_id)
            return

        if zone_id not in self.manual_room_temp:
            self.manual_room_temp[zone_id] = {}

        self.manual_room_temp[zone_id][room_id] = self._override(zones[zone_id], temperature)

        _LOGGER.info(
            "Manual room temperature set for %s/%s: %.1f°C (until schedule changes)",
            zone_id,
            room_id,
            temperature,
        )
        await self._changed()

    async def clear_manual_room_temperature(self, zone_id: str, room_id: str) -> None:
        """Clear manual room temperature override, reverting to zone override or schedule."""
        if zone_id in self.manual_room_temp and room_id in self.manual_room_temp[zone_id]:
            del self.manual_room_temp[zone_id][room_id]
            if not self.manual_room_temp[zone_id]:
                del self.manual_room_temp[zone_id]
            _LOGGER.info("Manual room temperature cleared for %s/%s", zone_id, room_id)
            await self._changed()

    async def skip_to_next(self, zone_id: str, room_id: str | None = None) -> None:
        """Go to the next scheduled temperature now, for a room or a whole zone.

        It's a manual temperature equal to the next scheduled one: when that change
        comes, the override ends and the schedule carries on at the same temperature.
        Ends the boost (a boost would hide it). A zone skip also ends its rooms' own
        manual temperatures and boosts, so the whole zone moves. Pressing it again
        while skipped does nothing.
        """
        if self.away_mode:
            raise ServiceValidationError("Away mode is on: turn it off to skip to the next scheduled temperature")
        zone_config = self.config.get("zones", {}).get(zone_id)
        if not isinstance(zone_config, dict):
            raise ServiceValidationError(f"Zone {zone_id} not found")
        rooms = zone_config.get(CONF_ROOMS, {})
        if room_id is not None and room_id not in rooms:
            raise ServiceValidationError(f"Room {room_id} not found in zone {zone_id}")

        now = dt_util.now()
        upcoming = self.schedule_manager.upcoming_changes(zone_config, now, 1)
        if not upcoming:
            raise ServiceValidationError(f"{zone_config.get('name', zone_id)} has no schedule change to skip to")
        next_temp = upcoming[0][1]
        scheduled = self.schedule_manager.get_scheduled_temperature(zone_config, now)
        override = self._override(zone_config, next_temp, skip=True)

        if room_id is None:
            current = self.manual_zone_temp.get(zone_id, {})
            if current.get("skip") and current.get("last_scheduled_temp") == scheduled:
                return
            self.boost_manager.boost_state.pop(zone_id, None)
            self.manual_room_temp.pop(zone_id, None)
            self.manual_zone_temp[zone_id] = override
            _LOGGER.info("Zone %s skipped to its next scheduled temperature, %.1f°C", zone_id, next_temp)
        else:
            current = self.manual_room_temp.get(zone_id, {}).get(room_id, {})
            if current.get("skip") and current.get("last_scheduled_temp") == scheduled:
                return
            self.boost_manager.boost_state.get(zone_id, {}).pop(room_id, None)
            # A room's own manual temperature is used as set: include its offset here
            override["temperature"] = self._apply_room_offset(zone_id, room_id, rooms[room_id], next_temp)
            self.manual_room_temp.setdefault(zone_id, {})[room_id] = override
            _LOGGER.info(
                "Room %s/%s skipped to its next scheduled temperature, %.1f°C",
                zone_id, room_id, override["temperature"],
            )
        await self._changed()

    @staticmethod
    def _override_info(override: dict | None) -> dict[str, Any]:
        """A manual override for the entities' attributes. A room following the schedule
        while its zone has an override (see follow_schedule) shows no override."""
        override = override or {}
        if override.get("follow_schedule"):
            return {"active": False, "temperature": None, "skipped": False, "follows_schedule": True}
        return {
            "active": bool(override),
            "temperature": override.get("temperature"),
            "skipped": bool(override.get("skip")),
        }

    @staticmethod
    def _until(info: dict, upcoming: list, current_time) -> dict[str, Any]:
        """until (local HH:MM), until_tomorrow and until_timestamp for an active override:
        when its temperature next changes. None if it never does."""
        when = None
        if info.get("active"):
            index = 1 if info.get("skipped") else 0
            if len(upcoming) > index:
                when = upcoming[index][0]
        if when is None:
            return {"until": None, "until_tomorrow": False, "until_timestamp": None}
        local = dt_util.as_local(when)
        today = dt_util.as_local(current_time).date()
        return {
            "until": local.strftime("%H:%M"),
            "until_tomorrow": local.date() == today + timedelta(days=1),
            "until_timestamp": local.isoformat(),
        }

    async def follow_schedule(self, zone_id: str, room_id: str) -> None:
        """Put a room back on the schedule: end its own override, and if its zone has an
        override (a manual temperature or a skip), keep this room on the schedule anyway
        until the next change. The zone and its other rooms keep the zone's override."""
        zone_config = self.config.get("zones", {}).get(zone_id)
        if not isinstance(zone_config, dict) or room_id not in zone_config.get(CONF_ROOMS, {}):
            return
        if zone_id not in self.manual_zone_temp:
            await self.clear_manual_room_temperature(zone_id, room_id)
            return
        now = dt_util.now()
        scheduled = self.schedule_manager.get_scheduled_temperature(zone_config, now)
        room_config = zone_config[CONF_ROOMS][room_id]
        self.manual_room_temp.setdefault(zone_id, {})[room_id] = self._override(
            zone_config, self._apply_room_offset(zone_id, room_id, room_config, scheduled), follow_schedule=True,
        )
        _LOGGER.info("Room %s/%s follows the schedule, not its zone's override", zone_id, room_id)
        await self._changed()

    def is_skipped(self, zone_id: str, room_id: str | None = None) -> bool:
        """Skipped to the next scheduled temperature: the room's own override, else
        (or for a zone) the zone's."""
        if room_id is not None:
            room_override = self.manual_room_temp.get(zone_id, {}).get(room_id)
            if room_override is not None:
                return bool(room_override.get("skip"))
        return bool(self.manual_zone_temp.get(zone_id, {}).get("skip"))

    async def set_manual_zone_temperature(
        self, zone_id: str, temperature: float
    ) -> None:
        """Set manual temperature for a zone until next schedule change."""
        zones = self.config.get("zones", {})
        if zone_id not in zones:
            _LOGGER.error("Zone %s not found", zone_id)
            return

        self.manual_zone_temp[zone_id] = self._override(zones[zone_id], temperature)

        _LOGGER.info(
            "Manual temperature set for zone %s: %.1f°C (until schedule changes)",
            zone_id,
            temperature,
        )
        await self._changed()

    @staticmethod
    def _migrate_storage_data(data: dict) -> dict:
        """Migrate storage data from older versions to the current schema.

        v1 -> v2: room_heating_state was stored as a flat dict; v2 wraps it in
        {"room_heating_state": ..., "zone_avg_heating_active": ...}.
        HeatingLogic.restore_state handles this transparently, but we record the
        migration so that _save_state immediately writes the new schema.
        """
        stored_version = data.get("version", 1)
        if stored_version < 2:
            _LOGGER.info(
                "Migrating heating manager storage from v%d to v%d",
                stored_version,
                STORAGE_VERSION,
            )
            # No structural change needed here: HeatingLogic.restore_state already
            # handles the old flat format via its backward-compat branch.
            data["version"] = STORAGE_VERSION
        return data

    async def _load_state(self) -> None:
        """Load persistent state from storage.

        Whatever can't be used is left out: without heating, a lost setting matters little.
        """
        try:
            data = as_dict(await self._store.async_load())
        except Exception:
            _LOGGER.exception("Could not read the saved state; starting without it")
            data = {}
        if data:
            data = self._migrate_storage_data(data)
            zones = self.config.get("zones", {})

            def restore_settings() -> None:
                self.away_mode = data.get("away_mode") is True
                self.rooms_off = {
                    zone_id: [room_id for room_id in rooms if isinstance(room_id, str)]
                    for zone_id, rooms in as_dict(data.get("rooms_off")).items() if isinstance(rooms, list)
                }

            def restore_overrides() -> None:
                self.manual_zone_temp = {
                    zone_id: override for zone_id, value in as_dict(data.get("manual_zone_temp")).items()
                    if (override := clean_override(value)) is not None
                }
                self.manual_room_temp = clean_rooms(data.get("manual_room_temp"), clean_override)
                for override in (
                    *self.manual_zone_temp.values(),
                    *(o for rooms in self.manual_room_temp.values() for o in rooms.values()),
                ):
                    override["ends"] = as_number(override.get("ends"))

            def restore_boost_durations() -> None:
                def clean(minutes: Any) -> int | None:
                    number = as_number(minutes)
                    return None if number is None else int(min(max(number, MIN_BOOST_DURATION), MAX_BOOST_DURATION))

                # Rooms deleted since the last save don't keep a boost duration
                self.boost_durations = {
                    zone_id: kept
                    for zone_id, durations in clean_rooms(data.get("boost_durations"), clean).items()
                    if (kept := {
                        room_id: minutes for room_id, minutes in durations.items()
                        if room_id in zones.get(zone_id, {}).get("rooms", {})
                    })
                }

            self._restore("rooms switched off and away mode", restore_settings)
            self._restore("manual temperatures", restore_overrides)
            self._restore("boost durations", restore_boost_durations)
            self._restore(
                "sensor readings", lambda: self.temperature_manager.restore_values(data.get("last_sensor_values"))
            )
            self._restore("boosts", lambda: self.boost_manager.restore_state(data.get("boost_state")))
            self._restore(
                "heating state",
                lambda: self.heating_logic.restore_state(as_dict(data.get("room_heating_state"))),
            )
            # trv_offset_by_heat (3.5-3.13: TRV offsets while heated / not, for
            # comparison only) is no longer used and drops out on the next save
            self._restore(
                "TRV offsets",
                lambda: self.trv_controller.restore_offset_history(as_dict(data.get("trv_offset_history"))),
            )
            if self.heating_analytics is not None:
                self._restore(
                    "analytics", lambda: self.heating_analytics.restore_history(data.get("analytics_history", {}))
                )

        if self.heating_analytics is not None:
            # Rooms deleted since the last save don't keep a log
            keep = {
                zone_id: set(rooms)
                for zone_id, zone in self.config.get("zones", {}).items()
                if isinstance(zone, dict) and isinstance(rooms := zone.get("rooms"), dict)
            }
            try:
                log = await self._log_store.async_load()
            except Exception:
                _LOGGER.exception("Could not read the saved analytics log; starting without it")
            else:
                self._restore("analytics log", lambda: self.heating_analytics.restore_log(log, keep=keep))

    @staticmethod
    def _restore(what: str, restore: Callable[[], None]) -> None:
        """Restore one part of the saved state; if it can't be used, start without it."""
        try:
            restore()
        except Exception:
            _LOGGER.exception("The saved %s can't be used; starting without them", what)

    async def async_save_state(self) -> None:
        """Save persistent state to storage now."""
        await self._save_state()
        if self.heating_analytics is not None and self.heating_analytics.log_version != self._log_saved_version:
            await self._log_store.async_save(self._log_data())

    def _log_data(self) -> dict:
        """The log of heated stretches, for its own file."""
        self._log_save_pending = False
        self._log_saved_version = self.heating_analytics.log_version
        return self.heating_analytics.get_log_for_storage()

    async def _save_state(self) -> None:
        """Save persistent state to storage."""
        await self._store.async_save(self._state_data())

    def _state_data(self) -> dict:
        """Build the persistent state, to be written now (any delayed save is done with)."""
        self._state_save_pending = False
        data = {
            "version": STORAGE_VERSION,
            "away_mode": self.away_mode,
            "boost_state": self.boost_manager.get_state_for_storage(),
            "manual_zone_temp": self.manual_zone_temp,
            "manual_room_temp": self.manual_room_temp,
            "rooms_off": self.rooms_off,
            "last_sensor_values": self.temperature_manager.values_for_storage(),
            "boost_durations": self.boost_durations,
            "room_heating_state": self.heating_logic.get_state_for_storage(),
            "trv_offset_history": self.trv_controller.get_offset_history_for_storage(),
        }

        # Add analytics history if enabled
        if self.heating_analytics is not None:
            data["analytics_history"] = self.heating_analytics.get_history_for_storage()

        return data

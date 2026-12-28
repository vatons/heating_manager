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
    CONF_SENSORS,
    CONF_TEMPERATURE_OFFSET,
    DEFAULT_BOOST_TEMP_INCREASE,
    DEFAULT_HEATING_DEMAND_MODE,
    DEFAULT_FAILSAFE_MINUTES,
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
from .entry_data import GLOBAL_UNIQUE_ID
from .heating_analytics import HeatingAnalytics
from .heating_logic import HeatingLogic
from .schedule_manager import ScheduleManager
from .stored_state import as_dict, as_number, clean_override, clean_rooms
from .temperature_manager import TRV_SILENT_TIME_NO_SENSORS, TemperatureManager, state_last_reported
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
# A room heated this long without getting warmer, and this far (°C) below target, gets a notice
NOT_WARMING_TIME = timedelta(hours=4)
NOT_WARMING_RISE = 1.0
NOT_WARMING_DEFICIT = 1.5
NOT_WARMING_ISSUE = "not_warming"
# Readings of one room this far apart (°C) for this long get a notice: one of them is wrong
SENSORS_APART = 4.0
TRV_COLDER = 5.0                # TRVs normally read warmer than the room, not colder
DISAGREEMENT_GRACE = timedelta(hours=2)
DISAGREEMENT_ISSUE = "readings_disagree"
# TRVs' readings count against a working sensor's (for frost) once it hasn't moved for this
# long: it may be stuck
SENSOR_QUIET_TIME = timedelta(hours=3)
# A sensor thought to be stuck isn't reported while its room's TRVs agree to within this (°C)
SENSOR_AGREES = 1.5
# How long to heat each hour (minutes) for a TRV that says a room is freezing although its
# sensor, which moves, doesn't; and not once that sensor reads this (°C)
FROST_DISPUTED_MINUTES = 15
FROST_DISPUTED_MAX_TEMP = 23.0
# If a sensor turns out to be stuck, what was learned up to this long after it moved is kept
SENSOR_TRUSTED_TIME = timedelta(minutes=30)
# A held room's TRVs are set to its target, but at most this (°C): enough to be safe, if
# other rooms make the boiler run, without heating for a sensor that may be wrong
HELD_SETBACK_TEMP = 16.0
# A zone whose update fails keeps its last demand for this long
FAILED_ZONE_HOLD = timedelta(hours=1)
# The failsafe doesn't run when it's at least this warm outside (°C)
FAILSAFE_MAX_OUTDOOR = 12.0
# The documentation's boiler automation uses this entity
DEFAULT_GLOBAL_ENTITY = "climate.heating_manager"
BOILER_AUTOMATION_ISSUE = "boiler_automation"
NEVER = dt_util.utc_from_timestamp(0)
ISSUES = (
    MISSING_ENTITIES_ISSUE, SENSOR_PROBLEMS_ISSUE, TRV_PROBLEMS_ISSUE, NOT_WARMING_ISSUE,
    DISAGREEMENT_ISSUE, BOILER_AUTOMATION_ISSUE,
)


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
        failsafe_minutes: int = DEFAULT_FAILSAFE_MINUTES,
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
        # The same for each TRV's reading, (zone_id, room_id, trv_id), while heating relies on
        # it: what it's held, those found stuck and where, and when one turned out to work
        self._trv_reading_held: dict[tuple[str, ...], dict[str, Any]] = {}
        self._trv_stuck: dict[tuple[str, ...], float] = {}
        self._trv_proven: dict[tuple[str, ...], datetime] = {}
        # (zone_id, room_id) -> what the room's sensors read when they last moved, when that
        # was, and the TRV offsets learned until then (see _sensor_quiet)
        self._sensor_moved: dict[tuple[str, str], dict[str, Any]] = {}
        # What failed unexpectedly, and since when: (zone_id,), (zone_id, room_id) or ("extra", what)
        self._failures: dict[tuple[str, ...], datetime] = {}
        # When this update and the one before began
        self._this_update: datetime | None = None
        self._previous_update: datetime | None = None
        # An override ended in this update, so the state is saved at once
        self._overrides_expired = False
        # Minutes of each hour the boiler runs for a zone without any temperature (0: off)
        self.failsafe_minutes = failsafe_minutes
        self._blind_since: dict[str, datetime] = {}     # zone_id -> no temperature since
        # (zone_id, room_id) -> {"lowest", "heated", "checked"}: a room being heated
        self._warming: dict[tuple[str, str], dict[str, Any]] = {}
        # (zone_id, room_id) -> readings too far apart since
        self._disagree_since: dict[tuple[str, str], datetime] = {}
        self._zone_demand_holds: dict[str, DemandHold] = {}
        self._global_demand_hold = DemandHold()
        self.global_heating_demand = False
        self.global_demand_hold: str | None = None
        self._active_issues: set[str] = set()
        # trv_id -> (since, what's wrong)
        self._trv_problems: dict[str, tuple[datetime, str]] = {}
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
        self.temperature_manager.trv_offset = self.trv_controller.learned_offset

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
            try:
                return await self._async_update()
            except Exception as err:
                _LOGGER.exception("Error updating heating manager data: %s", err)
                raise UpdateFailed(f"Error updating data: {err}") from err

    async def _async_update(self) -> dict:
        if not self._loaded_state:
            self._loaded_state = True
            await self._load_state()

        self.trv_controller.start_update()
        zones = self.config.get("zones", {})
        current_time = dt_util.now()
        self.outdoor_temperature = self._read_outdoor_temperature()
        self._overrides_expired = False
        self._previous_update, self._this_update = self._this_update, dt_util.utcnow()

        result = {}
        for zone_id, zone_config in zones.items():
            if not isinstance(zone_config, dict):
                _LOGGER.error(
                    "Zone '%s' config must be a mapping, got %s — skipping",
                    zone_id, type(zone_config).__name__,
                )
                continue
            # A fault in one zone (or room, see _update_zone) must cost only that one:
            # failing the update would stop the heating and frost protection everywhere
            try:
                result[zone_id] = await self._update_zone(zone_id, zone_config, zones, current_time)
            except Exception:
                self._log_failure((zone_id,), f"Zone {zone_id}")
                result[zone_id] = self._failed_zone(zone_id, zone_config)
            else:
                self._failures.pop((zone_id,), None)

        # Only figures and notices to look at: heating mustn't stop for them
        self._run_extra("Heating analytics", self._record_analytics, result, current_time)
        self._run_extra("The analytics log", self._save_log_later)
        self._run_extra("The check for missing entities", self._async_check_missing_entities, zones)
        self._run_extra("The check for sensor problems", self._async_check_sensor_problems, result)
        self._run_extra("The check for TRV problems", self._async_check_trv_problems, result)
        self._run_extra("The check for cold rooms", self._async_check_not_warming, result)
        self._run_extra("The check for disagreeing readings", self._async_check_disagreement, result)
        self._run_extra("The check of boiler automations", self._async_check_boiler_automation)

        # Global demand (any zone), with the same minimum on/off times, so zones
        # taking turns can't short-cycle a boiler shared between them
        self.global_heating_demand, self.global_demand_hold = self._global_demand_hold.apply(
            any(zone.get("heating_demand") for zone in result.values()),
            dt_util.utcnow(),
            self.min_boiler_on_time,
            self.min_boiler_off_time,
        )

        if self._overrides_expired:
            try:
                await self._save_state()
            except Exception:
                self._log_failure(("extra", "save"), "Saving the state")
            else:
                self._failures.pop(("extra", "save"), None)
        elif not self._state_save_pending:
            # Learned TRV offsets, heating state and analytics change every
            # update; persist them periodically (and on shutdown) so they
            # survive restarts and power cuts.
            self._state_save_pending = True
            self._store.async_delay_save(self._state_data, STATE_SAVE_DELAY)

        return result

    def _log_failure(self, key: tuple[str, ...], what: str) -> None:
        """Log an unexpected error (from an except block) when it starts, not at every update."""
        if key not in self._failures:
            self._failures[key] = dt_util.utcnow()
            _LOGGER.exception("%s: unexpected error; the rest of the house carries on", what)

    def _run_extra(self, what: str, function: Callable[..., None], *args: Any) -> None:
        """Run something the heating can do without."""
        key = ("extra", what)
        try:
            function(*args)
        except Exception:
            self._log_failure(key, what)
        else:
            self._failures.pop(key, None)

    def _save_log_later(self) -> None:
        if (
            self.heating_analytics is not None
            and self.heating_analytics.log_version != self._log_saved_version
            and not self._log_save_pending
        ):
            self._log_save_pending = True
            self._log_store.async_delay_save(self._log_data, LOG_SAVE_DELAY)

    def _empty_zone(self, zone_id: str, zone_config: dict) -> dict[str, Any]:
        """A zone's data before anything is known: no rooms, no demand."""
        return {
            "rooms": {},
            "schedule": zone_config.get(CONF_SCHEDULE, {}),
            "name": zone_config.get("name", zone_id),
            "heating_demand": False,
            "heating_demand_requested": False,
            "demand_hold": None,
            "failsafe": False,
            "monitoring_only": bool(zone_config.get(CONF_MONITORING_ONLY, False)),
            "heating_demand_mode": zone_config.get(CONF_HEATING_DEMAND_MODE, self.heating_demand_mode),
            "heat_source": zone_config.get(CONF_HEAT_SOURCE),
            "heat_flowing": False,
            "heat_flowing_basis": "zone_demand",
            "manual_zone_override": {**self._override_info(None), **self._until({}, [], None)},
            "schedule_info": {"current_temperature": None, "current_period": None, "next_period": None},
        }

    def _failed_room(self, room_id: str, room_config: Any) -> dict[str, Any]:
        """A room whose update failed: nothing known, nothing asked for."""
        room_config = room_config if isinstance(room_config, dict) else {}
        return {
            "name": room_config.get("name", room_id),
            "failed": True,
            "temperature": None,
            "control_temperature": None,
            "trv_temperature": None,
            "trv_readings": {},
            "relies_on_trv": False,
            "target_temperature": None,
            "boost": None,
            "needs_heating": False,
            "heated": False,
            "off": False,
            "watchdog": None,
            "held": False,
            "frost_protection": False,
            "trvs": room_config.get("trvs") or [],
            "sensors": [],
            "temperature_source": "unavailable",
            "sensors_status": [],
            "temperature_last_seen": None,
            "trv_offset_info": {},
            "heating_analytics": None,
            "manual_room_override": {**self._override_info(None), **self._until({}, [], None)},
        }

    def _failed_zone(self, zone_id: str, zone_config: dict) -> dict[str, Any]:
        """A zone whose update failed. It carries on calling for heat (or not) as it last
        did for FAILED_ZONE_HOLD: a passing fault shouldn't switch the boiler."""
        zone_data = self._empty_zone(zone_id, zone_config)
        rooms = zone_config.get(CONF_ROOMS)
        for room_id, room_config in rooms.items() if isinstance(rooms, dict) else ():
            zone_data["rooms"][room_id] = self._failed_room(room_id, room_config)
        previous = (self.data or {}).get(zone_id, {})
        if timedelta(0) <= dt_util.utcnow() - self._failures[(zone_id,)] < FAILED_ZONE_HOLD:
            for key in ("heating_demand", "heating_demand_requested"):
                zone_data[key] = bool(previous.get(key)) and not zone_data["monitoring_only"]
        elif not zone_data["monitoring_only"]:
            for key in ("failsafe", "heating_demand", "heating_demand_requested"):
                zone_data[key] = self._failsafe(zone_id, zone_data["rooms"])
        return zone_data

    async def _update_zone(self, zone_id: str, zone_config: dict, zones: dict, current_time: datetime) -> dict:
        """Work out what a zone and its rooms need, and send its TRVs their setpoints."""
        zone_data = self._empty_zone(zone_id, zone_config)
        rooms = zone_config.get(CONF_ROOMS, {})
        if not isinstance(rooms, dict):
            _LOGGER.error(
                "Zone '%s': 'rooms' must be a mapping, got %s — skipping zone",
                zone_id, type(rooms).__name__,
            )
            return zone_data

        if self._expire_overrides(zone_id, zone_config, current_time):
            self._overrides_expired = True

        trv_commands: list[dict[str, Any]] = []
        for room_id, room_config in rooms.items():
            if not isinstance(room_config, dict):
                _LOGGER.error(
                    "Zone '%s', room '%s' config must be a mapping, got %s — skipping",
                    zone_id, room_id, type(room_config).__name__,
                )
                continue
            try:
                room_data, command = await self._update_room(
                    zone_id, room_id, zone_config, room_config, zones, current_time, zone_data["monitoring_only"],
                )
            except Exception:
                self._log_failure((zone_id, room_id), f"Zone {zone_id} / room {room_id}")
                zone_data["rooms"][room_id] = self._failed_room(room_id, room_config)
                continue
            self._failures.pop((zone_id, room_id), None)
            zone_data["rooms"][room_id] = room_data
            if command is not None:
                trv_commands.append(command)

        if not zone_data["monitoring_only"]:
            requested = self.heating_logic.calculate_zone_heating_demand(
                zone_data["rooms"], zone_data["heating_demand_mode"], zone_id=zone_id
            )
            zone_data["failsafe"] = self._failsafe(zone_id, zone_data["rooms"])
            requested = requested or zone_data["failsafe"]
            hold = self._zone_demand_holds.setdefault(zone_id, DemandHold())
            zone_data["heating_demand_requested"] = requested
            zone_data["heating_demand"], zone_data["demand_hold"] = hold.apply(
                requested, dt_util.utcnow(), self.min_boiler_on_time, self.min_boiler_off_time,
            )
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
        current_period, next_period = self.schedule_manager.get_period_info(zone_config, current_time)
        zone_data["schedule_info"] = {
            "current_temperature": self.schedule_manager.get_scheduled_temperature(zone_config, current_time),
            "current_period": current_period,
            "next_period": next_period,
        }

        self._run_watchdog(zone_id, zone_config, zone_data)
        return zone_data

    def _room_target(
        self, zone_id: str, room_id: str, zone_config: dict, room_config: dict,
        boost_info: dict | None, current_time: datetime,
    ) -> float:
        """The room's target - priority: away > boost > manual room > manual zone > schedule.

        The room's temperature_offset only adjusts targets the room inherits (schedule,
        zone override); away, boost and a room's own manual temperature are used as set.
        """
        if self.away_mode:
            return self.frost_protection_temp
        if boost_info:
            return boost_info["temperature"]
        if room_id in self.manual_room_temp.get(zone_id, {}):
            target = self.manual_room_temp[zone_id][room_id]["temperature"]
        else:
            target = self._room_default_temperature(zone_id, room_id, zone_config, room_config, current_time)
        if target is None:
            _LOGGER.error(
                "CRITICAL: target_temp is None for Zone %s / Room %s. "
                "This should not happen. Using minimum_temp as fallback.",
                zone_id, room_id,
            )
            return self.minimum_temp
        return target

    async def _update_room(
        self, zone_id: str, room_id: str, zone_config: dict, room_config: dict,
        zones: dict, current_time: datetime, monitoring_only: bool,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Work out what a room needs. Returns its data, and the setpoint command for its
        TRVs, sent once the zone's demand is known (None: already set, or left alone)."""
        key = (zone_id, room_id)
        room_temp, metadata = await self.temperature_manager.get_room_temperature(
            zone_id, room_id, room_config, zones
        )
        source = metadata["source"]
        boost_info = self.boost_manager.get_boost_info(zone_id, room_id, current_time)
        target_temp = self._room_target(zone_id, room_id, zone_config, room_config, boost_info, current_time)
        room_off = self.is_room_off(zone_id, room_id)
        watchdog = self._watchdog_fault(zone_id, room_id, room_temp, source)

        # What the room's TRVs say: as they read, and less how much warmer than the room
        # they've been (learned while its sensors worked). None if that reading is stuck too.
        trv_readings = self.temperature_manager.trv_readings(room_config)
        usable = {
            trv_id: value for trv_id, value in trv_readings.items()
            if self._trv_reading_works((*key, trv_id), value)
        }
        estimates = [
            value - self.temperature_manager.trv_correction(zone_id, room_id, trv_id, room_config)
            for trv_id, value in usable.items()
        ]
        trv_estimate = sum(estimates) / len(estimates) if estimates else None
        sensor_quiet = self._sensor_quiet(key, room_temp if source == "local_sensors" else None)

        # The watchdog found the room's own reading faulty: heat it by its TRVs' instead
        control_temp = trv_estimate if watchdog else room_temp
        # Nothing left to go by: no call for heat (except against frost), TRVs at a setback
        held = bool(watchdog) and control_temp is None

        # Frost: the coldest reading counts, of each TRV too. A dead sensor can go on reporting
        # its last temperature, and an average can hide a freezing TRV. While the sensor moves,
        # either may be wrong: a TRV that reads far too low, which mustn't heat its room without
        # end, or a sensor that has been left in a warm room. So then only for part of each hour,
        # and not while the sensor says the room is hot, or it's mild outside.
        if watchdog == "sensor_stuck" and estimates:
            readings = estimates
        elif source in ("local_sensors", "restored"):
            use_trvs = sensor_quiet or watchdog or (
                self._in_first_minutes(FROST_DISPUTED_MINUTES)
                and room_temp is not None and room_temp < FROST_DISPUTED_MAX_TEMP
                and not self._is_mild_outside()
            )
            readings = [room_temp, *(usable.values() if use_trvs else ())]
        else:
            readings = [room_temp, *estimates]
        coldest = min((t for t in readings if t is not None), default=None)
        # By the TRVs alone, so if their reading doesn't move either, it's no use
        relies_on_trv = bool(watchdog) and control_temp is not None

        if room_off or held:
            # Only kept from freezing
            frost_target = self.frost_protection_temp if room_off else min(self.frost_protection_temp, target_temp)
            needs_heating = frost_protection = self.heating_logic.calculate_heating_need(
                zone_id, room_id, coldest, frost_target
            )
            if frost_protection and not monitoring_only:
                target_temp = frost_target
        else:
            # Smart deadband logic
            needs_heating = self.heating_logic.calculate_heating_need(zone_id, room_id, control_temp, target_temp)
            frost_protection = self.heating_logic.needs_frost_protection(
                zone_id, room_id, coldest, min(self.frost_protection_temp, target_temp)
            )
            needs_heating = needs_heating or frost_protection
        if frost_protection and coldest != room_temp:
            relies_on_trv = True

        command = None
        if monitoring_only:
            # Monitoring-only zone: report temperatures, never heat or touch TRVs
            needs_heating = frost_protection = False
        elif (room_off or held) and not frost_protection:
            needs_heating = False
            setpoint = self.minimum_temp if room_off else min(target_temp, HELD_SETBACK_TEMP)
            for trv_id in room_config.get("trvs", []):
                await self.trv_controller.set_trv_setpoint(trv_id, setpoint)
        else:
            command = dict(
                room_id=room_id, room_config=room_config, target_temp=target_temp,
                room_temp=coldest if frost_protection else control_temp,
                needs_heating=needs_heating,
                # Only learn TRV offsets against the room's own sensors
                learn_offset=(
                    source == "local_sensors" and not watchdog and (not frost_protection or coldest == room_temp)
                ),
                # Not where a TRV's own reading is the room's temperature
                use_offset=bool(room_config.get(CONF_SENSORS)) and not (
                    frost_protection and coldest != room_temp and coldest in usable.values()
                ),
            )

        return {
            "name": room_config.get("name", room_id),
            "failed": False,
            "temperature": room_temp,
            # What heating goes by: the temperature, or the TRVs' if the watchdog doubts it
            "control_temperature": control_temp,
            "trv_temperature": sum(trv_readings.values()) / len(trv_readings) if trv_readings else None,
            "trv_readings": trv_readings,
            "relies_on_trv": relies_on_trv,
            "target_temperature": target_temp,
            "boost": boost_info,
            "needs_heating": needs_heating,
            "off": room_off,
            "watchdog": watchdog,
            "held": held,
            "frost_protection": frost_protection,
            "trvs": room_config.get("trvs", []),
            # Entity ids, for backwards compatibility in attributes
            "sensors": self.temperature_manager.get_sensor_entity_ids(room_config),
            "temperature_source": source,
            "sensors_status": metadata["sensors_status"],
            "temperature_last_seen": metadata["last_seen"],
            "trv_offset_info": {},  # filled in once TRV setpoints are sent
            "heating_analytics": None,  # filled in once the zone's demand is known
            "manual_room_override": self._override_info(self.manual_room_temp.get(zone_id, {}).get(room_id)),
        }, command

    def _trv_reading_works(self, key: tuple[str, ...], reading: float) -> bool:
        """Whether to use a TRV's reading: not if it was found stuck and hasn't moved since."""
        stuck_at = self._trv_stuck.get(key)
        if stuck_at is None:
            return True
        if abs(reading - stuck_at) < SENSOR_MOVED - 1e-9:
            return False
        del self._trv_stuck[key]
        self._trv_proven[key] = dt_util.utcnow()
        return True

    def _sensor_quiet(self, key: tuple[str, str], room_temp: float | None) -> bool:
        """Whether the room's own sensors have read the same for SENSOR_QUIET_TIME (or since
        a restart). room_temp None: they have no reading now, so nothing is learned about them."""
        now = dt_util.utcnow()
        moved = self._sensor_moved.get(key)
        if room_temp is not None and (
            moved is None or moved["since"] > now or abs(room_temp - moved["value"]) >= SENSOR_MOVED - 1e-9
        ):
            moved = self._sensor_moved[key] = {
                "value": room_temp, "since": now, "offsets": self.trv_controller.offsets(*key),
                "devices": self._room_devices(*key),
            }
        elif room_temp is not None and now - moved["since"] < SENSOR_TRUSTED_TIME:
            moved["offsets"] = self.trv_controller.offsets(*key)
        return moved is None or now - moved["since"] >= SENSOR_QUIET_TIME

    def _failsafe(self, zone_id: str, rooms: dict[str, dict]) -> bool:
        """Whether to run the boiler although nothing in the zone has a temperature (sensors
        and TRVs all offline): failsafe_minutes of every hour, if set. TRVs usually go on
        regulating by themselves, so the heat gets where it's needed."""
        now = dt_util.utcnow()
        heated = [room for room in rooms.values() if room["trvs"]]
        if not heated or any(
            # A last known temperature, however old, says nothing about now
            room["trv_readings"] or room["frost_protection"]
            or (room["control_temperature"] is not None and room["temperature_source"] != "last_known")
            for room in heated
        ):
            self._blind_since.pop(zone_id, None)
            return False
        since = self._blind_since.setdefault(zone_id, now)
        if since > now:         # the clock has been put back
            since = self._blind_since[zone_id] = now
        if not self.failsafe_minutes or self._is_mild_outside():
            return False
        # By the clock, so all zones run together: a boiler they share would otherwise run
        # for each in turn
        return now - since >= SENSOR_PROBLEM_GRACE and self._in_first_minutes(self.failsafe_minutes)

    def _is_mild_outside(self) -> bool:
        return self.outdoor_temperature is not None and self.outdoor_temperature >= FAILSAFE_MAX_OUTDOOR

    def _in_first_minutes(self, minutes: int) -> bool:
        """Whether it's the first minutes of the hour, or the first update since they began
        (updates can be 10 minutes apart)."""
        now = dt_util.utcnow()
        hour = now.replace(minute=0, second=0, microsecond=0)
        return now.minute < minutes or (self._previous_update is not None and self._previous_update < hour)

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
        """Why the watchdog doubts this room's reading, or None. It's trusted again once its
        sensors work: back on its own sensors, or a stuck reading has moved."""
        fault = self.watchdog_faults.get((zone_id, room_id))
        if fault is None:
            return None
        if fault["reason"] == "sensors_stale":
            room_config = self.config["zones"][zone_id][CONF_ROOMS][room_id]
            recovered = source == "local_sensors" or not room_config.get(CONF_SENSORS)
        elif source == "local_sensors" and fault.get("source", source) not in ("local_sensors", "restored"):
            # It was a fallback that was stuck; the room has a working sensor of its own now
            recovered = True
        else:
            # Another source's reading (a fallback, while the sensor drops out) says nothing
            recovered = (
                source == fault.get("source", source)
                and room_temp is not None
                and abs(room_temp - fault["value"]) >= SENSOR_MOVED - 1e-9
            )
        if recovered:
            _LOGGER.warning("Zone %s / room %s: sensor working again, heating resumes", zone_id, room_id)
            del self.watchdog_faults[(zone_id, room_id)]
            if fault["reason"] == "sensor_stuck":
                self._sensor_proven[(zone_id, room_id)] = dt_util.utcnow()
            self._room_reading_held.pop((zone_id, room_id), None)
            return None
        return fault["reason"]

    @staticmethod
    def _is_recent(when: datetime | None, now: datetime) -> bool:
        return when is not None and timedelta(0) <= now - when < SENSOR_PROVEN_TIME

    @staticmethod
    def _time_reading(
        readings: dict, key: tuple[str, ...], value: float | None, now: datetime, heated: bool, calling: bool
    ) -> dict[str, Any] | None:
        """Keep count of how long a reading hasn't changed while its room was heated, and
        while its zone was calling. value None: it isn't wanted now, so forget it."""
        held = readings.get(key)
        if value is None:
            readings.pop(key, None)
            return None
        if held is None or abs(value - held["value"]) > 1e-9:
            held = readings[key] = {
                "value": value, "checked": now, "heated": timedelta(0), "calling": timedelta(0),
            }
            return held
        # Pauses (a boiler cycling, the minimum off time) don't count, but don't
        # start the count again either
        passed = max(timedelta(0), min(now - held["checked"], MAX_UPDATE_GAP))
        held["checked"] = now
        if heated:
            held["heated"] += passed
        if calling:
            held["calling"] += passed
        return held

    def _run_watchdog(self, zone_id: str, zone_config: dict, zone_data: dict) -> None:
        """After a zone has called for heat continuously for max_heating_duration, look for
        rooms keeping it calling because of a faulty sensor.

        From the next update they're heated by their TRVs' own reading instead, or if that's
        no use either, only against frost (see _update_room). A room that's warming slowly,
        or holding steady below target on a cold day, isn't a fault. Faults are a calling
        room whose sensors are stale (on a fallback temperature), or whose reading hasn't
        changed at all for STUCK_SENSOR_TIME of being heated, in one go or not. Overrides
        (boost, manual temperatures) are left alone.
        """
        now = dt_util.utcnow()  # UTC: wall-clock subtraction is off by an hour across DST
        for room_id, room_data in zone_data["rooms"].items():
            key = (zone_id, room_id)
            wanted = room_data["needs_heating"]
            heated, calling = bool(room_data.get("heated")), bool(zone_data["heating_demand"])
            self._time_reading(
                self._room_reading_held, key, room_data["temperature"] if wanted else None, now, heated, calling
            )
            for trv_id in room_data["trvs"]:
                reading = room_data["trv_readings"].get(trv_id) if wanted else None
                self._time_reading(self._trv_reading_held, (*key, trv_id), reading, now, heated, calling)
            if room_data["relies_on_trv"]:
                # Nothing else would end this room's heating
                self._check_trv_readings(key, room_data["trvs"], now)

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
                and not self._is_recent(self._sensor_proven.get(key), now)
            ):
                reason = "sensor_stuck"
            else:
                continue
            _LOGGER.error(
                "Zone %s / room %s: calling for heat for over %d minutes with %s; going by its "
                "TRVs' own temperature, if they have one, until its sensor works again",
                zone_id, room_id, self.max_heating_duration.total_seconds() // 60,
                "stale sensors" if reason == "sensors_stale" else "a reading that hasn't changed",
            )
            self.watchdog_faults[key] = {
                "reason": reason, "value": room_data["temperature"], "source": source,
                "devices": self._room_devices(*key),
            }
            room_data["watchdog"] = reason
            if reason == "sensor_stuck" and source == "trv":
                # The stuck reading is the TRVs' own
                self._trv_stuck.update(
                    {(*key, trv_id): value for trv_id, value in room_data["trv_readings"].items()}
                )
            else:
                self._check_trv_readings(key, room_data["trvs"], now)
                if moved := self._sensor_moved.get(key):
                    self.trv_controller.restore_offsets(zone_id, room_id, moved["offsets"])
        if any(key[0] == zone_id for key in self.watchdog_faults):
            # Look again after another full period if the zone keeps calling
            self._zone_heating_start[zone_id] = now

    def _check_trv_readings(self, room: tuple[str, str], trv_ids: list[str], now: datetime) -> None:
        """Stop using those of a room's TRV temperatures that haven't changed in hours of heating."""
        for trv_id in trv_ids:
            key = (*room, trv_id)
            held = self._trv_reading_held.get(key)
            if (
                held is None
                or (held["heated"] < STUCK_SENSOR_TIME and held["calling"] < STUCK_SENSOR_CALLING_TIME)
                or self._is_recent(self._trv_proven.get(key), now)
            ):
                continue
            _LOGGER.error(
                "Zone %s / room %s: the temperature of %s hasn't changed in %d hours of heating; not "
                "using it until it does", *key, STUCK_SENSOR_TIME.total_seconds() // 3600,
            )
            self._trv_stuck[key] = held["value"]
            del self._trv_reading_held[key]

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
            key = (zone_id, command["room_id"], "trvs")
            try:
                await self.trv_manager.set_trv_temperatures(
                    zone_id, allow_raise=allow_raise, **command,
                )
            except Exception:
                self._log_failure(key, f"Setting the TRVs of {zone_id} / {command['room_id']}")
            else:
                self._failures.pop(key, None)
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
                    if isinstance(sensor.get("last_seen"), str):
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
    def _update_issue(self, issue_id: str, placeholder: str, problems: list[str], **placeholders: str) -> None:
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
                translation_placeholders={placeholder: "\n".join(sorted(problems)), **placeholders},
            )
            self._active_issues.add(issue_id)
        elif issue_id in self._active_issues:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._active_issues.discard(issue_id)

    @callback
    def _async_check_trv_problems(self, result: dict) -> None:
        """Raise a repair issue for TRVs that are offline or don't do as they're told.

        Nothing else would say so: the room just gets colder while the boiler runs.
        """
        now = dt_util.utcnow()
        problems = []
        seen = set()
        for zone_id, zone_data in result.items():
            if zone_data["monitoring_only"]:
                continue
            for room_id, room_data in zone_data["rooms"].items():
                for trv_id in room_data["trvs"]:
                    known = self._trv_problems.get(trv_id)
                    state = self.hass.states.get(trv_id)
                    if state is not None and state.state == "unavailable":
                        reason = "unavailable"
                    elif trv_id in self.trv_controller.undelivered:
                        reason = "not taking commands"
                    elif trv_id in self.trv_controller.held:
                        # Not being told anything now, so no news of whether it would do
                        # it. One that was reported stays so while nothing about it has changed
                        reason = self.trv_controller.not_following(trv_id)
                        if known is None or reason != known[1]:
                            continue
                    elif (reason := self.trv_controller.not_following(trv_id)) is not None:
                        pass
                    elif (zone_id, room_id, trv_id) in self._trv_stuck:
                        reason = "its temperature reading is stuck"
                    elif (
                        state is not None and not room_data["sensors"]
                        and state.attributes.get("current_temperature") is not None
                        and now - state_last_reported(state) >= TRV_SILENT_TIME_NO_SENSORS
                    ):
                        reason = "hasn't reported for a day, and its room has no other sensor"
                    else:
                        continue
                    seen.add(trv_id)
                    since = known[0] if known else now
                    self._trv_problems[trv_id] = (since, reason)
                    if now - since >= TRV_PROBLEM_GRACE:
                        problems.append(f"- {trv_id} ({zone_data['name']} / {room_data['name']}): {reason}")
        for trv_id in set(self._trv_problems) - seen:
            del self._trv_problems[trv_id]
        self._update_issue(TRV_PROBLEMS_ISSUE, "trvs", problems)

    @callback
    def _async_check_not_warming(self, result: dict) -> None:
        """Raise a repair issue for rooms that stay cold although they're heated for hours: a
        valve that's stuck shut, a sensor in the wrong place, radiators that can't keep up.
        The boiler may be running all day for them."""
        now = dt_util.utcnow()
        problems = []
        seen = set()
        for zone_id, zone_data in result.items():
            for room_id, room_data in zone_data["rooms"].items():
                temp, target = room_data["control_temperature"], room_data["target_temperature"]
                if temp is None or target is None or not room_data["needs_heating"]:
                    continue
                key = (zone_id, room_id)
                seen.add(key)
                warming = self._warming.get(key)
                if warming is None or temp >= warming["lowest"] + NOT_WARMING_RISE:
                    self._warming[key] = {"lowest": temp, "heated": timedelta(0), "checked": now}
                    continue
                if room_data.get("heated"):
                    warming["heated"] += max(timedelta(0), min(now - warming["checked"], MAX_UPDATE_GAP))
                warming["checked"] = now
                warming["lowest"] = min(warming["lowest"], temp)
                if warming["heated"] >= NOT_WARMING_TIME and target - temp >= NOT_WARMING_DEFICIT:
                    problems.append(
                        f"- {zone_data['name']} / {room_data['name']}: {temp:.1f} °C, target {target:.1f} °C"
                    )
        for key in set(self._warming) - seen:
            del self._warming[key]
        self._update_issue(NOT_WARMING_ISSUE, "rooms", problems)

    @callback
    def _async_check_disagreement(self, result: dict) -> None:
        """Raise a repair issue for rooms whose readings are far apart: one of them is wrong,
        and the room may be freezing or overheating for it."""
        now = dt_util.utcnow()
        problems = []
        seen = set()
        for zone_id, zone_data in result.items():
            if zone_data["monitoring_only"]:
                continue
            for room_id, room_data in zone_data["rooms"].items():
                values = [s["value"] for s in room_data["sensors_status"] if s.get("status") == "active"]
                temp, trv = room_data["temperature"], room_data["trv_temperature"]
                # With three or more sensors the median copes with an odd one
                if len(values) == 2 and abs(values[0] - values[1]) >= SENSORS_APART:
                    what = f"its sensors read {min(values):.1f} and {max(values):.1f} °C"
                elif (
                    values and trv is not None and temp - trv >= TRV_COLDER
                    and not any((zone_id, room_id, trv_id) in self._trv_stuck for trv_id in room_data["trvs"])
                ):
                    what = f"its sensor reads {temp:.1f} °C but its TRVs {trv:.1f} °C"
                else:
                    continue
                key = (zone_id, room_id)
                seen.add(key)
                if now - self._disagree_since.setdefault(key, now) >= DISAGREEMENT_GRACE:
                    problems.append(f"- {zone_data['name']} / {room_data['name']}: {what}")
        for key in set(self._disagree_since) - seen:
            del self._disagree_since[key]
        self._update_issue(DISAGREEMENT_ISSUE, "rooms", problems)

    @callback
    def _async_check_boiler_automation(self) -> None:
        """Raise a repair issue if an automation follows climate.heating_manager (as in the
        documentation) but this installation's whole-house entity has another id, as with
        some set up from YAML: the boiler would never come on."""
        entity_id = er.async_get(self.hass).async_get_entity_id("climate", DOMAIN, GLOBAL_UNIQUE_ID)
        automations: list[str] = []
        if (
            entity_id is not None and entity_id != DEFAULT_GLOBAL_ENTITY
            and self.hass.states.get(DEFAULT_GLOBAL_ENTITY) is None
            and "automation" in self.hass.config.components
        ):
            from homeassistant.components.automation import automations_with_entity

            automations = [f"- {a}" for a in automations_with_entity(self.hass, DEFAULT_GLOBAL_ENTITY)]
        self._update_issue(
            BOILER_AUTOMATION_ISSUE, "automations", automations, entity_id=entity_id or "",
        )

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
                if room_data["failed"]:
                    reason = "an unexpected error stops it being controlled (see the log)"
                elif room_data["held"]:
                    reason = "sensor stale or stuck and no TRV temperature, so it's only heated against frost"
                elif room_data["watchdog"]:
                    if (
                        source == "local_sensors"
                        and abs(room_data["control_temperature"] - room_data["temperature"]) <= SENSOR_AGREES
                    ):
                        # Its TRVs say about the same: most likely the room is just holding steady
                        continue
                    reason = "sensor stale or stuck, using its TRVs' own temperature"
                elif room_data["temperature"] is None:
                    reason = "no temperature, so it can't call for heat"
                    if self.failsafe_minutes and room_data["trvs"]:
                        reason += f" (failsafe: heating {self.failsafe_minutes} minutes an hour if its zone has none)"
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
        stored_version = as_number(data.get("version", 1))
        if stored_version is None or stored_version < 2:
            _LOGGER.info(
                "Migrating heating manager storage from v%s to v%d",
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

            # Rooms deleted since the last save: a new room given the same id mustn't start
            # switched off, or with the old one's overrides and learned offsets
            for key in (
                "rooms_off", "manual_room_temp", "boost_state", "trv_offset_history",
            ):
                self._restore(key.replace("_", " "), lambda key=key: self._drop_deleted_rooms(data, key))
            self._restore("rooms switched off and away mode", restore_settings)
            self._restore("manual temperatures", restore_overrides)
            self._restore("boost durations", restore_boost_durations)
            self._restore("doubted sensors", lambda: self._restore_doubts(as_dict(data.get("doubts"))))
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

    def _room_devices(self, zone_id: str, room_id: str) -> list[str]:
        """The room's sensors and TRVs, to tell whether they've been changed."""
        zone = as_dict(self.config.get("zones", {}).get(zone_id))
        room = as_dict(as_dict(zone.get(CONF_ROOMS)).get(room_id))
        return sorted([*self.temperature_manager.get_sensor_entity_ids(room), *(room.get("trvs") or [])])

    def _restore_doubts(self, stored: dict) -> None:
        """Carry on doubting the sensors and TRVs that were stuck before the restart."""
        def entries(name: str, length: int) -> list:
            return [
                (tuple(entry[:-1]), entry[-1])
                for entry in (stored.get(name) if isinstance(stored.get(name), list) else [])
                if isinstance(entry, list) and len(entry) == length
                and all(isinstance(part, str) for part in entry[:-1])
                and entry[1] in as_dict(as_dict(self.config.get("zones", {}).get(entry[0])).get(CONF_ROOMS))
            ]

        for key, fault in entries("sensors", 3):
            fault = as_dict(fault)
            if fault.get("devices") != self._room_devices(*key):
                continue        # about sensors or TRVs that have been replaced since
            value = as_number(fault.get("value"))
            if fault.get("reason") == "sensors_stale" or (fault.get("reason") == "sensor_stuck" and value is not None):
                self.watchdog_faults[key] = {
                    "reason": fault["reason"], "value": value, "source": str(fault.get("source")),
                    "devices": fault["devices"],
                }
        for key, value in entries("trvs", 4):
            if as_number(value) is not None:
                self._trv_stuck[key] = value
        for key, moved in entries("moved", 3):
            moved = as_dict(moved)
            if moved.get("devices") != self._room_devices(*key):
                continue
            since = dt_util.parse_datetime(moved["since"]) if isinstance(moved.get("since"), str) else None
            if as_number(moved.get("value")) is not None and since is not None and since.tzinfo is not None:
                self._sensor_moved[key] = {
                    "value": moved["value"], "since": since, "devices": moved["devices"],
                    "offsets": {
                        trv_id: offset for trv_id, offset in as_dict(moved.get("offsets")).items()
                        if as_number(offset) is not None
                    },
                }

    def _drop_deleted_rooms(self, data: dict, key: str) -> None:
        zones = self.config.get("zones", {})
        for zone_id, stored in as_dict(data.get(key)).items():
            zone = zones.get(zone_id)
            rooms = zone.get(CONF_ROOMS) if isinstance(zone, dict) else None
            if not isinstance(rooms, dict):
                rooms = {}
            if isinstance(stored, dict):
                data[key][zone_id] = {room_id: value for room_id, value in stored.items() if room_id in rooms}
            elif isinstance(stored, list):
                data[key][zone_id] = [room_id for room_id in stored if room_id in rooms]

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
            # What the watchdog has found out: a restart mustn't mean finding out again
            "doubts": {
                "sensors": [[*key, fault] for key, fault in self.watchdog_faults.items()],
                "trvs": [[*key, value] for key, value in self._trv_stuck.items()],
                "moved": [
                    [*key, {**moved, "since": moved["since"].isoformat()}]
                    for key, moved in self._sensor_moved.items()
                ],
            },
        }

        # Add analytics history if enabled
        if self.heating_analytics is not None:
            data["analytics_history"] = self.heating_analytics.get_history_for_storage()

        return data

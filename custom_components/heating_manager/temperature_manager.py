"""Temperature management for Heating Manager."""
from collections.abc import Callable
from datetime import datetime, timedelta
from statistics import median
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ROOMS,
    CONF_SENSORS,
    CONF_TRVS,
    FALLBACK_MODE_LAST_KNOWN,
    FALLBACK_MODE_TRV,
    FALLBACK_MODE_ZONE_AVERAGE,
    DEFAULT_MAX_TEMP_CHANGE_PER_MIN,
    DEFAULT_SENSOR_TIMEOUT,
)
from .temperature_validator import TemperatureValidator
from .units import climate_attr_celsius, sensor_celsius

_LOGGER = logging.getLogger(__name__)


# After Home Assistant starts (or the integration reloads), sensors from integrations
# that load slowly (e.g. Zigbee2MQTT, ZHA) have no state for a while. Until they do,
# within this grace period, a room uses its sensors' last readings from before the
# restart instead of falling back (e.g. to the zone average), which made graphs spike.
STARTUP_GRACE = timedelta(minutes=10)
# Readings from before the restart are only used if they're no older than this
MAX_RESTORED_AGE = timedelta(hours=24)


# A TRV's temperature isn't used once it hasn't reported for this long. Longer if it's all
# its room has: one that's steady may have nothing new to report
TRV_SILENT_TIME = timedelta(hours=6)
TRV_SILENT_TIME_NO_SENSORS = timedelta(hours=24)

# A last seen time further in the future than this is wrong, so it isn't used
MAX_CLOCK_SKEW = timedelta(minutes=5)


def state_last_reported(state) -> datetime:
    """Return when an entity last reported, even if its value did not change.

    state.last_updated only moves when the value or attributes change, so a
    sensor sitting at a steady temperature would look dead. last_reported
    (Home Assistant 2024.3+) moves on every report.
    """
    return getattr(state, "last_reported", None) or state.last_updated


class TemperatureManager:
    """Manages temperature sensor reading and zone average calculations."""

    def __init__(
        self,
        hass: HomeAssistant,
        fallback_mode: str = FALLBACK_MODE_ZONE_AVERAGE,
        sensor_timeout: timedelta = timedelta(minutes=DEFAULT_SENSOR_TIMEOUT),
    ) -> None:
        """Initialize the temperature manager.

        fallback_mode decides where a room's temperature comes from when it has
        no fresh sensor reading: "zone_average", "trv" or "last_known". A reading
        is fresh if the sensor has reported within sensor_timeout.
        """
        self.hass = hass
        if fallback_mode not in (
            FALLBACK_MODE_ZONE_AVERAGE, FALLBACK_MODE_TRV, FALLBACK_MODE_LAST_KNOWN
        ):
            _LOGGER.warning(
                "Unknown fallback_mode %r, using %r", fallback_mode, FALLBACK_MODE_ZONE_AVERAGE
            )
            fallback_mode = FALLBACK_MODE_ZONE_AVERAGE
        self.fallback_mode = fallback_mode
        self.sensor_timeout = sensor_timeout
        # How much warmer than its room a TRV reads (zone_id, room_id, trv_id); set by the coordinator
        self.trv_offset: Callable[[str, str, str], float] = lambda zone_id, room_id, trv_id: 0.0
        self.last_sensor_values: dict[str, dict[str, Any]] = {}  # entity_id -> {value, timestamp}
        # Readings saved before the last restart, for sensors that haven't loaded yet
        self.restored_values: dict[str, dict[str, Any]] = {}
        self.started = dt_util.utcnow()
        # Problems already logged, so each is logged when it starts, not at every update
        self._logged: set[tuple[str, ...]] = set()
        self._validator = TemperatureValidator(max_change_per_min=DEFAULT_MAX_TEMP_CHANGE_PER_MIN)

    def _warn_once(self, key: tuple[str, ...], message: str, *args) -> None:
        """Log a problem when it starts; _recovered logs when it ends."""
        if key not in self._logged:
            self._logged.add(key)
            _LOGGER.warning(message, *args)

    def _recovered(self, key: tuple[str, ...], message: str, *args) -> None:
        if key in self._logged:
            self._logged.discard(key)
            _LOGGER.info(message, *args)

    def _last_seen(self, state, last_seen_id: Any, current_time: datetime) -> tuple[datetime, str]:
        """When a sensor last reported, by its last seen entity if it has a usable one, else
        by Home Assistant's report time. Returns that and which was used."""
        # Not an entity id: `last_seen: true` in an old import
        last_seen_state = self.hass.states.get(last_seen_id) if isinstance(last_seen_id, str) else None
        if last_seen_state and last_seen_state.state not in ("unknown", "unavailable"):
            try:
                # ISO format: YYYY-MM-DDTHH:MM:SS+00:00
                last_seen = dt_util.parse_datetime(last_seen_state.state)
            except (ValueError, TypeError) as err:
                last_seen = None
                self._warn_once(
                    ("last_seen", last_seen_id), "Failed to parse last_seen from %s: %s", last_seen_id, err
                )
            if last_seen is not None:
                if last_seen.tzinfo is None:
                    # No UTC offset given: assume HA's local time zone
                    last_seen = last_seen.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                # In the future it would keep a dead sensor fresh
                if last_seen <= current_time + MAX_CLOCK_SKEW:
                    return last_seen, "dedicated_sensor"
        return state_last_reported(state), "state_last_reported"

    async def get_room_temperature(
        self, zone_id: str, room_id: str, room_config: dict, all_zones: dict
    ) -> tuple[float | None, dict]:
        """Get the current temperature for a room with metadata.

        Returns:
            tuple: (temperature, metadata_dict)
            metadata_dict contains:
                - source: str ("local_sensors", "zone_average", "unavailable")
                - sensors_status: list of sensor status dicts
                - last_seen: datetime of most recent sensor reading
        """
        sensors = room_config.get(CONF_SENSORS, [])
        current_time = dt_util.now()

        metadata = {
            "source": "unavailable",
            "sensors_status": [],
            "last_seen": None,
        }

        if not sensors:
            # No sensors configured: the room's own TRVs are the best guess, then the zone
            return await self._fallback_temperature(
                zone_id, room_id, room_config, all_zones, metadata, prefer_trv=True
            )

        valid_temps = []
        sensors_status = []
        most_recent_time = None

        for sensor_config in sensors:
            # Support both old format (string) and new format (dict with temperature and optional last_seen)
            if isinstance(sensor_config, str):
                # Old format: just the sensor entity ID
                temp_sensor_id = sensor_config
                last_seen_sensor_id = None
            elif isinstance(sensor_config, dict):
                # New format: dict with 'temperature' and optional 'last_seen'
                temp_sensor_id = sensor_config.get("temperature")
                last_seen_sensor_id = sensor_config.get("last_seen")
            else:
                _LOGGER.warning("Invalid sensor configuration format: %s", sensor_config)
                continue

            if not temp_sensor_id:
                _LOGGER.warning("Missing temperature sensor in configuration: %s", sensor_config)
                continue

            state = self.hass.states.get(temp_sensor_id)
            sensor_info = {
                "entity_id": temp_sensor_id,
                "value": None,
                "last_seen": None,
                "last_seen_source": None,
                "status": "unavailable",
            }

            if state and state.state not in ("unknown", "unavailable"):
                try:
                    temp = sensor_celsius(state)

                    # Validate reading is physically plausible
                    previous_data = self.last_sensor_values.get(temp_sensor_id)
                    if previous_data and previous_data["timestamp"] > current_time:
                        # The clock has been put back: nothing to compare with
                        previous_data = None
                    previous_value = previous_data["value"] if previous_data else None
                    previous_time = previous_data["timestamp"] if previous_data else None
                    time_delta_seconds = (
                        (current_time - previous_time).total_seconds()
                        if previous_time is not None
                        else None
                    )
                    if not self._validator.validate(temp, previous_value, time_delta_seconds):
                        self._warn_once(
                            ("sensor", temp_sensor_id),
                            "Sensor %s: ignoring its reading of %.1f°C (%s) until it's plausible",
                            temp_sensor_id, temp, self._validator.problem,
                        )
                        sensor_info["status"] = "invalid"
                        sensors_status.append(sensor_info)
                        continue

                    self._recovered(
                        ("sensor", temp_sensor_id), "Sensor %s: readings are plausible again", temp_sensor_id
                    )

                    last_updated, sensor_info["last_seen_source"] = self._last_seen(
                        state, last_seen_sensor_id, current_time
                    )

                    sensor_info["value"] = temp
                    sensor_info["last_seen"] = last_updated.isoformat()

                    # Track most recent sensor reading
                    if most_recent_time is None or last_updated > most_recent_time:
                        most_recent_time = last_updated

                    # Check if sensor is recent enough
                    if current_time - last_updated < self.sensor_timeout:
                        valid_temps.append(temp)
                        sensor_info["status"] = "active"
                        # Update last known value
                        self.last_sensor_values[temp_sensor_id] = {
                            "value": temp,
                            "timestamp": last_updated,
                        }
                    else:
                        sensor_info["status"] = "timeout"
                except (ValueError, TypeError):
                    self._warn_once(
                        ("sensor", temp_sensor_id), "Invalid temperature from sensor %s: %s",
                        temp_sensor_id, state.state,
                    )
                    sensor_info["status"] = "invalid"

            sensors_status.append(sensor_info)

        metadata["sensors_status"] = sensors_status
        if most_recent_time:
            metadata["last_seen"] = most_recent_time.isoformat()

        # Combine fresh readings: the median with three or more sensors, so one
        # outlier (a sensor by a fridge, oven or window) can't skew the room; the
        # mean otherwise
        if valid_temps:
            self._room_recovered(zone_id, room_id)
            metadata["source"] = "local_sensors"
            if len(valid_temps) >= 3:
                return median(valid_temps), metadata
            return sum(valid_temps) / len(valid_temps), metadata

        # Try to use last known values if within timeout
        for sensor_config in sensors:
            # Extract temperature sensor ID from config (support both formats)
            if isinstance(sensor_config, str):
                temp_sensor_id = sensor_config
            elif isinstance(sensor_config, dict):
                temp_sensor_id = sensor_config.get("temperature")
            else:
                continue

            if not temp_sensor_id:
                continue

            if temp_sensor_id in self.last_sensor_values:
                last_data = self.last_sensor_values[temp_sensor_id]
                # (In the future: the clock has been put back, so its age isn't known)
                if timedelta(0) <= current_time - last_data["timestamp"] < self.sensor_timeout:
                    metadata["source"] = "local_sensors"
                    metadata["last_seen"] = last_data["timestamp"].isoformat()
                    return last_data["value"], metadata

        # Just started and the sensors haven't loaded yet: their readings from before
        if (restored := self._restored_temperature(sensors, current_time)) is not None:
            metadata["source"] = "restored"
            return restored, metadata

        return await self._fallback_temperature(zone_id, room_id, room_config, all_zones, metadata)

    def _restored_temperature(self, sensors: list, current_time: datetime) -> float | None:
        """During STARTUP_GRACE, a room's readings from before the restart.

        Only for sensors with no state yet (still loading); a sensor that's
        loaded but stale is genuinely stale. Combined like live readings.
        """
        if not timedelta(0) <= dt_util.utcnow() - self.started <= STARTUP_GRACE:
            return None
        values = []
        for sensor_config in sensors:
            entity_id = sensor_config if isinstance(sensor_config, str) else (
                sensor_config.get("temperature") if isinstance(sensor_config, dict) else None
            )
            restored = self.restored_values.get(entity_id) if entity_id else None
            if restored is None:
                continue
            state = self.hass.states.get(entity_id)
            if state is not None and state.state not in ("unknown", "unavailable"):
                continue
            if current_time - restored["timestamp"] <= MAX_RESTORED_AGE:
                values.append(restored["value"])
        if not values:
            return None
        return median(values) if len(values) >= 3 else sum(values) / len(values)

    def values_for_storage(self) -> dict[str, dict[str, Any]]:
        """Each sensor's last good reading, saved so a restart can bridge the gap."""
        return {
            entity_id: {"value": data["value"], "timestamp": data["timestamp"].isoformat()}
            for entity_id, data in self.last_sensor_values.items()
        }

    def restore_values(self, stored: Any) -> None:
        """Load the readings saved before the restart."""
        for entity_id, data in (stored or {}).items() if isinstance(stored, dict) else ():
            try:
                timestamp = dt_util.parse_datetime(data["timestamp"])
                if timestamp is None:
                    continue
                value = float(data["value"])
                if timestamp.tzinfo is not None and self._validator.is_in_valid_range(value):
                    self.restored_values[entity_id] = {"value": value, "timestamp": timestamp}
            except (KeyError, TypeError, ValueError):
                continue

    def trv_temperature(self, room_config: dict, zone_id: str, room_id: str) -> float | None:
        """The room's temperature (°C) by its available TRVs: their average, less how much
        warmer than the room each has been reading."""
        temps = [
            value - self.trv_correction(zone_id, room_id, trv_id, room_config)
            for trv_id, value in self.trv_readings(room_config).items()
        ]
        return sum(temps) / len(temps) if temps else None

    def trv_correction(self, zone_id: str, room_id: str, trv_id: str, room_config: dict) -> float:
        """What to take off a TRV's reading. Nothing in a room without sensors: what was
        learned while it had some is out of date, and it may have an offset of its own."""
        return self.trv_offset(zone_id, room_id, trv_id) if room_config.get(CONF_SENSORS) else 0.0

    def trv_readings(self, room_config: dict) -> dict[str, float]:
        """trv_id -> internal temperature (°C), of the room's TRVs that have a plausible one.

        Not one from a TRV that hasn't reported at all for hours: when a Zigbee network
        stops, its devices may keep their last state instead of becoming unavailable.
        """
        readings = {}
        silent = TRV_SILENT_TIME if room_config.get(CONF_SENSORS) else TRV_SILENT_TIME_NO_SENSORS
        now = dt_util.utcnow()
        for trv_id in room_config.get(CONF_TRVS, []):
            state = self.hass.states.get(trv_id)
            if state is None or state.state in ("unknown", "unavailable") or now - state_last_reported(state) >= silent:
                continue
            value = climate_attr_celsius(self.hass, state, "current_temperature")
            if value is not None and self._validator.is_in_valid_range(value):
                readings[trv_id] = value
        return readings

    def _room_recovered(self, zone_id: str, room_id: str) -> None:
        self._recovered(
            ("room", zone_id, room_id), "Zone %s / room %s: has a temperature sensor again", zone_id, room_id
        )

    async def _fallback_temperature(
        self,
        zone_id: str,
        room_id: str,
        room_config: dict,
        all_zones: dict,
        metadata: dict,
        prefer_trv: bool = False,
    ) -> tuple[float | None, dict]:
        """Room temperature when no fresh sensor reading exists, per fallback_mode.

        prefer_trv (rooms with no sensors configured) uses the TRVs regardless of
        fallback_mode. "trv" and "last_known" fall back to the zone average if
        they have no data. With no zone average either (e.g. the zone's only sensor
        has died) the room's TRVs are used whatever the mode: without a temperature
        it could never call for heat.
        """
        if prefer_trv or self.fallback_mode == FALLBACK_MODE_TRV:
            trv_temp = self.trv_temperature(room_config, zone_id, room_id)
            if trv_temp is not None:
                metadata["source"] = "trv"
                return trv_temp, metadata

        if self.fallback_mode == FALLBACK_MODE_LAST_KNOWN:
            latest: tuple[datetime, float] | None = None
            for temp_sensor_id in self.get_sensor_entity_ids(room_config):
                candidates = []
                if temp_sensor_id in self.last_sensor_values:
                    known = self.last_sensor_values[temp_sensor_id]
                    candidates.append((known["timestamp"], known["value"]))
                state = self.hass.states.get(temp_sensor_id)
                if state is not None and state.state not in ("unknown", "unavailable"):
                    try:
                        value = sensor_celsius(state)
                    except (TypeError, ValueError):
                        value = None
                    if value is not None and self._validator.is_in_valid_range(value):
                        candidates.append((state_last_reported(state), value))
                for candidate in candidates:
                    if latest is None or candidate[0] > latest[0]:
                        latest = candidate
            if latest is not None:
                metadata["source"] = "last_known"
                metadata["last_seen"] = latest[0].isoformat()
                return latest[1], metadata

        zone_temp = await self.get_zone_average_temperature(zone_id, all_zones)
        if zone_temp is not None:
            self._room_recovered(zone_id, room_id)
        else:
            self._warn_once(
                ("room", zone_id, room_id),
                "Zone %s / room %s: no temperature sensor in the zone has a fresh reading",
                zone_id, room_id,
            )
        if zone_temp is None and (trv_temp := self.trv_temperature(room_config, zone_id, room_id)) is not None:
            metadata["source"] = "trv"
            return trv_temp, metadata
        metadata["source"] = "zone_average"
        return zone_temp, metadata

    async def get_zone_average_temperature(
        self, zone_id: str, all_zones: dict
    ) -> float | None:
        """Calculate the average temperature for all rooms in a zone.

        Only includes sensor readings that are within sensor_timeout so that
        stale cached state values do not corrupt the zone average used as a
        fallback for rooms without sensors.
        """
        zone_config = all_zones.get(zone_id, {})
        rooms = zone_config.get(CONF_ROOMS, {})
        current_time = dt_util.now()

        temps = []
        for room_id, room_config in rooms.items():
            sensors = room_config.get(CONF_SENSORS, [])
            for sensor_config in sensors:
                # Support both old format (string) and new format (dict)
                if isinstance(sensor_config, str):
                    temp_sensor_id, last_seen_id = sensor_config, None
                elif isinstance(sensor_config, dict):
                    temp_sensor_id, last_seen_id = sensor_config.get("temperature"), sensor_config.get("last_seen")
                else:
                    continue

                if not temp_sensor_id:
                    continue

                state = self.hass.states.get(temp_sensor_id)
                if state and state.state not in ("unknown", "unavailable"):
                    try:
                        temp = sensor_celsius(state)
                        if (
                            current_time - self._last_seen(state, last_seen_id, current_time)[0] < self.sensor_timeout
                            # Not a faulty sensor's -127 °C, which would call for heat
                            and self._validator.is_in_valid_range(temp)
                        ):
                            temps.append(temp)
                    except (ValueError, TypeError):
                        pass

        if temps:
            return sum(temps) / len(temps)

        return None

    def get_sensor_entity_ids(self, room_config: dict) -> list[str]:
        """Extract sensor entity IDs from room config for backwards compatibility.

        Returns list of temperature sensor entity IDs.
        """
        sensors_config = room_config.get(CONF_SENSORS, [])
        sensor_entity_ids = []

        for sensor_config in sensors_config:
            if isinstance(sensor_config, str):
                sensor_entity_ids.append(sensor_config)
            elif isinstance(sensor_config, dict):
                temp_id = sensor_config.get("temperature")
                if temp_id:
                    sensor_entity_ids.append(temp_id)

        return sensor_entity_ids

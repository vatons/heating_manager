"""Boost mode management for Heating Manager."""
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ROOMS,
    CONF_SENSORS,
    CONF_ZONES,
    DEFAULT_BOOST_TEMP_INCREASE,
    MAX_BOOST_DURATION,
    MAX_BOOST_TEMP,
    MIN_BOOST_DURATION,
    MIN_TARGET_TEMP,
)
from .stored_state import as_number, clean_rooms

_LOGGER = logging.getLogger(__name__)


class BoostManager:
    """Manages boost mode state and operations."""

    def __init__(self, hass: HomeAssistant, boost_duration: int) -> None:
        """Initialize the boost manager."""
        self.hass = hass
        self.boost_duration = boost_duration
        self.boost_state: dict[str, dict[str, dict]] = {}  # zone_id -> room_id -> boost_info

    def _expire_boost_if_needed(self, zone_id: str, room_id: str, current_time: datetime) -> None:
        """Remove a boost entry if it has expired. Called before any read."""
        if zone_id not in self.boost_state:
            return
        if room_id not in self.boost_state[zone_id]:
            return
        boost = self.boost_state[zone_id][room_id]
        # More time left than it was set for: the clock has been put back, so when it
        # should end isn't known
        left = boost["end_time"] - current_time
        if left < timedelta(0) or left > timedelta(minutes=boost["duration"] + 1):
            del self.boost_state[zone_id][room_id]
            if not self.boost_state[zone_id]:
                del self.boost_state[zone_id]

    def get_boost_info(
        self, zone_id: str, room_id: str, current_time: datetime
    ) -> dict | None:
        """Return active boost information, or None if expired or not set.

        Expired boosts are removed as part of this call so that stale entries
        do not accumulate. This side-effect is intentional and documented; the
        underlying cleanup logic is isolated in _expire_boost_if_needed.
        """
        self._expire_boost_if_needed(zone_id, room_id, current_time)

        return (
            self.boost_state.get(zone_id, {}).get(room_id)
        )

    async def set_boost(
        self,
        zone_id: str,
        room_id: str,
        config: dict,
        duration: int | None = None,
        temperature: float | None = None,
        get_room_temp_callback=None,
    ) -> bool:
        """Set boost mode for a room.

        Args:
            zone_id: Zone identifier
            room_id: Room identifier
            config: Full integration config
            duration: Boost duration in minutes (uses default if None)
            temperature: Target boost temperature (calculated from current temp if None)
            get_room_temp_callback: Async callback to get room temperature (required if temperature is None)

        Returns:
            True if boost was set, False if it could not be set.
        """
        # Verify room exists and has sensors
        zones = config.get(CONF_ZONES, {})
        if zone_id not in zones:
            _LOGGER.error("Zone %s not found", zone_id)
            return False

        rooms = zones[zone_id].get(CONF_ROOMS, {})
        if room_id not in rooms:
            _LOGGER.error("Room %s not found in zone %s", room_id, zone_id)
            return False

        # Check if room has sensors
        sensors = rooms[room_id].get(CONF_SENSORS, [])
        if not sensors:
            _LOGGER.error(
                "Cannot boost room %s in zone %s: no temperature sensors",
                room_id,
                zone_id,
            )
            return False

        # Calculate boost parameters
        if duration is None:
            duration = self.boost_duration

        # UTC: adding minutes to a local time is wall-clock arithmetic, which
        # makes a boost an hour short or long across a daylight-saving change
        end_time = dt_util.utcnow() + timedelta(minutes=duration)

        if temperature is None:
            # Get current room temperature and add boost
            if get_room_temp_callback is None:
                _LOGGER.error(
                    "Cannot calculate boost temperature: no callback provided"
                )
                return False

            room_temp, _ = await get_room_temp_callback(
                zone_id, room_id, rooms[room_id], zones
            )
            if room_temp is None:
                _LOGGER.error(
                    "Cannot calculate boost temperature for %s/%s: room temperature unavailable",
                    zone_id,
                    room_id,
                )
                return False
            temperature = room_temp + DEFAULT_BOOST_TEMP_INCREASE
            _LOGGER.debug(
                "Boost temperature calculated from current room temp: %.1f°C + %.1f°C = %.1f°C",
                room_temp, DEFAULT_BOOST_TEMP_INCREASE, temperature
            )

        if temperature > MAX_BOOST_TEMP:
            _LOGGER.warning(
                "Boost temperature %.1f°C for %s/%s exceeds maximum (%.1f°C), clamping",
                temperature, zone_id, room_id, MAX_BOOST_TEMP,
            )
            temperature = MAX_BOOST_TEMP

        # Store boost state
        if zone_id not in self.boost_state:
            self.boost_state[zone_id] = {}

        self.boost_state[zone_id][room_id] = {
            "temperature": temperature,
            "end_time": end_time,
            "duration": duration,
        }

        _LOGGER.info(
            "Boost set for %s/%s: %.1f°C for %d minutes",
            zone_id,
            room_id,
            temperature,
            duration,
        )
        return True

    def update_temperature(self, zone_id: str, room_id: str, temperature: float) -> bool:
        """Update the target temperature of an active boost, preserving its end time.

        Returns:
            True if the boost was updated, False if no active boost exists.
        """
        if zone_id in self.boost_state and room_id in self.boost_state[zone_id]:
            self.boost_state[zone_id][room_id]["temperature"] = temperature
            _LOGGER.info(
                "Boost temperature updated for %s/%s: %.1f°C",
                zone_id,
                room_id,
                temperature,
            )
            return True
        return False

    def clear_boost(self, zone_id: str, room_id: str) -> bool:
        """Clear boost mode for a room.

        Returns:
            True if boost was cleared, False if no boost was active
        """
        if zone_id in self.boost_state and room_id in self.boost_state[zone_id]:
            del self.boost_state[zone_id][room_id]
            if not self.boost_state[zone_id]:
                del self.boost_state[zone_id]

            _LOGGER.info("Boost cleared for %s/%s", zone_id, room_id)
            return True

        return False

    def get_state_for_storage(self) -> dict:
        """Serialize boost state for storage.

        Returns:
            Dictionary with boost state in serializable format
        """
        boost_serialized = {}
        for zone_id, rooms in self.boost_state.items():
            boost_serialized[zone_id] = {}
            for room_id, boost_info in rooms.items():
                boost_serialized[zone_id][room_id] = {
                    "temperature": boost_info["temperature"],
                    "end_time": boost_info["end_time"].isoformat(),
                    "duration": boost_info["duration"],
                }
        return boost_serialized

    def restore_state(self, stored_boost: dict) -> None:
        """Restore boost state from storage.

        Only restores boost entries that haven't expired.
        """
        current_time = dt_util.utcnow()

        def clean(boost_info: Any) -> dict | None:
            if not isinstance(boost_info, dict) or not isinstance(boost_info.get("end_time"), str):
                return None
            temperature = as_number(boost_info.get("temperature"))
            end_time = dt_util.parse_datetime(boost_info["end_time"])
            if (
                temperature is None or not MIN_TARGET_TEMP - 1 <= temperature <= MAX_BOOST_TEMP
                or end_time is None or end_time.tzinfo is None or end_time <= current_time
            ):
                return None
            duration = as_number(boost_info.get("duration")) or self.boost_duration
            return {
                "temperature": temperature,
                "end_time": end_time,
                "duration": min(max(duration, MIN_BOOST_DURATION), MAX_BOOST_DURATION),
            }

        self.boost_state = clean_rooms(stored_boost, clean)

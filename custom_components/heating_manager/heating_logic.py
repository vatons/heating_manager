"""Heating logic calculations for Heating Manager."""
import logging

from .const import (
    HEATING_DEMAND_MODE_ANY_ROOM,
    HEATING_DEMAND_MODE_ZONE_AVERAGE,
    MINIMAL_DEADBAND,
    TARGET_REACHED_THRESHOLD,
)

_LOGGER = logging.getLogger(__name__)

# An average of sensors can come out a hair under the target it equals
_FLOAT_TOLERANCE = 1e-6


class HeatingLogic:
    """Manages heating need calculations and zone demand logic."""

    def __init__(self, heating_deadband: float) -> None:
        """Initialize the heating logic manager."""
        self.heating_deadband = heating_deadband
        self.room_heating_state: dict[str, dict[str, dict]] = {}  # zone_id -> room_id -> {previous_target, target_reached, heating}
        self._zone_avg_heating_active: dict[str, bool] = {}  # zone_id -> current demand state (hysteresis)
        # zone_id -> {"previous_target", "target_reached"}: same smart deadband as rooms
        self._zone_avg_target_state: dict[str, dict] = {}

    def calculate_heating_need(
        self, zone_id: str, room_id: str, room_temp: float | None, target_temp: float | None
    ) -> bool:
        """Calculate if a room needs heating using smart deadband logic.

        Smart deadband logic:
        - When target temperature changes: Use minimal deadband (0.1°C) to heat immediately
        - When room hasn't reached target yet: Use minimal deadband (0.1°C)
        - When room reached target and is maintaining: Use full configured deadband
        - Once heating, carry on until the room is at its target (hysteresis)

        The deadband only decides when heating starts. Stopping at the same temperature
        would switch the boiler on and off every few minutes, and leave the room a
        deadband short of its target.
        """
        if room_temp is None or target_temp is None:
            return False

        # Initialize room heating state if not exists
        if zone_id not in self.room_heating_state:
            self.room_heating_state[zone_id] = {}

        if room_id not in self.room_heating_state[zone_id]:
            self.room_heating_state[zone_id][room_id] = {
                "previous_target": target_temp,
                "target_reached": False,
            }

        room_state = self.room_heating_state[zone_id][room_id]
        previous_target = room_state.get("previous_target")
        target_reached = room_state.get("target_reached", False)

        # Check if target temperature changed
        target_changed = previous_target is None or abs(target_temp - previous_target) > TARGET_REACHED_THRESHOLD

        if target_changed:
            # Target changed - reset state and use minimal deadband
            room_state["previous_target"] = target_temp
            room_state["target_reached"] = False
            target_reached = False
            _LOGGER.debug(
                "Zone %s / Room %s: Target changed from %.1f°C to %.1f°C, using minimal deadband (%.1f°C)",
                zone_id,
                room_id,
                previous_target if previous_target is not None else 0.0,
                target_temp,
                MINIMAL_DEADBAND,
            )

        # Check if room has reached target
        if not target_reached and room_temp >= target_temp - TARGET_REACHED_THRESHOLD:
            room_state["target_reached"] = True
            target_reached = True
            _LOGGER.debug(
                "Zone %s / Room %s: Target %.1f°C reached (room at %.1f°C)",
                zone_id,
                room_id,
                target_temp,
                room_temp,
            )

        # Determine deadband to use
        if not target_reached:
            # Room hasn't reached target yet - use minimal deadband for responsive heating
            deadband = MINIMAL_DEADBAND
            _LOGGER.debug(
                "Zone %s / Room %s: Target not reached yet, using minimal deadband (%.1f°C)",
                zone_id,
                room_id,
                deadband,
            )
        else:
            # Room has reached target - use full configured deadband to prevent cycling
            deadband = self.heating_deadband
            _LOGGER.debug(
                "Zone %s / Room %s: Target reached, using full deadband (%.1f°C)",
                zone_id,
                room_id,
                deadband,
            )

        # Start below target - deadband; once started, stop only at the target
        if room_state.get("heating"):
            needs_heating = room_temp < target_temp - _FLOAT_TOLERANCE
        else:
            needs_heating = room_temp < target_temp - deadband
        room_state["heating"] = needs_heating

        _LOGGER.debug(
            "Zone %s / Room %s: temp=%.1f°C, target=%.1f°C, deadband=%.1f°C, needs_heating=%s",
            zone_id,
            room_id,
            room_temp,
            target_temp,
            deadband,
            needs_heating,
        )

        return needs_heating

    def calculate_zone_heating_demand(self, rooms: dict, mode: str, zone_id: str) -> bool:
        """Calculate whether a zone requires heating based on the configured mode.

        Args:
            rooms: Dictionary of room data with temperatures and targets
            mode: "any_room" or "zone_average"
            zone_id: Zone identifier (used to key per-zone hysteresis state)

        Returns:
            True if zone needs heating, False otherwise
        """
        _zone_id_key = zone_id
        # Frost protection: a room switched off by the user that's freezing gets heat,
        # whatever the mode (an average could hide it)
        if any(data.get("frost_protection") for data in rooms.values()):
            return True

        # Rooms switched off by the user, or held by the watchdog, take no part in zone demand
        rooms = {
            room_id: data for room_id, data in rooms.items()
            if not data.get("off") and not data.get("watchdog")
        }

        # A boosted room that wants heat gets it whatever the mode (an average could hide
        # it). One that's warm enough, or in away mode, doesn't: its TRVs are closing, and
        # the boiler would run against shut valves.
        for room_data in rooms.values():
            if room_data.get("boost") and room_data.get("needs_heating"):
                _LOGGER.debug(
                    "Zone heating demand: TRUE (boosted room %s wants heat, overriding mode '%s')",
                    room_data.get("name", "unknown"),
                    mode,
                )
                return True

        if mode == HEATING_DEMAND_MODE_ZONE_AVERAGE:
            # Zone average mode: hysteresis keyed by zone_id.
            room_temps = []
            target_temps = []

            for room_data in rooms.values():
                room_temp = room_data.get("temperature")
                target_temp = room_data.get("target_temperature")

                if room_temp is not None and target_temp is not None:
                    room_temps.append(room_temp)
                    target_temps.append(target_temp)

            if not room_temps or not target_temps:
                return False

            avg_room_temp = sum(room_temps) / len(room_temps)
            avg_target_temp = sum(target_temps) / len(target_temps)

            # Smart deadband, as for rooms: after the average target changes, turn on
            # with the minimal deadband until the average first reaches the target;
            # after that, use the full deadband to prevent short-cycling. Without this,
            # a small target increase (e.g. 0.2°C) never fires the boiler.
            target_state = self._zone_avg_target_state.setdefault(
                _zone_id_key, {"previous_target": None, "target_reached": False}
            )
            previous_target = target_state["previous_target"]
            if previous_target is None or abs(avg_target_temp - previous_target) > TARGET_REACHED_THRESHOLD:
                target_state["previous_target"] = avg_target_temp
                target_state["target_reached"] = False
            if avg_room_temp >= avg_target_temp - TARGET_REACHED_THRESHOLD:
                target_state["target_reached"] = True
            deadband = self.heating_deadband if target_state["target_reached"] else MINIMAL_DEADBAND

            # Hysteresis: turn on when below (target - deadband),
            # turn off only when at or above target.
            currently_active = self._zone_avg_heating_active.get(_zone_id_key, False)
            if currently_active:
                # Stay on until average reaches target
                demand = avg_room_temp < avg_target_temp
            else:
                # Turn on only when clearly below target
                demand = avg_room_temp < avg_target_temp - deadband
            self._zone_avg_heating_active[_zone_id_key] = demand
            return demand

        else:  # HEATING_DEMAND_MODE_ANY_ROOM (default)
            # Any room mode: if any room needs heating
            # Note: Boost is already factored into target_temp, so we only check needs_heating
            for room_data in rooms.values():
                if room_data.get("needs_heating"):
                    return True

            return False

    def get_state_for_storage(self) -> dict:
        """Get room heating state for persistence."""
        return {
            "room_heating_state": self.room_heating_state,
            "zone_avg_heating_active": self._zone_avg_heating_active,
            "zone_avg_target_state": self._zone_avg_target_state,
        }

    def restore_state(self, stored_state: dict) -> None:
        """Restore room heating state from storage."""
        if isinstance(stored_state, dict) and "room_heating_state" in stored_state:
            self.room_heating_state = stored_state.get("room_heating_state", {})
            self._zone_avg_heating_active = stored_state.get("zone_avg_heating_active", {})
            self._zone_avg_target_state = stored_state.get("zone_avg_target_state", {})
        else:
            # Backward-compat: old storage stored room_heating_state directly
            self.room_heating_state = stored_state

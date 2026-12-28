"""TRV controller with intelligent setpoint calculation using sensor offset.

Commands are only sent when they change something, to spare TRV batteries and the
Zigbee network: a TRV already at the wanted setpoint isn't sent it again (except
every RESEND_INTERVAL, in case a command was lost or the TRV was changed by hand).
While no heat can reach a room (its zone isn't calling and the heat source is off),
a command that would raise a TRV's setpoint (open its valve) is held back; lowering
one is always sent.
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_TRV_DEFAULT_OFFSET,
    MAX_TRV_CORRECTION,
    MAX_TRV_OFFSET,
    MAX_VALID_TEMP,
    MIN_TRV_OFFSET,
    MIN_VALID_TEMP,
    TRV_DEFICIT_LARGE_THRESHOLD,
    TRV_DEFICIT_MEDIUM_THRESHOLD,
    TRV_DEFICIT_SMALL_THRESHOLD,
    TRV_MAINTAIN_BOOST,
    TRV_MIN_SETPOINT,
    TRV_PROPORTIONAL_BOOST_FACTOR,
    TRV_SMALL_DEFICIT_BOOST,
)
from .stored_state import as_number, clean_rooms
from .units import climate_attr_celsius, from_celsius, interval_to_celsius, system_unit, to_celsius

_LOGGER = logging.getLogger(__name__)

# An unchanged setpoint is sent again after this long
RESEND_INTERVAL = timedelta(minutes=30)
# Setpoints closer than this (in the TRV's unit) are the same
SETPOINT_TOLERANCE = 0.05
# How long one update waits for TRVs to answer, in all (seconds). The boiler signal
# follows the update, so a TRV that hangs mustn't hold it up.
MAX_WAIT = 10
# A TRV that answers within this (seconds) isn't slow
FAST_ANSWER = 5
# A TRV that hasn't answered by then (seconds) is sent its setpoint again
SEND_TIMEOUT = 120
# Some TRVs round setpoints without saying so (no target_temp_step), so they never report
# the one sent. After this many sends that leave the TRV at the same nearby setpoint,
# that's taken as its answer, until RESEND_INTERVAL has passed.
ROUNDING_SENDS = 3
# Only a setpoint this close (°C) can be rounding; one further off is sent again each time
ROUNDING_LIMIT = 1.0
# The wanted setpoint drifts a little as offsets are learned: within this (°C) it's the same
ROUNDING_DRIFT = 0.25


@dataclass
class _Sent:
    """Sends of (nearly) one setpoint that the TRV hasn't reported back."""

    command: float
    count: int = 0
    reported: float | None = None   # what the TRV has shown since


class TRVController:
    """Manages TRV setpoint calculation using dynamic sensor offset tracking.

    This controller solves the problem of TRVs with internal temperature sensors
    that read warmer than the actual room temperature (due to proximity to radiator).

    By tracking the offset between the TRV's internal sensor and external room
    sensors, it calculates optimal TRV setpoints that compensate for this bias.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        enabled: bool = True,
        max_boost: float = 5.0,
        max_absolute_setpoint: float = 30.0,
        overshoot_threshold: float = 0.3,
        cooldown_offset: float = 1.0,
        ema_alpha: float = 0.15,
    ) -> None:
        """Initialize the TRV controller.

        Args:
            hass: Home Assistant instance
            enabled: Whether intelligent TRV control is enabled
            max_boost: Maximum boost to add above learned offset (°C)
            max_absolute_setpoint: Absolute maximum TRV setpoint (°C)
            overshoot_threshold: Temperature above target to trigger cooling (°C)
            cooldown_offset: Temperature below target to set for faster cooling (°C)
            ema_alpha: Exponential moving average smoothing factor (0.1=stable, 0.2=responsive)
        """
        self.hass = hass
        self.enabled = enabled
        self.max_boost = max_boost
        self.max_absolute_setpoint = max_absolute_setpoint
        self.overshoot_threshold = overshoot_threshold
        self.cooldown_offset = cooldown_offset
        self.ema_alpha = ema_alpha

        # Offset EMA storage: zone_id -> room_id -> trv_id -> float (EMA value)
        # Store per-TRV since different TRVs in same room may have different offsets
        self.offset_ema: dict[str, dict[str, dict[str, float]]] = {}

        # Default offset used before any EMA history is available.
        # 0.0 rather than a positive value: assuming no offset is safer than
        # assuming a fixed 2°C bias that may not apply to the actual TRV hardware.
        self.default_offset = DEFAULT_TRV_DEFAULT_OFFSET

        # trv_id -> when a setpoint was last sent (not saved: sent again after a restart)
        self._last_sent: dict[str, datetime] = {}
        self._unconfirmed: dict[str, _Sent] = {}
        # Commands TRVs haven't answered yet, and TRVs warned about for being slow
        self._sending: dict[str, asyncio.Task] = {}
        self._slow: set[str] = set()
        # TRVs whose last command failed or was never answered
        self.undelivered: set[str] = set()
        # trv_id -> the last setpoint it should have, and whether for heating (so not off)
        self._wanted: dict[str, tuple[float, bool]] = {}
        self._wait_left = MAX_WAIT
        # TRVs whose raise is being held back because no heat can reach them
        self.held: set[str] = set()

    def calculate_trv_setpoint(
        self,
        zone_id: str,
        room_id: str,
        trv_id: str,
        room_temp: float | None,
        target_temp: float,
        trv_internal_temp: float | None,
        needs_heating: bool,
        learn_offset: bool = True,
        use_offset: bool = True,
    ) -> float:
        """Calculate optimal TRV setpoint using dynamic sensor offset.

        Args:
            zone_id: Zone identifier
            room_id: Room identifier
            trv_id: TRV entity ID
            room_temp: External room sensor temperature (°C)
            target_temp: Desired room temperature (°C)
            trv_internal_temp: TRV's internal sensor temperature (°C)
            needs_heating: Whether room currently needs heating
            learn_offset: Update the learned offset from this reading. False when
                room_temp is a fallback (zone average, TRV, stale value) rather
                than the room's own sensors.
            use_offset: False when room_temp is the TRVs' own reading, as it is.

        Returns:
            Optimal TRV setpoint temperature (°C)
        """
        # Disabled or no TRV reading - use exact target
        if not self.enabled or trv_internal_temp is None:
            return target_temp

        # No room reading: nothing to learn from, but keep compensating for the
        # TRV's known sensor bias. A plain target would shut a TRV whose internal
        # sensor reads warm, leaving a cold room unheated.
        if room_temp is None:
            ema_offset = self._get_ema_offset(zone_id, room_id, trv_id)
            setpoint = target_temp + ema_offset
            _LOGGER.debug(
                "Room temperature unknown, using target=%.1f°C + learned offset=%.1f°C = %.1f°C",
                target_temp, ema_offset, setpoint
            )
            return max(TRV_MIN_SETPOINT, min(setpoint, self.max_absolute_setpoint))

        # Calculate current sensor offset
        current_offset = trv_internal_temp - room_temp

        # Update offset EMA for learning
        if learn_offset:
            self._update_offset_ema(zone_id, room_id, trv_id, current_offset)

        # Get learned EMA offset for this TRV
        ema_offset = self._get_ema_offset(zone_id, room_id, trv_id) if use_offset else 0.0

        _LOGGER.debug(
            "TRV offset tracking - Zone: %s, Room: %s, TRV: %s | "
            "Room: %.1f°C, TRV Internal: %.1f°C, Current offset: %.1f°C, EMA offset: %.1f°C",
            zone_id, room_id, trv_id, room_temp, trv_internal_temp,
            current_offset, ema_offset
        )

        # Room is overshooting - cool down
        if room_temp > target_temp + self.overshoot_threshold:
            setpoint = target_temp - self.cooldown_offset  # Set low to cool faster
            _LOGGER.debug(
                "Room overshooting target, setting TRV low to cool: %.1f°C", setpoint
            )
            return max(setpoint, TRV_MIN_SETPOINT)

        # Room at target - maintain with small boost
        if not needs_heating:
            setpoint = target_temp + ema_offset + TRV_MAINTAIN_BOOST
            _LOGGER.debug(
                "Room at target, maintaining: target=%.1f°C + offset=%.1f°C + boost=%.1f°C = %.1f°C",
                target_temp, ema_offset, TRV_MAINTAIN_BOOST, setpoint
            )
            return max(TRV_MIN_SETPOINT, min(setpoint, self.max_absolute_setpoint))

        # Room needs heating - calculate adaptive boost
        deficit = target_temp - room_temp

        if deficit > TRV_DEFICIT_LARGE_THRESHOLD:
            # Large deficit - maximum boost for rapid heating
            boost = self.max_boost
            reason = "large deficit"
        elif deficit > TRV_DEFICIT_MEDIUM_THRESHOLD:
            # Medium deficit - proportional boost
            boost = min(deficit * TRV_PROPORTIONAL_BOOST_FACTOR, self.max_boost)
            reason = "medium deficit (proportional)"
        elif deficit > TRV_DEFICIT_SMALL_THRESHOLD:
            # Small deficit - moderate boost
            boost = TRV_SMALL_DEFICIT_BOOST
            reason = "small deficit"
        else:
            # Tiny deficit - minimal boost
            boost = TRV_MAINTAIN_BOOST
            reason = "tiny deficit"

        # Calculate final setpoint using EMA offset (already smoothed)
        setpoint = target_temp + ema_offset + boost

        # Apply safety bounds
        setpoint = max(TRV_MIN_SETPOINT, min(setpoint, self.max_absolute_setpoint))

        _LOGGER.debug(
            "Calculating TRV setpoint (%s): "
            "target=%.1f°C + ema_offset=%.1f°C + boost=%.1f°C = %.1f°C "
            "(deficit=%.1f°C, effective_overshoot=%.1f°C)",
            reason, target_temp, ema_offset, boost, setpoint,
            deficit, setpoint - target_temp
        )

        return setpoint

    def _update_offset_ema(
        self, zone_id: str, room_id: str, trv_id: str, offset: float
    ) -> None:
        """Update offset EMA for a specific TRV.

        Uses exponential moving average: EMA_new = α × current + (1 - α) × EMA_old
        """
        offset = max(MIN_TRV_OFFSET, min(offset, MAX_TRV_OFFSET))
        # Initialize nested dictionaries if needed
        if zone_id not in self.offset_ema:
            self.offset_ema[zone_id] = {}
        if room_id not in self.offset_ema[zone_id]:
            self.offset_ema[zone_id][room_id] = {}

        # If first reading, initialize with current offset
        if trv_id not in self.offset_ema[zone_id][room_id]:
            self.offset_ema[zone_id][room_id][trv_id] = offset
            _LOGGER.debug(
                "Initialized EMA for %s/%s/%s: %.1f°C (first reading)",
                zone_id, room_id, trv_id, offset
            )
        else:
            # Calculate EMA: new = α × current + (1 - α) × old
            old_ema = self.offset_ema[zone_id][room_id][trv_id]
            new_ema = (self.ema_alpha * offset) + ((1 - self.ema_alpha) * old_ema)
            self.offset_ema[zone_id][room_id][trv_id] = new_ema

            _LOGGER.debug(
                "Updated EMA for %s/%s/%s: %.1f°C -> %.1f°C (current: %.1f°C, α=%.2f)",
                zone_id, room_id, trv_id, old_ema, new_ema, offset, self.ema_alpha
            )

    def _get_ema_offset(
        self, zone_id: str, room_id: str, trv_id: str
    ) -> float:
        """Get EMA learned offset for a specific TRV."""
        ema = (
            self.offset_ema
            .get(zone_id, {})
            .get(room_id, {})
            .get(trv_id)
        )

        if ema is not None:
            _LOGGER.debug(
                "EMA offset for %s/%s/%s: %.1f°C",
                zone_id, room_id, trv_id, ema
            )
            return ema

        _LOGGER.debug(
            "No EMA history for %s/%s/%s, using default: %.1f°C",
            zone_id, room_id, trv_id, self.default_offset
        )
        return self.default_offset

    def learned_offset(self, zone_id: str, room_id: str, trv_id: str) -> float:
        """How much warmer than its room this TRV has been reading, to take off its reading.

        Never negative (so not added): too cold a guess only heats a little too much.
        """
        return max(0.0, min(self._get_ema_offset(zone_id, room_id, trv_id), MAX_TRV_CORRECTION))

    def offsets(self, zone_id: str, room_id: str) -> dict[str, float]:
        """A copy of what the room's TRVs have been learned to read above the room."""
        return dict(self.offset_ema.get(zone_id, {}).get(room_id, {}))

    def restore_offsets(self, zone_id: str, room_id: str, offsets: dict[str, float]) -> None:
        """Go back to offsets() of an earlier time: those since were learned from a faulty sensor."""
        self.offset_ema.setdefault(zone_id, {}).setdefault(room_id, {}).update(offsets)

    def not_following(self, trv_id: str) -> str | None:
        """How a TRV differs from what it was told, or None. Its integration may accept every
        command although the TRV (flat battery, out of range) never gets one."""
        if trv_id not in self._wanted or (state := self.hass.states.get(trv_id)) is None:
            return None
        command, for_heating = self._wanted[trv_id]
        if state.state == "unknown":
            return "not reporting (unknown)"
        if state.state == "off":
            return "off, and doesn't switch to heat" if for_heating else None
        reported = _reported_setpoint(state)
        if reported is None or self._celsius_apart(reported, command) <= ROUNDING_LIMIT:
            return None
        return f"told to go to {command:g}° but still at {reported:g}°"

    def get_offset_history_for_storage(self) -> dict[str, Any]:
        """Serialize offset EMA for persistent storage.

        Returns:
            Dictionary suitable for JSON serialization
        """
        return self.offset_ema

    def restore_offset_history(self, stored_history: dict[str, Any]) -> None:
        """Restore offset EMA from persistent storage.

        Args:
            stored_history: Previously serialized offset EMA data
        """
        if stored_history:
            # Check if this is old list-based history and convert to EMA
            if self._is_old_list_format(stored_history):
                _LOGGER.info("Converting old list-based offset history to EMA format")
                self.offset_ema = self._convert_old_history_to_ema(stored_history)
            else:
                # Already in EMA format
                self.offset_ema = stored_history
            # An unusable offset (null, from a TRV that once reported NaN) is learned again
            self.offset_ema = clean_rooms(self.offset_ema, _clean_offsets)

            _LOGGER.info(
                "Restored TRV offset EMA for %d zones",
                len(self.offset_ema)
            )

    def _is_old_list_format(self, data: dict[str, Any]) -> bool:
        """Check if stored data is in old list format."""
        for zone_data in data.values():
            if isinstance(zone_data, dict):
                for room_data in zone_data.values():
                    if isinstance(room_data, dict):
                        for trv_data in room_data.values():
                            # Old format: list of floats
                            # New format: single float
                            return isinstance(trv_data, list)
        return False

    def _convert_old_history_to_ema(self, old_history: dict[str, Any]) -> dict[str, dict[str, dict[str, float]]]:
        """Convert old list-based history to EMA format by averaging."""
        ema_data: dict[str, dict[str, dict[str, float]]] = {}

        for zone_id, zone_data in clean_rooms(old_history, lambda v: v if isinstance(v, dict) else None).items():
            ema_data[zone_id] = {}
            for room_id, room_data in zone_data.items():
                ema_data[zone_id][room_id] = {}
                for trv_id, history_list in room_data.items():
                    history_list = [
                        offset for offset in (history_list if isinstance(history_list, list) else [])
                        if as_number(offset) is not None
                    ]
                    if history_list:
                        # Convert list to average
                        avg = sum(history_list) / len(history_list)
                        ema_data[zone_id][room_id][trv_id] = avg
                        _LOGGER.debug(
                            "Converted %s/%s/%s: %d readings -> EMA %.1f°C",
                            zone_id, room_id, trv_id, len(history_list), avg
                        )

        return ema_data

    async def set_trv_temperature(
        self,
        zone_id: str,
        room_id: str,
        trv_id: str,
        target_temp: float,
        room_temp: float | None,
        needs_heating: bool,
        learn_offset: bool = True,
        allow_raise: bool = True,
        use_offset: bool = True,
    ) -> None:
        """Set TRV temperature with intelligent setpoint calculation.

        Args:
            zone_id: Zone identifier
            room_id: Room identifier
            trv_id: TRV entity ID
            target_temp: Desired room temperature (°C)
            room_temp: External room sensor temperature (°C)
            needs_heating: Whether room currently needs heating
            allow_raise: False while no heat can reach the room: a higher setpoint
                than the TRV has (or switching it on) is held back
        """
        # Read TRV's internal temperature sensor
        trv_state = self.hass.states.get(trv_id)
        trv_internal_temp = climate_attr_celsius(self.hass, trv_state, "current_temperature")
        if trv_internal_temp is not None and not MIN_VALID_TEMP <= trv_internal_temp <= MAX_VALID_TEMP:
            trv_internal_temp = None    # a faulty reading: nothing to learn from

        # Calculate optimal setpoint
        trv_setpoint = self.calculate_trv_setpoint(
            zone_id, room_id, trv_id,
            room_temp, target_temp, trv_internal_temp, needs_heating,
            learn_offset=learn_offset, use_offset=use_offset,
        )

        # Fit the setpoint to what this TRV accepts (in its unit). Home Assistant
        # rejects a set_temperature outside the entity's min/max range, which would
        # leave the TRV at its previous setpoint (e.g. shut while the room is cold).
        command = self._apply_trv_limits(trv_id, trv_state, trv_setpoint)
        trv_setpoint = to_celsius(command, system_unit(self.hass))

        reported = _reported_setpoint(trv_state)
        is_off = trv_state is not None and trv_state.state == "off"
        if not allow_raise and (is_off or reported is None or command > reported + SETPOINT_TOLERANCE):
            if trv_id not in self.held:
                _LOGGER.debug(
                    "TRV %s: no heat can reach the room, holding back %.1f (has %s)",
                    trv_id, command, reported,
                )
            self.held.add(trv_id)
            return
        self.held.discard(trv_id)
        self._wanted[trv_id] = (command, True)
        if not is_off and self._unchanged(trv_id, reported, command):
            return

        # Check if climate domain is available
        if not self.hass.services.has_service("climate", "set_temperature"):
            _LOGGER.debug("Climate service not yet available, skipping TRV %s update", trv_id)
            return

        # A TRV that is off ignores setpoints, so switch it back to heat.
        switch_on = is_off and "heat" in (trv_state.attributes.get("hvac_modes") or [])
        if switch_on and trv_id not in self._sending:
            _LOGGER.warning("TRV %s is off, switching it to heat", trv_id)
        if await self._send(trv_id, command, switch_on):
            _LOGGER.info(
                "Set TRV %s: target=%.1f°C, setpoint=%.1f°C "
                "(room=%.1f°C, trv_internal=%.1f°C, overshoot=%.1f°C)",
                trv_id, target_temp, trv_setpoint,
                room_temp if room_temp else 0,
                trv_internal_temp if trv_internal_temp else 0,
                trv_setpoint - target_temp
            )

    async def set_trv_setpoint(self, trv_id: str, setpoint: float) -> bool:
        """Send a fixed setpoint to a TRV, fitted to its limits.

        Errors are logged rather than raised, so one unreachable TRV cannot
        break the caller. Returns True if the command was delivered.
        """
        trv_state = self.hass.states.get(trv_id)
        command = self._apply_trv_limits(trv_id, trv_state, setpoint)
        self.held.discard(trv_id)
        self._wanted[trv_id] = (command, False)
        if self._unchanged(trv_id, _reported_setpoint(trv_state), command):
            return True
        return await self._send(trv_id, command)

    def start_update(self) -> None:
        """A coordinator update starts: it may wait for TRVs for MAX_WAIT in all."""
        self._wait_left = MAX_WAIT

    async def _send(self, trv_id: str, command: float, switch_on: bool = False) -> bool:
        """Send a TRV its setpoint, waiting for it only as long as the update can spare.

        A TRV that takes longer (its integration or network hangs) carries on in the
        background, so it can't hold up the other TRVs or the boiler signal. Until it
        answers or SEND_TIMEOUT passes it isn't sent anything else; the update after
        that sends what's wanted by then. Returns True if the command was delivered.
        """
        if trv_id in self._sending:
            _LOGGER.debug("TRV %s: still waiting for its last command", trv_id)
            return False
        task = self.hass.async_create_background_task(
            self._deliver(trv_id, command, switch_on), f"heating_manager set {trv_id}"
        )
        self._sending[trv_id] = task
        task.add_done_callback(lambda _: self._sending.pop(trv_id, None))
        # No waiting for a TRV already known to be slow
        wait = 0 if trv_id in self._slow else self._wait_left
        started = self.hass.loop.time()
        await asyncio.wait({task}, timeout=wait)
        waited = self.hass.loop.time() - started
        self._wait_left = max(0.0, self._wait_left - waited)
        if not task.done():
            # Not its fault if an earlier TRV used up the time
            if waited >= FAST_ANSWER:
                self._mark_slow(trv_id)
            return False
        return not task.cancelled() and task.result()

    async def _deliver(self, trv_id: str, command: float, switch_on: bool) -> bool:
        """Make the service calls. Errors are logged, not raised: one unreachable TRV
        mustn't break the update, but an undelivered setpoint means it's uncontrolled."""
        started = self.hass.loop.time()
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                if switch_on:
                    await self.hass.services.async_call(
                        "climate", "set_hvac_mode",
                        {"entity_id": trv_id, "hvac_mode": "heat"},
                        blocking=True,
                    )
                await self.hass.services.async_call(
                    "climate", "set_temperature",
                    {"entity_id": trv_id, "temperature": command},
                    blocking=True,
                )
        except TimeoutError:
            self._mark_slow(trv_id)
            self.undelivered.add(trv_id)
            _LOGGER.debug("TRV %s: no answer in %d seconds, giving up on this command", trv_id, SEND_TIMEOUT)
            return False
        except Exception as err:
            _LOGGER.error("Error setting TRV %s temperature: %s", trv_id, err)
            self.undelivered.add(trv_id)
            return False
        self._record_sent(trv_id, command)
        self.undelivered.discard(trv_id)
        if trv_id in self._slow and self.hass.loop.time() - started < FAST_ANSWER:
            self._slow.discard(trv_id)
            _LOGGER.info("TRV %s answers promptly again", trv_id)
        return True

    def _mark_slow(self, trv_id: str) -> None:
        if trv_id not in self._slow:
            self._slow.add(trv_id)
            _LOGGER.warning(
                "TRV %s isn't answering commands: heating carries on without waiting for it, "
                "but its setpoint may be out of date", trv_id,
            )

    def cancel_pending(self) -> None:
        """Drop commands still waiting for a TRV (the integration is unloading)."""
        for task in list(self._sending.values()):
            task.cancel()

    def _unchanged(self, trv_id: str, reported: float | None, command: float) -> bool:
        """The TRV already has this setpoint (or its rounding of it), sent recently enough."""
        if reported is None:
            return False
        if abs(command - reported) <= SETPOINT_TOLERANCE:
            self._unconfirmed.pop(trv_id, None)
        elif not self._is_rounding(trv_id, reported, command):
            return False
        last_sent = self._last_sent.get(trv_id)
        # Not if it was "sent" in the future: the clock has been put back
        return last_sent is not None and timedelta(0) <= dt_util.utcnow() - last_sent < RESEND_INTERVAL

    def _is_rounding(self, trv_id: str, reported: float, command: float) -> bool:
        """The TRV keeps answering this setpoint with the same one nearby."""
        sent = self._unconfirmed.get(trv_id)
        if sent is None:
            return False
        if sent.reported != reported:
            # First answer, or it has changed since (e.g. by hand): start counting again
            sent.count = 1 if sent.reported is None else 0
            sent.reported = reported
        return (
            sent.count >= ROUNDING_SENDS
            and self._celsius_apart(command, reported) < ROUNDING_LIMIT
            and self._celsius_apart(command, sent.command) < ROUNDING_DRIFT
        )

    def _record_sent(self, trv_id: str, command: float) -> None:
        self._last_sent[trv_id] = dt_util.utcnow()
        sent = self._unconfirmed.get(trv_id)
        if sent is None or self._celsius_apart(command, sent.command) >= ROUNDING_DRIFT:
            sent = self._unconfirmed[trv_id] = _Sent(command)
        sent.count += 1

    def _celsius_apart(self, first: float, second: float) -> float:
        return interval_to_celsius(abs(first - second), system_unit(self.hass))

    def _apply_trv_limits(self, trv_id: str, trv_state: Any, setpoint: float) -> float:
        """Convert a °C setpoint to the TRV's unit, round to its step and clamp to its range.

        Climate entities express min/max/step and accept set_temperature in Home
        Assistant's unit system, so the result is in that unit.
        """
        setpoint = from_celsius(setpoint, system_unit(self.hass))
        if trv_state is None:
            return setpoint

        def _attr_float(name: str) -> float | None:
            try:
                value = trv_state.attributes.get(name)
                number = float(value) if value is not None else None
            except (ValueError, TypeError):
                return None
            return number if number is not None and math.isfinite(number) else None

        original = setpoint

        step = _attr_float("target_temp_step")
        if step is not None and step > 0:
            setpoint = round(round(setpoint / step) * step, 2)

        min_temp = _attr_float("min_temp")
        max_temp = _attr_float("max_temp")
        if max_temp is not None and setpoint > max_temp:
            setpoint = max_temp
        if min_temp is not None and setpoint < min_temp:
            setpoint = min_temp

        if setpoint != original:
            _LOGGER.debug(
                "TRV %s: setpoint %.2f°C adjusted to %.2f°C "
                "(step=%s, min=%s, max=%s)",
                trv_id, original, setpoint, step, min_temp, max_temp,
            )
        return setpoint


def _reported_setpoint(trv_state: Any) -> float | None:
    """The setpoint the TRV reports, in its unit (as commands are sent)."""
    if trv_state is None:
        return None
    try:
        value = trv_state.attributes.get("temperature")
        number = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return number if number is not None and math.isfinite(number) else None


def _clean_offsets(offsets: Any) -> dict[str, float] | None:
    """A room's stored TRV offsets, without any that aren't usable numbers."""
    if not isinstance(offsets, dict):
        return None
    return {trv_id: offset for trv_id, offset in offsets.items() if as_number(offset) is not None} or None

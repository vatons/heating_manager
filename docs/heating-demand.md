# Heating demand and the boiler

[← Back to the README](../README.md)

When rooms and zones call for heat, and how to switch your boiler from that.

## Controlling the boiler

Heating Manager doesn't switch the boiler itself: an automation follows the `hvac_action` of a climate entity. Use `climate.heating_manager` for a boiler that serves every zone (it's `heating` when any zone calls), or a zone's entity (e.g. `climate.downstairs`) for its own valve or circuit.

```yaml
automation:
  - alias: "Boiler on"
    triggers:
      - trigger: state
        entity_id: climate.heating_manager
        attribute: hvac_action
        to: "heating"
    actions:
      - action: switch.turn_on
        target:
          entity_id: switch.main_boiler

  - alias: "Boiler off"
    triggers:
      - trigger: state
        entity_id: climate.heating_manager
        attribute: hvac_action
        to: "idle"
      # Fail-safe: don't leave the boiler on if Heating Manager stops working
      - trigger: state
        entity_id: climate.heating_manager
        to: "unavailable"
        for: "00:10:00"
    actions:
      - action: switch.turn_off
        target:
          entity_id: switch.main_boiler
```

This can't help if Home Assistant itself stops. If your relay has an auto-off timer or a hardware thermostat can limit it, use that too.

## Heating demand modes

You can configure how the zone heating demand is calculated using the `heating_demand_mode` setting:

**`any_room` (default)** - Zone demand is ON if **any single room** needs heating:
- More responsive - heats as soon as one room gets cold
- Better for ensuring all rooms stay comfortable
- May use more energy if rooms have different heating needs

**`zone_average`** - Zone demand is ON if the **average zone temperature** is below the **average target temperature**:
- More energy efficient - only heats when the overall zone is cold
- Better for zones where rooms naturally vary in temperature
- Prevents heating the whole zone for one cold room
- Uses the same smart deadband as rooms: after the schedule (or an override) raises the average target, the zone heats as soon as it's 0.1°C below it; once the target is reached, it waits until the average drops below target minus the heating deadband, then heats back up to the target

**Configuration:** set the default in **Configure → Settings → Heating demand → Default heating demand mode**. To override it for one zone, use the zone's form (its ⚙ on the integration page).

The zone's `hvac_action` is `heating` based on the configured mode:
- **any_room**: any room starts below its target minus the deadband, and carries on until it reaches the target
- **zone_average**: the same, for the average room temperature and average target

Whatever the mode, a **boosted** room calls for heat until it reaches its boost temperature, and a room switched off calls if it's [close to freezing](entities.md#switching-a-room-off).

## Heating deadband

The heating deadband controls how much the temperature must drop below the target before heating is demanded. The system uses intelligent logic to balance responsiveness with energy efficiency:

**Smart Deadband Logic:**
- **When schedule changes to a new target**: Uses minimal deadband (0.1°C) for immediate response
- **When heating toward target**: Uses minimal deadband (0.1°C) until target is reached
- **When maintaining reached target**: Uses full configured deadband (default 0.3°C) to prevent short-cycling
- **Once heating has started**: Carries on until the room reaches its target, so the boiler runs in a few longer spells rather than many short ones

**Example Scenarios:**

1. **Schedule changes from 18°C to 19.5°C, room is at 19.1°C**
   - Target just changed → Uses 0.1°C deadband
   - Room will heat immediately to reach new target

2. **Room has reached 19.5°C and cools to 19.2°C**
   - Target reached → Uses full 0.3°C deadband
   - Room will heat when it falls below 19.2°C (19.5 - 0.3), and stop at 19.5°C

3. **Room has cooled to 19.4°C, maintaining 19.5°C target**
   - Target reached, within deadband → No heating
   - Prevents cycling for small fluctuations

**Configuration:** **Configure → Settings → Heating demand → Heating deadband** (default 0.3°C).

Lower values (0.2°C) = More precise temperature control, more frequent cycling
Higher values (0.5°C) = Less cycling, more temperature variation

## Boiler protection

To stop the boiler short-cycling, set **Minimum boiler on time** and **Minimum boiler off time** in **Configure → Settings → Boiler protection** (minutes, 0 = off, the default). Once a zone starts calling for heat it keeps calling for at least the on time; once it stops, it waits at least the off time before calling again. The global entity is held the same way, so zones taking turns can't cycle a shared boiler. TRVs aren't held: a room that's warm enough still closes its TRV.

**Watchdog.** A faulty sensor can keep a zone calling for heat forever: one that has stopped reporting (the room heats on a fallback temperature), or one stuck on the same reading. Once a zone has called for heat continuously for **Watchdog check after** (**Configure → Settings → Boiler protection**, 240 minutes by default, 0 = off), each room keeping it calling is checked. A room whose sensors are stale, or whose reading hasn't changed at all for 2 hours while heated, is held: its TRVs go to minimum and it stops calling for heat, until its sensor works again (back on its own sensors, or a stuck reading moves). Its `watchdog` attribute shows `sensors_stale` or `sensor_stuck` meanwhile, and the reason is logged. A room that's just slow to warm, or holding steady below target on a very cold day, keeps heating. Boosts and manual temperatures are left alone.

The zone entity shows `heating_demand_requested` (what the rooms want now) next to `heating_demand` (what's being signalled), and `demand_hold` (`min_on`, `min_off` or null) explains any difference. The global entity has `demand_hold` too.

## Monitoring-only zones

A zone can be set to **monitoring only** (in the zone's form). Use this for rooms you want to see but not heat, such as a bathroom or cloakroom with sensors but no controllable radiators. A monitoring-only zone:

- Still shows each room's temperature, target, sensor status and analytics
- Never calls for heat: its zone entity always reports `idle`, and it is left out of the global entity's demand and averages, so it can't switch the boiler on
- Never sends commands to TRVs in its rooms

## Heat source

Heating Manager only asks for heat; your boiler automation decides whether the boiler runs. So a room counts as heated, for analytics, only while heat is actually going in: the room wants heat **and** the zone's heat source is on. Time when a room wants heat but none arrives (a zone in `zone_average` mode that isn't calling, the minimum boiler off time, your boiler automation or the boiler's own timer, hot water priority) counts as not heated instead.

To tell Heating Manager when the heat source is on, set **Heat source** under **Advanced** in the zone's form:
- a switch, binary sensor or input boolean that's on while the boiler is heating (e.g. a boiler relay, or an OpenTherm flame sensor), or
- a climate entity whose `hvac_action` is `heating` (e.g. the boiler's own thermostat).

Without one, or while it's unavailable, the zone's own call for heat (after the minimum boiler on/off times) is used. The zone entity shows `heat_flowing` and `heat_flowing_basis` (`heat_source` or `zone_demand`), and each room shows `heated`.

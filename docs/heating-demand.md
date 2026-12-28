# Heating demand and the boiler

[← Back to the README](../README.md)

When rooms and zones call for heat, and how to switch your boiler from that.

## Controlling the boiler

Heating Manager doesn't switch the boiler itself: an automation follows the `hvac_action` of a climate entity. Use the whole-house entity, `climate.heating_manager`, for a boiler that serves every zone (it's `heating` when any zone calls), or a zone's entity (e.g. `climate.downstairs`) for its own valve or circuit.

**Check the entity's ID first.** On some installations set up from YAML the whole-house entity has another ID, e.g. `climate.global_hm`. Find yours on the integration's page, under the **Heating Manager** device, and use it in **both** places below: with an ID that doesn't exist the boiler never comes on. (A [repair notice](troubleshooting.md#repair-notice-an-automation-follows-an-entity-heating-manager-doesnt-have) warns about `climate.heating_manager` if you don't have it.)

```yaml
automation:
  - alias: "Boiler follows Heating Manager"
    triggers:
      - trigger: state
        entity_id: climate.heating_manager
        attribute: hvac_action
      # Also check after a restart and every 5 minutes, so the boiler can't stay
      # wrong if a change was missed
      - trigger: homeassistant
        event: start
      - trigger: time_pattern
        minutes: "/5"
    actions:
      - if:
          - condition: template
            value_template: "{{ is_state_attr('climate.heating_manager', 'hvac_action', 'heating') }}"
        then:
          - action: switch.turn_on
            target:
              entity_id: switch.main_boiler
        else:
          - action: switch.turn_off
            target:
              entity_id: switch.main_boiler
```

The boiler is off whenever Heating Manager isn't calling for heat, including while it's unavailable (e.g. for a few seconds after you change its settings).

**Replace the older pair of automations** ("Boiler on" and "Boiler off") that this page showed before version 3.16 if you used them. They only reacted to changes, so after a restart the boiler could stay on in a warm house, or off in a cold one.

**Leave the water somewhere to go.** For a few minutes at a time the boiler can run with every TRV shut: for the rest of its minimum on time, or before slow battery TRVs open. Have an automatic bypass valve, or one radiator without a TRV, as most boilers require anyway.

**Fit a frost thermostat.** None of this helps if Home Assistant, its computer or the relay stops. A hard-wired frost thermostat, or the boiler's own frost protection, keeps the house from freezing whatever software does. If your relay has an auto-off timer or a hardware thermostat can limit it, use that too.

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

Whatever the mode, a **boosted** room calls for heat until it reaches its boost temperature, and so does a room that's [close to freezing](#frost-protection).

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

**Minimum boiler on time** and **Minimum boiler off time** (**Configure → Settings → Boiler protection**, in minutes, 0 = off) stop the boiler short-cycling. Once a zone starts calling for heat it keeps calling for at least the on time; once it stops, it waits at least the off time before calling again. The global entity is held the same way, so zones taking turns can't cycle a shared boiler. TRVs aren't held: a room that's warm enough still closes its TRV.

New installations start with 5 minutes each, which allows at most 6 starts an hour and suits most gas boilers. Use 10 or more for an oil boiler or a heat pump. **If you installed before 3.16, both are probably still 0: set them**, above all with sensors that report in steps of 0.5 °C, which can start the boiler 9 or 10 times an hour.

**Watchdog.** A faulty sensor can keep a zone calling for heat forever: one that has stopped reporting (the room heats on a fallback temperature), or one stuck on the same reading. Once a zone has called for heat continuously for **Watchdog check after** (**Configure → Settings → Boiler protection**, 240 minutes by default, 0 = off), each room keeping it calling is checked. A room's sensor is doubted if it's stale, or if its reading hasn't changed at all during 2 hours of heating (6 hours of calling, if the zone's heat source says it's off). Until it works again (back on its own sensors, or a stuck reading moves):

- **The room is heated to its normal target by its TRVs' own temperature.** What each TRV was learned to read above the room, before the sensor failed, is taken off. That depends on how hot the radiator is, so the room may be 2 or 3 °C too warm in mild weather.
- **If its TRVs report no temperature, or theirs is stuck too**, there's nothing to heat by. The room stops calling for heat (except against [frost](#frost-protection)) and its TRVs are set to 16 °C, or its target if lower: they regulate by themselves, so the room stays liveable while other rooms make the boiler run.

The room's `watchdog` attribute shows `sensors_stale` or `sensor_stuck` meanwhile, and the reason is logged. Boosts and manual temperatures are left alone.

A room that's just slow to warm keeps heating. A room holding steady just below target on a very cold day can look stuck. That does little harm, as its TRVs say about the same; while they agree with the sensor to within 1.5 °C, there's no repair notice. Once the reading moves, that sensor isn't doubted again for 12 hours.

The zone entity shows `heating_demand_requested` (what the rooms want now) next to `heating_demand` (what's being signalled), and `demand_hold` (`min_on`, `min_off` or null) explains any difference. The global entity has `demand_hold` too.

## Frost protection

A room that falls 0.3 °C below the **frost protection temperature** (**Configure → Settings → Temperatures**, 7 °C by default) calls for heat until it's back up to it, whatever its zone's demand mode, so warm rooms can't hide a freezing one in `zone_average` mode. This covers every room with a TRV and a temperature: in away mode, switched off, or with a faulty sensor. It never heats a room above its own target, so a schedule may go lower.

If the room's sensors have failed, or haven't moved for 3 hours, the coldest reading counts: theirs or that of any of its TRVs. A dead sensor can go on reporting its last temperature. If a sensor that moves says the room is warm but a TRV says it's freezing, either can be wrong: the TRV, or a sensor that's been left in another room. The room is then heated for 15 minutes of each hour, unless its sensor reads 23 °C or more or it's 12 °C or warmer outside, and you get a [repair notice](troubleshooting.md#repair-notice-readings-that-disagree). (A TRV reading that hasn't moved after 2 hours of this heating is ignored until it does.) TRVs often read a few degrees warm, so a room that has only them can get colder than the setting: set it with some margin, e.g. 10 °C.

## When everything is offline

If every sensor and TRV in a zone goes offline (e.g. the Zigbee stick fails), or stops reporting for 6 hours (24 for a TRV in a room without sensors), Heating Manager knows no temperature and doesn't call for heat, so in winter the house keeps getting colder. A [repair notice](troubleshooting.md#repair-notice-rooms-without-a-working-temperature-sensor) appears after 10 minutes, but only if someone looks.

**Failsafe heating per hour** (**Configure → Settings → Sensors**, 0 = off by default) makes the zone call for heat for the first that many minutes of each hour instead, once it has had no temperature for 10 minutes. Zones run at the same time, so a shared boiler doesn't run for each in turn. 15 minutes is a good start. Most TRVs go on regulating at their last setpoint without a connection, so heat still goes where it's needed; one with a flat battery may be stuck open or shut. It doesn't run if an outdoor temperature is set and it's 12 °C or warmer. The zone entity shows `failsafe: true` meanwhile.

The [minimum boiler on time](#boiler-protection) still applies, so the boiler may run longer than you set. In Zigbee2MQTT, turn on **Availability**, so that devices that stop answering show as unavailable: it's noticed hours sooner.

It's a backstop for a dead radio, not for a stopped Home Assistant: have a hard-wired frost thermostat too.

Monitoring-only zones aren't protected.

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

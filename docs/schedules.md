# Schedules, offsets and overrides

[← Back to the README](../README.md)

What temperature a room aims for, and why. In order: away mode, a boost, the room's own manual temperature, the zone's manual temperature, then the schedule.

## Schedules

Each zone has a weekday schedule (Monday to Friday) and a weekend schedule (Saturday and Sunday), or one for every day with **Same as weekdays**. They're on the second page of the zone's form (**Next** after the rooms), under a summary of the week as the heating works it out, with days that have the same changes grouped and days with their own schedule marked. The summary shows the saved schedule; it updates after you submit. A schedule is a list of temperature changes: a time, and the temperature from then until the next change.

```
06:00  19.5 °C
08:00  18.5 °C
16:00  19.5 °C
21:00  17.5 °C   ← lasts overnight, until 06:00 the next morning
```

- The last change of a day carries on past midnight until the first change of the next day, including from Friday into Saturday (weekday to weekend schedule) and from Sunday into Monday. With the example above and a weekend schedule starting at 08:30, Saturday is 17.5 °C until 08:30.
- To drop the temperature overnight, add a change with the lower temperature (e.g. 22:00 → 16 °C). A change at 00:00 starts the day at a set temperature whatever the day before ended on.
- The order in the list doesn't matter; two changes can't share a time.
- A schedule with no changes uses **Temperature outside schedule** (Configure → Settings) all day.
- New zones start with 19 °C from 06:30 and the temperature outside schedule (**7 °C** by default) from 22:00. For warmer nights, change the 22:00 entry, e.g. to 16 °C.
- Times are picked with the time picker; in YAML, write them as `"07:30"` (quoted or not).

**Different days.** A day can have its own schedule, e.g. a day working from home or a Sunday lie-in: open **Different days** in the zone's form (collapsed until used) and add changes to that day. A day with changes uses them instead of its weekday or weekend schedule; an empty day uses its usual one. Carry-over works the same way: the day before's last change lasts until the day's own first change, and its last change lasts into the next day. For no heating on a day, give it one change at 00:00 at the temperature outside schedule. In YAML to import, add `monday:` … `sunday:` lists of changes next to `weekday:` and `weekend:`:

```yaml
schedule:
  weekday:
    - {start: "06:00", temperature: 19.5}
    - {start: "21:00", temperature: 17.5}
  weekend:
    - {start: "08:30", temperature: 20}
    - {start: "23:00", temperature: 16}
  wednesday:                # home all day
    - {start: "07:00", temperature: 19.5}
    - {start: "21:00", temperature: 17.5}
```

## Room temperature offsets

You can configure individual temperature adjustments for specific rooms within a zone. This allows you to maintain different comfort levels in different rooms while keeping them all on the same heating schedule.

**Configuration:** set the room's **Temperature offset** in its zone's **Rooms** list.

**How it works:**

When the zone schedule sets a target temperature of 19.5°C:
- A bedroom with an offset of −2.0 will target **17.5°C** (19.5 - 2.0)
- An office with +1.5 will target **21.0°C** (19.5 + 1.5)
- Rooms without an offset will target **19.5°C**

**Common use cases:**
- **Cooler bedrooms**: Many people prefer sleeping in cooler rooms
- **Warmer bathrooms**: Keep bathrooms slightly warmer for comfort
- **Passive rooms**: Rooms that naturally stay warmer (south-facing, smaller) can be offset lower
- **Active rooms**: Home offices or living rooms can be offset higher during work hours

**Important notes:**
- The offset applies to targets the room inherits from its zone: the schedule and a zone-level manual temperature
- Targets set for the room itself are used exactly as set: a manual temperature set on the room's climate entity, and boost temperatures
- Away mode uses the frost protection temperature exactly, without the offset
- Offsets can be positive (warmer) or negative (cooler)
- The room's climate entity shows the offset target; setting the room back to that value clears its manual override
- Each room's heating demand and TRV control uses the offset-adjusted target

## Manual temperatures and boost

**Manual room override** (dragging the temperature slider on a room climate entity):
- Sets a per-room manual temperature that overrides the schedule and any zone-level override
- Behaviour depends on whether boost is currently active for that room:
  - **No boost active**: any temperature other than the current scheduled temperature sets a manual room override; setting back to the scheduled temperature clears it immediately
  - **Boost active + new temp above schedule**: keeps boost running but updates its target temperature
  - **Boost active + new temp below schedule**: clears boost and sets a manual room override at the lower temperature
  - **Boost active + new temp equals schedule**: clears both boost and manual override (reverts to schedule)
- Persists until the schedule moves to a different temperature period, then automatically clears (also while away mode is on, so it doesn't come back when you do)
- Switching preset back to `schedule` also clears the override

**Manual zone override** (dragging the temperature slider on a zone climate entity):
- Sets a zone-wide manual temperature that overrides the schedule for all rooms in the zone
- Per-room manual overrides are cleared when a zone override is set
- Persists until the schedule moves to a different temperature period, then automatically clears
- Switching preset back to `schedule` also clears the override

**Boost** (via the `boost` preset or `set_boost` service):
- Temporarily raises a specific room's temperature above the schedule
- Default: +2°C above the room's current target (or its current temperature, if higher) for 30 minutes
- Room-level — other rooms in the zone continue following the schedule
- Any existing manual room override for that room is cleared when boost activates
- Boost state persists across Home Assistant restarts
- When boost expires, room returns to the scheduled (or manual zone) temperature
- Switching preset back to `schedule` also clears any active boost

## Skip to next

Go to the next scheduled temperature now, instead of waiting for it: e.g. at 18:00, with 17 °C scheduled from 21:00, the room drops to 17 °C straight away. When 21:00 comes the schedule carries on at 17 °C, with no step.

| Where | How |
|---|---|
| A room | The **Skip to next** preset on its climate entity, `button.<zone>_<room>_skip_to_next`, or `heating_manager.skip_to_next` on its climate entity |
| A zone | The **Skip to next** preset on the zone's climate entity, `button.<zone>_skip_to_next`, or `heating_manager.skip_to_next` on it |
| The whole house | The **Skip to next** preset on `climate.heating_manager`, or `heating_manager.skip_to_next` on it: every zone with a change to skip to |

```yaml
action: heating_manager.skip_to_next
target:
  entity_id: climate.downstairs
```

- The room or zone shows the `skip_to_next` preset meanwhile, with `manual_override.skipped: true`; a zone's rooms show it too (`from_zone: true`). Choose **Schedule** to undo it: on the zone for every room, on a room for just that room.
- A room's temperature offset is included: a room with −1 °C skips to 16 °C, not 17 °C.
- It ends the boost (a boost would hide it). Skipping a zone also ends its rooms' own manual temperatures and boosts, so the whole zone moves.
- If the next change is tomorrow (skipping after the evening change), it lasts until tomorrow's first change.
- Pressing it again while skipped does nothing.
- Not in away mode, and not for a zone whose schedule never changes: the buttons are unavailable then.
- Editing the zone's schedule so the temperature in force now changes ends it.

## Away mode

Set the heating mode for all zones using the `heating_manager.set_mode` service:

**Schedule Mode** - Follow the configured heating schedules:

```yaml
action: heating_manager.set_mode
data:
  mode: schedule
```

**Away Mode** - Enable frost protection for all zones:

```yaml
action: heating_manager.set_mode
data:
  mode: away
```

Rooms are heated only if they fall below the [frost protection](heating-demand.md#frost-protection) temperature (**Configure → Settings → Temperatures**), and a boost doesn't call for heat while away mode is on.

## Upgrading from periods

For 3.6 and earlier. Schedules used to be periods with a start and an end, and any time outside every period used the temperature outside schedule. On upgrade, and when importing such YAML, each period becomes a change at its start, and each gap after a period becomes a change to the temperature outside schedule (its value at the time). The temperature at every minute of the week stays exactly the same, including overnight between weekdays and weekends; where a day needs it for that, a change at 00:00 is added. If you later change the temperature outside schedule, update those converted changes in the zone's form too.

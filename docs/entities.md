# Entities, presets and actions

[← Back to the README](../README.md)

Every entity, preset, action and attribute.

## Entities

Entity IDs are based on names. Installs migrated from YAML keep their existing entity IDs.

**Global:**
- `climate.heating_manager` (another ID on some installations that began with YAML) - Global climate entity showing combined heating demand across all zones

**Per Zone:**
- `climate.<zone name>` (e.g. `climate.downstairs`) - Zone climate entity with manual temperature adjustment and heating demand status

**Per Room:**
- `climate.<zone name>_<room name>` (e.g. `climate.downstairs_lounge`) - Room climate control entity
- `button.<zone name>_<room name>_boost` and `..._cancel_boost`, `sensor.<zone name>_<room name>_boost_ends` and `number.<zone name>_<room name>_boost_duration` - see [Boost](#boost)

  Structured attributes for better organization:
  - **Identification**:
    - `zone_id`, `zone_name`, `room_id`
  - **Heating Status**:
    - `needs_heating` - Boolean indicating if heating is required
    - `away_mode` - Current away mode status
    - `watchdog` - `sensors_stale` or `sensor_stuck` while the [watchdog](heating-demand.md#boiler-protection) doubts the room's sensors, and heats it by its TRVs' own temperature
    - `frost_protection` - The room is being heated to keep it from [freezing](heating-demand.md#frost-protection)
  - **Boost** (grouped object):
    - `boost.temperature` - Boost target temperature (null if not active)
    - `boost.end_time` - When boost will end (ISO format)
    - `boost.duration_minutes` - Total boost duration
    - `boost.time_remaining_minutes` - Minutes remaining
  - **Sensors** (array of sensor status objects):
    - Each sensor includes: `entity_id`, `value`, `last_seen`, `last_seen_source`, `status`
    - Status values: `"active"`, `"timeout"`, `"unavailable"`, `"invalid"`
  - **Manual Override** (grouped object):
    - `manual_override.active` - Boolean, true if a manual room override is set
    - `manual_override.temperature` - The manual override temperature (null if not active)
  - **TRV Control** (grouped object, only present if TRVs exist):
    - `enabled` - Whether intelligent control is active
    - `trvs` - Array of TRV offset data with `entity_id`, `internal_temp`, `current_offset`, `learned_offset`, `setpoint`

## Presets

Room, zone and whole-house climate entities have these presets:

- `schedule` - Follow the configured schedule (also clears any active boost or manual override)
- `manual` - Shown while a temperature set on the room or zone overrides the schedule. Choose `schedule` to clear it; choosing `manual` holds the current target until the schedule changes (rooms and zones only; on a zone it holds the zone's schedule temperature, and each room keeps its offset)
- `away` - Frost protection mode
- `boost` - Temporarily boost room temperature above the schedule
- `skip_to_next` - Go to the next scheduled temperature now (see [Skip to next](schedules.md#skip-to-next)); on the whole house, every zone

## Overrides

A room with no override of its own shows its zone's: the zone's `manual` or `skip_to_next` preset, and `manual_override` with `from_zone: true` and the room's actual target.

`manual_override` on rooms and zones also says when the override's temperature ends: `until` (local time, e.g. `"21:00"`), `until_tomorrow` (true when that's tomorrow) and `until_timestamp` (full date and time, for changes further away). For a manual temperature that's the next schedule change; for a skip, the change after the one skipped to (the override itself hands over to the schedule at the change skipped to, so the preset shows `schedule` from then, at the same temperature). All three are empty with no override, or when the schedule never changes. Choosing `schedule` on such a room puts just that room back on the schedule until the next change; the zone and its other rooms keep the zone's override. Choose `schedule` on the zone to end it for every room.

## Switching a room off

A room's climate entity can be switched **Off** (zones and the whole house can't). Its TRVs are then held at the temperature outside schedule and it doesn't call for heat, whatever the schedule says.

The exception is frost: if an off room falls below the **frost protection temperature** (**Configure → Settings → Temperatures**, 7 °C by default), it's heated back up to it. See [Frost protection](heating-demand.md#frost-protection). Meanwhile the room still shows as off, with `hvac_action: heating` and `frost_protection: true`. A room with no working temperature sensor or TRV can't be protected this way.

## Boost

Each room's device has its own boost controls, so you can boost from any dashboard card, automation or voice assistant:

| Entity | What it does |
|---|---|
| `button.<zone>_<room>_boost` | Boosts the room for its boost duration |
| `button.<zone>_<room>_cancel_boost` | Ends the boost |
| `sensor.<zone>_<room>_boost_ends` | When the boost ends (dashboards show "in 25 minutes"); unknown when not boosted |
| `number.<zone>_<room>_boost_duration` | The room's boost duration in minutes. Starts at **Configure → Settings → Boost duration**; change it here to give this room its own |

Rooms without a temperature sensor can't be boosted, so their boost buttons and duration are unavailable.

A boost raises the room to its current target (or its temperature, if higher) + 2°C. Boosting a room that's switched off turns it back on, and switching a boosted room off ends its boost.

The room's climate entity also has a **Boost** preset (with **Schedule** to cancel), which uses the same duration. Home Assistant's tile card can show the presets as buttons, next to the target:

```yaml
type: tile
entity: climate.downstairs_lounge
features:
  - type: target-temperature
  - type: climate-preset-modes
    style: icons
    preset_modes: [schedule, boost]
```

Leave `away` out of a room's presets: it switches away mode on for the whole house. **Schedule** also clears a manual temperature set on the room.

For a set duration or temperature, use the `heating_manager.set_boost` action on one or more rooms. Target a zone (e.g. `climate.downstairs`) or the whole house (`climate.heating_manager`) to boost each of its rooms that has temperature sensors; `clear_boost` on a zone or the house ends all of their rooms' boosts:

```yaml
action: heating_manager.set_boost
target:
  entity_id: climate.downstairs_living_room
data:
  duration: 60  # minutes (optional, default: the room's boost duration)
  temperature: 22  # in your unit system (optional, default: room's current target, or its temperature if higher, + 2°C)
```

Clear boost:

```yaml
action: heating_manager.clear_boost
target:
  entity_id: climate.downstairs_living_room
```

**Check boost status:** besides the sensor, the room climate entity's attributes have `boost.temperature`, `boost.end_time` and `boost.time_remaining_minutes`.

## Zone attributes

The zone climate entity attributes include:
- `heating_demand` - Boolean, true when zone requires heating
- `rooms_needing_heat` - List of room IDs currently requiring heating
- `boost.active` - Boolean, true if any room in the zone has an active boost
- `boost.room_ids` - List of room IDs with active boost
- `manual_override.active` - Boolean, true if a zone-level manual override is set
- `manual_override.temperature` - The manual override temperature (null if not active)
- `away_mode` - Current away mode status
- `schedule.current_temperature` - Currently scheduled target temperature
- `schedule.current_period` - The temperature now: since when (`start`, with `yesterday: true` if it started the day before), until when (`end`, the next change) and `temperature`
- `schedule.next_period` - The next change (`start`, `temperature`, and `tomorrow: true` if it's the next day)

## Whole-house attributes

The global climate entity attributes include:
- `heating.zones_needing_heat` - List of zone IDs requiring heating
- `heating.rooms_needing_heat` - List of "zone_id/room_id" pairs requiring heating
- `boost.active` - Boolean, true if any room in any zone has an active boost
- `boost.room_ids` - List of "zone_id/room_id" pairs with active boost
- `total_zones` - Total number of configured zones
- `zones_demanding_heat` - Number of zones currently demanding heat
- `away_mode` - Current away mode status

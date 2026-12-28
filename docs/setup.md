# Setup, migration and upgrading

[← Back to the README](../README.md)

Adding zones and rooms, importing an old YAML configuration, and what upgrades change.

## Setting up

Everything is set up in the Home Assistant UI; no YAML is needed. Requires Home Assistant 2025.7 or later.

1. Go to **Settings → Devices & services → Add integration** and choose **Heating Manager**.
2. Name your first zone (an area served by one boiler or heating circuit, e.g. "Downstairs"). It starts with a 06:30–22:00 schedule at 19°C.
3. On the integration's page, each zone is a card holding its rooms' devices, titled with a short summary such as `Downstairs · 3 rooms` (plus `monitoring only` if set). Collapse a card with its arrow.
   - **Add zone** adds a zone. Click a zone's **⚙** (gear) to change it, or use its **⋮** menu to delete it (with its rooms).
   - A zone's form has:
     - **Name**
     - **Rooms**: add, edit, reorder or delete rooms. Each room has a name, its TRVs, its temperature sensors and an optional temperature offset. A TRV can belong to one room only.
     - **Heating demand mode** and **Monitoring only**
     - **Weekday schedule** and **Weekend schedule**: a list of temperature changes, each a time and a temperature that lasts until the next change (see [Schedules](schedules.md)). Turn on **Same as weekdays** to use one schedule all week.
     - **Advanced**: the zone's **heat source** (optional, see [Heat source](heating-demand.md#heat-source)), and pairs of temperature sensors with separate "last seen" entities.
   - **Configure** has **Settings** (one form: temperatures, heating demand, boiler protection, sensors and boost, with TRV control, analytics and update interval in collapsed sections; the defaults suit most homes) and **Import from YAML file**.

Changes apply as soon as you submit a form.

Each zone and each room appears as a device; rooms are linked to their zone. A room keeps its entity when you rename it, reorder the list or change its TRVs and sensors. Renaming a room *and* changing its TRVs and sensors in the same save, when rooms are also added or removed, makes it a new room with a new entity; do one change at a time to avoid that. Moving a room to another zone (deleting it from one and adding it to the other) also gives it a new entity.

## Migrating from YAML

If you used an earlier version configured with `heating_manager:` in `configuration.yaml`, just upgrade and restart. Your `heating_manager.yaml` is imported into the UI automatically, keeping your zones, rooms, schedules and settings, as well as your entity IDs, history, boosts, overrides and learned TRV offsets.

If the automatic import didn't happen (for example, you removed the YAML before upgrading, or the integration was set up with no zones), use **Configure → Import from YAML file** instead. Enter the file's path relative to your config folder (e.g. `heating_manager.yaml`) and choose whether to also import settings. You'll see the zones, rooms and settings found before anything changes. Zones in the file are added, or replace a zone with the same ID (its rooms are replaced too; rooms with the same ID or name keep their entities); other zones are kept. Schedules in the file can use periods with an end (as before 3.7) or changes without one; periods are converted as described under [Schedules](schedules.md#upgrading-from-periods), and any that overlap are listed as warnings (where they do, the earlier one is used, as before). This works any time, not just when upgrading.

Anything that can't be right isn't imported, and is listed before you confirm (or in the log, for the automatic import): a schedule temperature above 30 °C, a room offset beyond ±5 °C, a TRV that isn't a climate entity. A schedule temperature below 5 °C is raised to 5 °C.

After the automatic import, Home Assistant shows a repair notice: remove the `heating_manager:` entry from `configuration.yaml`, delete `heating_manager.yaml` and restart. From then on, make changes on the integration page; edits to the YAML are ignored.

## Upgrading

Version 3.0 moved zones and rooms out of the Configure menu and onto the integration page; 3.2 moves each zone's rooms into the zone's form; 3.7 turns schedule periods into temperature changes (see [Schedules](schedules.md#upgrading-from-periods)). Your existing setup (2.x or 3.x) is converted automatically on the first restart, keeping entity IDs, history, learned TRV offsets and any device names or areas you set. Room IDs are unique across zones: if two zones had a room with the same ID (e.g. two `bathroom`s), the second becomes `<zone>_bathroom`; its entity ID doesn't change.

**3.16** changes a few things about how your heating behaves:

- **Replace your boiler automation** if it came from this documentation: the older pair could leave the boiler on or off after a restart. See [Controlling the boiler](heating-demand.md#controlling-the-boiler).
- Set the [minimum boiler on and off times](heating-demand.md#boiler-protection) if they're 0. Only new installations get the new default of 5 minutes.
- A freezing room calls for heat in every mode, also when its sensor has failed. In away mode with `zone_average`, that means one cold room is enough.
- A manual temperature ends at the next schedule change even if Home Assistant was off at the time.

## Fahrenheit

Heating Manager works with Home Assistant set to °F. Sensor readings and TRV temperatures, limits and step sizes are converted automatically, and the room, zone and global climate entities display °F. Schedules, offsets and the temperatures in the forms and **Configure** are entered in °C. The `set_boost` service's `temperature` is in your unit system.

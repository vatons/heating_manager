# Heating Manager for Home Assistant

Multi-zone heating for Home Assistant: a schedule for each zone, control of every room through its TRVs, and a signal to run your boiler only when heat is wanted.

- **Zones and rooms**, each with its own climate entity, set up entirely in the UI
- **Schedules** per zone for weekdays, weekends or single days, with an offset for each room
- **Boost**, **skip to next**, manual temperatures and **away mode**
- **TRV control** that learns how far each TRV's own sensor is off, and spares its battery
- **Boiler protection**: minimum on/off times against short-cycling, and a watchdog for faulty sensors
- **Frost protection** for every room, even switched off or with a dead sensor
- **Analytics**: how fast each room warms and cools, and when it will reach its target

## Install

Requires Home Assistant 2025.7 or later.

**With HACS:** open HACS, choose **⋮ → Custom repositories**, add `https://github.com/vatons/heating_manager` as an **Integration**, install it and restart Home Assistant.

**Manually:** copy `custom_components/heating_manager` into your `custom_components` folder and restart Home Assistant.

## Get started

1. Go to **Settings → Devices & services → Add integration** and choose **Heating Manager**.
2. Name your first zone: an area served by one boiler or heating circuit, e.g. "Downstairs". It starts at 19 °C from 06:30 and drops to **7 °C at 22:00**; change that in step 3 if you want warmer nights.
3. Click the zone's **⚙** and add its rooms, each with its TRVs and temperature sensors. The next page is the schedule.
4. Add an automation to [switch your boiler](docs/heating-demand.md#controlling-the-boiler) when the whole-house entity (usually `climate.heating_manager`; check yours) calls for heat. Heating Manager controls TRVs itself, but not the boiler.
5. Optional: under **Configure → Settings**, check the frost protection temperature, the minimum boiler on and off times, and the [failsafe](docs/heating-demand.md#when-everything-is-offline) for when every device is offline.

Software can stop: have a hard-wired frost thermostat, or a boiler with its own frost protection, as well.

Upgrading from a YAML setup? It's [imported automatically](docs/setup.md#migrating-from-yaml).

## Everyday use

| To | Do this |
|---|---|
| Change a room or zone until the next schedule change | Set the temperature on its climate entity |
| Warm a room for a while | Press its **Boost** button, or use the **Boost** preset |
| Go to the next scheduled temperature early | **Skip to next** button or preset |
| Go back to the schedule | **Schedule** preset |
| Stop heating a room | Switch its climate entity **Off** (it's still protected from frost) |
| Go away | **Away** preset on `climate.heating_manager`, or the `heating_manager.set_mode` action |

Each zone is `climate.<zone>` and each room `climate.<zone>_<room>`.

## Reference

| Page | What's in it |
|---|---|
| [Setup](docs/setup.md) | Zone and room options, YAML import, upgrading, Fahrenheit |
| [Schedules and overrides](docs/schedules.md) | Schedules, room offsets, manual temperatures, skip to next, away mode |
| [Entities and actions](docs/entities.md) | Every entity, preset, action and attribute; boost; switching rooms off |
| [Heating demand and the boiler](docs/heating-demand.md) | Boiler automation, demand modes, deadband, boiler protection, heat source |
| [Temperature sensors](docs/sensors.md) | How a room's temperature is worked out, and fallbacks |
| [TRV control](docs/trv-control.md) | Learned offsets, setpoints, tuning |
| [Heating analytics](docs/analytics.md) | Warming and cooling rates, time to target, the log |
| [Example automations](docs/examples.md) | Arrival boost, away mode, dashboards |
| [Troubleshooting](docs/troubleshooting.md) | Repair notices and common problems |
| [Development](docs/development.md) | Running the tests |

## Support

Report problems and request features in [GitHub Issues](https://github.com/vatons/heating_manager/issues).

MIT licence: see [LICENSE](LICENSE).

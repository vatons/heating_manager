# Temperature sensors

[← Back to the README](../README.md)

How a room's temperature is worked out, and what happens when sensors stop working.

## Room temperature

1. **One or two fresh sensors**: their average. **Three or more**: the median, so one odd sensor (by a fridge, oven or window) can't skew the room.
2. A sensor that hasn't reported within the [sensor timeout](#sensor-timeout) (2 hours by default) is left out.
3. **No fresh sensor**: the room uses the [fallback](#when-a-rooms-sensors-stop-working) you've chosen.
4. **No sensors configured**: the room uses its TRVs' own temperature, then the zone average, and can't be boosted.

## Choosing sensors

Pick a room's temperature sensors in its zone's **Rooms** list. Sensors can report in °C or °F; readings are converted.

A sensor counts as fresh if it reported within the sensor timeout, using Home Assistant's own report time.

**MQTT sensors (e.g. Zigbee2MQTT): pair each with its last seen entity**, under **Advanced** in the zone's form. Home Assistant doesn't pass on that an MQTT sensor repeated the same reading, so a room holding a steady temperature looks just like a dead sensor. In Zigbee2MQTT, turn on `last_seen` (as `ISO_8601`) under Settings → Advanced, then enable each device's "Last seen" entity in Home Assistant.

**Benefits of dedicated last_seen sensors:**
- More accurate timestamps for battery-powered sensors
- Reflects when sensor actually measured (not when HA received update)

**Last seen sensor format:** ISO 8601 datetime string: `YYYY-MM-DDTHH:MM:SS+00:00`

The system automatically uses the most accurate timestamp available and indicates the source in sensor attributes (`last_seen_source`: `"dedicated_sensor"` or `"state_last_reported"`).

A last seen time more than 5 minutes in the future is ignored: Home Assistant's report time is used instead.

## Sensor timeout

**Configure → Settings → Sensors → Sensor timeout** sets how long a sensor may be silent before it isn't used: 2 hours by default, up to 12 hours. Many battery sensors only report when the temperature changes, or once an hour or more. If a room keeps losing its sensor while it's steady, raise this to a little over the sensor's longest silence. The longer it is, the later a dead sensor is noticed, so with last seen entities (or sensors that report every few minutes) 60 minutes is better.

## When a room's sensors stop working

Set in **Configure → Settings → Sensors → When a room's sensors are unavailable**. Used when none of a room's sensors has reported within the sensor timeout:

- `zone_average`: Use the average of the zone's other fresh sensors (default, recommended)
- `trv`: Use the average internal temperature of the room's TRVs, less what each was learned to read above the room
- `last_known`: Use the room's most recent sensor reading, however old. Only good for short gaps: if the room was warm enough when its sensor died, it won't be heated again until it's close to freezing

If `trv` or `last_known` has no data, the zone average is used. If there's no zone average either (e.g. the zone's only sensor has died), the room uses its TRVs' own temperature whatever this setting, so it can still call for heat.

These are for gaps. If the sensor stays away and the room keeps its zone calling for hours, the [watchdog](heating-demand.md#boiler-protection) takes over.

After 10 minutes on a fallback, or with no temperature at all, the room is listed in a [repair notice](troubleshooting.md#repair-notice-rooms-without-a-working-temperature-sensor).

TRV offsets are only learned from the room's own sensors, never from a fallback temperature.

After Home Assistant restarts, some sensor integrations (Zigbee2MQTT, ZHA, cloud integrations) take a few minutes to load. For the first 10 minutes, a room whose sensors haven't loaded yet (or are unavailable) keeps the readings it had before the restart, if they are under 24 hours old, instead of dropping to the fallback. This avoids spikes in the room's graph. These readings aren't used for learning TRV offsets or for analytics.

A room with TRVs but **no sensors configured** always uses its TRVs' own temperature (then the zone average), whatever this setting, so it still calls for heat on its own. TRV sensors sit by the radiator and usually read 2 to 4 °C warm, so such a room ends up that much below its target. Give it a **temperature offset** of about +3 °C in the zone's form (check with a thermometer), and remember that its [frost protection](heating-demand.md#frost-protection) is that much late too. A room sensor is much better.

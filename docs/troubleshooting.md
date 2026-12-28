# Troubleshooting

[← Back to the README](../README.md)

## Boost Not Working

- Check that the room has temperature sensors configured
- Verify sensors are updating (check state in Developer Tools)
- Check logs for errors: `Settings > System > Logs`

## Repair notice: "Heating Manager can't use some entities"

A TRV or sensor used by a room has been missing (renamed, deleted, or its integration didn't load) or disabled for 10 minutes. The notice lists each one with its room. Update the room in its zone's form, or re-enable/restore the entity; the notice clears by itself. Devices that are merely offline (state "unavailable") aren't listed here.

Heating Manager's own climate entities are listed too if a room uses one as a TRV or sensor, or a zone as its heat source. They're ignored, because a room would be setting its own target. Choose the TRV or boiler itself.

## Repair notice: rooms without a working temperature sensor

A heated room has had no working sensor for 10 minutes, on top of the [sensor timeout](sensors.md#sensor-timeout). The notice lists each room and what's happening meanwhile: it's heating on a fallback temperature or by its TRVs' own, or it has no temperature so can't call for heat (except against frost, or by the [failsafe](heating-demand.md#when-everything-is-offline)). "An unexpected error" is a bug: the rest of the house carries on, and the log has the details to report. Check the sensor's battery, signal and integration. The notice clears by itself once the sensor works again.

## Repair notice: "Heating Manager can't control some TRVs"

For 30 minutes, a TRV has been unavailable, hasn't taken its commands, or hasn't done what it was told: it's still off, or at another setpoint. Until it's back, its room may get cold while the boiler runs for it, or stay too warm. Check its battery, signal, mode and integration. A TRV is also listed if its temperature reading is stuck, or if it's all its room has and it hasn't reported for a day. The notice clears by itself.

## Repair notice: rooms that aren't getting warmer

A room has been heated for 4 hours without gaining 1 °C, and is still 1.5 °C or more below its target. Check that the boiler really runs, that the TRV opens its valve (a stuck pin is common after summer) and that the radiator gets hot. In very cold weather the radiators may simply not keep up: if that's normal for the room, lower its target.

## Repair notice: readings that disagree

For 2 hours, a room's two sensors have been 4 °C or more apart, or its TRVs 5 °C or more colder than its sensors. One of them is wrong or in the wrong place. With two sensors the average is used, so the room may be too cold or too warm.

## Repair notice: an automation follows an entity Heating Manager doesn't have

An automation uses `climate.heating_manager`, but your whole-house entity has the ID shown in the notice. If that automation switches your boiler, the boiler may never come on: change the ID everywhere in it.

## Repair notice: couldn't import everything from your YAML

The automatic import left out the parts listed. Put them right in the zones' forms before you delete the file. The notice goes away once `heating_manager:` is removed from `configuration.yaml` and Home Assistant is restarted.

## TRVs Not Responding

- Each TRV can belong to one room only. The zone's form rejects a TRV already used elsewhere; in an import, a TRV listed in several rooms is kept in the first and a warning is shown
- Ensure TRV entity IDs in config match actual entities
- Check TRV is online and responding to Home Assistant
- Verify the climate integration for your TRVs supports `set_temperature` service
- A log warning that a TRV "isn't answering commands" means its integration accepted the command but never finished it: check that integration, the hub and the TRV's battery
- A TRV that doesn't move while its room is cold: check `held` in the room entity's `trv_control.trvs` attributes. It's `true` while no heat can reach the room (the zone isn't calling and its heat source is off); the TRV is raised as soon as the zone calls or heat flows

## Temperature Readings Incorrect

- Check which sensors are being used: see room temperature sensor attributes
- Check how often the sensor reports: longer than the [sensor timeout](sensors.md#sensor-timeout) and it isn't used
- Check fallback mode in configuration

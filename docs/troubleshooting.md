# Troubleshooting

[← Back to the README](../README.md)

## Boost Not Working

- Check that the room has temperature sensors configured
- Verify sensors are updating (check state in Developer Tools)
- Check logs for errors: `Settings > System > Logs`

## Repair notice: "Heating Manager can't find some entities"

A TRV or sensor used by a room has been missing (renamed, deleted, or its integration didn't load) or disabled for 10 minutes. The notice lists each one with its room. Update the room in its zone's form, or re-enable/restore the entity; the notice clears by itself. Devices that are merely offline (state "unavailable") aren't listed here.

## Repair notice: rooms without a working temperature sensor

A heated room has had no working sensor for 10 minutes, on top of the 30 minutes a sensor may be silent. The notice lists each room and what's happening meanwhile: it's heating on a fallback temperature, it has no temperature so can't call for heat, or the watchdog is holding its TRVs at minimum. Check the sensor's battery, signal and integration. The notice clears by itself once the sensor works again.

## TRVs Not Responding

- Each TRV can belong to one room only. The zone's form rejects a TRV already used elsewhere; in an import, a TRV listed in several rooms is kept in the first and a warning is shown
- Ensure TRV entity IDs in config match actual entities
- Check TRV is online and responding to Home Assistant
- Verify the climate integration for your TRVs supports `set_temperature` service
- A log warning that a TRV "isn't answering commands" means its integration accepted the command but never finished it: check that integration, the hub and the TRV's battery
- A TRV that doesn't move while its room is cold: check `held` in the room entity's `trv_control.trvs` attributes. It's `true` while no heat can reach the room (the zone isn't calling and its heat source is off); the TRV is raised as soon as the zone calls or heat flows

## Temperature Readings Incorrect

- Check which sensors are being used: see room temperature sensor attributes
- Verify sensor update frequency (should be < 15 minutes)
- Check fallback mode in configuration

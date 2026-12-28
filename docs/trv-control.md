# TRV control

[← Back to the README](../README.md)

**Problem:** Many TRVs have internal temperature sensors mounted directly on the radiator, causing them to read significantly warmer than the actual room temperature. This leads to slow or inadequate heating.

**Solution:** The integration uses **intelligent offset tracking** to compensate for this bias automatically.

## How It Works

1. **Reads both sensors**: External room sensor + TRV's internal sensor
2. **Calculates offset**: `offset = trv_internal_temp - room_temp`
3. **Learns over time**: Tracks offset history to understand typical behavior
4. **Adjusts TRV setpoint**: Sets TRV higher to compensate for warm internal sensor
5. **Adapts dynamically**: Adjusts as radiator heats/cools and offset changes

## Example Scenario

**Without intelligent control:**
- Room sensor: 16°C (actual room temperature)
- TRV internal sensor: 22°C (warm from radiator)
- Target: 20°C
- TRV set to: 20°C
- **Problem**: TRV thinks room is at 22°C, barely heats, room never reaches 20°C ❌

**With intelligent control:**
- Room sensor: 16°C
- TRV internal sensor: 22°C
- Calculated offset: 6°C (22 - 16)
- Target: 20°C
- Deficit: 4°C (20 - 16) → Large deficit
- Adaptive boost: 5°C (maximum)
- **TRV set to**: 20 + 6 + 5 = **31°C** (capped at 30°C max)
- **Result**: TRV thinks it needs to heat from 22°C to 30°C (8°C jump), heats aggressively ✅
- Room quickly reaches 20°C target ✅

## Adaptive Heating Logic

The system intelligently adjusts the boost based on how far the room is from target:

| Room Deficit | Boost Added | Example (target 20°C) |
|-------------|-------------|----------------------|
| > 3°C (very cold) | Maximum (5°C) | Room 16°C → TRV 31°C* |
| 1.5-3°C (cold) | Proportional (deficit × 1.5) | Room 18°C → TRV 29°C* |
| 0.5-1.5°C (approaching) | Moderate (1.5°C) | Room 19°C → TRV 27.5°C* |
| < 0.5°C (nearly there) | Minimal (0.5°C) | Room 19.7°C → TRV 26.5°C* |
| At target | Maintain (0.5°C) | Room 20°C → TRV 26.5°C* |

*Assuming 6°C learned offset. Actual values depend on your TRV and radiator configuration.

## Commands sent to TRVs

To spare TRV batteries and the Zigbee network, a TRV is only sent a setpoint when it changes something:

- **Unchanged setpoints aren't sent again.** If a TRV already reports the setpoint Heating Manager wants, nothing is sent. It's sent again every 30 minutes anyway, in case a command was lost, and a TRV changed by hand is put back at the next update. After a restart each TRV gets its setpoint once. A TRV that rounds setpoints without telling Home Assistant its step size never reports quite what was sent; after three tries its rounded setpoint (within 1 °C) is accepted, until the 30 minutes are up.
- **No opening a valve while no heat can arrive.** While a zone isn't calling for heat and its heat source is off (e.g. a cold room outvoted in `zone_average` mode), a setpoint that would raise a TRV, or switch it on, is held back: the TRV keeps what it has. It goes out in the same update the zone starts calling or heat starts flowing. The TRV shows `held: true` in the room entity's `trv_control.trvs` attributes meanwhile.
- **A TRV that hangs doesn't hold up the rest.** Each update waits up to 10 seconds in all for TRVs to answer, then carries on, so the other TRVs and the boiler signal aren't delayed. The slow TRV's command keeps going in the background for up to 2 minutes, then is sent again. A warning in the log names the TRV, once.
- **Lowering is always sent**, so heat Heating Manager doesn't know about (a boiler shared with another zone, without a heat source set) can't overheat a room through a TRV left high.
- **While the zone is calling, setpoints are sent even if the heat source still reads off**, so a boiler automation that waits for TRVs to ask for heat still works.

TRV offsets keep learning throughout: they come from the TRV's reported temperature, not from commands.

## Self-Learning Behavior (Exponential Moving Average)

The system uses an **Exponential Moving Average (EMA)** for efficient, adaptive offset learning:

- **First reading**: Initializes EMA with current offset
- **Subsequent readings**: `EMA_new = α × current_offset + (1 - α) × EMA_old`
- **Smoothing factor (α)**: Configurable (default 0.15)
  - Lower α (0.10) = More stable, slower adaptation
  - Higher α (0.20) = More responsive, faster adaptation
- **Memory efficient**: Stores single float per TRV instead of array of readings
- **Persistent**: Learned EMAs saved and restored across restarts
- **Per-TRV**: Each TRV learns its own offset characteristics
- **Automatic migration**: Old list-based history automatically converted to EMA on upgrade

## Configuration

Set under **Configure → Settings → TRV control**:

| Setting | Former YAML key | Default |
|---|---|---|
| Smart TRV control | `trv_overshoot_enabled` | on |
| Maximum TRV boost | `trv_overshoot_max` | 5.0°C |
| Overshoot threshold | `trv_overshoot_threshold` | 0.3°C |
| Cooldown offset | `trv_cooldown_offset` | 1.0°C |
| TRV offset learning rate | `trv_offset_ema_alpha` | 0.15 |

**Tuning Guide:**
- **Rooms heat too slowly?** Increase **Maximum TRV boost** to 6-7°C
- **Rooms overshoot target?**
  - Reduce **Maximum TRV boost** to 3-4°C
  - Decrease **Overshoot threshold** to 0.2°C for earlier cooling
  - Increase **Cooldown offset** to 1.5°C for more aggressive cooling
- **Offset learning too reactive?** Decrease **TRV offset learning rate** to 0.10
- **Offset learning too slow?** Increase **TRV offset learning rate** to 0.20
- **Disable for specific setup?** Turn off **Smart TRV control**

**Note**: This feature requires TRVs that expose their internal `current_temperature` attribute to Home Assistant. Most modern smart TRVs support this.

"""Regression tests: boiler short-cycling, heat demand with nothing to heat, dead sensors,
frost in rooms switched off, and learned state surviving a power cut."""
from __future__ import annotations

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.helpers import issue_registry as ir

from custom_components.heating_manager.const import DOMAIN, STORAGE_KEY
from custom_components.heating_manager.coordinator import (
    LOG_SAVE_DELAY,
    LOG_STORAGE_KEY,
    STATE_SAVE_DELAY,
)

from .conftest import (
    ALL_DAY_19,
    FakeTRV,
    entry_from_options,
    local_dt,
    make_config,
    make_room,
    set_temp,
    single_room_config,
)
from .test_scenarios import AT_CHANGE, Thermal, rig, run_closed_loop  # noqa: F401

SENSOR = "sensor.room_temperature"
FROST = 5.0                     # make_coordinator's frost_protection_temp
ISSUE = "sensor_problems"


@pytest.fixture
async def one_room(hass, add_trvs, make_coordinator, freezer):
    """A coordinator with one room (19°C all day), its TRV, and a tick helper."""
    freezer.move_to(local_dt(hour=12))
    trv = (await add_trvs(FakeTRV("room_trv", current_temperature=18.0)))["climate.room_trv"]
    set_temp(hass, SENSOR, 18.0)
    coordinator = make_coordinator(single_room_config())
    await coordinator.async_refresh()

    async def tick(minutes=1, temp=None):
        freezer.tick(timedelta(minutes=minutes))
        if temp is not None:
            set_temp(hass, SENSOR, temp)
        await coordinator.async_refresh()
        assert coordinator.last_update_success

    return coordinator, trv, tick


def zone_of(coordinator):
    return coordinator.data["zone_1"]


def room_of(coordinator, room_id="room"):
    return zone_of(coordinator)["rooms"][room_id]


def issue_text(hass) -> str | None:
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE)
    return None if issue is None else issue.translation_placeholders["rooms"]


# ---------------------------------------------------------------------------
# Short-cycling
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["any_room", "zone_average"])
async def test_boiler_does_not_short_cycle_holding_a_room_at_target(rig, mode):  # noqa: F811
    r = await rig(mode=mode, start_temp=19.5, settle_minutes=5)
    r.freezer.move_to(AT_CHANGE())
    # 8 hours at 20°C, up to midnight, with the minimum boiler on/off times off
    history = await run_closed_loop(r, Thermal(room=19.5), minutes=8 * 60 - 1)
    temps, demand = [h[0] for h in history], [h[2] for h in history]
    starts = sum(now and not before for before, now in zip(demand, demand[1:]))
    assert starts <= 16, f"{starts} boiler starts in 8 hours"
    assert max(temps[120:]) >= 19.9, "heating must carry on to the target, not stop a deadband short"


# ---------------------------------------------------------------------------
# Boost
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["any_room", "zone_average"])
async def test_boost_does_not_call_for_heat_in_away_mode(hass, one_room, mode):
    coordinator, _, tick = one_room
    coordinator.heating_demand_mode = mode
    await coordinator.set_boost("zone_1", "room", 120, 22.0)
    await tick(temp=18.0)
    assert zone_of(coordinator)["heating_demand"] is True
    await coordinator.set_away_mode(True)
    await tick(temp=18.0)
    assert room_of(coordinator)["boost"] is not None
    assert zone_of(coordinator)["heating_demand"] is False
    assert coordinator.global_heating_demand is False


async def test_boost_stops_calling_once_the_room_is_warm_enough(hass, one_room):
    coordinator, trv, tick = one_room
    await coordinator.set_boost("zone_1", "room", 120, 21.0)
    await tick(temp=18.0)
    assert zone_of(coordinator)["heating_demand"] is True
    await tick(10, temp=20.9)
    assert zone_of(coordinator)["heating_demand"] is True        # right up to the target
    await tick(10, temp=21.5)
    assert zone_of(coordinator)["heating_demand"] is False
    assert trv.target_temperature < 21.0                         # its valve is shut too
    await tick(20, temp=20.5)
    assert zone_of(coordinator)["heating_demand"] is True        # still boosted: tops up


# ---------------------------------------------------------------------------
# Dead sensors
# ---------------------------------------------------------------------------

async def test_dead_only_sensor_falls_back_to_the_trv_and_is_reported(hass, one_room):
    coordinator, trv, tick = one_room
    hass.states.async_set(SENSOR, "unavailable")
    await tick(31)
    room = room_of(coordinator)
    assert (room["temperature"], room["temperature_source"]) == (18.0, "trv")
    assert zone_of(coordinator)["heating_demand"] is True, "the house must not go cold"
    assert issue_text(hass) is None                              # grace period

    await tick(11)
    assert "Zone 1 / Room: no recent reading, using its TRVs' own temperature" in issue_text(hass)

    await tick(temp=18.0)
    assert room_of(coordinator)["temperature_source"] == "local_sensors"
    assert issue_text(hass) is None


async def test_room_without_any_temperature_is_reported(hass, one_room):
    coordinator, trv, tick = one_room
    hass.states.async_set(SENSOR, "unavailable")
    trv.set_available(False)
    await tick(31)
    await tick(11)
    assert zone_of(coordinator)["heating_demand"] is False
    assert "Zone 1 / Room: no temperature, so it can't call for heat" in issue_text(hass)


async def test_zone_average_still_comes_before_the_trv(hass, add_trvs, make_coordinator, freezer):
    freezer.move_to(local_dt(hour=12))
    await add_trvs(FakeTRV("a_trv", current_temperature=25.0))
    hass.states.async_set("sensor.a", "unavailable")
    set_temp(hass, "sensor.b", 17.0)
    coordinator = make_coordinator(make_config({"zone_1": {"schedule": ALL_DAY_19, "rooms": {
        "a": make_room("A", ["climate.a_trv"], ["sensor.a"]),
        "b": make_room("B", [], ["sensor.b"]),
    }}}))
    await coordinator.async_refresh()
    assert room_of(coordinator, "a")["temperature_source"] == "zone_average"
    assert room_of(coordinator, "a")["temperature"] == 17.0


async def test_monitoring_only_zone_is_not_reported(hass, make_coordinator, freezer):
    freezer.move_to(local_dt(hour=12))
    config = single_room_config(trvs=())
    config["zones"]["zone_1"]["monitoring_only"] = True
    coordinator = make_coordinator(config)
    for _ in range(3):
        await coordinator.async_refresh()
        freezer.tick(timedelta(minutes=11))
    assert issue_text(hass) is None


async def test_unloading_clears_the_sensor_notice(hass, add_trvs, freezer):
    freezer.move_to(local_dt(hour=12))
    await add_trvs(FakeTRV("room_trv"))
    entry = entry_from_options({"zones": single_room_config(sensors=({"temperature": SENSOR},))["zones"]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    freezer.tick(timedelta(minutes=11))
    await entry.runtime_data.async_refresh()
    assert issue_text(hass) is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert issue_text(hass) is None


# ---------------------------------------------------------------------------
# Frost protection for rooms switched off
# ---------------------------------------------------------------------------

async def test_off_room_is_heated_only_to_keep_it_from_freezing(hass, one_room):
    coordinator, trv, tick = one_room
    await coordinator.set_room_off("zone_1", "room", True)
    await tick(temp=8.0)
    assert zone_of(coordinator)["heating_demand"] is False
    assert trv.target_temperature == coordinator.minimum_temp

    trv.set_internal_temperature(3.0)
    await tick(30, temp=3.0)
    room = room_of(coordinator)
    assert room["off"] is True and room["frost_protection"] is True
    assert room["target_temperature"] == FROST
    assert zone_of(coordinator)["heating_demand"] is True
    assert trv.valve_open

    trv.set_internal_temperature(5.5)
    await tick(30, temp=5.5)
    assert room_of(coordinator)["frost_protection"] is False
    assert zone_of(coordinator)["heating_demand"] is False
    assert trv.target_temperature == coordinator.minimum_temp


async def test_freezing_off_room_is_not_averaged_away(hass, add_trvs, make_coordinator, freezer):
    freezer.move_to(local_dt(hour=12))
    await add_trvs(FakeTRV("a_trv", current_temperature=20.0), FakeTRV("b_trv", current_temperature=2.0))
    set_temp(hass, "sensor.a", 20.0)
    set_temp(hass, "sensor.b", 2.0)
    coordinator = make_coordinator(make_config({"zone_1": {
        "schedule": ALL_DAY_19, "heating_demand_mode": "zone_average", "rooms": {
            "a": make_room("A", ["climate.a_trv"], ["sensor.a"]),
            "b": make_room("B", ["climate.b_trv"], ["sensor.b"]),
        },
    }}))
    await coordinator.set_room_off("zone_1", "b", True)
    await coordinator.async_refresh()
    assert zone_of(coordinator)["heating_demand"] is True


async def test_off_room_shows_heating_while_protected(hass, add_trvs, freezer):
    freezer.move_to(local_dt(hour=12))
    await add_trvs(FakeTRV("room_trv", current_temperature=12.0))
    set_temp(hass, SENSOR, 12.0)
    entry = entry_from_options({"zones": single_room_config(sensors=({"temperature": SENSOR},))["zones"]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    await coordinator.set_room_off("zone_1", "room", True)
    await coordinator.async_refresh()
    state = hass.states.get("climate.zone_1_room")
    assert (state.state, state.attributes["hvac_action"]) == ("off", "off")

    freezer.tick(timedelta(minutes=30))
    set_temp(hass, SENSOR, 3.0)
    await coordinator.async_refresh()
    state = hass.states.get("climate.zone_1_room")
    assert (state.state, state.attributes["hvac_action"]) == ("off", "heating")
    assert state.attributes["frost_protection"] is True
    await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------------------
# Saving learned state while running
# ---------------------------------------------------------------------------

async def test_learned_state_and_log_are_saved_while_updates_keep_coming(
    hass, hass_storage, one_room, freezer
):
    """Updates come more often than the save delay; each used to put the save off again."""
    coordinator, _, _ = one_room
    analytics = coordinator.heating_analytics

    async def run(seconds, temp):
        for _ in range(seconds // 60 + 1):
            freezer.tick(timedelta(seconds=60))
            set_temp(hass, SENSOR, temp)
            async_fire_time_changed(hass)
            await coordinator.async_refresh()
            await hass.async_block_till_done()

    await run(STATE_SAVE_DELAY, 18.0)
    offsets = hass_storage[STORAGE_KEY]["data"]["trv_offset_history"]
    assert "climate.room_trv" in offsets["zone_1"]["room"]

    # And again for the next period, not just once
    del hass_storage[STORAGE_KEY]
    await run(STATE_SAVE_DELAY + 60, 18.0)
    assert STORAGE_KEY in hass_storage

    # The log of heated stretches, too
    for step in range(1, 9):                     # warms past 19°C: the heated stretch is logged
        await run(0, 18.0 + 0.2 * step)
    assert len(analytics.get_log("zone_1", "room")) == 1
    assert LOG_STORAGE_KEY not in hass_storage
    await run(LOG_SAVE_DELAY, 19.6)
    assert len(hass_storage[LOG_STORAGE_KEY]["data"]["rooms"]["zone_1"]["room"]) == 1


async def test_periodic_save_resumes_after_an_immediate_one(hass, hass_storage, one_room, freezer):
    coordinator, _, _ = one_room
    await coordinator.set_away_mode(True)        # saves now, dropping the delayed save
    del hass_storage[STORAGE_KEY]
    for _ in range(STATE_SAVE_DELAY // 60 + 2):
        freezer.tick(timedelta(seconds=60))
        async_fire_time_changed(hass)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert STORAGE_KEY in hass_storage

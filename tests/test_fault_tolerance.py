"""Regression tests: faults that must not leave the house cold, or the boiler running."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
import re

import pytest
from pytest_homeassistant_custom_component.common import async_mock_service
import yaml

from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.heating_manager.const import DOMAIN, STORAGE_KEY
from custom_components.heating_manager.coordinator import DemandHold
from custom_components.heating_manager.entry_data import default_settings, yaml_to_options

from .conftest import FakeTRV, entry_from_options, local_dt, make_config, make_room, set_temp

DOCS = Path(__file__).parent.parent / "docs"
FROST = 5.0                     # make_coordinator's frost_protection_temp


def all_week(*changes):
    entries = [{"start": start, "temperature": temperature} for start, temperature in changes]
    return {"weekday": entries, "weekend": entries}


ALL_DAY_20 = all_week(("00:00", 20.0))
DAY_AND_NIGHT = all_week(("07:00", 19.5), ("21:00", 15.0))


def config(rooms="a", schedule=ALL_DAY_20, mode="any_room", **zone):
    return make_config(
        {"z": {"name": "Zone", "schedule": schedule, "rooms": {
            r: make_room(r.upper(), [f"climate.{r}_trv"], [f"sensor.{r}"]) for r in rooms
        }, **zone}},
        heating_demand_mode=mode,
    )


def report(hass, entity_id, value):
    """A sensor reports, even if its value is the same."""
    hass.states.async_set(entity_id, str(value), {"unit_of_measurement": "°C"}, force_update=True)


def room(coordinator, room_id="a"):
    return coordinator.data["z"]["rooms"][room_id]


def issue(hass, issue_id):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


@pytest.fixture
async def trvs(hass, add_trvs, freezer):
    freezer.move_to(local_dt(hour=12))
    return await add_trvs(FakeTRV("a_trv"), FakeTRV("b_trv"))


# ---------------------------------------------------------------------------
# The boiler automation in the docs
# ---------------------------------------------------------------------------

@pytest.fixture
async def boiler(hass):
    """The documented automation, set up as Home Assistant starts. Returns the last call."""
    calls = []
    for service in ("turn_on", "turn_off"):
        async_mock_service(hass, "switch", service)
        hass.services.async_register("switch", service, lambda call: calls.append(call.service))

    async def start(action):
        page = (DOCS / "heating-demand.md").read_text(encoding="utf-8")
        automation = yaml.safe_load(re.search(r"```yaml\n(.*?)```", page, re.S).group(1))
        hass.set_state(CoreState.not_running)      # as while Home Assistant sets things up
        hass.states.async_set("climate.heating_manager", "heat", {"hvac_action": action})
        assert await async_setup_component(hass, "automation", automation)
        await hass.async_block_till_done()
        await hass.async_start()
        await hass.async_block_till_done()
        return calls

    yield start
    # Stops its 5-minute timer
    await hass.services.async_call("automation", "turn_off", {"entity_id": "all"}, blocking=True)


@pytest.mark.parametrize(("action", "service"), [("heating", "turn_on"), ("idle", "turn_off")])
async def test_documented_automation_puts_the_boiler_right_after_a_restart(hass, boiler, action, service):
    assert (await boiler(action))[-1:] == [service]


async def test_documented_automation_follows_heating_manager(hass, boiler):
    calls = await boiler("idle")
    for state, attributes, service in (
        ("heat", {"hvac_action": "heating"}, "turn_on"),
        ("heat", {"hvac_action": "idle"}, "turn_off"),
        ("heat", {"hvac_action": "heating"}, "turn_on"),
        ("unavailable", {}, "turn_off"),
        ("heat", {"hvac_action": "heating"}, "turn_on"),
    ):
        hass.states.async_set("climate.heating_manager", state, attributes)
        await hass.async_block_till_done()
        assert calls[-1] == service


# ---------------------------------------------------------------------------
# Frost
# ---------------------------------------------------------------------------

async def test_room_held_for_a_dead_sensor_is_still_kept_from_freezing(hass, trvs, make_coordinator, freezer):
    trv = trvs["climate.a_trv"]
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    hass.states.async_set("sensor.a", "unavailable")
    for _ in range(300):
        freezer.tick(timedelta(minutes=1))
        await coordinator.async_refresh()
    assert room(coordinator)["watchdog"] == "sensors_stale"
    assert coordinator.global_heating_demand is False

    trv.set_internal_temperature(FROST - 1)
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()
    assert room(coordinator)["watchdog"] == "sensors_stale"
    assert room(coordinator)["frost_protection"] is True
    assert coordinator.global_heating_demand is True
    assert trv.valve_open
    # The TRV's reading moved, so the room is heated by it as usual. If it then stays put for
    # half a day it's stuck too: only against frost now, for as long as it takes
    assert room(coordinator)["target_temperature"] == 20.0
    for _ in range(420):
        freezer.tick(timedelta(minutes=2))
        await coordinator.async_refresh()
    assert coordinator.global_heating_demand is True
    assert room(coordinator)["target_temperature"] == FROST

    trv.set_internal_temperature(20.0)
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()
    assert coordinator.global_heating_demand is False


@pytest.mark.parametrize("mode", ["any_room", "zone_average"])
async def test_freezing_room_is_heated_while_away_in_every_mode(hass, trvs, make_coordinator, mode):
    trvs["climate.b_trv"].set_internal_temperature(2.0)
    set_temp(hass, "sensor.a", 14.0)
    set_temp(hass, "sensor.b", 2.0)
    coordinator = make_coordinator(config("ab", mode=mode))
    coordinator.away_mode = True
    await coordinator.async_refresh()
    assert coordinator.global_heating_demand is True
    assert trvs["climate.b_trv"].valve_open
    assert not trvs["climate.a_trv"].valve_open


async def test_freezing_room_with_a_dead_sensor_isnt_hidden_by_warm_ones(hass, trvs, make_coordinator):
    """Its zone's average (its fallback temperature) is warm, but its own TRV is freezing."""
    trvs["climate.b_trv"].set_internal_temperature(2.0)
    set_temp(hass, "sensor.a", 20.5)
    hass.states.async_set("sensor.b", "unavailable")
    coordinator = make_coordinator(config("ab"))
    await coordinator.async_refresh()
    assert room(coordinator, "b")["temperature"] == 20.5
    assert room(coordinator, "b")["frost_protection"] is True
    assert coordinator.global_heating_demand is True
    assert trvs["climate.b_trv"].valve_open


@pytest.mark.parametrize("off", [False, True])
async def test_a_warm_trv_doesnt_hide_a_freezing_zone(hass, trvs, make_coordinator, off):
    """B's sensor is dead and its zone's average is freezing: a TRV by a warm pipe isn't proof."""
    trvs["climate.b_trv"].set_internal_temperature(15.0)
    set_temp(hass, "sensor.a", 2.0)
    hass.states.async_set("sensor.b", "unavailable")
    coordinator = make_coordinator(config("ab"))
    if off:
        coordinator.rooms_off = {"z": ["a", "b"]}
        coordinator._loaded_state = True
    await coordinator.async_refresh()
    assert room(coordinator, "b")["frost_protection"] is True


async def test_frost_protection_never_heats_above_a_rooms_own_target(hass, trvs, make_coordinator):
    """An away temperature above the night's target doesn't heat the house all night."""
    set_temp(hass, "sensor.a", 12.0)
    coordinator = make_coordinator(config(schedule=all_week(("00:00", 11.0))), frost_protection_temp=15.0)
    await coordinator.async_refresh()
    assert room(coordinator)["frost_protection"] is False
    assert coordinator.global_heating_demand is False


# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------

async def run(hass, coordinator, freezer, minutes, value, flame=lambda minute: "on"):
    demand = 0
    for minute in range(minutes):
        freezer.tick(timedelta(minutes=1))
        hass.states.async_set("binary_sensor.flame", flame(minute))
        report(hass, "sensor.a", value)
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        demand += coordinator.global_heating_demand
    return demand


@pytest.mark.parametrize(("flame", "most"), [
    (lambda minute: "on", 300),
    (lambda minute: "off" if minute % 30 >= 25 else "on", 300),     # cycling
    (lambda minute: "off", 400),                                    # says off, though it's heating
])
async def test_watchdog_finds_a_stuck_sensor_whatever_the_heat_source_says(
    hass, trvs, make_coordinator, freezer, flame, most
):
    coordinator = make_coordinator(config(heat_source="binary_sensor.flame"))
    assert 240 <= await run(hass, coordinator, freezer, 600, 15.0, flame) <= most
    assert room(coordinator)["watchdog"] == "sensor_stuck"


async def test_watchdog_trusts_a_coarse_sensor_once_it_has_moved(hass, trvs, make_coordinator, freezer):
    """A 0.5 °C sensor in a room holding steady on a very cold day: held once at most, not
    over and over."""
    coordinator = make_coordinator(config())
    await run(hass, coordinator, freezer, 300, 18.5)
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    await run(hass, coordinator, freezer, 1, 18.0)                  # cooling: it works
    assert room(coordinator)["watchdog"] is None
    assert await run(hass, coordinator, freezer, 600, 18.5) == 600

    # But it isn't trusted for ever
    await run(hass, coordinator, freezer, 400, 18.5)
    assert room(coordinator)["watchdog"] == "sensor_stuck"


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

async def test_a_steady_reading_doesnt_stop_heating(hass, trvs, make_coordinator, freezer):
    """A heat loss of almost nothing puts the time to target past any valid date."""
    coordinator = make_coordinator(config(schedule=all_week(("00:00", 16.0))), outdoor_temperature_entity="sensor.out")
    set_temp(hass, "sensor.a", 19.0)
    report(hass, "sensor.out", 5.0)
    await coordinator.async_refresh()
    learned = coordinator.heating_analytics.rooms["z"]["a"]
    learned.heat_loss, learned.heat_loss_stretches = 1e-13, 5
    learned.cooling_rate, learned.cooling_stretches = -0.3, 5
    for _ in range(60):                                             # past the radiators' overrun
        freezer.tick(timedelta(minutes=1))
        report(hass, "sensor.a", 19.0)
        report(hass, "sensor.out", 5.0)
        await coordinator.async_refresh()
        assert coordinator.last_update_success
    analytics = room(coordinator)["heating_analytics"]
    assert analytics["heat_loss_per_degree"] == 1e-13
    assert analytics["eta_status"] != "still_warming" and analytics["eta_minutes"] is None


async def test_heating_carries_on_when_analytics_fail(hass, trvs, make_coordinator, monkeypatch, caplog):
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    monkeypatch.setattr(coordinator.heating_analytics, "get_analytics", lambda *a, **k: 1 / 0)
    for _ in range(3):
        await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.global_heating_demand is True
    assert caplog.text.count("Heating analytics: unexpected error") == 1


# ---------------------------------------------------------------------------
# Bad values
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value", [float("nan"), float("inf"), 900.0])
async def test_a_bad_trv_reading_does_no_lasting_harm(hass, trvs, make_coordinator, value):
    trv = trvs["climate.a_trv"]
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    before = coordinator._state_data()["trv_offset_history"]["z"]["a"]["climate.a_trv"]
    trv.set_internal_temperature(value)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    trv.set_internal_temperature(18.0)
    await coordinator.async_refresh()
    assert trv.valve_open
    assert coordinator._state_data()["trv_offset_history"]["z"]["a"]["climate.a_trv"] == before


BAD = [None, "x", 5, [], [1], {"z": None}, {"z": 1}, {"z": {"a": None}}, {"z": {"a": "x"}}, {"z": {"a": {}}},
       {"z": {"a": {"climate.a_trv": None}}}, {"z": {"a": {"climate.a_trv": [None]}}},
       {"z": {"a": {"temperature": None, "last_scheduled_temp": 20.0}}},
       {"z": {"temperature": None}}, {"z": {"a": {"temperature": 21, "end_time": None}}},
       {"z": {"a": {"temperature": 21, "end_time": "2099-01-01T00:00:00", "duration": None}}}]


@pytest.mark.parametrize("key", [
    "away_mode", "boost_state", "manual_zone_temp", "manual_room_temp", "rooms_off", "last_sensor_values",
    "boost_durations", "room_heating_state", "trv_offset_history", "analytics_history",
])
async def test_unusable_saved_values_dont_stop_heating(hass, trvs, make_coordinator, hass_storage, key):
    set_temp(hass, "sensor.a", 18.0)
    cases = list(BAD)
    if key == "room_heating_state":
        cases += [{part: bad} for part in ("room_heating_state", "zone_avg_heating_active", "zone_avg_target_state") for bad in BAD]
    if key == "analytics_history":
        cases += [{"format": 2, "rooms": bad} for bad in BAD]
    for mode in ("any_room", "zone_average"):
        for bad in cases:
            hass_storage[STORAGE_KEY] = {
                "version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {"version": 2, key: bad},
            }
            coordinator = make_coordinator(config(mode=mode))
            for _ in range(2):
                await coordinator.async_refresh()
                assert coordinator.last_update_success, (key, bad, coordinator.last_exception)
            assert coordinator.global_heating_demand is True, (key, bad)


async def test_good_saved_values_survive_next_to_bad_ones(hass, trvs, make_coordinator, hass_storage):
    set_temp(hass, "sensor.a", 18.0)
    hass_storage[STORAGE_KEY] = {"version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {
        "version": 2, "away_mode": True, "rooms_off": {"z": ["b"]}, "manual_room_temp": 7,
        "trv_offset_history": {"z": {"a": {"climate.a_trv": 1.5, "climate.x": None}}},
    }}
    coordinator = make_coordinator(config("ab"))
    await coordinator._load_state()
    assert coordinator.away_mode is True
    assert coordinator.is_room_off("z", "b")
    assert coordinator.trv_controller.offset_ema == {"z": {"a": {"climate.a_trv": 1.5}}}


async def test_unreadable_storage_doesnt_stop_heating(hass, trvs, make_coordinator, monkeypatch):
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())

    async def broken():
        raise OSError("disk")

    monkeypatch.setattr(coordinator._store, "async_load", broken)
    monkeypatch.setattr(coordinator._log_store, "async_load", broken)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.global_heating_demand is True


# ---------------------------------------------------------------------------
# Dead TRVs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fault", ["unavailable", "failing"])
async def test_repair_notice_for_a_dead_trv(hass, trvs, make_coordinator, freezer, fault):
    trv = trvs["climate.a_trv"]
    coordinator = make_coordinator(config())
    if fault == "unavailable":
        trv.set_available(False)
    else:
        trv.fail_with = HomeAssistantError("no route")

    async def minutes(count):
        for _ in range(count):
            freezer.tick(timedelta(minutes=1))
            report(hass, "sensor.a", 18.0)
            await coordinator.async_refresh()

    await minutes(29)
    assert issue(hass, "trv_problems") is None
    await minutes(3)
    text = issue(hass, "trv_problems").translation_placeholders["trvs"]
    assert "climate.a_trv (Zone / A)" in text

    trv.fail_with = None
    trv.set_available(True)
    await minutes(2)
    assert issue(hass, "trv_problems") is None


# ---------------------------------------------------------------------------
# Overrides and outages
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("zone_wide", [False, True])
async def test_override_ends_if_home_assistant_was_off_at_the_change(
    hass, trvs, make_coordinator, freezer, zone_wide
):
    """20:00 to 07:01 the next day: the schedule is back at the temperature it had."""
    freezer.move_to(local_dt(hour=20))
    set_temp(hass, "sensor.a", 18.0)
    before = make_coordinator(config(schedule=DAY_AND_NIGHT))
    await before.async_refresh()
    if zone_wide:
        await before.set_manual_zone_temperature("z", 12.0)
    else:
        await before.set_manual_room_temperature("z", "a", 12.0)
    await before.async_save_state()

    freezer.move_to(local_dt(hour=20, minute=30))                   # a short outage keeps it
    set_temp(hass, "sensor.a", 18.0)
    during = make_coordinator(config(schedule=DAY_AND_NIGHT))
    await during.async_refresh()
    assert room(during)["target_temperature"] == 12.0

    freezer.move_to(local_dt(day=15, hour=7, minute=1))
    set_temp(hass, "sensor.a", 18.0)
    after = make_coordinator(config(schedule=DAY_AND_NIGHT))
    await after.async_refresh()
    assert room(after)["target_temperature"] == 19.5


async def test_override_set_in_the_hour_that_comes_twice_lasts_until_its_change(
    hass, trvs, make_coordinator, freezer
):
    """Clocks go back on 1 November 2026, 02:00 to 01:00 (the tests' US time zone)."""
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config(schedule=all_week(("01:30", 15.0), ("07:00", 19.5))))
    freezer.move_to(local_dt(2026, 11, 1, 1, 10).replace(fold=1))
    await coordinator.async_refresh()
    await coordinator.set_manual_room_temperature("z", "a", 21.0)
    await coordinator.async_refresh()
    assert room(coordinator)["target_temperature"] == 21.0
    freezer.tick(timedelta(minutes=21))
    await coordinator.async_refresh()
    assert room(coordinator)["target_temperature"] == 15.0


# ---------------------------------------------------------------------------
# Heating Manager's own entities
# ---------------------------------------------------------------------------

async def test_own_entities_arent_used_as_trvs(hass, trvs):
    er.async_get(hass).async_get_or_create("climate", DOMAIN, "old", suggested_object_id="own")
    set_temp(hass, "sensor.a", 18.0)
    entry = entry_from_options({"settings": default_settings(), "zones": {"z": {
        "name": "Zone", "schedule": ALL_DAY_20, "heat_source": "climate.own",
        "rooms": {"a": make_room("A", ["climate.own", "climate.a_trv"], [{"temperature": "sensor.a"}])},
    }}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    zone = entry.runtime_data.config["zones"]["z"]
    assert zone["rooms"]["a"]["trvs"] == ["climate.a_trv"]
    assert "heat_source" not in zone
    text = issue(hass, "missing_entities").translation_placeholders["entities"]
    assert text.count("climate.own") == 2


# ---------------------------------------------------------------------------
# YAML import
# ---------------------------------------------------------------------------

def import_zone(zone):
    problems = []
    options = yaml_to_options({"zones": {"z": {"rooms": {}, **zone}}}, problems=problems)
    return options["zones"]["z"], problems


@pytest.mark.parametrize("day", ["weekday", "monday"])
def test_import_checks_temperatures(day):
    zone, problems = import_zone({"schedule": {day: [
        {"start": "06:00", "temperature": 66}, {"start": "07:00", "temperature": 19.5},
        {"start": "08:00", "temperature": float("nan")}, {"start": "22:00", "temperature": 3},
    ]}})
    assert zone["schedule"][day] == [
        {"start": "07:00", "temperature": 19.5}, {"start": "22:00", "temperature": 5.0},
    ]
    assert len([p for p in problems if "°C" in p and "z, " in p]) == 3


@pytest.mark.parametrize("trvs", ["climate.x", ["climate.x"], "climate.x, switch.y", ["climate.x", None, 5]])
@pytest.mark.parametrize("sensors", ["sensor.x", {"temperature": "sensor.x"}, ["sensor.x"]])
def test_import_accepts_a_single_trv_or_sensor(trvs, sensors):
    zone, _ = import_zone({"rooms": {"a": {"trvs": trvs, "sensors": sensors}}})
    assert zone["rooms"]["a"]["trvs"] == ["climate.x"]
    assert zone["rooms"]["a"]["sensors"] == [{"temperature": "sensor.x"}]


def test_import_checks_room_offsets():
    zone, problems = import_zone({"rooms": {"a": {"temperature_offset": 19}, "b": {"temperature_offset": -2}}})
    assert "temperature_offset" not in zone["rooms"]["a"]
    assert zone["rooms"]["b"]["temperature_offset"] == -2
    assert len([p for p in problems if "temperature_offset" in p]) == 1


@pytest.mark.parametrize("zones", [[{"name": "z"}], "z", 5, None])
def test_import_survives_zones_that_arent_a_mapping(zones):
    assert yaml_to_options({"zones": zones})["zones"] == {}


async def test_a_wrong_temperature_already_stored_isnt_used(hass, trvs, make_coordinator):
    set_temp(hass, "sensor.a", 20.0)
    coordinator = make_coordinator(config(schedule=all_week(("00:00", 19.0), ("06:00", 66.0))))
    await coordinator.async_refresh()
    assert room(coordinator)["target_temperature"] == 19.0
    assert coordinator.global_heating_demand is False


# ---------------------------------------------------------------------------
# Boiler signal, clock and updates
# ---------------------------------------------------------------------------

async def test_an_action_that_takes_several_steps_doesnt_flicker_demand(hass, trvs, freezer):
    """A room overridden to 21, then its zone set to 22: it wants heat before and after."""
    set_temp(hass, "sensor.a", 20.0)
    entry = entry_from_options({"settings": default_settings(), "zones": {"z": {
        "name": "Zone", "schedule": all_week(("00:00", 17.0)),
        "rooms": {"a": make_room("A", ["climate.a_trv"], [{"temperature": "sensor.a"}])},
    }}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data

    async def act(entity, service="set_temperature", **data):
        await hass.services.async_call("climate", service, {"entity_id": entity, **data}, blocking=True)
        await coordinator.async_refresh()

    await act("climate.zone_a", temperature=21)
    actions, updates = [], []
    coordinator.async_add_listener(lambda: actions.append(coordinator.global_heating_demand))
    original = coordinator._async_update_data

    async def counted():
        updates.append(coordinator.manual_zone_temp.get("z", {}).get("temperature"))
        return await original()

    coordinator._async_update_data = counted
    await act("climate.zone", temperature=22)
    assert updates and set(updates) == {22}
    assert actions and all(actions)
    await act("climate.heating_manager", "set_preset_mode", preset_mode="boost")
    await act("climate.zone_a", temperature=23)
    assert all(actions)


async def test_a_failing_action_still_applies_what_it_changed(hass, trvs, make_coordinator):
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    with pytest.raises(ValueError):
        async with coordinator.batch_changes():
            await coordinator.set_away_mode(True)
            raise ValueError
    await coordinator.async_refresh()
    assert coordinator.global_heating_demand is False


def test_demand_isnt_held_after_the_clock_is_put_back():
    hold = DemandHold()
    noon = local_dt(hour=12)
    ten = timedelta(minutes=10)
    assert hold.apply(True, noon, ten, ten) == (True, None)
    assert hold.apply(False, noon - timedelta(hours=1), ten, ten) == (False, None)


async def test_readings_are_used_after_the_clock_is_put_back(hass, trvs, make_coordinator, freezer):
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config(), min_boiler_on_time=5)
    await coordinator.async_refresh()
    assert coordinator.global_heating_demand is True
    freezer.move_to(local_dt(hour=11))
    report(hass, "sensor.a", 20.5)
    await coordinator.async_refresh()
    assert room(coordinator)["temperature"] == 20.5
    assert coordinator.global_heating_demand is False


async def test_a_last_seen_time_in_the_future_doesnt_keep_a_dead_sensor_fresh(
    hass, trvs, make_coordinator, freezer
):
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["sensors"] = [{"temperature": "sensor.a", "last_seen": "sensor.a_seen"}]
    set_temp(hass, "sensor.a", 18.0)
    hass.states.async_set("sensor.a_seen", local_dt(year=2030).isoformat())
    coordinator = make_coordinator(cfg)
    await coordinator.async_refresh()
    assert room(coordinator)["temperature_source"] == "local_sensors"
    freezer.tick(timedelta(minutes=31))
    await coordinator.async_refresh()
    assert room(coordinator)["temperature_source"] != "local_sensors"


@pytest.mark.parametrize(("timeout", "source"), [(30, "trv"), (120, "local_sensors")])
async def test_sensor_timeout_is_a_setting(hass, trvs, make_coordinator, freezer, timeout, source):
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config(), sensor_timeout=timeout)
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=90))
    await coordinator.async_refresh()
    assert room(coordinator)["temperature_source"] == source


async def test_updates_dont_overlap(hass, trvs, make_coordinator, monkeypatch):
    """A slow, older update mustn't finish after a newer one and undo it."""
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    running, most = 0, 0
    original = coordinator.temperature_manager.get_room_temperature

    async def slow(*args):
        nonlocal running, most
        running += 1
        most = max(most, running)
        for _ in range(5):          # (the clock is frozen, so no real sleep)
            await asyncio.sleep(0)
        running -= 1
        return await original(*args)

    monkeypatch.setattr(coordinator.temperature_manager, "get_room_temperature", slow)
    await asyncio.gather(*(coordinator._async_update_data() for _ in range(3)))
    assert most == 1


def test_new_installs_protect_the_boiler():
    """At most 6 starts an hour."""
    settings = default_settings()
    assert settings["min_boiler_on_time"] + settings["min_boiler_off_time"] >= 10


# ---------------------------------------------------------------------------
# Rules no other test would miss if they broke
# ---------------------------------------------------------------------------

async def test_house_demand_uses_its_on_and_off_times_the_right_way_round(hass, trvs, make_coordinator, freezer):
    """10 minutes on, 1 off: off for 2 minutes is enough to start again."""
    coordinator = make_coordinator(config(), min_boiler_on_time=10, min_boiler_off_time=1)
    seen = {}
    for minute in range(15):
        temperature = 21.0 if 1 <= minute < 13 else 18.0
        report(hass, "sensor.a", temperature)
        coordinator.temperature_manager.last_sensor_values.clear()      # a jump like that is a bad reading
        await coordinator.async_refresh()
        seen[minute] = coordinator.global_heating_demand
        freezer.tick(timedelta(minutes=1))
    assert seen[9] is True and seen[11] is False and seen[13] is True


async def test_room_stops_wanting_heat_right_after_its_held(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(config())
    for _ in range(300):
        await run(hass, coordinator, freezer, 1, 15.0)
        if room(coordinator)["watchdog"]:
            break
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    await run(hass, coordinator, freezer, 1, 15.0)
    assert room(coordinator)["needs_heating"] is False


async def test_held_rooms_arent_part_of_the_zones_average(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(config("ab", mode="zone_average"))
    coordinator.watchdog_faults[("z", "a")] = {"reason": "sensor_stuck", "value": 10.0}
    trvs["climate.a_trv"].set_available(False)                      # so nothing to heat it by
    report(hass, "sensor.a", 10.0)
    report(hass, "sensor.b", 20.5)
    await coordinator.async_refresh()
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    assert coordinator.global_heating_demand is False


async def test_a_reading_must_stay_the_same_for_two_hours_to_be_stuck(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(config(), max_heating_duration=30)
    await run(hass, coordinator, freezer, 118, 15.0)
    assert room(coordinator)["watchdog"] is None
    await run(hass, coordinator, freezer, 35, 15.0)
    assert room(coordinator)["watchdog"] == "sensor_stuck"


@pytest.mark.parametrize(("higher", "held"), [(0.03, False), (0.2, True)])
async def test_only_a_real_raise_is_held_back(hass, trvs, make_coordinator, higher, held):
    controller = make_coordinator(config()).trv_controller
    controller.enabled = False                                      # setpoint = target
    trvs["climate.a_trv"].set_available(True)
    reported = trvs["climate.a_trv"].target_temperature
    await controller.set_trv_temperature(
        "z", "a", "climate.a_trv", reported + higher, 18.0, True, allow_raise=False
    )
    assert ("climate.a_trv" in controller.held) is held


@pytest.mark.parametrize(("room_temp", "setpoint"), [(20.2, 20.5), (20.4, 19.0)])
async def test_trvs_are_only_set_low_past_the_overshoot_threshold(hass, make_coordinator, room_temp, setpoint):
    controller = make_coordinator(config(), trv_overshoot_threshold=0.3, trv_cooldown_offset=1.0).trv_controller
    assert controller.calculate_trv_setpoint(
        "z", "a", "t", room_temp, 20.0, room_temp, needs_heating=False, learn_offset=False
    ) == setpoint


async def test_maximum_trv_boost_also_limits_a_medium_one(hass, make_coordinator):
    controller = make_coordinator(config(), trv_overshoot_max=2.0).trv_controller
    assert controller.calculate_trv_setpoint(
        "z", "a", "t", 17.5, 20.0, 17.5, needs_heating=True, learn_offset=False
    ) == 22.0


async def test_sensor_stuck_on_a_freezing_reading_doesnt_heat_a_warm_room(hass, trvs, make_coordinator, freezer):
    """Once it's known to be stuck, the room's TRV is believed instead."""
    trvs["climate.a_trv"].set_internal_temperature(20.0)
    coordinator = make_coordinator(config())
    trvs["climate.a_trv"].set_internal_temperature(2.0)
    await run(hass, coordinator, freezer, 35, 2.0)                  # it was that cold once
    for minute in range(250):
        trvs["climate.a_trv"].set_internal_temperature(20.0 + minute % 60 / 100)
        await run(hass, coordinator, freezer, 1, 2.0)
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    await run(hass, coordinator, freezer, 1, 2.0)
    assert room(coordinator)["frost_protection"] is False
    assert coordinator.global_heating_demand is False

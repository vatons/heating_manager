"""Regression tests: sensors and TRVs that fail while looking healthy, and mistakes in setting up."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol

from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.heating_manager.const import DOMAIN, STORAGE_KEY
from custom_components.heating_manager.coordinator import HELD_SETBACK_TEMP
from custom_components.heating_manager.entry_data import default_settings, yaml_to_options

from .conftest import FakeTRV, entry_from_options, local_dt, make_room, set_temp
from .test_fault_tolerance import ALL_DAY_20, all_week, config, issue, report, room

A = "climate.a_trv"


@pytest.fixture
async def trvs(hass, add_trvs, freezer):
    freezer.move_to(local_dt(hour=12))
    return await add_trvs(FakeTRV("a_trv"), FakeTRV("b_trv"))


async def minutes(hass, coordinator, freezer, count, sensors=None, trv=None):
    """Run for this long; sensors {id: value}, trv(minute) sets TRV readings. Returns
    the minutes of heat demand."""
    demand = 0
    for minute in range(count):
        freezer.tick(timedelta(minutes=1))
        for sensor, value in (sensors or {}).items():
            report(hass, sensor, value)
        if trv:
            trv(minute)
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        demand += coordinator.global_heating_demand
    return demand


def text(hass, issue_id):
    found = issue(hass, issue_id)
    return "" if found is None else "\n".join((found.translation_placeholders or {}).values())


# ---------------------------------------------------------------------------
# 1. A sensor stuck on a warm reading
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("away", [False, True])
@pytest.mark.parametrize("off", [False, True])
async def test_a_sensor_stuck_warm_doesnt_let_a_room_freeze(hass, trvs, make_coordinator, freezer, away, off):
    """Not at once: a sensor is only doubted once it hasn't moved for 3 hours."""
    coordinator = make_coordinator(config())
    coordinator._loaded_state = True
    coordinator.away_mode = away
    if off:
        coordinator.rooms_off = {"z": ["a"]}
    # Hours at a warm reading have spoiled the learned offset too
    coordinator.trv_controller.offset_ema = {"z": {"a": {A: -18.0}}}
    await minutes(hass, coordinator, freezer, 170, {"sensor.a": 20.0})
    trvs[A].set_internal_temperature(2.0)
    await minutes(hass, coordinator, freezer, 5, {"sensor.a": 20.0})
    assert room(coordinator)["frost_protection"] is False
    await minutes(hass, coordinator, freezer, 7, {"sensor.a": 20.0})
    assert dt_util.utcnow().minute > 0
    assert room(coordinator)["frost_protection"] is True
    assert coordinator.global_heating_demand is True
    assert trvs[A].valve_open


async def test_a_trv_stuck_cold_doesnt_run_the_boiler_for_ever(hass, trvs, make_coordinator, freezer):
    """E.g. one that reports 0 until it has measured. The room's sensor works."""
    trvs[A].set_internal_temperature(0.0)
    coordinator = make_coordinator(config())
    # 15 minutes an hour until the sensor has been steady for 3 hours, then 2 hours
    assert 155 <= await minutes(hass, coordinator, freezer, 600, {"sensor.a": 20.5}) <= 175
    assert "stuck" in text(hass, "trv_problems")
    # Its reading moves: it's believed again
    trvs[A].set_internal_temperature(1.0)
    await minutes(hass, coordinator, freezer, 1, {"sensor.a": 20.5})
    assert room(coordinator)["frost_protection"] is True


async def test_notice_when_readings_disagree(hass, trvs, make_coordinator, freezer):
    trvs[A].set_internal_temperature(12.0)
    coordinator = make_coordinator(config())
    await minutes(hass, coordinator, freezer, 110, {"sensor.a": 20.5})
    assert issue(hass, "readings_disagree") is None
    await minutes(hass, coordinator, freezer, 15, {"sensor.a": 20.5})
    assert "Zone / A: its sensor reads 20.5 °C but its TRVs 12.0 °C" in text(hass, "readings_disagree")
    trvs[A].set_internal_temperature(20.0)
    await minutes(hass, coordinator, freezer, 1, {"sensor.a": 20.5})
    assert issue(hass, "readings_disagree") is None


async def test_notice_when_two_sensors_disagree(hass, trvs, make_coordinator, freezer):
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["sensors"] = ["sensor.a", "sensor.a2"]
    coordinator = make_coordinator(cfg)
    await minutes(hass, coordinator, freezer, 125, {"sensor.a": 20.0, "sensor.a2": 12.0})
    assert "12.0 and 20.0" in text(hass, "readings_disagree")


# ---------------------------------------------------------------------------
# 2. A dead or stuck sensor on a cold day
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fallback", ["zone_average", "trv", "last_known"])
async def test_a_dead_sensors_room_is_heated_by_its_trv(hass, trvs, make_coordinator, freezer, fallback):
    trv = trvs[A]
    trv.set_internal_temperature(21.0)
    coordinator = make_coordinator(config(), fallback_mode=fallback)
    await minutes(hass, coordinator, freezer, 60, {"sensor.a": 18.0})     # learns that it reads 3 °C warm
    hass.states.async_set("sensor.a", "unavailable")

    def cooling(minute):
        trv.set_internal_temperature(21.0 - minute / 200)
    await minutes(hass, coordinator, freezer, 400, trv=cooling)
    assert room(coordinator)["watchdog"] == "sensors_stale"
    assert coordinator.global_heating_demand is True
    assert room(coordinator)["target_temperature"] == 20.0
    assert trv.valve_open

    trv.set_internal_temperature(22.5)                                    # 19.5: not there yet
    await minutes(hass, coordinator, freezer, 1)
    assert coordinator.global_heating_demand is True
    trv.set_internal_temperature(23.2)
    await minutes(hass, coordinator, freezer, 1)
    assert coordinator.global_heating_demand is False


async def test_without_a_trv_temperature_a_dead_sensors_room_gets_a_setback(hass, trvs, make_coordinator, freezer):
    """The TRV regulates itself, so with heat from other rooms' calls this one stays liveable."""
    trvs[A].set_internal_temperature(None)
    coordinator = make_coordinator(config("ab"))
    await minutes(hass, coordinator, freezer, 60, {"sensor.a": 18.0, "sensor.b": 18.0})
    hass.states.async_set("sensor.a", "unavailable")
    for step in range(300):
        await minutes(hass, coordinator, freezer, 1, {"sensor.b": 18.0 + step % 5 / 10})
    assert room(coordinator)["watchdog"] == "sensors_stale" and room(coordinator)["held"] is True
    assert trvs[A].target_temperature == HELD_SETBACK_TEMP
    assert "only heated against frost" in text(hass, "sensor_problems")


async def test_a_stuck_sensor_dropping_out_isnt_trusted(hass, trvs, make_coordinator, freezer):
    """While it's gone the room has a fallback reading; that it differs proves nothing."""
    coordinator = make_coordinator(config())

    def moving(minute):
        trvs[A].set_internal_temperature(21.0 + minute % 10 / 10)
    trvs[A].set_internal_temperature(15.0)
    await minutes(hass, coordinator, freezer, 35, {"sensor.a": 15.0})              # it still works
    await minutes(hass, coordinator, freezer, 260, {"sensor.a": 15.0}, moving)
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    hass.states.async_set("sensor.a", "unavailable")
    await minutes(hass, coordinator, freezer, 60, trv=moving)
    assert await minutes(hass, coordinator, freezer, 60, {"sensor.a": 15.0}, moving) == 0
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    await minutes(hass, coordinator, freezer, 1, {"sensor.a": 15.2}, moving)
    assert room(coordinator)["watchdog"] is None


# ---------------------------------------------------------------------------
# 3. Steady MQTT sensors
# ---------------------------------------------------------------------------

async def test_a_sensor_steady_for_over_an_hour_is_still_used(hass, trvs, make_coordinator, freezer):
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config(), sensor_timeout=default_settings()["sensor_timeout"])
    await minutes(hass, coordinator, freezer, 110)
    assert room(coordinator)["temperature_source"] == "local_sensors"


async def test_the_zones_average_goes_by_last_seen_too(hass, trvs, make_coordinator, freezer):
    cfg = config("ab")
    cfg["zones"]["z"]["rooms"]["b"]["sensors"] = [{"temperature": "sensor.b", "last_seen": "sensor.b_seen"}]
    set_temp(hass, "sensor.b", 18.0)
    coordinator = make_coordinator(cfg)
    freezer.tick(timedelta(hours=5))
    hass.states.async_set("sensor.b_seen", local_dt(hour=17).isoformat())
    await coordinator.async_refresh()
    assert (room(coordinator)["temperature"], room(coordinator)["temperature_source"]) == (18.0, "zone_average")


# ---------------------------------------------------------------------------
# 4. TRVs that ignore what they're told
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fault", ["ignores", "off", "unknown"])
async def test_notice_for_a_trv_that_ignores_commands(hass, trvs, make_coordinator, freezer, monkeypatch, fault):
    trv = trvs[A]

    async def ignore(self, *args, **kwargs):
        pass
    monkeypatch.setattr(FakeTRV, "async_set_temperature", ignore)
    monkeypatch.setattr(FakeTRV, "async_set_hvac_mode", ignore)
    if fault == "off":
        trv._attr_hvac_mode = "off"
    if fault == "unknown":
        trv._attr_hvac_mode = None
    trv.async_write_ha_state()
    coordinator = make_coordinator(config())
    await minutes(hass, coordinator, freezer, 29, {"sensor.a": 18.0})
    assert issue(hass, "trv_problems") is None
    await minutes(hass, coordinator, freezer, 3, {"sensor.a": 18.0})
    assert "climate.a_trv (Zone / A)" in text(hass, "trv_problems")
    monkeypatch.undo()
    trv._attr_hvac_mode = "heat"
    await minutes(hass, coordinator, freezer, 2, {"sensor.a": 18.0})
    assert issue(hass, "trv_problems") is None


async def test_no_notice_for_trvs_that_work(hass, trvs, make_coordinator, freezer):
    """Including one that rounds, and through times without heat, when raises are held back."""
    trvs[A]._attr_target_temperature_step = 0.5
    coordinator = make_coordinator(config("ab"))
    for value in (18.0, 19.0, 20.0, 20.5, 19.9, 19.6):
        await minutes(hass, coordinator, freezer, 40, {"sensor.a": value, "sensor.b": value})
    assert issue(hass, "trv_problems") is None
    assert issue(hass, "readings_disagree") is None
    assert issue(hass, "not_warming") is None


async def test_notice_for_a_silent_trv_in_a_room_without_sensors(hass, trvs, make_coordinator, freezer):
    trvs[A].set_internal_temperature(20.5)
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["sensors"] = []
    trvs[A]._attr_target_temperature = 20.5
    trvs[A].async_write_ha_state()
    coordinator = make_coordinator(cfg, trv_overshoot_enabled=False)
    with patch.object(coordinator.trv_controller, "set_trv_temperature"):
        for hour in range(24):
            await minutes(hass, coordinator, freezer, 1)
            assert issue(hass, "trv_problems") is None
            freezer.tick(timedelta(minutes=59))
        await minutes(hass, coordinator, freezer, 45)
    assert "hasn't reported" in text(hass, "trv_problems")


async def test_notice_for_a_room_that_doesnt_warm(hass, trvs, make_coordinator, freezer):
    """A valve that's stuck shut: the TRV does as it's told, and the room cools anyway."""
    coordinator = make_coordinator(config())
    for minute in range(235):
        await minutes(hass, coordinator, freezer, 1, {"sensor.a": 18.0 - minute / 100})
    assert issue(hass, "not_warming") is None
    await minutes(hass, coordinator, freezer, 10, {"sensor.a": 15.6})
    assert "Zone / A: 15.6 °C, target 20.0 °C" in text(hass, "not_warming")
    for step in range(12):
        await minutes(hass, coordinator, freezer, 1, {"sensor.a": 15.6 + step / 10})
    assert issue(hass, "not_warming") is None


# ---------------------------------------------------------------------------
# 5. No temperature at all
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("setting", "outdoor", "expected"), [
    (0, None, 0), (15, None, 45), (15, 3.0, 45), (15, 14.0, 0),
])
async def test_failsafe_when_everything_is_offline(
    hass, trvs, make_coordinator, freezer, setting, outdoor, expected
):
    coordinator = make_coordinator(
        config("ab"), failsafe_minutes=setting, outdoor_temperature_entity="sensor.out" if outdoor else None,
    )
    outside = {"sensor.out": outdoor} if outdoor else {}
    await minutes(hass, coordinator, freezer, 5, {"sensor.a": 21.0, "sensor.b": 21.0, **outside})
    for sensor in ("sensor.a", "sensor.b"):
        hass.states.async_set(sensor, "unavailable")
    for trv in trvs.values():
        trv.set_available(False)
    await minutes(hass, coordinator, freezer, 40, outside)          # the sensors' last readings still count
    assert abs(await minutes(hass, coordinator, freezer, 180, outside) - expected) <= 1

    trvs[A].set_available(True)
    trvs[A].set_internal_temperature(21.0)
    assert await minutes(hass, coordinator, freezer, 60, outside) == 0


async def test_the_failsafe_is_off_by_default():
    assert default_settings()["failsafe_minutes"] == 0


# ---------------------------------------------------------------------------
# 6. A fault in one place only costs that place
# ---------------------------------------------------------------------------

def two_zones():
    cfg = config()
    cfg["zones"]["y"] = {"name": "Other", "schedule": ALL_DAY_20, "rooms": {"b": make_room("B", ["climate.b_trv"], ["sensor.b"])}}
    return cfg


async def test_one_rooms_error_doesnt_stop_the_house(hass, trvs, make_coordinator, monkeypatch, caplog, freezer):
    coordinator = make_coordinator(config("ab"))
    original = coordinator.temperature_manager.get_room_temperature

    async def broken(zone_id, room_id, *args):
        if room_id == "a":
            raise RuntimeError("boom")
        return await original(zone_id, room_id, *args)
    monkeypatch.setattr(coordinator.temperature_manager, "get_room_temperature", broken)
    await minutes(hass, coordinator, freezer, 15, {"sensor.a": 18.0, "sensor.b": 18.0})
    assert room(coordinator)["failed"] is True
    assert coordinator.global_heating_demand is True
    assert trvs["climate.b_trv"].valve_open
    assert caplog.text.count("Zone z / room a: unexpected error") == 1
    assert "Zone / A: an unexpected error" in text(hass, "sensor_problems")
    monkeypatch.undo()
    await minutes(hass, coordinator, freezer, 1, {"sensor.a": 18.0})
    assert room(coordinator)["failed"] is False


async def test_a_failing_zone_keeps_its_demand_for_an_hour(hass, trvs, make_coordinator, monkeypatch, freezer):
    coordinator = make_coordinator(two_zones())
    sensors = {"sensor.a": 18.0, "sensor.b": 21.0}
    await minutes(hass, coordinator, freezer, 5, sensors)
    original = coordinator._update_zone

    async def broken(zone_id, *args):
        if zone_id == "z":
            raise RuntimeError("boom")
        return await original(zone_id, *args)
    monkeypatch.setattr(coordinator, "_update_zone", broken)
    assert await minutes(hass, coordinator, freezer, 120, sensors) == 60
    assert coordinator.data["y"]["rooms"]["b"]["temperature"] == 21.0


async def test_entities_cope_with_a_failed_zone_and_room(hass, trvs, freezer):
    entry = entry_from_options({"settings": default_settings(), "zones": {"z": {"name": "Zone", "schedule": ALL_DAY_20, "rooms": {
        "a": make_room("A", [A], [{"temperature": "sensor.a"}]),
    }}}})
    entry.add_to_hass(hass)
    set_temp(hass, "sensor.a", 18.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    for method in ("_update_room", "_update_zone"):
        with patch.object(coordinator, method, side_effect=RuntimeError("boom")):
            await coordinator.async_refresh()
            await hass.async_block_till_done()
        for entity in ("climate.zone_a", "climate.zone", "climate.heating_manager"):
            assert hass.states.get(entity).state == "heat", (method, entity)
            assert coordinator.last_update_success


@pytest.mark.parametrize("last_seen", [True, 5, "yes", ["sensor.x"]])
async def test_a_last_seen_that_isnt_an_entity(hass, trvs, last_seen):
    """Stored by an earlier version's import: it stopped heating everywhere."""
    entry = entry_from_options({"settings": default_settings(), "zones": {"z": {"name": "Zone", "schedule": ALL_DAY_20, "rooms": {
        "a": make_room("A", [A], [{"temperature": "sensor.a"}]),
    }}}})
    entry.add_to_hass(hass)
    sub = next(iter(entry.subentries.values()))
    rooms = [{**sub.data["rooms"][0], "sensors": [{"temperature": "sensor.a", "last_seen": last_seen}]}]
    hass.config_entries.async_update_subentry(entry, sub, data={**sub.data, "rooms": rooms})
    set_temp(hass, "sensor.a", 18.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data["z"]["rooms"]["a"]["temperature"] == 18.0
    # The zone's form can be opened and submitted again
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "zone"), context={"source": "reconfigure", "subentry_id": sub.subentry_id}
    )
    assert flow["type"] == "form"
    advanced = next(v for k, v in flow["data_schema"].schema.items() if str(k) == "advanced")
    assert advanced({}).get("last_seen") == []


# ---------------------------------------------------------------------------
# 7. The boiler automation and the whole-house entity's id
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("object_id", "warned"), [("global_hm", True), ("heating_manager", False)])
async def test_notice_when_the_boiler_automation_uses_another_id(hass, trvs, object_id, warned):
    er.async_get(hass).async_get_or_create(
        "climate", DOMAIN, "heating_manager_global", suggested_object_id=object_id
    )
    assert await async_setup_component(hass, "automation", {"automation": [
        {"alias": "Boiler", "triggers": [
            {"trigger": "state", "entity_id": "climate.heating_manager", "attribute": "hvac_action"},
        ], "actions": []},
        {"alias": "Other", "triggers": [{"trigger": "state", "entity_id": "sensor.x"}], "actions": []},
    ]})
    entry = entry_from_options({"settings": default_settings(), "zones": {"z": {"name": "Zone", "schedule": ALL_DAY_20, "rooms": {
        "a": make_room("A", [A], [{"temperature": "sensor.a"}]),
    }}}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    notice = text(hass, "boiler_automation")
    assert ("automation.boiler" in notice and "climate.global_hm" in notice) is warned
    assert "automation.other" not in notice


# ---------------------------------------------------------------------------
# 8. Boost length
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("duration", "accepted"), [(480, True), (481, False), (3600, False), (0, False), (10**10, False)])
async def test_boost_duration_is_limited(hass, trvs, duration, accepted):
    entry = entry_from_options({"settings": default_settings(), "zones": {"z": {"name": "Zone", "schedule": ALL_DAY_20, "rooms": {
        "a": make_room("A", [A], [{"temperature": "sensor.a"}]),
    }}}})
    entry.add_to_hass(hass)
    set_temp(hass, "sensor.a", 18.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async def boost():
        await hass.services.async_call(
            DOMAIN, "set_boost", {"entity_id": "climate.zone_a", "duration": duration}, blocking=True
        )
    if accepted:
        await boost()
    else:
        with pytest.raises(vol.Invalid):
            await boost()
    assert bool(entry.runtime_data.boost_manager.boost_state) is accepted


async def test_a_boost_ends_after_the_clock_is_put_back(hass, trvs, make_coordinator, freezer):
    set_temp(hass, "sensor.a", 20.5)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    await coordinator.set_boost("z", "a", duration=30, temperature=25)
    freezer.move_to(local_dt(day=13, hour=12))
    await coordinator.async_refresh()
    assert room(coordinator)["boost"] is None


# ---------------------------------------------------------------------------
# YAML import
# ---------------------------------------------------------------------------

GOOD = {"weekday": [{"start": "06:00", "temperature": 19}], "weekend": [{"start": "06:00", "temperature": 19}]}
ROOMS = {"a": {"trvs": ["climate.x"], "sensors": ["sensor.x"]}}


def problems_in(top=None, **zone):
    problems = []
    options = yaml_to_options(
        {"zones": {"z": {"name": "Z", "schedule": GOOD, "rooms": ROOMS, **zone}}, **(top or {})}, problems=problems
    )
    return problems, options


def test_a_good_file_has_no_problems():
    assert problems_in({
        "minimum_temp": 10, "sensor_timeout": 60, "fallback_mode": "trv", "analytics_enabled": True,
        "outdoor_temperature": "sensor.out", "analytics_history_size": 5,
    }, monitoring_only=False, heating_demand_mode="any_room", heat_source="switch.boiler")[0] == []


@pytest.mark.parametrize(("zone", "expected"), [
    ({"schedule": {"weekdays": GOOD["weekday"]}}, "did you mean 'weekday'"),
    ({"schedule": GOOD["weekday"]}, "must have weekday and weekend"),
    ({"schedule": {"weekday": 19.5}}, "isn't a schedule entry"),
    ({"schedule": None}, "no schedule"),
    ({"rooms": [{"name": "A"}]}, "not a list"),
    ({"rooms": {}}, "no rooms"),
    ({"rooms": {"a": {"trv": ["climate.x"]}}}, "did you mean 'trvs'"),
    ({"rooms": {"a": {"sensors": ["sensor.x"]}}}, "nothing heats it"),
    ({"rooms": {"a": {"trvs": ["climate.x"], "sensors": [{"temperature": "sensor.x", "last_seen": True}]}}}, "last_seen"),
    ({"schedule": {"weekday": [{"start": "06:00", "temperature": 19, "5": None}]}}, "'5' isn't known"),
    ({"schedule": {"weekday": [{"start": 6, "temperature": 19}]}}, "read as 00:06"),
    ({"schedule": {**GOOD, "monday": [{"start": "06:00", "end": "09:00", "temperature": 19}]}}, "no end"),
    ({"monitoring_only": "perhaps"}, "monitoring_only"),
    ({"heating_demand_mode": "average"}, "heating_demand_mode"),
    ({"heat_source": "boiler"}, "heat_source"),
])
def test_import_reports_what_it_cant_use(zone, expected):
    problems, _ = problems_in(**zone)
    assert any(expected in problem for problem in problems), problems


def test_monitoring_only_can_be_written_as_text():
    problems, options = problems_in(monitoring_only="true")
    assert options["zones"]["z"]["monitoring_only"] is True and problems == []


@pytest.mark.parametrize("setting", [{"minimum_temp": 45}, {"frost_protection_temp": "warm"}, {"fallback_mode": "x"}, {"minimum_tmp": 9}])
def test_import_reports_settings_it_cant_use(setting):
    assert len(problems_in(setting)[0]) == 1


async def test_automatic_import_says_what_it_left_out(hass, tmp_path):
    file = tmp_path / "hm.yaml"
    file.write_text("zones:\n  z:\n    schedule: {weekdays: [{start: '06:00', temperature: 19}]}\n    rooms: {a: {trvs: [climate.x]}}\n")
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {"config_file": str(file)}})
    await hass.async_block_till_done()
    assert "weekdays" in text(hass, "yaml_import_problems")
    assert ir.async_get(hass).async_get_issue(DOMAIN, "yaml_import_problems").is_persistent
    for entry in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------------------
# Deleted rooms, and the database
# ---------------------------------------------------------------------------

async def test_deleted_rooms_state_isnt_kept(hass, trvs, make_coordinator, hass_storage):
    hass_storage[STORAGE_KEY] = {"version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {
        "version": 2, "rooms_off": {"z": ["a", "gone"], "gone": ["x"]},
        "manual_room_temp": {"z": {"gone": {"temperature": 25, "last_scheduled_temp": 20.0}}},
        "trv_offset_history": {"z": {"gone": {"climate.x": 4.0}, "a": {A: 2.0}}},
    }}
    coordinator = make_coordinator(config())
    await coordinator._load_state()
    data = coordinator._state_data()
    assert data["rooms_off"].get("z") == ["a"] and not data["rooms_off"].get("gone")
    assert data["trv_offset_history"] == {"z": {"a": {A: 2.0}}}
    assert data["manual_room_temp"] == {}


def test_bulky_attributes_arent_recorded():
    from custom_components.heating_manager.climate import GlobalClimate, RoomClimate, ZoneClimate
    for entity in (RoomClimate, ZoneClimate, GlobalClimate):
        assert {"sensors", "heating_analytics", "trv_control", "schedule"} <= entity._Entity__combined_unrecorded_attributes


@pytest.mark.parametrize("version", [None, "x", [], {"a": 1}, 1])
async def test_a_damaged_storage_version_keeps_the_rest(hass, trvs, make_coordinator, hass_storage, version):
    hass_storage[STORAGE_KEY] = {"version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {
        "version": version, "away_mode": True,
    }}
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.away_mode is True


async def test_absurd_saved_numbers_can_be_saved_again(hass, trvs, make_coordinator, hass_storage):
    hass_storage[STORAGE_KEY] = {"version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {
        "version": 2, "boost_state": {"z": {"a": {
            "temperature": 21, "end_time": "2026-01-15T21:00:00+00:00", "duration": 1e308,
        }}},
        "analytics_history": {"format": 2, "rooms": {"z": {"a": {"heating_stretches": 1e308}}}},
    }}
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    assert room(coordinator)["failed"] is False
    await coordinator.async_save_state()


async def test_heating_carries_on_when_the_state_cant_be_saved(hass, trvs, make_coordinator, monkeypatch, freezer):
    freezer.move_to(local_dt(hour=6, minute=30))
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config(schedule=all_week(("00:00", 17.0), ("07:00", 20.0))))
    await coordinator.async_refresh()
    await coordinator.set_manual_room_temperature("z", "a", 15.0)

    async def full(data):
        raise OSError("disk full")
    monkeypatch.setattr(coordinator._store, "async_save", full)
    freezer.tick(timedelta(minutes=31))
    report(hass, "sensor.a", 18.0)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.global_heating_demand is True


# ---------------------------------------------------------------------------
# Rules no other test would miss if they broke
# ---------------------------------------------------------------------------

async def test_a_spoiled_offset_doesnt_shut_the_valve_of_a_room_heated_by_its_trv(
    hass, trvs, make_coordinator, freezer
):
    """The offsets learned until the sensor stuck are used, not those learned from it since."""
    coordinator = make_coordinator(config())
    trvs[A].set_internal_temperature(21.0)
    await minutes(hass, coordinator, freezer, 5, {"sensor.a": 19.0})                 # reads 2 °C warm
    for step in range(260):
        trvs[A].set_internal_temperature(21.0 - step / 60)
        await minutes(hass, coordinator, freezer, 1, {"sensor.a": 19.0})
        if step == 220:
            learned = coordinator.trv_controller.offset_ema["z"]["a"][A]
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    assert learned < 0
    assert coordinator.trv_controller.offset_ema["z"]["a"][A] == pytest.approx(2.0, abs=0.4)
    trvs[A].set_internal_temperature(21.0)
    await minutes(hass, coordinator, freezer, 1, {"sensor.a": 19.0})
    assert room(coordinator)["control_temperature"] == pytest.approx(19.0, abs=0.4)
    assert room(coordinator)["needs_heating"] is True
    assert trvs[A].target_temperature > 21.5


@pytest.mark.parametrize("off", [False, True])
async def test_a_trv_that_reads_far_too_low_doesnt_overheat_its_room(hass, trvs, make_coordinator, freezer, off):
    """Its reading wobbles, so it isn't stuck; but the room's sensor moves, so either may be
    wrong: heat for part of each hour, and not once the sensor says it's hot."""
    coordinator = make_coordinator(config())
    coordinator._loaded_state = True
    if off:
        coordinator.rooms_off = {"z": ["a"]}

    def wobble(minute):
        trvs[A].set_internal_temperature(3.0 + minute % 3 / 10)
    demand = 0
    for hour in range(8):
        demand += await minutes(hass, coordinator, freezer, 60, {"sensor.a": 21.0 + hour % 2 / 5}, wobble)
    assert 118 <= demand <= 122
    await minutes(hass, coordinator, freezer, 10, {"sensor.a": 23.0}, wobble)      # a jump isn't used at once
    demand = 0
    for hour in range(8):
        demand += await minutes(hass, coordinator, freezer, 60, {"sensor.a": 23.0 + hour % 2 / 5}, wobble)
    assert demand == 0
    # A steady sensor is doubted after 3 hours, but the heat makes it move
    await minutes(hass, coordinator, freezer, 200, {"sensor.a": 21.0}, wobble)
    assert coordinator.global_heating_demand is True
    while dt_util.utcnow().minute < 20:
        await minutes(hass, coordinator, freezer, 1, {"sensor.a": 21.0}, wobble)
    await minutes(hass, coordinator, freezer, 2, {"sensor.a": 21.2}, wobble)
    assert coordinator.global_heating_demand is False
    assert "TRVs" in text(hass, "readings_disagree")


async def test_the_coldest_of_a_rooms_trvs_counts_for_frost(hass, trvs, make_coordinator, freezer):
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["trvs"] = [A, "climate.b_trv"]
    trvs[A].set_internal_temperature(20.0)
    trvs["climate.b_trv"].set_internal_temperature(4.0)
    coordinator = make_coordinator(cfg)
    await minutes(hass, coordinator, freezer, 185, {"sensor.a": 20.5})
    assert room(coordinator)["frost_protection"] is True


async def test_no_old_offset_in_a_room_without_sensors(hass, trvs, make_coordinator, freezer):
    """Learned before its sensor was removed."""
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["sensors"] = []
    coordinator = make_coordinator(cfg)
    coordinator.trv_controller.offset_ema = {"z": {"a": {A: 3.0}}}
    trvs[A].set_internal_temperature(20.5)
    await minutes(hass, coordinator, freezer, 1)
    assert room(coordinator)["temperature"] == 20.5
    trvs[A].set_internal_temperature(19.0)
    await minutes(hass, coordinator, freezer, 1)
    with_offset = trvs[A].target_temperature
    coordinator.trv_controller.offset_ema = {}
    await minutes(hass, coordinator, freezer, 1)
    assert trvs[A].target_temperature == with_offset


@pytest.mark.parametrize("fallback", ["zone_average", "trv", "last_known"])
async def test_failsafe_when_devices_keep_their_last_state(hass, trvs, make_coordinator, freezer, fallback):
    """A dead Zigbee network without availability: nothing's unavailable, nothing reports."""
    coordinator = make_coordinator(config(), failsafe_minutes=15, fallback_mode=fallback)
    trvs[A].set_internal_temperature(21.0)
    await minutes(hass, coordinator, freezer, 5, {"sensor.a": 21.0})
    with patch.object(FakeTRV, "async_set_temperature", AsyncMock()):       # it doesn't answer
        assert await minutes(hass, coordinator, freezer, 300) == 0
        await minutes(hass, coordinator, freezer, 90)
        assert 28 <= await minutes(hass, coordinator, freezer, 120) <= 32


async def test_failsafes_of_several_zones_run_together(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(two_zones(), failsafe_minutes=15)
    trvs[A].set_available(False)
    await minutes(hass, coordinator, freezer, 25, {"sensor.b": 21.0})
    trvs["climate.b_trv"].set_available(False)
    hass.states.async_set("sensor.b", "unavailable")
    await minutes(hass, coordinator, freezer, 60)
    assert await minutes(hass, coordinator, freezer, 120) == 30


async def test_failsafe_for_a_zone_that_keeps_failing(hass, trvs, make_coordinator, monkeypatch, freezer):
    coordinator = make_coordinator(config(), failsafe_minutes=15)
    monkeypatch.setattr(coordinator, "_update_zone", AsyncMock(side_effect=RuntimeError("boom")))
    await minutes(hass, coordinator, freezer, 90)
    assert await minutes(hass, coordinator, freezer, 60) == 15


async def test_a_repaired_trvs_notice_goes_while_its_held_back(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(config("ab", mode="zone_average"))
    sensors = {"sensor.a": 18.0, "sensor.b": 23.5}
    trvs[A].set_available(False)
    await minutes(hass, coordinator, freezer, 35, sensors)
    assert A in text(hass, "trv_problems")
    trvs[A].set_available(True)
    await minutes(hass, coordinator, freezer, 2, sensors)
    assert A in coordinator.trv_controller.held
    assert issue(hass, "trv_problems") is None


async def test_a_repaired_trvs_notice_goes_though_its_at_another_setpoint(hass, trvs, make_coordinator, freezer):
    """Its room is warm by then, so it's not told again."""
    coordinator = make_coordinator(config())
    trvs[A].set_available(True)
    await minutes(hass, coordinator, freezer, 5, {"sensor.a": 18.0})
    trvs[A].set_available(False)
    await minutes(hass, coordinator, freezer, 35, {"sensor.a": 18.0})
    assert "unavailable" in text(hass, "trv_problems")
    await minutes(hass, coordinator, freezer, 30, {"sensor.a": 20.05})
    trvs[A]._attr_target_temperature = 12.0
    trvs[A].set_available(True)
    await minutes(hass, coordinator, freezer, 5, {"sensor.a": 20.05})
    assert A in coordinator.trv_controller.held and trvs[A].target_temperature == 12.0
    assert issue(hass, "trv_problems") is None


async def test_a_restart_doesnt_forget_a_stuck_sensor_and_trv(hass, trvs, make_coordinator, freezer):
    before = make_coordinator(config())
    await minutes(hass, before, freezer, 300, {"sensor.a": 15.0})
    assert room(before)["held"] is True
    await before.async_save_state()
    after = make_coordinator(config())
    assert await minutes(hass, after, freezer, 60, {"sensor.a": 15.0}) == 0
    assert room(after)["watchdog"] == "sensor_stuck" and room(after)["held"] is True
    assert await minutes(hass, after, freezer, 1, {"sensor.a": 15.2}) == 1


@pytest.mark.parametrize("doubts", [
    None, 5, {"sensors": 5}, {"sensors": [[]], "trvs": [["z", "a", 5, 5]], "moved": [["z", "a", None]]},
    {"sensors": [["z", "a", {"reason": "x"}], ["z", "a", {"reason": "sensor_stuck", "value": "x"}]],
     "trvs": [["z", "a", A, "x"], [None, None, None, 1]],
     "moved": [["z", "a", {"value": 18, "since": "x"}], ["gone", "x", {}]]},
])
async def test_damaged_doubts_dont_stop_heating(hass, trvs, make_coordinator, hass_storage, doubts):
    hass_storage[STORAGE_KEY] = {"version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {
        "version": 2, "doubts": doubts, "away_mode": False,
    }}
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    assert room(coordinator)["failed"] is False and coordinator.global_heating_demand is True
    assert coordinator.watchdog_faults == {} and coordinator._trv_stuck == {}


async def test_an_absurd_saved_target_isnt_used(hass, trvs, make_coordinator, hass_storage):
    hass_storage[STORAGE_KEY] = {"version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {
        "version": 2, "manual_room_temp": {"z": {"a": {"temperature": 1e308, "last_scheduled_temp": 20.0}}},
    }}
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    assert room(coordinator)["target_temperature"] == 20.0


@pytest.mark.parametrize(("sensor", "learned"), [(28.0, -5.0), (5.5, 10.0)])
async def test_learned_offsets_are_limited(hass, trvs, make_coordinator, freezer, sensor, learned):
    trvs[A].set_internal_temperature(17.0 if sensor > 20 else 25.0)
    coordinator = make_coordinator(config())
    await minutes(hass, coordinator, freezer, 3, {"sensor.a": sensor})
    assert coordinator.trv_controller.offset_ema["z"]["a"][A] == learned


async def test_a_room_with_nothing_to_go_by_doesnt_count_in_its_zone(hass, trvs, make_coordinator, freezer):
    """Its wish for frost protection aside, a held room has no say (its reading is stuck)."""
    logic = make_coordinator(config()).heating_logic
    rooms = {
        "a": {"held": True, "control_temperature": 5.0, "needs_heating": False, "target_temperature": 20.0, "trvs": [A]},
        "b": {"control_temperature": 21.0, "needs_heating": False, "target_temperature": 20.0, "trvs": [A]},
    }
    assert logic.calculate_zone_heating_demand(rooms, "zone_average", zone_id="z") is False


async def test_a_held_back_trv_keeps_its_notice(hass, trvs, make_coordinator, freezer):
    """A TRV that's off, in a room that only sometimes has heat coming, is still reported."""
    async def ignore(self, *args, **kwargs):
        pass
    cfg = config("ab", mode="zone_average")
    with patch.object(FakeTRV, "async_set_hvac_mode", ignore):
        trvs[A]._attr_hvac_mode = "off"
        trvs[A].async_write_ha_state()
        coordinator = make_coordinator(cfg)
        await minutes(hass, coordinator, freezer, 20, {"sensor.a": 18.0, "sensor.b": 18.0})
        # B warms, so the zone stops calling: A's raise is held back
        for step in range(30):
            await minutes(hass, coordinator, freezer, 1, {"sensor.a": 18.0, "sensor.b": min(18.0 + step / 5, 23.5)})
        assert A in coordinator.trv_controller.held
        assert A in text(hass, "trv_problems")


@pytest.mark.parametrize("last_seen", [["sensor.x"], {"a": 1}])
async def test_an_impossible_last_seen_still_leaves_the_sensor_working(hass, trvs, make_coordinator, last_seen):
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["sensors"] = [{"temperature": "sensor.a", "last_seen": last_seen}]
    set_temp(hass, "sensor.a", 18.0)
    coordinator = make_coordinator(cfg)
    await coordinator.async_refresh()
    assert room(coordinator)["temperature"] == 18.0


async def test_no_boiler_notice_if_the_default_id_exists_too(hass, trvs):
    """E.g. a template entity made under that name on purpose."""
    er.async_get(hass).async_get_or_create("climate", DOMAIN, "heating_manager_global", suggested_object_id="global_hm")
    hass.states.async_set("climate.heating_manager", "heat")
    assert await async_setup_component(hass, "automation", {"automation": [{"alias": "Boiler", "triggers": [
        {"trigger": "state", "entity_id": "climate.heating_manager"}], "actions": []}]})
    entry = entry_from_options({"settings": default_settings(), "zones": {"z": {"name": "Zone", "schedule": ALL_DAY_20, "rooms": {}}}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert issue(hass, "boiler_automation") is None


async def test_offsets_are_still_learned_from_a_coarse_sensor_that_hasnt_moved(hass, trvs, make_coordinator, freezer):
    """Flat all night, then the radiator warms its TRV in the morning: without learning that,
    the TRV would shut in a cold room."""
    trvs[A].set_internal_temperature(18.0)
    coordinator = make_coordinator(config())
    await minutes(hass, coordinator, freezer, 220, {"sensor.a": 18.0})
    trvs[A].set_internal_temperature(24.0)
    await minutes(hass, coordinator, freezer, 15, {"sensor.a": 18.0})
    assert trvs[A].valve_open


async def test_no_notice_for_a_steady_room_whose_trv_agrees(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(config())

    def near(minute):
        trvs[A].set_internal_temperature(18.6 + minute % 7 / 10)
    trvs[A].set_internal_temperature(18.5)
    await minutes(hass, coordinator, freezer, 300, {"sensor.a": 18.5}, near)
    assert room(coordinator)["watchdog"] == "sensor_stuck"
    assert issue(hass, "sensor_problems") is None

    def apart(minute):
        trvs[A].set_internal_temperature(21.0 + minute % 7 / 10)
    await minutes(hass, coordinator, freezer, 15, {"sensor.a": 18.5}, apart)
    assert "Zone / A" in text(hass, "sensor_problems")


async def test_no_disputed_frost_heating_when_its_mild_outside(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(config(), outdoor_temperature_entity="sensor.out")
    trvs[A].set_internal_temperature(3.0)
    assert await minutes(hass, coordinator, freezer, 120, {"sensor.a": 21.0, "sensor.out": 15.0}) == 0
    assert await minutes(hass, coordinator, freezer, 30, {"sensor.a": 21.0, "sensor.out": 5.0}) > 0


@pytest.mark.parametrize("trv_works", [True, False])
@pytest.mark.parametrize("restart", [True, False])
async def test_a_sensor_fitted_after_a_fault_is_believed(hass, trvs, make_coordinator, freezer, trv_works, restart):
    """The room had only its TRV, whose reading stuck. The user gives it a sensor."""
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["sensors"] = []
    before = make_coordinator(cfg)
    trvs[A].set_internal_temperature(16.0)
    await minutes(hass, before, freezer, 300)
    assert room(before)["watchdog"] == "sensor_stuck" and room(before)["held"] is True
    if not trv_works:
        trvs[A].set_available(False)
    after = before
    if restart:
        await before.async_save_state()
        after = make_coordinator(config())
    else:
        after.config["zones"]["z"]["rooms"]["a"]["sensors"] = config()["zones"]["z"]["rooms"]["a"]["sensors"]
    await minutes(hass, after, freezer, 2, {"sensor.a": 17.5})
    assert room(after)["watchdog"] is None and room(after)["held"] is False
    assert after.global_heating_demand is True


async def test_doubts_about_a_removed_sensor_are_dropped(hass, trvs, make_coordinator, freezer):
    before = make_coordinator(config())
    await minutes(hass, before, freezer, 300, {"sensor.a": 15.0})
    assert room(before)["watchdog"] == "sensor_stuck"
    await before.async_save_state()
    cfg = config()
    cfg["zones"]["z"]["rooms"]["a"]["sensors"] = []
    after = make_coordinator(cfg)
    await minutes(hass, after, freezer, 1)
    assert room(after)["watchdog"] is None
    assert ("z", "a") not in after._sensor_moved


@pytest.mark.parametrize("start", [0, 3, 7])
async def test_the_failsafe_runs_whenever_updates_fall(hass, trvs, make_coordinator, freezer, start):
    """Updates 10 minutes apart can miss a short failsafe altogether."""
    coordinator = make_coordinator(config(), failsafe_minutes=2)
    trvs[A].set_available(False)
    freezer.tick(timedelta(minutes=start))
    ran = 0
    for update in range(18 + 12):
        await coordinator.async_refresh()
        ran += coordinator.global_heating_demand if update >= 12 else 0
        freezer.tick(timedelta(minutes=10))
    assert ran == 3


async def test_a_dead_sensor_is_noticed_after_the_clock_is_put_back(hass, trvs, make_coordinator, freezer):
    coordinator = make_coordinator(config())
    await minutes(hass, coordinator, freezer, 5, {"sensor.a": 18.0})
    hass.states.async_set("sensor.a", "unavailable")
    freezer.move_to(local_dt(day=13, hour=12))
    await coordinator.async_refresh()
    assert room(coordinator)["temperature_source"] != "local_sensors"


@pytest.mark.parametrize(("saved", "target"), [(1e308, 20.0), (22.0, 22.0)])
async def test_an_absurd_saved_boost_isnt_used(hass, trvs, make_coordinator, hass_storage, freezer, saved, target):
    hass_storage[STORAGE_KEY] = {"version": 2, "minor_version": 1, "key": STORAGE_KEY, "data": {
        "version": 2, "boost_state": {"z": {"a": {
            "temperature": saved, "end_time": "2026-01-14T20:20:00+00:00", "duration": 30,
        }}},
    }}
    coordinator = make_coordinator(config())
    await coordinator.async_refresh()
    assert room(coordinator)["target_temperature"] == target

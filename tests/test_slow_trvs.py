"""A TRV that hangs (its integration or network doesn't answer) can't hold up the
others or the boiler signal, and problems are logged when they start, not every update."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

import pytest

from custom_components.heating_manager import trv_controller

from .conftest import FakeTRV, local_dt, make_config, make_room, set_temp

ALL_DAY_20 = {day: [{"start": "00:00", "temperature": 20.0}] for day in ("weekday", "weekend")}
ROOMS = ("a", "b", "c")


@pytest.fixture
async def house(hass, add_trvs, make_coordinator, monkeypatch):
    """Rooms a, b and c at 15 °C, one TRV each. TRVs in `delays` take that long to answer
    (None: never). Waits are shortened: an update spares 0.4 s for its TRVs."""
    monkeypatch.setattr(trv_controller, "MAX_WAIT", 0.4)
    monkeypatch.setattr(trv_controller, "FAST_ANSWER", 0.2)
    monkeypatch.setattr(trv_controller, "SEND_TIMEOUT", 1.0)
    delays: dict[str, float | None] = {}
    started: list[str] = []
    original = FakeTRV.async_set_temperature

    async def set_temperature(self, **kwargs):
        room = self.entity_id.removeprefix("climate.").removesuffix("_trv")
        started.append(room)
        if room in delays:
            if delays[room] is None:
                await asyncio.Event().wait()
            await asyncio.sleep(delays[room])
        await original(self, **kwargs)

    monkeypatch.setattr(FakeTRV, "async_set_temperature", set_temperature)
    trvs = await add_trvs(*[FakeTRV(f"{r}_trv", current_temperature=15.0) for r in ROOMS])
    for room in ROOMS:
        set_temp(hass, f"sensor.{room}", 15.0)
    coordinator = make_coordinator(make_config({"zone_1": {
        "name": "Zone 1", "schedule": ALL_DAY_20,
        "rooms": {r: make_room(r, [f"climate.{r}_trv"], [f"sensor.{r}"]) for r in ROOMS},
    }}, heating_demand_mode="any_room"))

    async def update():
        """An update, and how long it took."""
        start = hass.loop.time()
        async with asyncio.timeout(5):
            await coordinator.async_refresh()
        assert coordinator.last_update_success
        return hass.loop.time() - start

    yield coordinator, trvs, delays, started, update
    coordinator.trv_controller.cancel_pending()


def sent(trvs, room):
    return trvs[f"climate.{room}_trv"].set_temperature_calls


async def test_hung_trv_doesnt_hold_up_the_boiler_or_other_trvs(house):
    coordinator, trvs, delays, _, update = house
    delays["a"] = None
    assert await update() < 1.0
    await asyncio.sleep(0.05)
    assert coordinator.data["zone_1"]["heating_demand"] is True
    assert sent(trvs, "b") and sent(trvs, "c") and not sent(trvs, "a")


async def test_boiler_is_turned_off_while_a_trv_hangs(hass, house):
    """The case that matters most: the rooms are warm but a TRV doesn't answer."""
    coordinator, _, delays, _, update = house
    await update()
    assert coordinator.global_heating_demand is True
    delays["a"] = None
    for room in ROOMS:
        # A real jump of 6 °C would be taken for a bad reading
        coordinator.temperature_manager.last_sensor_values[f"sensor.{room}"]["value"] = 21.0
        set_temp(hass, f"sensor.{room}", 21.0)
    await update()
    assert coordinator.global_heating_demand is False


async def test_all_trvs_hanging_costs_one_wait_not_one_each(house):
    _, _, delays, _, update = house
    delays.update(a=None, b=None, c=None)
    assert await update() < 1.0
    assert await update() < 0.3         # and nothing while they're still pending


async def test_pending_trv_isnt_sent_more_until_it_times_out(house):
    _, _, delays, started, update = house
    delays["a"] = None
    for _ in range(3):
        await update()
    assert started.count("a") == 1
    await asyncio.sleep(1.1)
    await update()
    assert started.count("a") == 2      # given up on, and tried again


async def test_slow_trv_still_gets_its_setpoint(house):
    """Slower than an update waits, but it works: its command isn't cancelled."""
    _, trvs, delays, started, update = house
    delays["a"] = 0.6
    await update()
    assert not sent(trvs, "a")
    await asyncio.sleep(0.4)
    assert len(sent(trvs, "a")) == 1
    await update()
    assert started.count("a") == 1      # delivered: not sent again


async def test_hung_trv_is_warned_about_once_and_recovers(house, caplog):
    caplog.set_level(logging.INFO)
    _, trvs, delays, _, update = house
    delays["a"] = None
    await update()
    await asyncio.sleep(1.1)
    await update()
    await asyncio.sleep(1.1)
    assert caplog.text.count("climate.a_trv isn't answering") == 1
    assert "climate.b_trv isn't answering" not in caplog.text
    delays.clear()
    await update()
    await asyncio.sleep(0.05)
    assert sent(trvs, "a")
    assert "climate.a_trv answers promptly again" in caplog.text


async def test_unloading_drops_pending_commands(house):
    coordinator, trvs, delays, _, update = house
    delays["a"] = 0.6
    await update()
    coordinator.trv_controller.cancel_pending()
    await asyncio.sleep(0.5)
    assert not sent(trvs, "a")


# ---------------------------------------------------------------------------
# Problems are logged once
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reading", ["unavailable", "broken", "-127"])
async def test_dead_sensor_is_logged_once_and_when_it_recovers(
    hass, add_trvs, make_coordinator, freezer, caplog, reading
):
    caplog.set_level(logging.INFO)
    freezer.move_to(local_dt(hour=12))
    await add_trvs(FakeTRV("room_trv", current_temperature=18.0))
    coordinator = make_coordinator(make_config({"zone_1": {
        "name": "Zone 1", "schedule": ALL_DAY_20,
        "rooms": {"room": make_room("room", ["climate.room_trv"], ["sensor.room"])},
    }}))

    def problems():
        return [r for r in caplog.records if r.levelno >= logging.WARNING
                and r.name.startswith("custom_components.heating_manager.temperature")]

    async def run(value, updates):
        for _ in range(updates):
            freezer.tick(timedelta(minutes=1))
            hass.states.async_set("sensor.room", value, {"unit_of_measurement": "°C"}, force_update=True)
            await coordinator.async_refresh()

    await run(reading, 60)
    first = len(problems())
    assert 1 <= first <= 2, [r.getMessage() for r in problems()]
    await run("18.0", 5)
    assert "has a temperature sensor again" in caplog.text
    assert len(problems()) == first
    await run(reading, 60)              # a new failure is logged again
    assert len(problems()) > first


async def test_impossible_reading_doesnt_reach_other_rooms(hass, add_trvs, make_coordinator):
    """A faulty sensor's -127 °C isn't part of the zone average other rooms fall back on."""
    await add_trvs(FakeTRV("a_trv", current_temperature=21.0), FakeTRV("b_trv", current_temperature=21.0))
    set_temp(hass, "sensor.a", -127.0)
    hass.states.async_set("sensor.b", "unavailable")
    coordinator = make_coordinator(make_config({"zone_1": {
        "name": "Zone 1", "schedule": ALL_DAY_20,
        "rooms": {r: make_room(r, [f"climate.{r}_trv"], [f"sensor.{r}"]) for r in "ab"},
    }}, heating_demand_mode="any_room"))
    await coordinator.async_refresh()
    zone = coordinator.data["zone_1"]
    assert [room["temperature"] for room in zone["rooms"].values()] == [21.0, 21.0]
    assert zone["heating_demand"] is False


async def test_a_trv_known_to_be_slow_isnt_waited_for(house):
    """It would use up the time meant for the others at every update."""
    coordinator, _, delays, _, update = house
    delays["a"] = None
    assert await update() >= 0.35
    await asyncio.sleep(1.1)                    # given up on, so it's sent again
    assert await update() < 0.2

"""Manual temperatures and skips end at their schedule change even while away mode or a
boost hides them, so they don't come back afterwards."""
from __future__ import annotations

from datetime import timedelta

import pytest

from .conftest import FakeTRV, local_dt, set_temp, single_room_config

SENSOR = "sensor.room_temperature"
SCHEDULE = {day: [{"start": "06:00", "temperature": 19.0}, {"start": "22:00", "temperature": 16.0}]
            for day in ("weekday", "weekend")}


@pytest.fixture
async def home(hass, add_trvs, make_coordinator, freezer):
    freezer.move_to(local_dt(hour=12))
    await add_trvs(FakeTRV("room_trv", current_temperature=18.0))
    set_temp(hass, SENSOR, 18.0)
    coordinator = make_coordinator(single_room_config(schedule=SCHEDULE))
    await coordinator.async_refresh()

    async def hours(count):
        for _ in range(count):
            freezer.tick(timedelta(hours=1))
            set_temp(hass, SENSOR, 18.0)
            await coordinator.async_refresh()
            assert coordinator.last_update_success

    return coordinator, hours


def target(coordinator):
    return coordinator.data["zone_1"]["rooms"]["room"]["target_temperature"]


async def override(coordinator, kind):
    if kind == "room":
        await coordinator.set_manual_room_temperature("zone_1", "room", 25.0)
    elif kind == "zone":
        await coordinator.set_manual_zone_temperature("zone_1", 25.0)
    else:
        await coordinator.skip_to_next("zone_1", "room")
    await coordinator.async_refresh()


@pytest.mark.parametrize("kind", ["room", "zone", "skip"])
async def test_override_does_not_return_after_a_week_away(home, kind):
    coordinator, hours = home
    await override(coordinator, kind)
    assert target(coordinator) != 19.0
    await coordinator.set_away_mode(True)
    await hours(7 * 24)                      # back at the same time of day
    await coordinator.set_away_mode(False)
    await coordinator.async_refresh()
    assert target(coordinator) == 19.0
    assert coordinator.manual_room_temp == {} and coordinator.manual_zone_temp == {}


@pytest.mark.parametrize("kind", ["room", "zone"])
async def test_override_survives_a_short_absence(home, kind):
    """Out and back within the same schedule period: the temperature still stands."""
    coordinator, hours = home
    await override(coordinator, kind)
    await coordinator.set_away_mode(True)
    await hours(3)
    await coordinator.set_away_mode(False)
    await coordinator.async_refresh()
    assert target(coordinator) == 25.0


async def test_zone_override_ends_behind_a_boost(home):
    coordinator, hours = home
    await override(coordinator, "zone")
    await coordinator.set_boost("zone_1", "room", 23 * 60, 22.0)
    await hours(24)
    assert target(coordinator) == 19.0

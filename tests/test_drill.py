import asyncio

import pytest

from desolder_station.services import StationError
from conftest import ALL_ITEMS


@pytest.fixture
async def drill(ready):
    ready.machine.drill.enabled = True
    ready.controller.update_config(ready.machine)
    return ready


async def test_disabled_by_default(ready):
    with pytest.raises(StationError, match="disabled"):
        await ready.drill_start(50, 1)


async def test_spin_pwm_and_stop(drill):
    r = await drill.drill_start(50, 2)
    assert drill.controller.log[-1] == "M3 S500" and drill.controller.status().drill_on
    assert r["duration_s"] == 2
    await drill.drill_stop()
    assert drill.controller.log[-1] == "M5" and not drill.controller.status().drill_on


async def test_duration_clamped_and_auto_stop(drill):
    drill.machine.drill.max_run_s = 1
    r = await drill.drill_start(100, 999)
    assert r["duration_s"] == 1 and drill.controller.log[-1] == "M3 S1000"
    await asyncio.sleep(0.2)  # simulator speed 500 -> timer fires almost at once
    assert not drill.controller.status().drill_on


async def test_axis_mode_uses_jog_and_cancel(drill):
    d = drill.machine.drill
    d.mode, d.axis.max_feed = "axis", 600
    await drill.drill_start(50, 10)
    assert drill.controller.log[-1] == "$J=G91 G21 A50 F300"
    await drill.drill_stop()
    assert not drill.controller.status().drill_on


async def test_drill_cycle_plunges_and_returns(drill):
    await drill.goto(x=50, y=50, z=20)
    r = await drill.drill_cycle(1.0, 60)
    assert r["depth_mm"] == 1.0
    assert drill.controller.status().mpos["z"] == pytest.approx(20)
    assert any("Z19 F10" in l for l in drill.controller.log)
    assert not drill.controller.status().drill_on and "M3 S600" in drill.controller.log


async def test_drill_cycle_limits(drill):
    with pytest.raises(StationError, match="Depth"):
        await drill.drill_cycle(50)
    drill.machine.drill.max_run_s = 5
    with pytest.raises(StationError, match="max_run_s"):
        await drill.drill_cycle(3.0)


async def test_refused_during_job_but_stop_allowed(drill):
    await drill.runner.start("sony_wh-ch720n", "auto", None, ALL_ITEMS)
    with pytest.raises(StationError) as e:
        await drill.drill_start(50, 1)
    assert e.value.status == 409
    await drill.drill_stop()
    await drill.runner.abort()
    await asyncio.wait_for(drill.runner.wait(), 30)


async def test_estop_stops_drill(drill):
    await drill.drill_start(50, 20)
    await drill.estop()
    assert not drill.controller.status().drill_on
    with pytest.raises(StationError) as e:
        await drill.drill_start(50, 1)
    assert e.value.status == 423

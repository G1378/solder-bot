import asyncio
import time

import pytest

from conftest import ALL_ITEMS
from desolder_station.engine.cycle import JobState
from desolder_station.services import StationError


async def start(st, mode="auto", pad_ids=None, model="sony_wh-ch720n", checklist=ALL_ITEMS):
    return await st.runner.start(model, mode, pad_ids, checklist)


async def test_full_auto_desolder_cycle(ready):
    st = ready
    await start(st)
    await asyncio.wait_for(st.runner.wait(), 60)
    j = st.runner.current()
    assert j["state"] == "done" and j["pct"] == 100
    run = st.db.get_run(j["run_id"])
    assert run["result"] == "done" and len(run["steps"]) == len(st.runner.plan.steps)
    s = st.controller.status()
    assert s.mpos["z"] == pytest.approx(60) and s.mpos["x"] == pytest.approx(10)


async def test_resolder_cycle_and_handover_prompt(ready):
    st = ready
    await start(st, "single", ["MIC"], model="sony_wh-ch520")
    for _ in range(400):
        await asyncio.sleep(0.05)
        if st.runner.prompt:
            break
    assert st.runner.prompt and st.runner.prompt["kind"] == "confirm"
    assert st.runner.state == JobState.PAUSED
    st.runner.confirm()
    await asyncio.wait_for(st.runner.wait(), 60)
    assert st.runner.state == JobState.DONE
    contacts = [s for s in st.db.get_run(st.runner.run_id)["steps"] if s["step_type"] == "Contact"]
    assert len(contacts) == 2


async def test_step_by_step_needs_confirmations(ready):
    st = ready
    await start(st, "step", ["BAT_POS", "BAT_NEG"])
    for _ in range(2):
        for _ in range(400):
            await asyncio.sleep(0.02)
            if st.runner.prompt:
                break
        st.runner.confirm()
        await asyncio.sleep(0.05)
    await asyncio.wait_for(st.runner.wait(), 60)
    assert st.runner.state == JobState.DONE


async def test_dry_run_never_goes_below_safe_z(ready):
    st = ready
    zs = []

    async def watch():
        async for ev in st.controller.events():
            if ev["type"] == "position":
                zs.append(ev["data"]["mpos"]["z"])

    t = asyncio.create_task(watch())
    await start(st, "dry_run", checklist=["template", "clear"])
    await asyncio.wait_for(st.runner.wait(), 60)
    t.cancel()
    assert st.runner.state == JobState.DONE and zs and min(zs) >= 60 - 1e-6


async def test_simulate_mode_runs_on_private_simulator(ready):
    st = ready
    real = st.controller
    await start(st, "simulate", checklist=[])
    await asyncio.wait_for(st.runner.wait(), 60)
    assert st.runner.state == JobState.DONE and st.controller is real


async def test_refuses_without_checklist_and_when_not_homed(station):
    with pytest.raises(StationError, match="not homed|alarm|ALARM"):
        await start(station)
    await station.unlock()
    await station.home()
    with pytest.raises(StationError, match="checklist"):
        await start(station, checklist=[])


async def test_no_motion_while_job_running(ready):
    st = ready
    await start(st)
    for call in (lambda: st.jog("x", 1, 1), st.home, lambda: st.goto(x=20), lambda: st.console("G4 P0"),
                 lambda: st.set_output("iron_power", True)):
        with pytest.raises(StationError) as e:
            await call()
        assert e.value.status == 409
    with pytest.raises(StationError, match="already running"):
        await start(st)
    await st.runner.abort()
    await asyncio.wait_for(st.runner.wait(), 30)


async def test_abort_mid_run_lifts_and_parks(ready):
    st = ready
    await start(st)
    for _ in range(300):
        await asyncio.sleep(0.02)
        if st.runner.idx >= 6:
            break
    await st.runner.abort()
    await asyncio.wait_for(st.runner.wait(), 30)
    assert st.runner.state == JobState.ABORTED
    s = st.controller.status()
    assert s.mpos["z"] >= 60 - 1e-6 and s.state == "idle"
    assert st.db.get_run(st.runner.run_id)["result"] == "aborted"


async def test_pause_resume(ready):
    st = ready
    await start(st)
    await asyncio.sleep(0.1)
    st.runner.pause()
    for _ in range(400):
        await asyncio.sleep(0.02)
        if st.runner.state == JobState.PAUSED:
            break
    assert st.runner.state == JobState.PAUSED
    idx = st.runner.idx
    await asyncio.sleep(0.2)
    assert st.runner.idx == idx
    st.runner.resume()
    await asyncio.wait_for(st.runner.wait(), 60)
    assert st.runner.state == JobState.DONE


async def test_alarm_mid_run_ends_in_error(ready):
    st = ready
    await start(st)
    for _ in range(300):
        await asyncio.sleep(0.02)
        if st.runner.idx >= 6:
            break
    st.controller.inject_alarm(1)
    await asyncio.wait_for(st.runner.wait(), 30)
    j = st.runner.current()
    assert j["state"] == "error" and "Alarm" in j["reason"] or "ALARM" in j["reason"]
    assert st.db.get_run(j["run_id"])["result"] == "error"


async def test_disconnect_mid_run_ends_in_error(ready):
    st = ready
    await start(st)
    await asyncio.sleep(0.2)
    st.controller.simulate_disconnect()
    await asyncio.wait_for(st.runner.wait(), 30)
    assert st.runner.state == JobState.ERROR


async def test_pad_error_prompts_retry_skip_abort(ready):
    st = ready
    await start(st, pad_ids=["BAT_POS", "MIC_POS"])
    st.machine.axes.x.max = 110  # BAT_POS (x=112.4) now violates the limit; MIC_POS (108) is fine
    for _ in range(400):
        await asyncio.sleep(0.02)
        if st.runner.prompt:
            break
    pr = st.runner.prompt
    assert pr and pr["kind"] == "error" and set(pr["options"]) == {"retry", "skip", "abort"}
    assert "outside the axis limits" in pr["message"]
    st.runner.skip()
    await asyncio.wait_for(st.runner.wait(), 60)
    assert st.runner.state == JobState.DONE
    steps = st.db.get_run(st.runner.run_id)["steps"]
    assert any(x["result"] == "error" for x in steps)
    assert not any(x["pad_id"] == "BAT_POS" and x["step_type"] == "Contact" for x in steps)
    assert any(x["pad_id"] == "MIC_POS" and x["step_type"] == "Contact" for x in steps)


async def test_pad_error_abort_choice(ready):
    st = ready
    await start(st, pad_ids=["BAT_POS"])
    st.machine.axes.x.max = 110
    for _ in range(400):
        await asyncio.sleep(0.02)
        if st.runner.prompt:
            break
    await st.runner.abort()
    await asyncio.wait_for(st.runner.wait(), 30)
    assert st.runner.state == JobState.ABORTED


async def test_estop_latency_and_lock(ready):
    st = ready
    await start(st)
    await asyncio.sleep(0.2)
    t0 = time.perf_counter()
    await st.estop()
    assert (time.perf_counter() - t0) < 0.1
    await asyncio.wait_for(st.runner.wait(), 30)
    assert st.runner.state == JobState.ABORTED and st.jog_locked
    with pytest.raises(StationError) as e:
        await st.jog("x", 1, 1)
    assert e.value.status == 423
    await st.unlock()
    assert not st.jog_locked


async def test_tension_and_output_helpers(ready):
    st = ready
    # This test covers the GRBL M7/M8/M9 quirk, so set the GRBL output codes explicitly
    # (the shipped machine.yaml uses the Marlin codes).
    for name, on in (("iron_power", "M8"), ("fume_fan", "M7")):
        o = st.store.machine.outputs[name]
        o.on, o.off, o.enabled = on, "M9", True
    st.controller.update_config(st.store.machine)
    await st.set_output("iron_power", True)
    await st.set_output("fume_fan", True)
    await st.set_output("fume_fan", False)  # shared M9: iron must be re-asserted
    assert st.controller.log[-2:] == ["M9", "M8"]
    assert st.controller.status().outputs == {"iron_power": True, "fume_fan": False}

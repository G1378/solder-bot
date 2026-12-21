"""Real GrblController against a fake GRBL board on a pty (skipped on Windows)."""
import asyncio
import copy
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="needs pty")

from desolder_station.config.loader import parse_yaml_text
from desolder_station.config.schema import MachineConfig
from desolder_station.motion.base import AlarmError, MotionError
from desolder_station.motion.grbl import GrblController

from fake_grbl import FakeGrbl

ROOT = Path(__file__).resolve().parents[1]


def machine(port):
    d = parse_yaml_text((ROOT / "config/machine.yaml").read_text())
    d["connection"].update(port=port, driver="grbl")
    d["homing"]["command"] = "$H"  # the shipped machine.yaml is set up for Marlin: use GRBL values here
    d["outputs"] = {"iron_power": {"on": "M8", "off": "M9"}, "fume_fan": {"on": "M7", "off": "M9"}}
    d["tension"]["axis"]["letter"] = "A"
    d["drill"]["enabled"] = True
    d["outputs"]["iron_power"]["enabled"] = True
    return MachineConfig.model_validate(d)


@pytest.fixture
async def rig():
    fake = FakeGrbl()
    ctl = GrblController(machine(fake.path))
    yield fake, ctl
    await ctl.disconnect()
    fake.close()


async def test_connect_reads_settings_and_alarm_state(rig):
    fake, ctl = rig
    await ctl.connect()
    s = ctl.status()
    assert s.connected and s.state == "alarm" and ctl.settings[22] == "1"
    assert s.settings_warnings == []


async def test_connect_when_board_does_not_reset_on_open():
    fake = FakeGrbl(banner_on_open=False)
    ctl = GrblController(machine(fake.path))
    try:
        await ctl.connect()
        assert ctl.status().connected
    finally:
        await ctl.disconnect(); fake.close()


async def test_connect_with_slow_boot():
    fake = FakeGrbl(boot_delay=2.5)  # Arduino bootloader delay after DTR toggle
    ctl = GrblController(machine(fake.path))
    try:
        await asyncio.wait_for(ctl.connect(), 20)
        assert ctl.status().connected
    finally:
        await ctl.disconnect(); fake.close()


async def test_home_move_jog_and_idle_wait(rig):
    fake, ctl = rig
    await ctl.connect()
    with pytest.raises(MotionError):  # error:9 while alarmed
        await ctl.move_abs(x=10, feed=600)
    await ctl.unlock()
    await ctl.home()
    s = ctl.status()
    assert s.homed and s.state == "idle" and s.mpos["z"] == pytest.approx(100)
    await ctl.move_abs(x=20, y=30, z=60, feed=3000)
    s = ctl.status()
    assert s.state == "idle" and s.mpos["x"] == pytest.approx(20) and s.mpos["z"] == pytest.approx(60)
    await ctl.jog("x", 1.0, 600)
    await asyncio.sleep(0.5)
    assert ctl.status().mpos["x"] == pytest.approx(21, abs=0.01)
    assert any(l.startswith("$J=G91 G21 X1 F600") for l in fake.log)


async def test_outputs_drill_and_tension_lines(rig):
    fake, ctl = rig
    await ctl.connect(); await ctl.unlock()
    await ctl.set_output("iron_power", True)
    await ctl.drill_start(50, 3)
    await asyncio.sleep(0.1)
    assert fake.spindle == 500 and ctl.status().drill_on and "M8" in fake.log
    await ctl.drill_stop()
    await asyncio.sleep(0.1)
    assert fake.spindle == 0 and not ctl.status().drill_on


async def test_estop_during_motion_gives_alarm_and_recovers(rig):
    fake, ctl = rig
    await ctl.connect(); await ctl.unlock(); await ctl.home()
    task = asyncio.create_task(ctl.move_abs(x=200, feed=300))
    await asyncio.sleep(0.4)
    await ctl.estop()
    with pytest.raises(MotionError):
        await task
    await asyncio.sleep(0.3)
    assert ctl.status().state in ("idle", "alarm")  # hold + reset keeps position unless motion was lost


async def test_connect_failure_gives_clear_error_and_no_background_reopen():
    d = machine("/dev/does-not-exist")
    d.connection.reconnect = False
    ctl = GrblController(d)
    with pytest.raises(MotionError) as e:
        await ctl.connect()
    assert "does-not-exist" in e.value.message and e.value.hint
    assert ctl.status().connected is False


async def test_user_connect_while_reconnect_loop_running():
    fake = FakeGrbl()
    m = machine("/dev/does-not-exist")
    ctl = GrblController(m)
    with pytest.raises(MotionError):
        await ctl.connect()  # starts the background reconnect loop (reconnect: true)
    m2 = machine(fake.path)
    ctl.update_config(m2)
    try:
        await asyncio.wait_for(ctl.connect(), 20)  # must not clash with the loop
        assert ctl.status().connected
        await asyncio.sleep(1.5)
        assert ctl.status().connected
    finally:
        await ctl.disconnect(); fake.close()

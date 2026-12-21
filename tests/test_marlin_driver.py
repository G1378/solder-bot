"""Marlin driver tests against a fake serial port that behaves like Marlin 1.1.8."""
import queue
import sys
import threading
import time
import types
from pathlib import Path

import pytest
import yaml

from desolder_station.config.schema import MachineConfig
from desolder_station.motion import gcode
from desolder_station.motion.base import AlarmError, MotionAborted, MotionError
from desolder_station.motion.marlin import MarlinController, MarlinError, is_fatal, parse_position


ROOT = Path(__file__).resolve().parents[1]


class FakeMarlin:
    """Just enough of Marlin's serial behaviour. Moves finish instantly; ok is sent per line."""

    instances: list = []
    emergency_parser = True

    def __init__(self, port, baud, timeout=0.1, write_timeout=2):
        self.rx: queue.Queue = queue.Queue()
        self.pos = {"X": 37.0, "Y": 12.0, "Z": 5.0}
        self.sent: list[str] = []
        self.relative = False
        self.halted = False
        self.closed = False
        self._buf = b""
        FakeMarlin.instances.append(self)
        self.rx.put(b"start\n")
        self.rx.put(b"echo: Marlin 1.1.8\n")

    def readline(self):
        try:
            return self.rx.get(timeout=0.05)
        except queue.Empty:
            return b""

    def close(self):
        self.closed = True

    def _out(self, *lines):
        for ln in lines:
            self.rx.put((ln + "\n").encode())

    def write(self, data: bytes):
        if self.closed:
            raise OSError("closed")
        self._buf += data
        while b"\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n", 1)
            self._handle(raw.decode().strip())

    def _handle(self, line):
        if not line:
            return  # real Marlin ignores empty lines
        self.sent.append(line)
        if self.halted:
            return
        if line == "M112":
            self.halted = True
            self._out("Error:Printer halted. kill() called!")
            return
        if line == "M410":
            return
        w = line.split()
        cmd = w[0]
        if cmd == "M115":
            self._out("FIRMWARE_NAME:Marlin 1.1.8 (GitHub) SOURCE_CODE_URL:github.com",
                      f"Cap:EMERGENCY_PARSER:{int(self.emergency_parser)}", "ok")
        elif cmd == "G28":
            self.pos = {"X": 0.0, "Y": 0.0, "Z": 0.0}
            self._out("ok")
        elif cmd in ("G0", "G1"):
            for word in w[1:]:
                if word[0] in "XYZ":
                    v = float(word[1:])
                    self.pos[word[0]] = self.pos[word[0]] + v if self.relative else v
            self._out("ok")
        elif cmd == "G91":
            self.relative = True
            self._out("ok")
        elif cmd == "G90":
            self.relative = False
            self._out("ok")
        elif cmd == "M114":
            p = self.pos
            self._out(f"X:{p['X']:.2f} Y:{p['Y']:.2f} Z:{p['Z']:.2f} E:0.00 Count X:0 Y:0 Z:0", "ok")
        elif cmd in ("G21", "M400", "M42", "M106", "M107"):
            self._out("ok")
        elif cmd == "M42X":
            self._out("Error:Protected pin", "ok")
        else:
            self._out(f"echo:Unknown command: \"{line}\"", "ok")


@pytest.fixture
def fake_serial(monkeypatch):
    FakeMarlin.instances = []
    FakeMarlin.emergency_parser = True
    mod = types.SimpleNamespace(Serial=FakeMarlin)
    monkeypatch.setitem(sys.modules, "serial", mod)
    monkeypatch.setattr(MarlinController, "BOOT_DELAY", 0.05)


def make_machine(**over) -> MachineConfig:
    """The shipped machine.yaml with the Marlin driver, a fake port and both outputs enabled."""
    data = yaml.safe_load((ROOT / "config" / "machine.yaml").read_text())
    data["connection"] = {"driver": "marlin", "port": "FAKE", "baud": 115200, "reconnect": False}
    data["outputs"] = {"iron_power": {"on": "M42 P3 S255", "off": "M42 P3 S0", "enabled": True},
                       "fume_fan": {"on": "M106 S255", "off": "M107", "enabled": True}}
    data.update(over)
    return MachineConfig.model_validate(data)


@pytest.fixture
async def ctl(fake_serial):
    c = MarlinController(make_machine())
    await c.connect()
    yield c
    await c.disconnect()


# ------------------------------------------------------------------ pure helpers
def test_parse_position():
    assert parse_position("X:10.00 Y:-2.50 Z:0.00 E:0.00 Count X:800 Y:-200 Z:0") == {"x": 10.0, "y": -2.5, "z": 0.0}
    assert parse_position("ok") is None
    assert parse_position("echo:X:1 Y:2 Z:3") is None


def test_is_fatal():
    assert is_fatal("Printer halted. kill() called!")
    assert is_fatal("Thermal Runaway, system stopped!")
    assert not is_fatal("Protected pin")


def test_marlin_gcode_builders():
    assert gcode.marlin_move_abs(x=10, y=20.5, z=3, feed=1500) == "G1 X10 Y20.5 Z3 F1500"
    assert gcode.marlin_move_abs(z=60, rapid=True) == "G0 Z60"
    assert gcode.marlin_jog("x", -0.05, 300) == ["G91", "G1 X-0.05 F300", "G90"]
    assert gcode.marlin_home("$H") == "G28" and gcode.marlin_home("G28 X Y") == "G28 X Y"
    assert gcode.marlin_axis_move("e", 3, 100) == "G1 E3 F100"
    assert gcode.marlin_init_modal() == ["G21", "G90"]
    for bad in (lambda: gcode.marlin_move_abs(feed=100), lambda: gcode.marlin_move_abs(x=1),
                lambda: gcode.marlin_jog("q", 1, 100)):
        with pytest.raises(ValueError):
            bad()


# ------------------------------------------------------------------ driver against the fake board
async def test_connect_reads_firmware_and_position(ctl):
    s = ctl.status()
    assert s.connected and s.state == "idle" and not s.homed
    assert ctl.firmware.startswith("Marlin 1.1.8")
    assert s.mpos == {"x": 37.0, "y": 12.0, "z": 5.0}
    assert s.settings_warnings == []
    assert "G21" in FakeMarlin.instances[-1].sent and "G90" in FakeMarlin.instances[-1].sent


async def test_warns_when_emergency_parser_is_off(fake_serial):
    FakeMarlin.emergency_parser = False
    c = MarlinController(make_machine())
    await c.connect()
    try:
        assert any("EMERGENCY_PARSER" in w for w in c.status().settings_warnings)
    finally:
        await c.disconnect()


async def test_home_and_move(ctl):
    await ctl.home()
    s = ctl.status()
    assert s.homed and s.state == "idle" and s.mpos == {"x": 0.0, "y": 0.0, "z": 0.0}
    await ctl.move_abs(x=50, y=60, z=10, feed=1500)
    sent = FakeMarlin.instances[-1].sent
    assert "G28" in sent and "G1 X50 Y60 Z10 F1500" in sent
    assert sent[sent.index("G1 X50 Y60 Z10 F1500") + 1] == "M400"
    assert ctl.status().mpos == {"x": 50.0, "y": 60.0, "z": 10.0} and ctl.status().state == "idle"


async def test_home_detects_failed_homing(ctl):
    fake = FakeMarlin.instances[-1]
    orig = fake._handle

    def broken(line):  # endstop never triggers: Marlin ends up at the far end without an error
        if line.startswith("G28"):
            fake.sent.append(line)
            fake.pos = {"X": 0.0, "Y": 0.0, "Z": 40.0}
            fake._out("ok")
        else:
            orig(line)
    fake._handle = broken
    with pytest.raises(MotionError, match="Homing ended away"):
        await ctl.home()
    assert not ctl.status().homed


async def test_jog_always_returns_to_absolute_mode(ctl):
    await ctl.home()
    await ctl.jog("x", 5, 600)
    await ctl.jog("z", -0.5, 100)
    fake = FakeMarlin.instances[-1]
    assert fake.relative is False
    assert fake.sent.count("G91") == 2 and fake.sent.count("G90") >= 3
    await ctl._sync()
    assert ctl.status().mpos["x"] == 5.0 and ctl.status().mpos["z"] == -0.5


async def test_outputs_use_m42_and_m106(ctl):
    await ctl.set_output("iron_power", True)
    await ctl.set_output("fume_fan", True)
    await ctl.set_output("fume_fan", False)
    await ctl.set_output("iron_power", False)
    sent = FakeMarlin.instances[-1].sent
    assert [x for x in sent if x.startswith(("M42", "M106", "M107"))] == ["M42 P3 S255", "M106 S255", "M107", "M42 P3 S0"]
    assert ctl.status().outputs == {"iron_power": False, "fume_fan": False}


async def test_unknown_command_and_error_lines_raise(ctl):
    with pytest.raises(MarlinError, match="does not know"):
        await ctl.send_raw("M999999")
    with pytest.raises(MarlinError, match="Protected pin"):
        await ctl.send_raw("M42X")
    # the ok that followed the error must not leak into the next command
    assert (await ctl.send_raw("M114"))[0].startswith("X:")


async def test_dwell_is_software_timed_and_cancellable(ctl):
    import asyncio
    t0 = time.monotonic()
    await ctl.dwell(0.2)
    assert 0.18 <= time.monotonic() - t0 < 1.0
    task = asyncio.create_task(ctl.dwell(30))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "G4" not in " ".join(FakeMarlin.instances[-1].sent)


async def test_feed_hold_and_soft_reset_keep_homing(ctl):
    await ctl.home()
    await ctl.feed_hold()
    assert ctl.status().state == "hold" and "M410" in FakeMarlin.instances[-1].sent
    await ctl.soft_reset()
    s = ctl.status()
    assert s.state == "idle" and s.homed


async def test_estop_halts_and_unlock_resets(ctl):
    await ctl.home()
    await ctl.estop()
    s = ctl.status()
    assert s.state == "alarm" and not s.homed and "M112" in FakeMarlin.instances[-1].sent
    with pytest.raises(AlarmError):
        await ctl.home()
    n = len(FakeMarlin.instances)
    await ctl.unlock()  # reopens the port = board reset
    s = ctl.status()
    assert len(FakeMarlin.instances) == n + 1 and FakeMarlin.instances[n - 1].closed
    assert s.connected and s.state == "idle" and not s.homed
    await ctl.home()
    assert ctl.status().homed


async def test_kill_message_from_marlin_becomes_alarm(ctl):
    events = []

    async def watch():
        async for ev in ctl.events():
            events.append(ev)
    import asyncio
    t = asyncio.create_task(watch())
    await asyncio.sleep(0.05)
    FakeMarlin.instances[-1].rx.put(b"Error:Printer halted. kill() called!\n")
    await asyncio.sleep(0.3)
    t.cancel()
    assert ctl.status().state == "alarm"
    assert any(e["type"] == "alarm" for e in events)


async def test_unexpected_restart_clears_homed(ctl):
    await ctl.home()
    FakeMarlin.instances[-1].rx.put(b"start\n")
    import asyncio
    await asyncio.sleep(0.3)
    assert not ctl.status().homed


async def test_settings_are_not_supported(ctl):
    assert await ctl.read_settings() == {}
    with pytest.raises(MotionError):
        await ctl.write_setting(100, "80")


async def test_tension_modes(fake_serial):
    c = MarlinController(make_machine(tension={"mode": "axis", "axis": {"letter": "E", "pull_mm": 3, "release_mm": 0, "feed": 100}}))
    assert c.tension_lines(True) == ["G1 E3 F100"] and c.tension_lines(False) == ["G1 E0 F100"]
    c2 = MarlinController(make_machine(tension={"mode": "spindle_pwm"}))
    with pytest.raises(MotionError):
        c2.tension_lines(True)

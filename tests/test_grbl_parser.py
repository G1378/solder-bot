import pytest

from desolder_station.motion import gcode
from desolder_station.motion.grbl import (GRBL_ALARMS, GRBL_ERRORS, alarm_text, error_text, parse_setting,
                                          parse_status, settings_warnings)


def test_status_mpos_full():
    s = parse_status("<Idle|MPos:1.000,2.500,-3.000|FS:0,0|WCO:10,20,30>")
    assert s["state"] == "idle" and s["mpos"] == {"x": 1.0, "y": 2.5, "z": -3.0}
    assert s["wco"]["z"] == 30 and s["feed"] == 0


def test_status_run_wpos_buffer():
    s = parse_status("<Run|WPos:0.000,1.000,2.000|Bf:15,127|FS:500,0|Pn:XZ>")
    assert s["state"] == "run" and s["wpos"]["y"] == 1.0 and s["buffer"] == {"planner": 15, "rx": 127}
    assert s["feed"] == 500 and s["pins"] == "XZ"


def test_status_substate_and_alarm():
    assert parse_status("<Hold:0|MPos:0,0,0>")["state"] == "hold"
    assert parse_status("<Alarm|MPos:0,0,0|FS:0,0>")["state"] == "alarm"
    assert parse_status("<Door:1|MPos:0,0,0>")["substate"] == "1"


def test_not_a_status():
    assert parse_status("ok") is None
    assert parse_status("error:9") is None


def test_error_alarm_tables():
    assert 9 in GRBL_ERRORS and 15 in GRBL_ERRORS and 1 in GRBL_ALARMS and 9 in GRBL_ALARMS
    assert "locked out" in error_text(9)
    assert "Unknown" in error_text(999)
    assert "Hard limit" in alarm_text(1)
    assert all(GRBL_ERRORS[k] for k in GRBL_ERRORS)


def test_settings_parse_and_warnings():
    assert parse_setting("$22=1") == (22, "1")
    assert parse_setting("ok") is None
    w = settings_warnings({22: "0", 20: "0", 13: "1"}, homing_enabled=True)
    assert len(w) == 3
    assert settings_warnings({22: "1", 20: "1", 13: "0"}, True) == []


def test_gcode_builders():
    assert gcode.move_abs(x=10, y=20.5, z=3, feed=1500) == "G53 G1 X10 Y20.5 Z3 F1500"
    assert gcode.move_abs(z=60, rapid=True) == "G53 G0 Z60"
    assert gcode.jog("x", -0.05, 300) == "$J=G91 G21 X-0.05 F300"
    assert gcode.dwell(2.5) == "G4 P2.5"
    assert gcode.spindle(0) == "M5" and gcode.spindle(600) == "M3 S600"
    assert gcode.axis_move("a", 3, 100) == "G90 G1 A3 F100"
    assert gcode.fmt(-0.0001) == "0"
    with pytest.raises(ValueError):
        gcode.move_abs(feed=100)
    with pytest.raises(ValueError):
        gcode.move_abs(x=1)
    with pytest.raises(ValueError):
        gcode.jog("q", 1, 100)


def test_circle_points_closed():
    pts = gcode.circle_points(10, 10, 0.25, 16)
    assert len(pts) == 16 and abs(pts[-1][0] - 10.25) < 1e-9 and abs(pts[-1][1] - 10) < 1e-9


class _P:
    def __init__(self, dev, desc, hwid=""):
        self.device, self.description, self.hwid = dev, desc, hwid


def _ports(monkeypatch, plist, windows):
    import serial.tools.list_ports as lp
    from desolder_station.motion import grbl
    monkeypatch.setattr(lp, "comports", lambda: plist)
    monkeypatch.setattr(grbl, "_is_windows", lambda: windows)
    return grbl


def test_resolve_port_explicit_and_auto(monkeypatch):
    g = _ports(monkeypatch, [_P("COM3", "Intel Serial over LAN"), _P("COM4", "USB-SERIAL CH340 (COM4)")], True)
    assert g.resolve_port("COM7") == "COM7"
    assert g.resolve_port("auto") == "COM4"
    assert g.resolve_port("/dev/ttyUSB0") == "COM4"  # Linux name on Windows -> auto-detect


def test_resolve_port_ignores_builtin_com1_when_board_is_unplugged(monkeypatch):
    from desolder_station.motion.base import MotionError
    g = _ports(monkeypatch, [_P("COM1", "Communications Port (COM1)", "ACPI\\PNP0501\\0")], True)
    with pytest.raises(MotionError, match="No USB serial port"):
        g.resolve_port("auto")


def test_resolve_port_errors(monkeypatch):
    from desolder_station.motion.base import MotionError
    g = _ports(monkeypatch, [], True)
    with pytest.raises(MotionError, match="No USB serial port"):
        g.resolve_port("auto")
    g = _ports(monkeypatch, [_P("COM3", "USB Serial Device"), _P("COM4", "Arduino Uno")], True)
    with pytest.raises(MotionError, match="Several"):
        g.resolve_port("")
    g = _ports(monkeypatch, [_P("/dev/ttyACM0", "Arduino Uno")], False)
    assert g.resolve_port("COM4") == "/dev/ttyACM0"

import pytest
from pathlib import Path

from desolder_station.config.loader import parse_yaml_text
from desolder_station.config.schema import MachineConfig
from desolder_station.engine.safety import IronIdleWatchdog, MoveContext, SafetyError, SafetyGuard

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def guard():
    return SafetyGuard(MachineConfig.model_validate(parse_yaml_text((ROOT / "config/machine.yaml").read_text())))


def test_xy_travel_below_safe_z_refused(guard):
    with pytest.raises(SafetyError, match="below safe Z"):
        guard.check_move((10, 10, 30), {"x": 50})
    guard.check_move((10, 10, 60), {"x": 50, "y": 50})


def test_xy_within_exempt_radius_allowed(guard):
    ctx = MoveContext(exempt_xy=(100, 100, 1.0))
    guard.check_move((100, 100, 14), {"x": 100.25}, ctx)
    with pytest.raises(SafetyError):
        guard.check_move((100, 100, 14), {"x": 105}, ctx)


def test_axis_limits(guard):
    with pytest.raises(SafetyError, match="outside the axis limits"):
        guard.check_move((10, 10, 60), {"x": 300})
    with pytest.raises(SafetyError):
        guard.check_move((10, 10, 60), {"z": -1})


def test_never_below_contact_minus_press(guard):
    ctx = MoveContext(contact_z=12.0)
    guard.check_move((10, 10, 20), {"z": 11.3}, ctx)
    with pytest.raises(SafetyError, match="below contact"):
        guard.check_move((10, 10, 20), {"z": 11.1}, ctx)


def test_dwell_clamped(guard):
    assert guard.clamp_dwell(999) == 30 and guard.clamp_dwell(2) == 2 and guard.clamp_dwell(-1) == 0


def test_jog_clamped_and_limited(guard):
    assert guard.check_jog("x", 50, 0.1, (10, 10, 60)) == pytest.approx(0.1)
    assert guard.check_jog("x", -50, 5, (10, 10, 60)) == -5
    with pytest.raises(SafetyError):
        guard.check_jog("x", -1, 1, (0.5, 10, 60))
    with pytest.raises(SafetyError):
        guard.check_jog("x", 1, 0.123, (10, 10, 60))  # not a configured step
    with pytest.raises(SafetyError, match="below safe Z"):
        guard.check_jog("x", 5, 5, (10, 10, 20))
    assert guard.check_jog("x", 1, 1, (10, 10, 20)) == 1  # small XY jog allowed low
    assert guard.check_jog("z", -10, 10, (10, 10, 60)) == -10


def test_iron_idle_watchdog(guard):
    w = IronIdleWatchdog(guard.machine)
    w.activity(0)
    assert w.tick(10, True) is None
    assert w.tick(301, True) == "warn"
    assert w.tick(400, True) == "warning"
    assert w.tick(901, True) == "off"
    assert w.tick(902, False) is None

"""Machine-level calibration: known-position gating, saved travel limits, steps/mm check."""
import pytest
from fastapi.testclient import TestClient

from desolder_station.engine.calibration import CalibrationStore, suggest_steps_per_mm
from desolder_station.main import create_app


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def home(client):
    assert client.post("/api/motion/unlock").status_code == 200
    assert client.post("/api/motion/home").status_code == 200


def test_not_ready_until_homed_and_limit_refused(client):
    st = client.get("/api/calibration/machine/status").json()
    assert not st["ready"] and any("homed" in r.lower() or "alarm" in r.lower() for r in st["reasons"])
    r = client.post("/api/calibration/machine/limit", json={"axis": "x"})
    assert r.status_code == 409
    home(client)
    st = client.get("/api/calibration/machine/status").json()
    assert st["ready"] and st["homed"]


def test_record_limit_applies_everywhere_and_can_be_undone(client, settings):
    home(client)
    assert client.post("/api/calibration/machine/measure-move", json={"axis": "x", "distance": 200}).status_code == 200
    r = client.post("/api/calibration/machine/limit", json={"axis": "x"})
    assert r.status_code == 200 and r.json()["status"]["calibrated"] == {"x": 200.0}
    snap = client.get("/api/state").json()
    assert snap["limits"]["x"]["max"] == 200.0 and snap["limits"]["y"]["max"] == 220 and snap["calibrated_limits"] == {"x": 200.0}
    # the safety guard now refuses a move past the calibrated limit, even though machine.yaml allows it
    r = client.post("/api/motion/goto", json={"x": 210, "y": 0, "z": 60})
    assert r.status_code == 422 and "outside the axis limits" in r.json()["detail"]["message"]
    # it is saved to disk
    assert CalibrationStore(settings.calibration_path).machine_limits() == {"x": 200.0}
    # shows in history and can be undone
    assert any("X max travel" in e["summary"] for e in client.get("/api/calibration/history").json()["history"])
    assert client.post("/api/calibration/undo").status_code == 200
    assert client.get("/api/state").json()["limits"]["x"]["max"] == 220


def test_limit_validation_and_clear(client):
    home(client)
    assert client.post("/api/calibration/machine/limit", json={"axis": "y", "value": 2}).status_code == 422     # too close to min
    assert client.post("/api/calibration/machine/limit", json={"axis": "y", "value": 500}).status_code == 422   # past machine.yaml
    assert client.post("/api/calibration/machine/limit", json={"axis": "y", "value": 150}).status_code == 200
    assert client.post("/api/calibration/machine/limit", json={"axis": "z", "value": 80}).status_code == 200
    s = client.post("/api/calibration/machine/limit/clear", json={"axis": "y"}).json()["status"]
    assert s["calibrated"] == {"z": 80.0}
    s = client.post("/api/calibration/machine/limit/clear", json={}).json()["status"]
    assert s["calibrated"] == {}


def test_jog_respects_calibrated_limit(client):
    home(client)
    assert client.post("/api/calibration/machine/limit", json={"axis": "x", "value": 30}).status_code == 200
    for _ in range(2):  # the simulator homes with Z at the top, so XY jogs are allowed
        assert client.post("/api/motion/jog", json={"axis": "x", "distance": 10, "step": 10}).status_code == 200
    r = client.post("/api/motion/jog", json={"axis": "x", "distance": 10, "step": 10})  # lands on 30 == limit
    assert r.status_code == 200
    r = client.post("/api/motion/jog", json={"axis": "x", "distance": 10, "step": 10})
    assert r.status_code == 422 and "range" in r.json()["detail"]["message"]


def test_steps_check_math_and_endpoint(client):
    r = suggest_steps_per_mm(80.0, 100.0, 98.0)
    assert r["new"] == pytest.approx(81.633, abs=1e-3) and r["error_mm"] == -2.0 and r["error_pct"] == -2.0
    with pytest.raises(ValueError):
        suggest_steps_per_mm(80, 0, 98)
    j = client.post("/api/calibration/machine/steps-check",
                    json={"axis": "x", "commanded": 100, "measured": 100.5, "current_steps_per_mm": 80.3}).json()
    assert j["new"] == pytest.approx(79.9, abs=0.01) and j["temporary_gcode"].startswith("M92 X")
    assert client.post("/api/calibration/machine/steps-check",
                       json={"axis": "x", "commanded": 100, "measured": 0, "current_steps_per_mm": 80}).status_code == 422


def test_measure_move_needs_homing_and_safe_z(client):
    assert client.post("/api/calibration/machine/measure-move", json={"axis": "x", "distance": 10}).status_code == 409
    home(client)
    assert client.post("/api/calibration/machine/measure-move", json={"axis": "z", "distance": -50}).status_code == 200
    r = client.post("/api/calibration/machine/measure-move", json={"axis": "x", "distance": 10})  # z 50 < safe z 60
    assert r.status_code == 422 and "safe Z" in r.json()["detail"]["message"]

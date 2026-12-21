import time

import pytest
from fastapi.testclient import TestClient

from desolder_station.main import create_app


@pytest.fixture
def client(settings):
    app = create_app(settings)
    with TestClient(app) as c:
        yield c


def wait_job(client, states=("done", "aborted", "error"), timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get("/api/jobs/current").json()
        if j["state"] in states:
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_state_and_index(client):
    s = client.get("/api/state").json()
    assert s["driver"] == "simulator" and s["demo"] and s["jog_steps_mm"][0] == 0.01
    assert client.get("/").status_code == 200
    assert "/api/state" in client.get("/openapi.json").json()["paths"]


def test_models_crud_and_validation(client):
    ms = client.get("/api/models").json()["models"]
    assert {m["id"] for m in ms} >= {"sony_wh-ch720n", "sony_wh-ch520"}
    r = client.post("/api/models", json={"id": "new_one", "name": "New"})
    assert r.status_code == 201
    assert client.post("/api/models", json={"id": "new_one", "name": "New"}).status_code == 422
    assert client.post("/api/models/new_one/duplicate", json={"new_id": "new_two"}).status_code == 201
    got = client.get("/api/models/new_one").json()
    assert "yaml" in got and got["model"]["pads"][0]["id"] == "PAD_1"
    bad = client.post("/api/models/validate", json={"yaml": "id: x\nname: y\n"}).json()
    assert not bad["ok"] and bad["errors"]
    r = client.put("/api/models/new_one", json={"yaml": "id: new_one\nname: y\n"})
    assert r.status_code == 422 and r.json()["detail"]["errors"]
    assert client.delete("/api/models/new_one").status_code == 200
    assert client.get("/api/models/new_one").status_code == 404


def test_motion_flow_and_calibration(client):
    assert client.post("/api/motion/jog", json={"axis": "x", "distance": 1, "step": 1}).status_code in (200, 409)
    assert client.post("/api/motion/unlock").status_code == 200
    assert client.post("/api/motion/home").status_code == 200
    assert client.post("/api/motion/jog", json={"axis": "x", "distance": 100, "step": 0.1}).status_code == 200
    r = client.post("/api/motion/goto", json={"model_id": "sony_wh-ch720n", "pad_id": "BAT_POS", "level": "approach"})
    assert r.status_code == 200, r.text
    st = client.get("/api/state").json()["machine"]["mpos"]
    assert st["x"] == pytest.approx(112.4, abs=1e-3) and st["z"] == pytest.approx(14.0, abs=1e-3)
    t = client.post("/api/calibration/sony_wh-ch720n/teach", json={"kind": "pad", "pad_id": "BAT_POS"}).json()
    assert t["before"]["x"] == pytest.approx(112.4)
    assert client.post("/api/calibration/sony_wh-ch720n/teach", json={"kind": "contact_z", "scope": "pad", "pad_id": "BAT_POS"}).status_code == 200
    assert client.get("/api/calibration/sony_wh-ch720n").json()["history"]
    assert client.post("/api/calibration/undo").status_code == 200
    assert client.post("/api/calibration/undo").status_code == 200
    assert client.post("/api/calibration/undo").status_code in (200, 409)


def test_goto_requires_home(client):
    client.post("/api/motion/unlock")
    r = client.post("/api/motion/goto", json={"x": 20})
    assert r.status_code == 409 and "homed" in r.json()["detail"]["message"]


def test_job_plan_start_and_runs_log(client):
    client.post("/api/motion/unlock")
    client.post("/api/motion/home")
    p = client.post("/api/jobs/plan", json={"model_id": "sony_wh-ch720n", "mode": "dry_run"}).json()
    assert p["steps"] and len(p["checklist"]) == 2
    r = client.post("/api/jobs/start", json={"model_id": "sony_wh-ch720n", "mode": "auto", "checklist": []})
    assert r.status_code == 409 and "checklist" in r.json()["detail"]["message"]
    r = client.post("/api/jobs/start", json={"model_id": "sony_wh-ch720n", "mode": "dry_run", "checklist": ["template", "clear"]})
    assert r.status_code == 201
    assert wait_job(client)["state"] == "done"
    runs = client.get("/api/runs").json()["runs"]
    rid = runs[0]["id"]
    assert client.get(f"/api/runs/{rid}").json()["steps"]
    csv = client.get(f"/api/runs/{rid}/export.csv")
    assert csv.status_code == 200 and "step_type" in csv.text
    assert client.get("/api/events").json()["events"]


def test_estop_endpoint(client):
    assert client.post("/api/motion/stop").status_code == 200
    assert client.get("/api/state").json()["jog_locked"] is True
    r = client.post("/api/motion/jog", json={"axis": "x", "distance": 1, "step": 1})
    assert r.status_code == 423


def test_console_and_raw(client):
    client.post("/api/motion/unlock")
    assert client.post("/api/console", json={"line": "$$"}).json()["lines"]


def test_machine_get_put_validation(client):
    m = client.get("/api/machine").json()
    r = client.put("/api/machine", json={"yaml": m["yaml"]})
    assert r.status_code == 200
    r = client.put("/api/machine", json={"yaml": m["yaml"].replace("safe_z: 60", "safe_z: 600")})
    assert r.status_code == 422 and "safe_z" in str(r.json())


def test_auth_token(settings):
    settings.token = "secret"
    with TestClient(create_app(settings)) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"Authorization": "Bearer secret"}).status_code == 200
        assert c.get("/api/state?token=secret").status_code == 200
        with pytest.raises(Exception):
            with c.websocket_connect("/ws?token=wrong"):
                pass
        with c.websocket_connect("/ws?token=secret") as ws:
            assert ws.receive_json()["type"] == "snapshot"


def test_websocket_snapshot_and_events(client):
    with client.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "snapshot"
        client.post("/api/motion/unlock")
        got = {ws.receive_json()["type"], ws.receive_json()["type"]}  # log + snapshot are emitted by unlock
        assert got <= {"state", "snapshot", "log", "position"} and "log" in got


def test_camera_absent_is_503(client):
    assert client.get("/camera/snapshot").status_code == 503


def test_drill_endpoints(client):
    client.post("/api/motion/unlock")
    assert client.post("/api/drill/start", json={"duration_s": 1}).status_code == 409  # disabled
    m = client.get("/api/machine").json()["yaml"].replace("drill:                    # drill driven by the spare filament-pusher (extruder) motor\n  enabled: false", "drill:\n  enabled: true")
    assert client.put("/api/machine", json={"yaml": m}).status_code == 200
    r = client.post("/api/drill/start", json={"speed_pct": 40, "duration_s": 2})
    assert r.status_code == 200 and r.json()["speed_pct"] == 40
    assert client.get("/api/state").json()["machine"]["drill_on"] is True
    assert client.post("/api/drill/stop").status_code == 200
    assert client.get("/api/state").json()["drill"]["enabled"] is True


def test_local_settings_override_and_build_info(client, settings):
    st = client.get("/api/state").json()
    assert st["build"]["version"] and "package_path" in st["build"] and st["connection"]["port"]
    assert st["drill"]["enabled"] is False
    r = client.post("/api/local-settings", json={"drill_enabled": True, "port": "COM4"})
    assert r.status_code == 200
    st = client.get("/api/state").json()
    assert st["drill"]["enabled"] is True and st["connection"]["port"] == "COM4" and st["connection"]["overridden"]
    assert (settings.data_dir / "local.json").exists()
    # survives a config reload / re-extracted machine.yaml
    mc = client.get("/api/machine").json()["yaml"]
    assert client.put("/api/machine", json={"yaml": mc}).status_code == 200
    st = client.get("/api/state").json()
    assert st["connection"]["port"] == "COM4" and st["drill"]["enabled"] is True

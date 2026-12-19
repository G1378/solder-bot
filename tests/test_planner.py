import pytest
from pathlib import Path

from desolder_station.config.loader import parse_yaml_text
from desolder_station.config.schema import MachineConfig, ModelConfig
from desolder_station.engine.calibration import ModelCalibration, PadOffset
from desolder_station.engine.planner import PlanError, StepType, plan

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def machine():
    return MachineConfig.model_validate(parse_yaml_text((ROOT / "config/machine.yaml").read_text()))


@pytest.fixture
def model():
    return ModelConfig.model_validate(parse_yaml_text((ROOT / "config/models/sony_wh-ch720n.yaml").read_text()))


def types(p):
    return [s.type for s in p.steps]


def test_auto_plan_structure(model, machine):
    p = plan(model, machine, mode="auto")
    t = types(p)
    assert t[0] == StepType.HOME and t[-1] == StepType.PARK
    assert t.count(StepType.CONTACT) == 6 and t.count(StepType.RETRACT) == 6
    assert t.count(StepType.TENSION_PULL) == t.count(StepType.TENSION_RELEASE) == 4  # 4 pads with tension
    assert t.count(StepType.CLEAN_TIP) == 1  # after pad 4 of 6
    assert [s.index for s in p.steps] == list(range(len(p.steps)))
    assert p.total_est_s > 0


def test_positions_use_origin_and_calibration(model, machine):
    p = plan(model, machine, mode="auto", pad_ids=["BAT_POS"])
    mv = next(s for s in p.steps if s.type == StepType.MOVE_XY)
    assert mv.params["x"] == pytest.approx(100 + 12.40) and mv.params["y"] == pytest.approx(80 + 31.15)
    cal = ModelCalibration(pad_offsets={"BAT_POS": PadOffset(0.2, -0.1, 0.05)}, contact_z=13.0)
    p2 = plan(model, machine, cal, pad_ids=["BAT_POS"])
    mv2 = next(s for s in p2.steps if s.type == StepType.MOVE_XY)
    assert mv2.params["x"] == pytest.approx(112.6) and mv2.params["y"] == pytest.approx(111.05)
    c = next(s for s in p2.steps if s.type == StepType.CONTACT)
    assert c.params["contact_z"] == pytest.approx(13.05) and c.params["z"] == pytest.approx(13.05 - 0.1)


def test_descent_order_and_pull_inside_dwell(model, machine):
    p = plan(model, machine, pad_ids=["BAT_POS"])
    t = types(p)
    i = t.index(StepType.CONTACT)
    assert t[i + 1:i + 5] == [StepType.DWELL, StepType.TENSION_PULL, StepType.DWELL, StepType.RETRACT]
    dw = [s for s in p.steps if s.type == StepType.DWELL]
    assert dw[0].params["seconds"] == 2.5 and dw[1].params["seconds"] == pytest.approx(1.5)
    assert t[i + 5] == StepType.TENSION_RELEASE


def test_dry_run_never_contacts(model, machine):
    p = plan(model, machine, mode="dry_run")
    t = types(p)
    for bad in (StepType.CONTACT, StepType.DESCEND, StepType.OUTPUT_ON, StepType.TENSION_PULL):
        assert bad not in t
    assert t.count(StepType.MOVE_XY) == 6


def test_step_mode_confirms_each_pad(model, machine):
    assert types(plan(model, machine, mode="step")).count(StepType.PAUSE) == 6


def test_both_action_has_mandatory_pause_and_two_phases(machine):
    m = ModelConfig.model_validate(parse_yaml_text((ROOT / "config/models/sony_wh-ch520.yaml").read_text()))
    p = plan(m, machine, mode="single", pad_ids=["MIC"])
    t = types(p)
    assert t.count(StepType.CONTACT) == 2 and t.count(StepType.PAUSE) == 1
    assert [s.phase for s in p.steps if s.type == StepType.CONTACT] == ["desolder", "resolder"]


def test_resolder_holds_wire_then_releases_after_retract(model, machine):
    model.pads[0].action = "resolder"
    p = plan(model, machine, pad_ids=["BAT_POS"])
    t = types(p)
    assert t.index(StepType.TENSION_PULL) < t.index(StepType.CONTACT)
    assert t.index(StepType.RETRACT) < t.index(StepType.TENSION_RELEASE)


def test_outputs_added_when_enabled(model, machine):
    machine.outputs["iron_power"].enabled = True
    t = types(plan(model, machine, mode="auto"))
    assert StepType.OUTPUT_ON in t and t[-1] == StepType.OUTPUT_OFF


def test_dwell_clamped_with_warning(model, machine):
    model.pads[0].dwell_s = 100
    model.pads[0].pull_delay_s = 1
    p = plan(model, machine, pad_ids=["BAT_POS"])
    assert any("clamped" in w for w in p.warnings)
    assert sum(s.params["seconds"] for s in p.steps if s.type == StepType.DWELL) <= 30 + 1e-9


def test_errors(model, machine):
    with pytest.raises(PlanError):
        plan(model, machine, mode="single")
    with pytest.raises(PlanError):
        plan(model, machine, pad_ids=["NOPE"])
    with pytest.raises(PlanError):
        plan(model, machine, mode="bogus")
    model.template.origin.x = 500
    with pytest.raises(PlanError):
        plan(model, machine)


def test_planner_is_pure(model, machine):
    a, b = plan(model, machine).to_dict(), plan(model, machine).to_dict()
    assert a == b

import copy
from pathlib import Path

import pytest
import yaml

from desolder_station.config.loader import ConfigError, ConfigStore, parse_yaml_text
from desolder_station.config.schema import MachineConfig, ModelConfig, validate_model_for_machine

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    return parse_yaml_text((ROOT / "config" / name).read_text())


def test_machine_yaml_valid_and_on_off_are_strings():
    m = MachineConfig.model_validate(load("machine.yaml"))
    assert m.outputs["iron_power"].on == "M42 P3 S255" and m.outputs["fume_fan"].off == "M107"


@pytest.mark.parametrize("f", ["models/sony_wh-ch720n.yaml", "models/sony_wh-ch520.yaml", "models/_example_template.yaml"])
def test_model_files_valid(f):
    m = ModelConfig.model_validate(load(f))
    assert m.pads


def test_duplicate_pad_ids_rejected():
    d = load("models/sony_wh-ch720n.yaml")
    d["pads"].append(copy.deepcopy(d["pads"][0]))
    with pytest.raises(Exception, match="duplicate pad ids"):
        ModelConfig.model_validate(d)


def test_sequence_unknown_pad_rejected():
    d = load("models/sony_wh-ch720n.yaml")
    d["sequence"] = ["NOPE"]
    with pytest.raises(Exception, match="unknown pads"):
        ModelConfig.model_validate(d)


def test_pull_delay_must_not_exceed_dwell():
    d = load("models/sony_wh-ch720n.yaml")
    d["pads"][0]["pull_delay_s"] = 99
    with pytest.raises(Exception, match="pull_delay_s"):
        ModelConfig.model_validate(d)


def test_unknown_field_rejected():
    d = load("models/sony_wh-ch720n.yaml")
    d["pads"][0]["bogus"] = 1
    with pytest.raises(Exception):
        ModelConfig.model_validate(d)


def test_pads_outside_machine_limits_detected():
    machine = MachineConfig.model_validate(load("machine.yaml"))
    model = ModelConfig.model_validate(load("models/sony_wh-ch720n.yaml"))
    assert validate_model_for_machine(model, machine) == []
    model.template.origin.x = 215.0
    errs = validate_model_for_machine(model, machine)
    assert any("outside machine range" in e for e in errs)


def test_pad_order_sequence_first():
    m = ModelConfig.model_validate(load("models/sony_wh-ch520.yaml"))
    m.sequence = ["MIC"]
    assert m.pad_order()[0].id == "MIC"


def test_machine_cross_validation():
    d = load("machine.yaml")
    d["motion"]["safe_z"] = 500
    with pytest.raises(Exception, match="safe_z"):
        MachineConfig.model_validate(d)


def test_atomic_save_keeps_backup_and_comments(tmp_path):
    import shutil
    shutil.copytree(ROOT / "config", tmp_path / "config")
    store = ConfigStore(tmp_path / "config")
    data = store.models["sony_wh-ch720n"].model_dump(mode="json", exclude_none=True)
    data["notes"] = "changed"
    store.save_model(data=data, expected_id="sony_wh-ch720n")
    p = tmp_path / "config/models/sony_wh-ch720n.yaml"
    assert p.with_name(p.name + ".bak").exists()
    assert "PLACEHOLDER" in p.read_text()  # header comment preserved
    assert yaml.safe_load(p.read_text())["notes"] == "changed"


def test_invalid_save_leaves_file_untouched(tmp_path):
    import shutil
    shutil.copytree(ROOT / "config", tmp_path / "config")
    store = ConfigStore(tmp_path / "config")
    p = tmp_path / "config/models/sony_wh-ch720n.yaml"
    before = p.read_text()
    with pytest.raises(ConfigError):
        store.save_model(text="id: sony_wh-ch720n\nname: x\n")
    assert p.read_text() == before


def test_hot_reload(tmp_path):
    import shutil, time, os
    shutil.copytree(ROOT / "config", tmp_path / "config")
    store = ConfigStore(tmp_path / "config")
    p = tmp_path / "config/models/sony_wh-ch720n.yaml"
    p.write_text(p.read_text().replace("Sony WH-CH720N", "Renamed"))
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert store.reload_if_changed()
    assert store.models["sony_wh-ch720n"].name == "Renamed"

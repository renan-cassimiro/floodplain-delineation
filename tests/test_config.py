import copy
from pathlib import Path

import pytest
import yaml

from floodplain_delineation.config import PROJECT_ROOT, load_config, parse_config
from floodplain_delineation.common.exceptions import ConfigError


def test_valid_config_loads_and_applies_documented_defaults(base_cfg, tmp_path):
    del base_cfg["execution"]
    cfg = parse_config(base_cfg)
    assert cfg.project_name == "potential_floodplain_delineation"
    assert cfg.processing.conditioning_method == "breach"
    assert cfg.outputs.intermediates == "intermediate" and cfg.indices == ("hand",)
    assert cfg.execution.overwrite is False
    assert cfg.inputs.dem.is_absolute()
    assert cfg.to_dict()["processing"]["hand"]["threshold"] == 3.0


def test_load_from_yaml_file_records_hash(base_cfg, tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text(yaml.safe_dump(base_cfg))
    cfg = load_config(f)
    assert len(cfg.source_sha256) == 64


def test_invalid_yaml_syntax(tmp_path):
    f = tmp_path / "bad.yaml"
    f.write_text("inputs: [unclosed\n  x: : :")
    with pytest.raises(ConfigError, match="Invalid YAML"):
        load_config(f)


def test_empty_and_missing_file(tmp_path):
    f = tmp_path / "empty.yaml"
    f.write_text("")
    with pytest.raises(ConfigError, match="empty"):
        load_config(f)
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


@pytest.mark.parametrize(
    "path",
    [
        "inputs.dem", "inputs.pilot_area", "inputs.vertical_units", "processing.buffer_distance",
        "processing.conditioning", "processing.flow", "processing.drainage.threshold_type",
        "processing.drainage.threshold_value", "processing.hand.threshold", "outputs.directory", "indices",
    ],
)
def test_missing_required_parameter_is_rejected(base_cfg, path):
    cfg = copy.deepcopy(base_cfg)
    node = cfg
    *parents, leaf = path.split(".")
    for p in parents:
        node = node[p]
    del node[leaf]
    with pytest.raises(ConfigError, match="Missing required"):
        parse_config(cfg)


def test_missing_required_top_level_section(base_cfg):
    del base_cfg["processing"]
    with pytest.raises(ConfigError, match="Missing required"):
        parse_config(base_cfg)


@pytest.mark.parametrize(
    "dotted, value",
    [
        ("processing.conditioning.method", "magic"),
        ("processing.flow.algorithm", "dinf"),
        ("processing.drainage.threshold_type", "percent"),
        ("processing.drainage.threshold_value", -1),
        ("processing.drainage.threshold_value", 0),
        ("processing.drainage.threshold_value", 12.5),   # cells must be whole
        ("processing.hand.threshold", -0.1),
        ("processing.buffer_distance", -10),
        ("processing.buffer_units", "furlongs"),
        ("processing.hand.threshold", True),              # bool is not a number
        ("processing.hand.threshold", "5"),
        ("processing.hand.threshold", float("nan")),
        ("inputs.vertical_units", "parsecs"),
        ("execution.overwrite", "yes"),
    ],
)
def test_invalid_values_are_rejected(base_cfg, dotted, value):
    node = base_cfg
    *parents, leaf = dotted.split(".")
    for p in parents:
        node = node[p]
    node[leaf] = value
    with pytest.raises(ConfigError):
        parse_config(base_cfg)


def test_area_threshold_may_be_fractional(base_cfg):
    base_cfg["processing"]["drainage"] = {"threshold_type": "area_km2", "threshold_value": 2.5}
    assert parse_config(base_cfg).processing.drainage_threshold_value == 2.5


def test_unknown_keys_rejected_at_any_level(base_cfg):
    base_cfg["processing"]["hand"]["thresh"] = 4
    with pytest.raises(ConfigError, match="Unknown parameter"):
        parse_config(base_cfg)
    base_cfg["processing"]["hand"].pop("thresh")
    base_cfg["extra"] = 1
    with pytest.raises(ConfigError, match="Unknown parameter"):
        parse_config(base_cfg)


@pytest.mark.parametrize("value", ["../escape", "hand", "rem", "REM/x", "."])
def test_intermediates_folder_must_be_relative_and_not_reserved(base_cfg, value):
    base_cfg["outputs"]["intermediates"] = value
    with pytest.raises(ConfigError):
        parse_config(base_cfg)


@pytest.mark.parametrize("key", ["final", "rem", "save_hand"])
def test_removed_output_parameters_are_rejected(base_cfg, key):
    base_cfg["outputs"][key] = "x"
    with pytest.raises(ConfigError, match="Unknown parameter"):
        parse_config(base_cfg)


def test_section_must_be_mapping(base_cfg):
    base_cfg["inputs"] = ["dem.tif"]
    with pytest.raises(ConfigError, match="mapping"):
        parse_config(base_cfg)


# ------------------------------- execution options for large runs / resume -------------------------------
def test_execution_defaults(base_cfg):
    del base_cfg["execution"]
    ex = parse_config(base_cfg).execution
    assert (ex.overwrite, ex.resume, ex.verbose, ex.whitebox_executable, ex.whitebox_version) == (False, False, True, None, None)


@pytest.mark.parametrize("key, value", [("resume", "yes"), ("whitebox_version", 2.4), ("max_procs", 4)])
def test_execution_rejects_bad_or_removed_options(base_cfg, key, value):
    base_cfg["execution"][key] = value
    with pytest.raises(ConfigError):
        parse_config(base_cfg)


def test_overwrite_and_resume_are_mutually_exclusive(base_cfg):
    base_cfg["execution"].update({"overwrite": True, "resume": True})
    with pytest.raises(ConfigError, match="cannot both be true"):
        parse_config(base_cfg)


def test_pilot_area_is_optional_and_path_typed(base_cfg):
    cfg = parse_config(base_cfg)
    assert isinstance(cfg.inputs.pilot_area, Path)
    base_cfg["inputs"]["pilot_area"] = None
    cfg = parse_config(base_cfg)
    assert cfg.inputs.pilot_area is None and cfg.to_dict()["inputs"]["pilot_area"] is None


# ------------------------------------------------ index selection ----------------------------------------------
@pytest.mark.parametrize("value", [[], ["twi"], "hand", ["hand", "hand"], None])
def test_invalid_index_selection(base_cfg, value):
    base_cfg["indices"] = value
    with pytest.raises(ConfigError):
        parse_config(base_cfg)


def test_index_sections_are_required_only_when_selected(base_cfg):
    del base_cfg["processing"]["hand"]
    base_cfg["indices"] = ["rem"]
    with pytest.raises(ConfigError, match="processing.rem"):
        parse_config(base_cfg)
    base_cfg["processing"]["rem"] = {"sampling_interval_pixels": 4}
    cfg = parse_config(base_cfg)
    assert cfg.processing.hand_threshold is None and cfg.processing.rem.idw_power == 2.0
    assert "hand" not in cfg.to_dict()["processing"]


@pytest.mark.parametrize("indices", [["hand"], ["rem"], ["rem", "hand"]])
def test_effective_configuration_can_be_loaded_again(base_cfg, tmp_path, indices):
    base_cfg["indices"] = indices
    base_cfg["processing"]["rem"] = {"sampling_interval_pixels": 4}
    base_cfg["processing"]["conditioning"] = {"method": "breach_least_cost", "breach_least_cost": {"max_distance_cells": 9}}
    first = parse_config(base_cfg).to_dict()
    f = tmp_path / "effective.yaml"
    f.write_text(yaml.safe_dump(first))
    assert load_config(f).to_dict() == first


def test_relative_paths_are_resolved_against_the_project_root(base_cfg, tmp_path, monkeypatch):
    base_cfg["inputs"]["dem"] = "data/input/dem.tif"
    monkeypatch.chdir(tmp_path)
    assert parse_config(base_cfg).inputs.dem == PROJECT_ROOT / "data" / "input" / "dem.tif"


@pytest.mark.parametrize("name", ["example.yaml", "amazon_basin.yaml", "synthetic.yaml"])
def test_shipped_configurations_are_valid(name):
    assert load_config(f"config/{name}").indices == ("hand", "rem")

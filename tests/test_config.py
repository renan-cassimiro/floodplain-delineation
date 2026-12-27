"""Configuration: required/optional parameters, indices and conditional sections, removed keys, path resolution."""

import copy
from pathlib import Path

import pytest
import yaml

from src.configuration import config as config_module
from src.configuration.config import (
    DEFAULT_PROCESSING_CRS, PROJECT_ROOT, load_config, parse_config,
)
from src.exceptions import ConfigError


def with_rem(cfg, **rem):
    cfg["indices"] = ["hand", "rem"]
    cfg["processing"]["rem"] = {"sampling_interval_pixels": 10, **rem}
    return cfg


def dig(cfg, dotted):
    *parents, leaf = dotted.split(".")
    node = cfg
    for p in parents:
        node = node[p]
    return node, leaf


# ------------------------------------------------------------------------------ defaults / loading
def test_valid_config_loads_and_applies_documented_defaults(base_cfg):
    del base_cfg["execution"]
    del base_cfg["processing"]["crs"]                 # the fixtures set the CRS explicitly; here the default applies
    cfg = parse_config(base_cfg)
    assert cfg.project_name == "potential_floodplain_delineation" and cfg.indices == ("hand",)
    assert cfg.processing.conditioning_method == "breach" and cfg.processing.crs == DEFAULT_PROCESSING_CRS == "ESRI:102033"
    assert cfg.processing.target_resolution is None and cfg.processing.dem_resampling == "bilinear"
    assert cfg.outputs.intermediates == "intermediate"
    assert (cfg.execution.overwrite, cfg.execution.resume, cfg.execution.verbose) == (False, False, True)
    assert cfg.inputs.dem.is_absolute() and cfg.to_dict()["processing"]["hand"]["threshold"] == 3.0


def test_load_from_yaml_file_records_hash(base_cfg, tmp_path):
    f = tmp_path / "c.yaml"
    f.write_text(yaml.safe_dump(base_cfg))
    cfg = load_config(f)
    assert len(cfg.source_sha256) == 64 and cfg.source_path == f.resolve()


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


def test_the_shipped_example_configurations_are_valid():
    for name in ("config/example.yaml", "config/amazon_basin.yaml"):
        cfg = load_config(name)                       # relative path: taken from the project root
        assert cfg.indices == ("hand", "rem") and cfg.processing.index_params['rem'] is not None and cfg.processing.index_params['hand'] is not None


# ------------------------------------------------------------------------------ required / invalid
@pytest.mark.parametrize("path", [
    "indices", "inputs.dem", "inputs.pilot_area", "inputs.vertical_units", "processing.buffer_distance",
    "processing.conditioning", "processing.flow", "processing.drainage.threshold_type",
    "processing.drainage.threshold_value", "processing.hand.threshold", "outputs.directory",
])
def test_missing_required_parameter_is_rejected(base_cfg, path):
    node, leaf = dig(base_cfg, path)
    del node[leaf]
    with pytest.raises(ConfigError, match="Missing required|required when"):
        parse_config(base_cfg)


def test_missing_required_top_level_section(base_cfg):
    del base_cfg["processing"]
    with pytest.raises(ConfigError, match="Missing required"):
        parse_config(base_cfg)


@pytest.mark.parametrize("dotted, value", [
    ("processing.conditioning.method", "magic"),
    ("processing.flow.algorithm", "dinf"),
    ("processing.drainage.threshold_type", "percent"),
    ("processing.drainage.threshold_value", -1),
    ("processing.drainage.threshold_value", 0),
    ("processing.drainage.threshold_value", 12.5),      # cells must be whole
    ("processing.hand.threshold", -0.1),
    ("processing.buffer_distance", -10),
    ("processing.buffer_units", "furlongs"),
    ("processing.hand.threshold", True),                # bool is not a number
    ("processing.hand.threshold", "5"),
    ("processing.hand.threshold", float("nan")),
    ("inputs.vertical_units", "parsecs"),
    ("execution.overwrite", "yes"),
    ("execution.resume", "yes"),
    ("execution.verbose", 1),
])
def test_invalid_values_are_rejected(base_cfg, dotted, value):
    node, leaf = dig(base_cfg, dotted)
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


def test_section_must_be_mapping(base_cfg):
    base_cfg["inputs"] = ["dem.tif"]
    with pytest.raises(ConfigError, match="mapping"):
        parse_config(base_cfg)


def test_pilot_area_is_optional_and_path_typed(base_cfg):
    assert isinstance(parse_config(base_cfg).inputs.pilot_area, Path)
    base_cfg["inputs"]["pilot_area"] = None
    cfg = parse_config(base_cfg)
    assert cfg.inputs.pilot_area is None and cfg.to_dict()["inputs"]["pilot_area"] is None


# ------------------------------------------------------------------------------ indices
@pytest.mark.parametrize("indices, expected", [(["hand"], ("hand",)), (["rem"], ("rem",)), (["rem", "hand"], ("hand", "rem")),
                                               (["HAND", "Rem"], ("hand", "rem"))])
def test_indices_selection_is_normalised(base_cfg, indices, expected):
    base_cfg["indices"] = indices
    base_cfg["processing"]["rem"] = {"sampling_interval_pixels": 5}
    if "hand" not in expected:
        del base_cfg["processing"]["hand"]
    if "rem" not in expected:
        del base_cfg["processing"]["rem"]
    cfg = parse_config(base_cfg)
    assert cfg.indices == expected and cfg.selects("hand") == ("hand" in expected) and cfg.selects("rem") == ("rem" in expected)


@pytest.mark.parametrize("indices", [[], None, "hand", ["hand", "hand"], ["flood"], [1], ["hand", None]])
def test_invalid_indices_are_rejected(base_cfg, indices):
    base_cfg["indices"] = indices
    with pytest.raises(ConfigError, match="indices"):
        parse_config(base_cfg)


def test_index_sections_are_conditional_in_both_directions(base_cfg):
    # selected index without its section
    base_cfg["indices"] = ["hand", "rem"]
    with pytest.raises(ConfigError, match="'processing.rem' is required"):
        parse_config(copy.deepcopy(base_cfg))
    # section present for an index that is not selected
    base_cfg["indices"] = ["hand"]
    base_cfg["processing"]["rem"] = {"sampling_interval_pixels": 10}
    with pytest.raises(ConfigError, match="not in 'indices'"):
        parse_config(copy.deepcopy(base_cfg))
    base_cfg["indices"] = ["rem"]
    with pytest.raises(ConfigError, match="'processing.hand' is present but 'hand' is not in 'indices'"):
        parse_config(copy.deepcopy(base_cfg))
    del base_cfg["processing"]["hand"]
    assert parse_config(base_cfg).indices == ("rem",)        # REM alone needs no HAND parameter at all


@pytest.mark.parametrize("rem, ok", [
    ({"sampling_interval_pixels": 10, "idw_power": 2.0}, True),
    ({"sampling_interval_pixels": 1}, True),
    ({}, False),                                                       # the interval is required
    ({"sampling_interval_pixels": 0}, False),
    ({"sampling_interval_pixels": 2.5}, False),
    ({"sampling_interval_pixels": True}, False),
    ({"sampling_interval_pixels": 5, "idw_power": 0}, False),
    ({"sampling_interval_pixels": 5, "idw_power": -1}, False),
    ({"sampling_interval_pixels": 5, "idw_power": float("inf")}, False),
    ({"sampling_interval_pixels": 5, "distance_crs": "EPSG:5880"}, False),    # parameter removed by design
])
def test_rem_parameters_validation(base_cfg, rem, ok):
    base_cfg["indices"] = ["hand", "rem"]
    base_cfg["processing"]["rem"] = rem
    if ok:
        r = parse_config(base_cfg).processing.index_params['rem']
        assert r.sampling_interval_pixels == rem["sampling_interval_pixels"] and r.idw_power == rem.get("idw_power", 2.0)
    else:
        with pytest.raises(ConfigError):
            parse_config(base_cfg)


# ------------------------------------------------------------------------------ outputs (hand/ and rem/ are automatic)
def test_hand_and_rem_directories_are_not_parameters(base_cfg):
    for key in ("final", "rem"):
        cfg = copy.deepcopy(base_cfg)
        cfg["outputs"][key] = key
        with pytest.raises(ConfigError, match=f"'outputs.{key}' is no longer a parameter.*automatically created"):
            parse_config(cfg)
    assert set(parse_config(with_rem(copy.deepcopy(base_cfg))).to_dict()["outputs"]) == {"directory", "intermediates"}


def test_output_subdirectory_rules(base_cfg):
    for bad in ("../escape", "a/b", "/abs", "hand", "rem"):
        cfg = copy.deepcopy(base_cfg)
        cfg["outputs"]["intermediates"] = bad
        with pytest.raises(ConfigError, match="relative|reserved"):
            parse_config(cfg)
    base_cfg["outputs"]["intermediates"] = "work"
    assert parse_config(base_cfg).outputs.intermediates == "work"


@pytest.mark.parametrize("key", ["save_hand", "save_basins", "save_rem_samples", "save_conditioned_dem"])
def test_save_flags_were_removed_with_a_clear_message(base_cfg, key):
    base_cfg["outputs"][key] = True
    with pytest.raises(ConfigError, match="no longer a parameter"):
        parse_config(base_cfg)


@pytest.mark.parametrize("key, value", [("max_procs", 4), ("heartbeat_seconds", 60), ("scratch_directory", "/tmp"), ("whitebox_version", "2.4.0")])
def test_removed_execution_options_are_rejected_with_a_clear_message(base_cfg, key, value):
    base_cfg["execution"][key] = value
    with pytest.raises(ConfigError, match="no longer a parameter"):
        parse_config(base_cfg)


def test_rem_enabled_flag_was_replaced_by_indices(base_cfg):
    base_cfg["indices"] = ["hand", "rem"]
    base_cfg["processing"]["rem"] = {"enabled": True, "sampling_interval_pixels": 10}
    with pytest.raises(ConfigError, match="selected through the top-level 'indices'"):
        parse_config(base_cfg)


def test_overwrite_and_resume_are_mutually_exclusive(base_cfg):
    base_cfg["execution"].update({"overwrite": True, "resume": True})
    with pytest.raises(ConfigError, match="cannot both be true"):
        parse_config(base_cfg)


# ------------------------------------------------------------------------------ paths: project root, never the cwd
def test_relative_paths_are_resolved_from_the_project_root_not_from_the_cwd(base_cfg, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    base_cfg["inputs"]["dem"] = "data/dem.tif"
    base_cfg["inputs"]["pilot_area"] = "../elsewhere/pilot.gpkg"
    base_cfg["outputs"]["directory"] = "outputs/run1"
    cfg = parse_config(base_cfg)
    assert cfg.inputs.dem == (PROJECT_ROOT / "data/dem.tif").resolve()
    assert cfg.inputs.pilot_area == (PROJECT_ROOT / "../elsewhere/pilot.gpkg").resolve()
    assert cfg.outputs.directory == (PROJECT_ROOT / "outputs/run1").resolve()
    eff = cfg.to_dict()
    assert all(Path(eff["inputs"][k]).is_absolute() for k in ("dem", "pilot_area")) and Path(eff["outputs"]["directory"]).is_absolute()


def test_relative_config_file_is_looked_up_from_the_project_root(tmp_path, monkeypatch, base_cfg):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "mine.yaml").write_text(yaml.safe_dump(base_cfg))
    with pytest.raises(ConfigError, match="not found"):                   # a file in the cwd must not be picked up
        load_config("config/mine.yaml" if not (PROJECT_ROOT / "config" / "mine.yaml").exists() else "config/none.yaml")
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
    assert load_config("config/mine.yaml").source_path == (tmp_path / "config" / "mine.yaml").resolve()


def test_absolute_paths_are_kept(base_cfg, tmp_path):
    cfg = parse_config(base_cfg)
    assert cfg.inputs.dem == (tmp_path / "dem.tif").resolve() and cfg.outputs.directory == (tmp_path / "out").resolve()


@pytest.mark.parametrize("indices", [("hand",), ("rem",), ("hand", "rem")])
def test_effective_configuration_is_itself_a_valid_idempotent_configuration(base_cfg, indices):
    base_cfg["indices"] = list(indices)
    base_cfg["processing"]["rem"] = {"sampling_interval_pixels": 4}
    for index in ("hand", "rem"):
        if index not in indices:
            del base_cfg["processing"][index]
    base_cfg["processing"]["conditioning"] = {"method": "breach_least_cost", "fill_remaining": True,
                                              "breach_least_cost": {"max_distance_cells": 30, "max_cost": 2.5, "minimize_distance": True}}
    first = parse_config(base_cfg).to_dict()
    assert parse_config(yaml.safe_load(yaml.safe_dump(first))).to_dict() == first

"""Run metadata (processing_summary.json), effective configuration copy, run id and git information."""

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from conftest import RES, X0, Y0, box, config_dict, requires_wbt, valley_terrain, write_dem, write_gpkg
from src import __version__
from src.configuration.config import parse_config
from src.exceptions import OutputError
from src.outputs.outputs import git_info, new_run_id, plan_outputs, prepare_output_dirs
from src.execution.pipeline import run_pipeline


# ----------------------------------------------------------------------------------- run id and git
def test_run_ids_are_utc_timestamps_with_a_unique_suffix():
    ids = {new_run_id() for _ in range(50)}
    assert len(ids) == 50 and all(re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{6}", i) for i in ids)
    assert new_run_id(datetime(2026, 12, 16, 15, 30, 0)).startswith("20261216T153000Z-")


def test_git_info_reports_the_commit_and_whether_the_tree_is_dirty(tmp_path):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)

    git("init", "-q"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (tmp_path / "f.txt").write_text("a"); git("add", "."); git("commit", "-qm", "c1")
    info = git_info(tmp_path)
    assert re.fullmatch(r"[0-9a-f]{40}", info["commit"]) and info["dirty"] is False
    (tmp_path / "f.txt").write_text("b")
    assert git_info(tmp_path)["dirty"] is True


def test_missing_git_never_breaks_a_run(tmp_path, monkeypatch):
    assert git_info(tmp_path)["commit"] is None                                 # not a repository
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("git")))
    info = git_info(tmp_path)
    assert info["commit"] is None and "git is not available" in info["note"]


# ----------------------------------------------------------------------------------- summary of a real run
@pytest.fixture
def finished_run(tmp_path):
    arr = valley_terrain()
    dem = write_dem(tmp_path / "dem.tif", arr)
    h, w = arr.shape
    gpkg = write_gpkg(tmp_path / "p.gpkg", [box(X0 + 30 * RES, Y0 - (h - 30) * RES, X0 + (w - 30) * RES, Y0 - 30 * RES)])
    cfg = parse_config(config_dict(tmp_path, dem, gpkg, indices=("hand", "rem")))
    return cfg, run_pipeline(cfg), tmp_path / "out"


@requires_wbt
@pytest.mark.wbt
def test_processing_summary_records_everything_needed_to_reconstruct_the_run(finished_run):
    cfg, s, out = finished_run
    on_disk = json.loads((out / "processing_summary.json").read_text())
    assert on_disk["run"]["id"] == s["run"]["id"] and on_disk["run"]["status"] == "success" and on_disk["run"]["resumed"] is False
    start, end = (datetime.fromisoformat(s["run"][k]) for k in ("started_utc", "finished_utc"))
    assert start.tzinfo is not None and end >= start and s["run"]["duration_seconds"] >= 0
    assert s["pipeline"]["name"] == "floodplain_delineation" and s["pipeline"]["version"] == __version__ and "commit" in s["pipeline"]["git"]
    assert s["indices"] == ["hand", "rem"]
    c = s["configuration"]
    eff_copy = yaml.safe_load(Path(c["effective_copy"]).read_text())
    assert eff_copy == c["effective"] == cfg.to_dict() and Path(c["effective_copy"]) == out / "config_effective.yaml"
    assert Path(s["inputs"]["dem"]).is_absolute() and {"hand", "rem"} <= set(c["effective"]["processing"])
    g = s["spatial"]["master_grid"]
    assert {"crs", "transform", "width", "height", "resolution", "bounds"} <= set(g) and g["width"] > 0 and len(g["transform"]) == 6
    v = s["software_versions"]
    for key in ("python", "numpy", "rasterio", "gdal", "proj", "geopandas", "shapely", "pyproj", "whitebox_tools_executable"):
        assert v[key] and v[key] != "unknown", key
    assert any(call["tool"] == "ElevationAboveStream" and call["returncode"] == 0 for call in s["whitebox_calls"])
    assert s["stages"]["conditioning"]["method"] == "breach" and s["stages"]["drainage"]["threshold"]["effective_cells"] == 150
    assert all(v["seconds"] >= 0 for v in s["performance"]["stages"].values()) and s["performance"]["total_seconds"] > 0
    assert s["products"]["hand"]["potential_floodplain"] and s["products"]["rem"]["rem"] and all(s["products"]["run_files"].values())
    assert isinstance(s["warnings"], list) and len(s["limitations"]) >= 5 and any("not validated" in x or "No validation" in x for x in s["limitations"])


@requires_wbt
@pytest.mark.wbt
def test_every_run_gets_its_own_id_and_a_resumed_run_is_flagged(tmp_path, finished_run):
    cfg, first, out = finished_run
    data = cfg.to_dict()
    data["execution"]["resume"] = True
    second = run_pipeline(parse_config(data))
    assert second["run"]["id"] != first["run"]["id"] and second["run"]["resumed"] is True
    assert yaml.safe_load((out / "config_effective.yaml").read_text())["execution"]["resume"] is True    # the copy reflects THIS run


def test_effective_configuration_records_defaults_and_resolved_paths(tmp_path):
    cfgd = config_dict(tmp_path, tmp_path / "dem.tif", tmp_path / "p.gpkg")
    for key in ("crs",):
        del cfgd["processing"][key]
    cfgd["inputs"]["dem"] = "relative/dem.tif"
    eff = parse_config(cfgd).to_dict()
    assert eff["processing"]["crs"] == "ESRI:102033" and eff["processing"]["dem_resampling"] == "bilinear"
    assert eff["processing"]["target_resolution"] is None and eff["outputs"]["intermediates"] == "intermediate"
    assert Path(eff["inputs"]["dem"]).is_absolute() and Path(eff["inputs"]["dem"]).name == "dem.tif"


# ----------------------------------------------------------------------------------- overwrite policy
def test_existing_products_are_never_overwritten_silently_and_inputs_are_protected(tmp_path):
    arr = valley_terrain()
    dem = write_dem(tmp_path / "dem.tif", arr)
    gpkg = write_gpkg(tmp_path / "p.gpkg", [box(X0, Y0 - 100 * RES, X0 + 100 * RES, Y0)])
    cfg = parse_config(config_dict(tmp_path, dem, gpkg))
    plan = plan_outputs(cfg)
    plan.intermediate_dir.mkdir(parents=True)
    (plan.intermediate_dir / "conditioned_dem.tif").write_bytes(b"precious")
    with pytest.raises(OutputError, match="already exist.*resume.*overwrite"):
        prepare_output_dirs(plan, cfg)
    assert (plan.intermediate_dir / "conditioned_dem.tif").read_bytes() == b"precious"
    clash = parse_config(config_dict(tmp_path, dem, gpkg, **{"outputs.directory": str(tmp_path)}))
    (tmp_path / "intermediate").mkdir(exist_ok=True)
    clash_plan = plan_outputs(clash)
    assert dem.resolve() not in {p.resolve() for p in clash_plan.all_files}

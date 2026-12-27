"""The single entry point ``scripts/run_pipeline.py`` (run as a real subprocess) and the project hygiene rules."""

import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml

from conftest import RES, X0, Y0, box, config_dict, requires_wbt, valley_terrain, write_dem, write_gpkg

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_pipeline.py"
FAKE = Path(__file__).parent / "fake_wbt.py"


def run_script(*args, cwd, env=None):
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=cwd, capture_output=True, text=True, env=env)


def write_config(tmp_path, **over):
    arr = valley_terrain()
    dem = write_dem(tmp_path / "dem.tif", arr)
    h, w = arr.shape
    gpkg = write_gpkg(tmp_path / "p.gpkg", [box(X0 + 30 * RES, Y0 - (h - 30) * RES, X0 + (w - 30) * RES, Y0 - 30 * RES)])
    cfg = config_dict(tmp_path, dem, gpkg, **over)
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path, tmp_path / "out"


@requires_wbt
@pytest.mark.wbt
def test_script_runs_from_any_directory_and_logs_to_terminal_and_file(tmp_path):
    cfg, out = write_config(tmp_path, indices=("hand", "rem"))
    elsewhere = tmp_path / "somewhere_else"
    elsewhere.mkdir()
    proc = run_script(cfg, cwd=elsewhere)
    assert proc.returncode == 0, proc.stderr[-800:]
    assert (out / "hand" / "potential_floodplain.tif").is_file() and (out / "rem" / "rem.tif").is_file()
    assert not list(elsewhere.iterdir())                                     # nothing is written into the working directory
    log_lines = [ln for ln in (out / "processing.log").read_text().splitlines() if ln.strip()]
    terminal = proc.stderr
    strip = lambda ln: ln.split(" | ", 2)[-1]                                # noqa: E731  (drop timestamp and level)
    # the same events reach both destinations, including per-stage timings and the total duration
    assert all(strip(ln) in terminal for ln in log_lines)
    text = "\n".join(log_lines)
    assert re.search(r"Stage 'D8 flow direction': finished in \d+:\d\d:\d\d", text) and re.search(r"Done in \d+:\d\d:\d\d", text)
    assert text.count("Done in") == 1 and terminal.count("Done in") == 1     # no duplicated terminal output
    assert "run 2" in text.splitlines()[0] or "run " in text.splitlines()[0]  # the first event identifies the run


def test_script_reports_configuration_errors_with_status_1_before_any_processing(tmp_path):
    cfg, out = write_config(tmp_path)
    data = yaml.safe_load(cfg.read_text())
    data["outputs"]["final"] = "final"
    cfg.write_text(yaml.safe_dump(data))
    proc = run_script(cfg, cwd=tmp_path)
    assert proc.returncode == 1 and "outputs.final" in proc.stderr and "automatically created" in proc.stderr
    assert not out.exists()


def test_script_relative_config_is_looked_up_from_the_project_root_not_the_cwd(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "only_in_cwd.yaml").write_text("indices: [hand]")
    proc = run_script("config/only_in_cwd.yaml", cwd=tmp_path)
    assert proc.returncode == 1 and "not found" in proc.stderr and str(ROOT / "config" / "only_in_cwd.yaml") in proc.stderr


def test_script_argument_handling(tmp_path):
    assert run_script("a.yaml", "b.yaml", cwd=tmp_path).returncode == 1          # at most one argument (no advanced CLI)
    assert run_script(tmp_path / "missing.yaml", cwd=tmp_path).returncode == 1


def test_script_external_tool_failure_is_reported_with_status_1_and_recorded(tmp_path):
    cfg, out = write_config(tmp_path, **{"execution.whitebox_executable": str(FAKE)})
    env = {**__import__("os").environ, "FAKE_WBT_MODE": "exit1"}
    proc = run_script(cfg, cwd=tmp_path, env=env)
    assert proc.returncode == 1 and "exit status 101" in proc.stderr
    summary = json.loads((out / "processing_summary.json").read_text())
    assert summary["run"]["status"] == "failed" and "exit status 101" in summary["error"]
    assert "Processing failed" in (out / "processing.log").read_text()


# ----------------------------------------------------------------------------- project hygiene and layout
APPROVED_TREE = {
    "config": {"amazon_basin.yaml", "example.yaml"},
    "scripts": {"run_pipeline.py", "make_synthetic_example.py"},
    "src": {"__init__.py", "wbt.py", "exceptions.py"},
    "src/configuration": {"__init__.py", "config.py"},
    "src/spatial": {"__init__.py", "inputs.py", "preprocessing.py", "reprojection.py", "rasters.py"},
    "src/hydrology": {"__init__.py", "conditioning.py", "flow.py", "drainage.py"},
    "src/indices": {"__init__.py", "hand.py", "rem.py"},
    "src/outputs": {"__init__.py", "outputs.py"},
    "src/execution": {"__init__.py", "pipeline.py", "logging.py"},
}


def test_project_layout_is_exactly_the_approved_tree():
    for directory, expected in APPROVED_TREE.items():
        found = {p.name for p in (ROOT / directory).iterdir() if p.is_file() and p.suffix in {".py", ".yaml"}}
        assert found == expected, f"{directory}: {sorted(found ^ expected)}"
    package_dirs = {p.name for p in (ROOT / "src").iterdir() if p.is_dir() and p.name != "__pycache__"}
    assert package_dirs == {"configuration", "spatial", "hydrology", "indices", "outputs", "execution"}
    top = {p.name for p in ROOT.iterdir() if not p.name.startswith(".") and p.name not in {"__pycache__", "data", "LICENSE"}}
    assert top == {"config", "scripts", "src", "tests", "docs", "README.md", "environment.yml"}
    assert not (ROOT / "floodplain_delineation").exists() and not (ROOT / "examples").exists() and not (ROOT / "pytest.ini").exists()
    assert (ROOT / "docs" / "methodology.md").is_file() and (ROOT / "docs" / "IMPLEMENTATION_REPORT.md").is_file()


def test_the_synthetic_data_script_is_a_data_helper_not_a_second_entry_point():
    text = (ROOT / "scripts" / "make_synthetic_example.py").read_text()
    assert "run_pipeline" not in text and "from src" not in text and "import src" not in text      # it only writes input data


def test_project_has_no_packaging_cli_or_stray_entry_files():
    for forbidden in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "main.py",
                      "src/cli.py", "src/__main__.py"):
        assert not (ROOT / forbidden).exists(), forbidden
    assert (ROOT / "environment.yml").is_file() and (ROOT / "README.md").is_file() and (ROOT / ".gitignore").is_file()
    assert not list(ROOT.glob("*.egg-info")) and not list(ROOT.glob("*/*.egg-info"))


def test_gitignore_covers_transient_artifacts_and_outputs():
    ignored = (ROOT / ".gitignore").read_text()
    for pattern in ("__pycache__/", "*.egg-info/", ".pytest_cache/", "settings.json", "data/output/", "outputs/"):
        assert pattern in ignored, pattern
    assert "*.pyc" in ignored or "*.py[cod]" in ignored


def test_no_unused_dependencies_in_the_environment_file():
    env = yaml.safe_load((ROOT / "environment.yml").read_text())
    deps = " ".join(str(d) for d in env["dependencies"] if not isinstance(d, dict)) + " " + " ".join(
        str(x) for d in env["dependencies"] if isinstance(d, dict) for x in d.get("pip", []))
    for needed in ("python", "numpy", "rasterio", "geopandas", "shapely", "pyproj", "pyyaml", "pytest", "whitebox"):
        assert needed in deps, needed
    assert "scipy" not in deps                                                # the REM does not use it

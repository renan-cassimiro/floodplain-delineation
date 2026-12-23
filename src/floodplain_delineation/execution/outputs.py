"""Output layout, overwrite/resume policy, software versions and run metadata."""

from __future__ import annotations

import json
import platform
import subprocess
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import geopandas as gpd
import numpy as np
import yaml
from rasterio.crs import CRS
from shapely.geometry import box

from .. import __version__
from ..config import HAND_DIR, PROJECT_ROOT, REM_DIR, Config
from ..preparation.inputs import SpatialDomain
from ..common.exceptions import OutputError
from ..common.logging_utils import get_logger

log = get_logger("outputs")

#: product key -> (folder, file name). Folder None = run root; "intermediate" = configured intermediates folder.
LAYOUT = {
    "dem_processing_crs": ("intermediate", "dem_processing_crs.tif"),
    "conditioned_dem": ("intermediate", "conditioned_dem.tif"),
    "flow_direction": ("intermediate", "flow_direction.tif"),
    "flow_accumulation": ("intermediate", "flow_accumulation.tif"),
    "drainage_network": ("intermediate", "drainage_network.tif"),
    "basins": ("intermediate", "basins.tif"),
    "rem_samples": ("intermediate", "rem_samples.npz"),
    "hand": (HAND_DIR, "hand.tif"),
    "potential_floodplain": (HAND_DIR, "potential_floodplain.tif"),
    "rem_drainage_surface": (REM_DIR, "rem_drainage_surface.tif"),
    "rem": (REM_DIR, "rem.tif"),
    "processing_summary": (None, "processing_summary.json"),
    "processing_log": (None, "processing.log"),
    "processing_area": (None, "processing_area.gpkg"),
    "effective_config": (None, "effective_config.yaml"),
    "stage_manifest": (None, "stage_manifest.json"),
}
#: Products that belong to one index only.
INDEX_PRODUCTS = {
    "hand": ("hand", "potential_floodplain"),
    "rem": ("basins", "rem_samples", "rem_drainage_surface", "rem"),
}
#: Files rewritten by every run, also when resuming.
REGENERATED = ("processing_summary", "processing_area", "effective_config")


@dataclass(frozen=True)
class OutputPlan:
    """Folders and files of one run."""
    root: Path
    paths: Dict[str, Path]
    dirs: Tuple[Path, ...]     # folders this run needs
    work_dir: Path


def plan_outputs(config: Config) -> OutputPlan:
    """Paths of every product; only the folders of the selected indices are created."""
    root = config.outputs.directory
    inter = root / config.outputs.intermediates
    folders = {None: root, "intermediate": inter, HAND_DIR: root / HAND_DIR, REM_DIR: root / REM_DIR}
    paths = {key: folders[folder] / name for key, (folder, name) in LAYOUT.items()}
    dirs = (inter, *(root / index for index in config.indices))
    return OutputPlan(root, paths, dirs, inter / ".wbt_tmp")


def prepare_output_dirs(plan: OutputPlan, config: Config) -> None:
    """Check conflicts (inputs / existing files) BEFORE any processing, then create directories.

    * default: any existing output file is an error;
    * ``execution.overwrite``: every known output of this directory is deleted (start from scratch);
    * ``execution.resume``: stage results and the manifest are kept (validated per stage); metadata, the
      processing area and (when HAND is selected) the floodplain mask are regenerated.
    """
    inputs = {config.inputs.dem.resolve()}
    if config.inputs.pilot_area is not None:
        inputs.add(Path(config.inputs.pilot_area).resolve())
    clash = [p for p in plan.paths.values() if p.resolve() in inputs]
    if clash:
        raise OutputError(f"Output path(s) coincide with input files: {clash}. Change outputs.directory.")
    existing = [p for p in plan.paths.values() if p.exists()]
    resume, overwrite = config.execution.resume, config.execution.overwrite
    if existing and not (overwrite or resume):
        names = ", ".join(str(p) for p in existing[:6]) + (" ..." if len(existing) > 6 else "")
        raise OutputError(
            f"Output file(s) already exist: {names}. Set execution.resume: true to reuse the up-to-date results "
            "of the previous run, execution.overwrite: true to start from scratch, or choose another "
            "outputs.directory."
        )
    regenerated = {plan.paths[k] for k in REGENERATED}
    if "hand" in config.indices:
        regenerated.add(plan.paths["potential_floodplain"])
    try:
        plan.root.mkdir(parents=True, exist_ok=True)
        probe = plan.root / ".write_test"
        probe.write_text("ok")
        probe.unlink()
        for p in existing:
            if overwrite or p in regenerated:
                p.unlink()
        for d in (*plan.dirs, plan.work_dir):
            d.mkdir(parents=True, exist_ok=True)
        stale = list(plan.work_dir.glob("*"))
        for d in plan.dirs:
            stale += list(d.glob("*.partial"))
        for f in stale:
            if f.is_file():
                f.unlink()
    except OSError as exc:
        raise OutputError(f"Cannot prepare the output directory {plan.root}: {exc}") from exc


def cleanup(plan: OutputPlan) -> None:
    """Remove the temporary WhiteboxTools directory."""
    try:
        for f in plan.work_dir.glob("*"):
            f.unlink()
        plan.work_dir.rmdir()
    except OSError:
        pass


def write_effective_config(path: Path, config: Config) -> None:
    """Save the configuration actually used (defaults applied, paths resolved)."""
    try:
        path.write_text(yaml.safe_dump(config.to_dict(), sort_keys=False, allow_unicode=True), encoding="utf-8")
    except OSError as exc:
        raise OutputError(f"Cannot write the effective configuration {path}: {exc}") from exc


def git_commit() -> Optional[str]:
    """Commit of the project repository, or ``None`` when Git or the repository is not available."""
    if not (PROJECT_ROOT / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), "describe", "--always", "--dirty", "--abbrev=40"],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _version(pkg: str) -> str:
    try:
        return metadata.version(pkg)
    except metadata.PackageNotFoundError:
        return "not installed"


def collect_versions(wbt_version: Optional[str]) -> Dict[str, str]:
    """Versions of Python, the geospatial libraries and WhiteboxTools."""
    import rasterio

    return {
        "floodplain_delineation": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "numpy": np.__version__,
        "rasterio": rasterio.__version__,
        "gdal": getattr(rasterio, "__gdal_version__", "unknown"),
        "geopandas": gpd.__version__,
        "shapely": _version("shapely"),
        "pyproj": _version("pyproj"),
        "pyyaml": _version("PyYAML"),
        "whitebox_python_package": _version("whitebox"),
        "whitebox_tools_executable": wbt_version or "unknown",
    }


def write_processing_area(path: Path, domain: SpatialDomain, crs: CRS) -> None:
    """GeoPackage (processing CRS) with the pilot area (clipped to the DEM), the full pilot area and the processing extent."""
    layers = {
        "pilot_area_in_dem": domain.pilot,
        "pilot_area_full": domain.pilot_full,
        "processing_extent": box(*domain.extent_bounds),
        "requested_extent": box(*domain.requested_bounds),
    }
    for i, (name, geom) in enumerate(layers.items()):
        gpd.GeoDataFrame({"name": [name]}, geometry=[geom], crs=crs.to_wkt()).to_file(
            path, layer=name, driver="GPKG", mode="w" if i == 0 else "a"
        )


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


def write_summary(path: Path, summary: Dict[str, Any]) -> None:
    """Write the run metadata as JSON."""
    try:
        path.write_text(json.dumps(summary, indent=2, default=_json_default), encoding="utf-8")
    except OSError as exc:
        raise OutputError(f"Cannot write processing summary {path}: {exc}") from exc

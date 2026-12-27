"""Output layout, directory preparation and run metadata.

Layout of ``outputs.directory`` (the directory of an index exists only when the index is selected)::

    intermediate/        shared intermediates and the intermediates of the indices (they back the resume)
    hand/                potential_floodplain.tif
    rem/                 rem_drainage_surface.tif, rem.tif
    processing_summary.json, processing.log, processing_area.gpkg, stage_manifest.json, config_effective.yaml
"""

from __future__ import annotations

import json
import platform
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, List, Optional

import geopandas as gpd
import numpy as np
import yaml
from rasterio.crs import CRS as RioCRS
from shapely.geometry import box

from ..configuration.config import Config
from ..exceptions import OutputError
from ..indices import INTERMEDIATE, registered
from ..spatial.inputs import SpatialDomain
from ..execution.logging import get_logger

log = get_logger("outputs")

#: Shared intermediates (always produced). The files of each index are declared by the index (``indices``).
SHARED_FILES = {
    "dem_processing_crs": "dem_processing_crs.tif",   # unconditioned DEM on the master processing grid (stage 0)
    "conditioned_dem": "conditioned_dem.tif",
    "flow_direction": "flow_direction.tif",
    "flow_accumulation": "flow_accumulation.tif",
    "drainage_network": "drainage_network.tif",
}
RUN_FILES = {
    "processing_summary": "processing_summary.json",
    "processing_log": "processing.log",
    "processing_area": "processing_area.gpkg",
    "stage_manifest": "stage_manifest.json",
    "config_effective": "config_effective.yaml",
}
#: Run files that are always regenerated, also when resuming (the log is appended, the manifest is reused).
REGENERATED = ("processing_summary", "processing_area", "config_effective")


@dataclass(frozen=True)
class OutputPlan:
    """Locations of every file and directory of one run."""

    root: Path
    intermediate_dir: Path
    index_dirs: Dict[str, Path]       # product directory of each SELECTED index (named after the index)
    work_dir: Path
    paths: Dict[str, Path]            # files of this run (shared + selected indices + run files)
    other_products: Dict[str, Path]   # files of indices NOT selected in this run (conflict checks only)

    @property
    def all_files(self) -> List[Path]:
        return list(self.paths.values()) + list(self.other_products.values())

    @property
    def product_dirs(self) -> List[Path]:
        return [self.intermediate_dir, *self.index_dirs.values()]


def plan_outputs(config: Config) -> OutputPlan:
    """Paths of every file of the run. The product directory of an index is ``<directory>/<index name>``: derived, never configured."""
    root = config.outputs.directory
    inter = root / config.outputs.intermediates
    paths = {k: inter / v for k, v in SHARED_FILES.items()}
    other: Dict[str, Path] = {}
    index_dirs: Dict[str, Path] = {}
    for name, spec in registered().items():
        selected = config.selects(name)
        if selected:
            index_dirs[name] = root / name
        target = paths if selected else other
        for key, (location, filename) in spec.files.items():
            target[key] = (inter if location == INTERMEDIATE else root / name) / filename
    paths.update({k: root / v for k, v in RUN_FILES.items()})
    return OutputPlan(root, inter, index_dirs, inter / ".wbt_tmp", paths, other)


def prepare_output_dirs(plan: OutputPlan, config: Config) -> None:
    """Check conflicts BEFORE any processing, then create the directories of the selected indices.

    * default: any existing output file (of any index) is an error;
    * ``execution.overwrite``: existing outputs are deleted (start from scratch);
    * ``execution.resume``: stage rasters and the manifest are kept (the pipeline decides, per stage, whether they
      are still up to date); the summary, the processing-area layer and the effective configuration are
      regenerated; products of indices not selected in this run are left untouched.
    Leftovers of an interrupted run (raw WhiteboxTools outputs, partial files) are always removed.
    """
    inputs = {config.inputs.dem.resolve()}
    if config.inputs.pilot_area is not None:
        inputs.add(Path(config.inputs.pilot_area).resolve())
    clash = [p for p in plan.all_files if p.resolve() in inputs]
    if clash:
        raise OutputError(f"Output path(s) coincide with input files: {clash}. Change outputs.directory.")
    existing = [p for p in plan.all_files if p.exists()]
    resume, overwrite = config.execution.resume, config.execution.overwrite
    if existing and not (overwrite or resume):
        names = ", ".join(str(p) for p in existing[:6]) + (" ..." if len(existing) > 6 else "")
        raise OutputError(
            f"Output file(s) already exist: {names}. Set execution.resume: true to reuse the up-to-date results "
            "of the previous run, execution.overwrite: true to start from scratch, or choose another "
            "outputs.directory."
        )
    try:
        for directory in plan.product_dirs:
            directory.mkdir(parents=True, exist_ok=True)
        probe = plan.root / ".write_test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        raise OutputError(f"Output directory {plan.root} is not writable: {exc}") from exc
    regenerated = {plan.paths[k] for k in REGENERATED}
    for path in existing:
        if overwrite or (resume and path in regenerated):
            try:
                path.unlink()
            except OSError as exc:
                raise OutputError(f"Cannot overwrite {path}: {exc}") from exc
    try:
        plan.work_dir.mkdir(parents=True, exist_ok=True)
        stale = list(plan.work_dir.glob("*"))
        for directory in plan.product_dirs:
            stale += list(directory.glob("*.partial"))
        for f in stale:
            if f.is_file():
                f.unlink()
    except OSError as exc:
        raise OutputError(f"Cannot prepare the working directory {plan.work_dir}: {exc}") from exc


def remove_work_dir(plan: OutputPlan) -> None:
    """Remove the temporary WhiteboxTools directory (raw tool outputs)."""
    try:
        for f in plan.work_dir.glob("*"):
            f.unlink()
        plan.work_dir.rmdir()
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Run metadata
# --------------------------------------------------------------------------- #
def new_run_id(now: Optional[datetime] = None) -> str:
    """Unique run identifier: UTC timestamp plus a short random suffix, e.g. ``20261216T153000Z-3fa9c1``."""
    now = now or datetime.now(timezone.utc)
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"


def git_info(root: Path) -> Dict[str, Any]:
    """Commit of the code that ran (and whether the working tree had uncommitted changes), if git is available."""
    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=15, check=False)

    try:
        head = run("rev-parse", "HEAD")
        if head.returncode != 0:
            return {"commit": None, "dirty": None, "note": "not a git repository or no commit yet"}
        status = run("status", "--porcelain")
        return {"commit": head.stdout.strip(), "dirty": bool(status.stdout.strip()) if status.returncode == 0 else None}
    except (OSError, subprocess.TimeoutExpired):
        return {"commit": None, "dirty": None, "note": "git is not available"}


def _version(pkg: str) -> str:
    try:
        return metadata.version(pkg)
    except metadata.PackageNotFoundError:
        return "not installed"


def collect_versions(wbt_version: Optional[str]) -> Dict[str, str]:
    """Versions of the interpreter, the libraries and the WhiteboxTools executable actually used."""
    import pyproj
    import rasterio

    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "numpy": np.__version__,
        "rasterio": rasterio.__version__,
        "gdal": getattr(rasterio, "__gdal_version__", "unknown"),
        "proj": pyproj.proj_version_str,
        "geopandas": gpd.__version__,
        "shapely": _version("shapely"),
        "pyproj": pyproj.__version__,
        "pyyaml": _version("PyYAML"),
        "whitebox_python_package": _version("whitebox"),
        "whitebox_tools_executable": wbt_version or "unknown",
    }


def write_processing_area(path: Path, domain: SpatialDomain, crs: RioCRS) -> None:
    """GeoPackage (processing CRS): pilot area (clipped / full), requested and effective processing extents."""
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


def write_effective_config(path: Path, config: Config) -> None:
    """Copy of the effective configuration (defaults applied, paths absolute) kept with the products."""
    try:
        path.write_text(yaml.safe_dump(config.to_dict(), sort_keys=False, allow_unicode=True), encoding="utf-8")
    except OSError as exc:
        raise OutputError(f"Cannot write the effective configuration {path}: {exc}") from exc


def _json_default(obj: Any) -> Any:
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    return str(obj)


def write_summary(path: Path, summary: Dict[str, Any]) -> None:
    """Write the single metadata file of the run (JSON)."""
    try:
        path.write_text(json.dumps(summary, indent=2, default=_json_default), encoding="utf-8")
    except OSError as exc:
        raise OutputError(f"Cannot write processing summary {path}: {exc}") from exc

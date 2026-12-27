"""Orchestration of the workflow: shared hydrology -> HAND and/or REM, with resumable stages and run metadata.

Stages (``ensure`` reuses an up-to-date stage when ``execution.resume`` is set):

    dem_reprojection -> conditioning -> flow_direction -> flow_accumulation -> drainage        (always)
    drainage, conditioning -> hand -> potential_floodplain                                      ('hand' selected)
    flow_direction, drainage -> basins -> rem_samples -> rem_surface -> rem                     ('rem' selected)

HAND and REM are independent products: neither feeds the other, and selecting only one never runs the other's
tools (REM-only runs never call ``ElevationAboveStream``; HAND-only runs never call ``Subbasins``).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

import numpy as np
import pyproj
import rasterio

from .. import __version__
from ..hydrology.conditioning import condition_dem, conditioning_plan
from ..configuration.config import PROJECT_ROOT, Config
from ..hydrology.drainage import drainage_diagnostics, extract_drainage, resolve_drainage_threshold
from ..hydrology.flow import compute_flow_accumulation, compute_flow_direction
from ..indices import registered
from ..spatial.inputs import prepare_spatial_domain, read_dem_info, validate_input_files
from .logging import WarningCollector, format_duration, get_logger, setup_logging
from ..outputs.outputs import (
    collect_versions,
    git_info,
    new_run_id,
    plan_outputs,
    prepare_output_dirs,
    remove_work_dir,
    write_effective_config,
    write_processing_area,
    write_summary,
)
from ..spatial.rasters import GridInfo
from ..spatial.reprojection import reproject_dem, warp_settings
from ..spatial.preprocessing import cell_geometry
from ..wbt import TESTED_WBT_VERSIONS, WhiteboxRunner, parse_version

log = get_logger("pipeline")

# --------------------------------------------------------------------------- #
# Resumable stages: fingerprints, the stage manifest and the executor
#
# A stage is *up to date* when its manifest fingerprint matches and its output files exist with the recorded
# size. The fingerprint hashes what determines the stage's result: the parameters that affect it, the fingerprints
# of the stages it depends on, the signature of the input files and the tool versions. Changing the HAND threshold
# therefore re-runs only the mask; changing the drainage threshold re-runs drainage and what depends on it;
# changing the DEM, the grid or the conditioning re-runs everything downstream. ``ensure(name)`` first makes sure
# the dependencies are available (running them only if they are not up to date), then runs the stage; when a
# downstream stage is already up to date its upstream stages are not touched.
#
# Limits (deliberate): the DEM is identified by path, size and modification time, not by a content hash (hashing
# a multi-GB raster would take minutes); intermediates edited by hand are detected only through their size.
# --------------------------------------------------------------------------- #

#: Bump when stage outputs change meaning, so older manifests are never reused.
MANIFEST_SCHEMA = 3


def file_signature(path: Path) -> Dict[str, Any]:
    """Path, size and mtime (ns) of a file; used to fingerprint large inputs cheaply."""
    st = Path(path).stat()
    return {"path": str(Path(path).resolve()), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def fingerprint(stage: str, params: Mapping[str, Any], upstream: Iterable[str] = ()) -> str:
    """SHA-256 of the stage name, its parameters and the fingerprints of its dependencies."""
    payload = {"schema": MANIFEST_SCHEMA, "stage": stage, "params": params, "upstream": sorted(upstream)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


class StageManifest:
    """JSON file with one entry per completed stage (written atomically)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.entries: Dict[str, Dict[str, Any]] = {}

    def load(self) -> None:
        """Read the manifest; an unreadable file or an unknown schema is treated as empty."""
        self.entries = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and data.get("schema") == MANIFEST_SCHEMA and isinstance(data.get("stages"), dict):
            self.entries = data["stages"]
        else:
            log.warning("Ignoring stage manifest %s (unknown schema).", self.path)

    def save(self) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"schema": MANIFEST_SCHEMA, "stages": self.entries}, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, self.path)

    def invalidate(self, stage: str) -> None:
        """Forget a stage *before* (re)running it, so a crash never leaves a stale 'valid' entry."""
        if self.entries.pop(stage, None) is not None:
            self.save()

    def record(
        self, stage: str, fp: str, outputs: Iterable[Path], result: Mapping[str, Any], seconds: float,
        warnings: Iterable[str] = (),
    ) -> None:
        self.entries[stage] = {
            "fingerprint": fp,
            "outputs": {str(p): Path(p).stat().st_size for p in outputs if Path(p).is_file()},
            "result": dict(result),
            "seconds": round(seconds, 2),
            "warnings": list(warnings),
        }
        self.save()

    def is_valid(self, stage: str, fp: str, outputs: Iterable[Path]) -> bool:
        """Entry exists with this fingerprint and every output file exists with the recorded size."""
        entry = self.entries.get(stage)
        if not entry or entry.get("fingerprint") != fp:
            return False
        recorded: Mapping[str, int] = entry.get("outputs", {})
        return all(Path(p).is_file() and recorded.get(str(p)) == Path(p).stat().st_size for p in outputs)

    def matches(self, stage: str, fp: str) -> bool:
        """Entry exists with this fingerprint (its outputs may have been deleted)."""
        entry = self.entries.get(stage)
        return bool(entry and entry.get("fingerprint") == fp)

    def result(self, stage: str) -> Optional[Dict[str, Any]]:
        entry = self.entries.get(stage)
        return dict(entry["result"]) if entry else None

    def warnings(self, stage: str) -> List[str]:
        entry = self.entries.get(stage)
        return list(entry.get("warnings", [])) if entry else []

    def seconds(self, stage: str) -> Optional[float]:
        entry = self.entries.get(stage)
        return entry.get("seconds") if entry else None


@dataclass
class StageSpec:
    """One resumable stage: its outputs, fingerprint, dependencies and the function that computes it."""

    name: str
    label: str
    outputs: Sequence[Path]
    fingerprint: str
    deps: Sequence[str]
    run: Callable[[], Dict[str, Any]]


@dataclass
class StageExecutor:
    """Runs :class:`StageSpec` objects in dependency order, reusing up-to-date results when ``resume`` is set."""

    manifest: StageManifest
    warnings: WarningCollector
    resume: bool
    specs: Dict[str, StageSpec] = field(default_factory=dict)
    done: set = field(default_factory=set)
    reused: List[str] = field(default_factory=list)
    timings: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def add(self, spec: StageSpec) -> None:
        self.specs[spec.name] = spec

    def ensure(self, name: str) -> None:
        """Make the result of stage ``name`` available: reuse it when up to date, otherwise run it."""
        if name in self.done:
            return
        spec = self.specs[name]
        if self.resume and self.manifest.is_valid(name, spec.fingerprint, spec.outputs):
            log.info("Stage '%s' is up to date (same inputs and parameters as the previous run); skipped.", spec.label)
            self.done.add(name)
            return
        for dep in spec.deps:
            self.ensure(dep)
        self.manifest.invalidate(name)
        log.info("Stage '%s': started.", spec.label)
        n_warn = len(self.warnings)
        started = time.monotonic()
        result = spec.run()
        seconds = time.monotonic() - started
        self.manifest.record(name, spec.fingerprint, spec.outputs, result, seconds, warnings=self.warnings.messages[n_warn:])
        self.timings[name] = {"status": "run", "seconds": round(seconds, 2)}
        self.done.add(name)
        log.info("Stage '%s': finished in %s.", spec.label, format_duration(seconds))

    def collect_reused(self, order: Sequence[str]) -> List[str]:
        """After ``ensure``: stages not run now that still have current results from a previous run.

        Their warnings are added again so the processing summary stays complete. Stages never consulted
        (because a downstream stage was already up to date) are included.
        """
        self.reused = []
        for name in order:
            spec = self.specs[name]
            if self.timings.get(name, {}).get("status") == "run" or not self.manifest.matches(name, spec.fingerprint):
                continue
            self.reused.append(name)
            self.timings[name] = {"status": "reused", "original_seconds": self.manifest.seconds(name)}
            for message in self.manifest.warnings(name):
                self.warnings.add(f"{message} [from a previous run of stage '{name}']")
        return self.reused

    def result(self, name: str) -> Optional[Dict[str, Any]]:
        """Result of a stage from this or a previous run, only if its fingerprint is current."""
        spec = self.specs.get(name)
        if spec is None or not self.manifest.matches(name, spec.fingerprint):
            return None
        return self.manifest.result(name)


GENERAL_LIMITATIONS = [
    "The DEM is reprojected and resampled to the processing CRS/grid before any hydrological operation (unless it "
    "already is on it); elevation values change and results can differ from runs in the original CRS.",
    "No validation or accuracy assessment against reference data was performed.",
    "Results depend on DEM vertical accuracy and artefacts (vegetation/building bias, voids, striping).",
    "Results are sensitive to the drainage threshold; the derived drainage network controls both indices.",
    "A processing buffer cannot guarantee correct upstream hydrology if the DEM does not extend sufficiently "
    "beyond the area of interest; edge effects may remain near the extent boundary.",
    "Single-direction D8 routing is used; flow over very flat terrain depends on WhiteboxTools flat handling.",
]

#: GDAL settings for the whole run. Rasters are read/written sequentially in stripes, so a large block cache is
#: useless (GDAL's default is 5 % of the RAM).
GDAL_OPTIONS = {"GDAL_CACHEMAX": 256}


def run_pipeline(config: Config) -> Dict[str, Any]:
    """Run the configured indices and return the processing summary (also written to disk)."""
    with rasterio.Env(**GDAL_OPTIONS):
        return _run(config)


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def _run(config: Config) -> Dict[str, Any]:
    started = datetime.now(timezone.utc)
    t_start = time.monotonic()

    # --- checks that must pass before anything is written --------------------
    validate_input_files(config)
    plan = plan_outputs(config)
    prepare_output_dirs(plan, config)
    setup_logging(plan.paths["processing_log"], config.execution.verbose, append=config.execution.resume)
    write_effective_config(plan.paths["config_effective"], config)
    warnings = WarningCollector()

    summary: Dict[str, Any] = {
        "run": {
            "id": new_run_id(started), "started_utc": started.isoformat(), "status": "running",
            "resumed": config.execution.resume,
        },
        "pipeline": {"name": "floodplain_delineation", "version": __version__, "git": git_info(PROJECT_ROOT)},
        "indices": list(config.indices),
        "configuration": {
            "source_file": str(config.source_path) if config.source_path else None,
            "source_sha256": config.source_sha256,
            "effective_copy": str(plan.paths["config_effective"]),
            "effective": config.to_dict(),
        },
        "inputs": {
            "dem": str(config.inputs.dem),
            "pilot_area": str(config.inputs.pilot_area) if config.inputs.pilot_area else None,
        },
        "stages": {},
    }
    executor = None
    runner = None
    wbt_version = None
    p = config.processing

    try:
        log.info("=== %s | run %s | indices: %s ===", config.project_name, summary["run"]["id"], ", ".join(config.indices))
        if config.execution.resume:
            log.info("Resume mode: up-to-date stages of the previous run will be reused.")

        # --- external tools (fail early, before heavy work) -------------------
        runner = WhiteboxRunner(config.execution.whitebox_executable, cwd=plan.work_dir)
        wbt_version = runner.version()
        cond_steps = conditioning_plan(p)
        tools = [t for t, _ in cond_steps] + ["D8Pointer", "D8FlowAccumulation", "ExtractStreams"]
        for name in config.indices:
            tools += registered()[name].tools(p.index_params[name])
        runner.verify_tools(tools)
        log.info("Using %s", wbt_version)
        found = parse_version(wbt_version)
        if found not in TESTED_WBT_VERSIONS:
            warnings.add(
                f"WhiteboxTools version '{found or wbt_version}' is not covered by this project's automated tests "
                f"(tested: {', '.join(TESTED_WBT_VERSIONS)}). Every stage output is still validated and tool rasters "
                "are rewritten with GDAL before reuse, but tool semantics were verified only on the tested versions."
            )

        # --- spatial preparation (always recomputed; cheap) ----------------------
        log.info("Spatial preparation: input validation, processing CRS and master grid")
        dem = read_dem_info(config.inputs.dem, warnings)
        domain = prepare_spatial_domain(dem, config, warnings)
        grid = domain.grid
        cell = cell_geometry(grid.pcrs, grid.transform, domain.extent_bounds)
        write_processing_area(plan.paths["processing_area"], domain, grid.crs)
        log.info("Processing CRS: %s (%s, %s); master grid %d x %d cells at %.6g x %.6g %s.",
                 domain.processing_crs.name, domain.processing_crs.authority, domain.processing_crs.unit_name,
                 grid.width, grid.height, grid.res_x, grid.res_y, domain.processing_crs.unit_name)
        summary["spatial"] = _spatial_summary(config, dem, domain, cell)
        thr = resolve_drainage_threshold(p.drainage_threshold_type, p.drainage_threshold_value, cell, warnings)
        log.info("Drainage threshold: %s %g -> %d contributing cells (%.4f km2)",
                 thr["type"], thr["configured_value"], thr["effective_cells"], thr["effective_area_km2"])

        # --- stages ---------------------------------------------------------------
        manifest = StageManifest(plan.paths["stage_manifest"])
        if config.execution.resume:
            manifest.load()
        executor = StageExecutor(manifest, warnings, config.execution.resume)
        ctx = _Context(config, plan, runner, warnings, dem, domain, GridInfo(grid.height, grid.width, grid.transform, grid.crs),
                       cell, thr, parse_version(wbt_version) or wbt_version, cond_steps)
        for spec in _shared_stages(ctx):
            executor.add(spec)
        index_stages: Dict[str, List[StageSpec]] = {}
        for name in config.indices:                 # the stages of each selected index come from its own module
            index_stages[name] = registered()[name].build_stages(ctx)
            for spec in index_stages[name]:
                executor.add(spec)
        for name in config.indices:
            log.info("Index '%s': computing", name)
            delivered = {plan.paths[key] for key in registered()[name].products}
            for spec in index_stages[name]:         # every stage whose result is a delivered product must be current
                if any(out in delivered for out in spec.outputs) or spec.name == registered()[name].final_stage:
                    executor.ensure(spec.name)
        executor.collect_reused(list(executor.specs))
        cached = executor.result("dem_reprojection") or {}
        if "dem_reprojection" in executor.reused and cached.get("pilot_signature") != ctx.pilot_sig:
            warnings.add(
                "The pilot area changed since the reused DEM-reprojection stage ran; its pilot-cell statistics refer "
                "to the previous pilot area (the products always use the current one)."
            )
        summary["product_validation"] = _validate_products(config, plan, ctx.mgrid)
        remove_work_dir(plan)
        summary["run"]["status"] = "success"
    except KeyboardInterrupt:
        summary["run"]["status"] = "interrupted"
        summary["error"] = "KeyboardInterrupt"
        log.error("Interrupted. Completed stages are kept; set execution.resume: true and run again to continue.")
        raise
    except Exception as exc:
        summary["run"]["status"] = "failed"
        summary["error"] = f"{type(exc).__name__}: {exc}"
        log.error("Processing failed: %s", exc)
        if executor is not None and executor.manifest.entries:
            log.error("Completed stages are kept in %s. Fix the problem and set execution.resume: true to continue "
                      "from the last completed stage instead of starting over.", plan.paths["stage_manifest"])
        raise
    finally:
        finished = datetime.now(timezone.utc)
        summary["run"].update(finished_utc=finished.isoformat(), duration_seconds=round((finished - started).total_seconds(), 2))
        try:
            summary["software_versions"] = collect_versions(wbt_version)
            summary["whitebox_calls"] = runner.calls if runner else []
            if executor is not None:
                _stage_results(summary, executor, config)
                summary["performance"] = {"total_seconds": round(time.monotonic() - t_start, 2), "stages": executor.timings}
        except Exception as exc:  # pragma: no cover - never mask the primary error
            log.debug("Could not complete the run summary: %s", exc)
        summary["products"] = _products(config, plan)
        summary["warnings"] = warnings.messages
        summary["limitations"] = GENERAL_LIMITATIONS + [x for name in config.indices for x in registered()[name].limitations]
        write_summary(plan.paths["processing_summary"], summary)

    log.info("Done in %s. Summary: %s", format_duration(time.monotonic() - t_start), plan.paths["processing_summary"])
    return summary


# --------------------------------------------------------------------------- #
# Stage builders
# --------------------------------------------------------------------------- #
class _Context:
    """State shared by the stage builders of one run."""

    def __init__(self, config, plan, runner, warnings, dem, domain, grid_info, cell, thr, wbt_id, cond_steps):
        self.config, self.plan, self.runner, self.warnings = config, plan, runner, warnings
        self.dem, self.domain, self.grid, self.cell, self.thr = dem, domain, grid_info, cell, thr
        self.cond_steps, self.paths, self.work = cond_steps, plan.paths, plan.work_dir
        self.mgrid = domain.grid
        self.common = {"package": __version__}
        self.wbt_id = wbt_id
        self.pilot_sig = (
            {**file_signature(config.inputs.pilot_area), "layer": config.inputs.pilot_layer}
            if config.inputs.pilot_area else None
        )
        m, p = self.mgrid, config.processing
        self.fp: Dict[str, str] = {}
        self.fp["dem_reprojection"] = fingerprint("dem_reprojection", {
            **self.common, "dem": file_signature(config.inputs.dem), "processing_crs": m.crs.to_wkt(),
            "grid": {"transform": list(tuple(m.transform))[:6], "width": m.width, "height": m.height},
            "resolution": [m.res_x, m.res_y],
            "resampling": "none" if m.identical_to_source else p.dem_resampling,
            "warp": None if m.identical_to_source else warp_settings(),
            "libs": {"gdal": rasterio.__gdal_version__, "rasterio": rasterio.__version__,
                     "proj": pyproj.proj_version_str, "numpy": np.__version__},
        })
        self.fp["conditioning"] = fingerprint(
            "conditioning", {**self.common, "method": p.conditioning_method, "steps": cond_steps, "wbt": wbt_id},
            [self.fp["dem_reprojection"]])
        self.fp["flow_direction"] = fingerprint("flow_direction", {**self.common, "wbt": wbt_id}, [self.fp["conditioning"]])
        self.fp["flow_accumulation"] = fingerprint("flow_accumulation", {**self.common, "wbt": wbt_id}, [self.fp["flow_direction"]])
        self.fp["drainage"] = fingerprint("drainage", {**self.common, "wbt": wbt_id, "threshold": thr},
                                          [self.fp["flow_accumulation"], self.fp["flow_direction"]])


def _shared_stages(c: _Context) -> List[StageSpec]:
    p, paths, work, warnings = c.config.processing, c.paths, c.work, c.warnings

    def reproject() -> Dict[str, Any]:
        info = reproject_dem(c.dem, c.domain, paths["dem_processing_crs"], p.dem_resampling, warnings)
        info["pilot_signature"] = c.pilot_sig
        return info

    def conditioning() -> Dict[str, Any]:
        return condition_dem(c.runner, p.conditioning_method, c.cond_steps, paths["dem_processing_crs"],
                             paths["conditioned_dem"], work, warnings)

    def direction() -> Dict[str, Any]:
        return compute_flow_direction(c.runner, paths["conditioned_dem"], paths["flow_direction"], work, c.grid, warnings)

    def accumulation() -> Dict[str, Any]:
        return compute_flow_accumulation(c.runner, paths["flow_direction"], paths["flow_accumulation"], work,
                                         paths["conditioned_dem"], c.grid, warnings)

    def drainage() -> Dict[str, Any]:
        extract_drainage(c.runner, paths["flow_accumulation"], paths["drainage_network"], work / "drainage_raw.tif", work,
                         c.thr["effective_cells"], paths["conditioned_dem"], c.grid, warnings)
        diag = drainage_diagnostics(paths["drainage_network"], paths["flow_direction"], c.cell)
        log.info("Drainage: %d cells (%.2f%% of the processing area), ~%.1f km.",
                 diag["drainage_cells"], diag["percent_of_processing_area"], diag["approx_length_km"])
        return {"threshold": c.thr, "diagnostics": diag}

    return [
        StageSpec("dem_reprojection", "DEM reprojection to the processing grid", [paths["dem_processing_crs"]],
                  c.fp["dem_reprojection"], [], reproject),
        StageSpec("conditioning", f"hydrological conditioning ({p.conditioning_method})", [paths["conditioned_dem"]],
                  c.fp["conditioning"], ["dem_reprojection"], conditioning),
        StageSpec("flow_direction", "D8 flow direction", [paths["flow_direction"]], c.fp["flow_direction"],
                  ["conditioning"], direction),
        StageSpec("flow_accumulation", "D8 flow accumulation", [paths["flow_accumulation"]], c.fp["flow_accumulation"],
                  ["flow_direction"], accumulation),
        StageSpec("drainage", "drainage network", [paths["drainage_network"]], c.fp["drainage"],
                  ["flow_accumulation", "flow_direction"], drainage),
    ]


# --------------------------------------------------------------------------- #
# Summary helpers
# --------------------------------------------------------------------------- #
def _spatial_summary(config: Config, dem, domain, cell) -> Dict[str, Any]:
    grid = domain.grid
    return {
        "source_dem_crs": dem.crs.to_string(),
        "source_dem_resolution_crs_units": list(dem.resolution),
        "processing_crs": domain.processing_crs.describe(),
        "master_grid": grid.describe(),
        "resolution": domain.resolution_info,
        "dem_resampling": config.processing.dem_resampling,
        "pilot_source_crs": domain.source_crs,
        "reprojection_note": (
            "The DEM and the pilot geometry are brought to the processing CRS/grid before any hydrological operation. "
            "The source DEM file is never modified. Reprojection/resampling changes elevation values and can change "
            "hydrological results compared with runs in the original CRS."
        ),
        "cell_size_m": [cell.dx_m, cell.dy_m],
        "cell_area_km2": cell.area_km2,
        "vertical_units": config.inputs.vertical_units,
        "dem_nodata": dem.nodata,
        "dem_dtype": dem.dtype,
        "pilot_features": domain.n_features,
        "pilot_coverage_by_dem": domain.coverage_fraction,
        "processing_extent_bounds": list(domain.extent_bounds),
        "requested_extent_bounds": list(domain.requested_bounds),
        "source_window": None if domain.window is None else [
            int(domain.window.col_off), int(domain.window.row_off), int(domain.window.width), int(domain.window.height)],
        "buffer": domain.buffer_info,
        "buffer_truncated_sides": domain.truncated_sides,
    }


def _stage_results(summary: Dict[str, Any], executor: StageExecutor, config: Config) -> None:
    """Results of every stage with a current fingerprint (this run or a previous one)."""
    res = {name: executor.result(name) for name in executor.specs}
    stages = summary["stages"]
    for name in ("dem_reprojection", "drainage", "hand", "potential_floodplain", "basins", "rem_samples", "rem_surface", "rem"):
        if res.get(name):
            stages[name] = res[name]
    if res.get("conditioning"):
        stages["conditioning"] = {"method": config.processing.conditioning_method, **res["conditioning"]}
    if res.get("flow_direction") or res.get("flow_accumulation"):
        stages["flow_routing"] = {"algorithm": config.processing.flow_algorithm,
                                  "direction": res.get("flow_direction"), "accumulation": res.get("flow_accumulation")}
    summary["stages_reused_from_previous_run"] = list(executor.reused)
    for name in config.indices:
        section = registered()[name].summarize(config, res)
        if section:
            summary[name] = section


def _products(config: Config, plan) -> Dict[str, Any]:
    """Products of the selected indices (path, or ``None`` when not produced) and the run files."""
    def entry(key: str) -> Any:
        path = plan.paths[key]
        return str(path) if path.exists() else None

    products: Dict[str, Any] = {name: {key: entry(key) for key in registered()[name].products} for name in config.indices}
    products["run_files"] = {k: entry(k) for k in ("processing_log", "processing_area", "stage_manifest", "config_effective")}
    products["run_files"]["processing_summary"] = str(plan.paths["processing_summary"])    # written right after this list
    return products


def _validate_products(config: Config, plan, grid) -> Dict[str, Any]:
    """Re-open the finished products of every selected index and verify them (raises on the first failure)."""
    report = {name: registered()[name].validate_products(config, plan.paths, grid) for name in config.indices}
    log.info("Product validation passed for: %s.", ", ".join(config.indices))
    return report

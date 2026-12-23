"""Orchestration: spatial preparation, shared hydrology, then the selected indices.

    dem_reprojection -> conditioning -> flow_direction -> flow_accumulation -> drainage
    drainage -> hand -> potential floodplain mask                                        [indices: hand]
    drainage -> basins -> rem_samples -> rem_surface -> rem                              [indices: rem]

Shared stages run once; a non-selected index is never computed. Heavy stages are resumable (see
:mod:`stages` and :mod:`manifest`); spatial preparation and the HAND threshold are cheap and always run.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List

import numpy as np
import pyproj
import rasterio

from . import __version__
from .config import Config
from .common.exceptions import WhiteboxError
from .hydrology.routing import (
    compute_flow_accumulation,
    compute_flow_direction,
    drainage_diagnostics,
    extract_drainage,
    resolve_drainage_threshold,
)
from .indices.hand import PRODUCT_TITLE, build_final_mask, compute_hand
from .indices.rem import (
    BASINS_FLAGS, BASINS_TOOL, IDW_METHOD_ID, REM_METHOD_ID, SAMPLING_METHOD_ID, STREAMS_INPUT_NODATA, compute_rem,
    delineate_basins, interpolate_surface, load_samples, sample_drainage, save_samples,
)
from .preparation.inputs import prepare_spatial_domain, read_dem_info, validate_input_files
from .common.logging_utils import WarningCollector, format_duration, get_logger, setup_logging
from .execution.manifest import StageManifest, file_signature, fingerprint
from .execution.outputs import (
    INDEX_PRODUCTS,
    cleanup,
    collect_versions,
    git_commit,
    plan_outputs,
    prepare_output_dirs,
    write_effective_config,
    write_processing_area,
    write_summary,
)
from .hydrology.conditioning import condition_dem, conditioning_plan
from .common.rasters import GridInfo
from .preparation.reprojection import reproject_dem, warp_settings
from .preparation.spatial import cell_geometry
from .execution.stages import StageExecutor, StageSpec
from .hydrology.whitebox import TESTED_WBT_VERSIONS, WhiteboxRunner, parse_version

log = get_logger("pipeline")

#: Raster blocks are read/written sequentially, so a large GDAL block cache is useless.
GDAL_OPTIONS = {"GDAL_CACHEMAX": 256}

LIMITATIONS = [
    "The DEM is reprojected and resampled to the processing CRS/grid before any hydrological operation (unless it "
    "already is on it); elevation values change and results can differ from runs in the original CRS.",
    "Products are topographic approximations; they are NOT observed inundation, hydraulic surfaces, flood "
    "frequency or a validated floodplain boundary.",
    "No validation or accuracy assessment against reference data was performed.",
    "Results depend on DEM vertical accuracy and artefacts (vegetation/building bias, voids, striping).",
    "Results are sensitive to the drainage threshold, resolution, conditioning and processing extent.",
    "A processing buffer cannot guarantee correct upstream hydrology if the DEM does not extend "
    "sufficiently beyond the area of interest; edge effects may remain near the extent boundary.",
    "Single-direction D8 routing is used; flow over very flat terrain depends on WhiteboxTools flat handling.",
]
INDEX_LIMITATIONS = {
    "hand": [
        "The HAND threshold is a user-chosen elevation above drainage, not a measured water level or return period.",
        "Cells whose D8 path leaves the extent without reaching drainage have no HAND value.",
    ],
    "rem": [
        "The REM is DEM minus a surface interpolated from sampled drainage elevations; it is not a water surface.",
        "Euclidean IDW per stream-link basin does not guarantee longitudinal hydrological continuity and does not "
        "respect topographic barriers inside a basin.",
        "The REM depends on the basin units, the sampling interval and the IDW exponent; its reference is the "
        "unconditioned DEM, so it need not agree with HAND (conditioned DEM).",
        "Distances are computed in the processing CRS; unless it is equidistant, they differ from ground distances.",
    ],
}


def _check_wbt_version(pin: Any, version_text: str, warnings: WarningCollector) -> None:
    """Enforce ``execution.whitebox_version`` when set; otherwise warn about untested versions."""
    found = parse_version(version_text)
    if pin is not None:
        if found != pin:
            raise WhiteboxError(
                f"execution.whitebox_version is '{pin}' but the installed WhiteboxTools reports "
                f"'{version_text}'. Install that version or update the configuration."
            )
        return
    if found not in TESTED_WBT_VERSIONS:
        warnings.add(
            f"WhiteboxTools version '{found or version_text}' is not covered by this project's tests "
            f"(tested: {', '.join(TESTED_WBT_VERSIONS)}). Set execution.whitebox_version to pin a validated version."
        )


def _required_tools(config: Config) -> List[str]:
    """WhiteboxTools tools needed by the selected indices."""
    tools = [tool for tool, _ in conditioning_plan(config.processing)]
    tools += ["D8Pointer", "D8FlowAccumulation", "ExtractStreams"]
    if "hand" in config.indices:
        tools.append("ElevationAboveStream")
    if "rem" in config.indices:
        tools.append(BASINS_TOOL)
    return tools


def run_pipeline(config: Config) -> Dict[str, Any]:
    """Run the selected indices and return the processing summary."""
    with rasterio.Env(**GDAL_OPTIONS):
        return _run_pipeline(config)


def _run_pipeline(config: Config) -> Dict[str, Any]:
    """Body of :func:`run_pipeline`, inside the GDAL environment."""
    started = datetime.now(timezone.utc)
    t_start = time.monotonic()
    p = config.processing

    # --- checks that must pass before anything is written or removed ---------
    validate_input_files(config)
    warnings = WarningCollector(deferred=True)     # logged once the log file exists
    t_prep = time.monotonic()
    dem = read_dem_info(config.inputs.dem, warnings)
    domain = prepare_spatial_domain(dem, config, warnings)
    prep_seconds = round(time.monotonic() - t_prep, 2)
    runner = WhiteboxRunner(config.execution.whitebox_executable)
    wbt_version = runner.version()
    runner.verify_tools(_required_tools(config))
    plan = plan_outputs(config)
    if config.execution.whitebox_version is not None:
        _check_wbt_version(config.execution.whitebox_version, wbt_version, warnings)
    prepare_output_dirs(plan, config)
    setup_logging(plan.paths["processing_log"], config.execution.verbose, append=config.execution.resume)

    summary: Dict[str, Any] = {
        "run_id": f"{started:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}",
        "status": "running",
        "pipeline_version": __version__,
        "git_commit": git_commit(),
        "indices": list(config.indices),
        "started_utc": started.isoformat(),
        "configuration": {
            "effective": config.to_dict(),
            "effective_copy": str(plan.paths["effective_config"]),
            "source_file": str(config.source_path) if config.source_path else None,
            "source_sha256": config.source_sha256,
        },
        "inputs": {
            "dem": str(config.inputs.dem),
            "pilot_area": str(config.inputs.pilot_area) if config.inputs.pilot_area else None,
        },
        "stages": {},
    }
    executor = None

    try:
        write_effective_config(plan.paths["effective_config"], config)
        log.info("=== %s | run %s | indices: %s ===", config.project_name, summary["run_id"],
                 ", ".join(config.indices))
        log.info("Using %s", wbt_version)
        _check_wbt_version(config.execution.whitebox_version, wbt_version, warnings)
        if config.execution.resume:
            log.info("Resume mode: up-to-date stages of the previous run will be reused.")

        # --- spatial preparation (validated above) ----------------------------
        warnings.flush()
        mgrid = domain.grid
        cell = cell_geometry(mgrid.pcrs, mgrid.transform, domain.extent_bounds)
        write_processing_area(plan.paths["processing_area"], domain, mgrid.crs)
        width, height = mgrid.width, mgrid.height
        grid = GridInfo(height, width, mgrid.transform, mgrid.crs)
        proc_crs = domain.processing_crs
        log.info("Processing CRS: %s (%s); grid %d x %d cells at %.6g x %.6g %s.", proc_crs.name,
                 proc_crs.authority, width, height, mgrid.res_x, mgrid.res_y, proc_crs.unit_name)
        summary["spatial"] = {
            "source_dem_crs": dem.crs.to_string(),
            "source_dem_resolution_crs_units": list(dem.resolution),
            "processing_crs": proc_crs.describe(),
            "master_grid": mgrid.describe(),
            "resolution": domain.resolution_info,
            "dem_resampling": p.dem_resampling,
            "pilot_source_crs": domain.source_crs,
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
                int(domain.window.col_off), int(domain.window.row_off), int(domain.window.width),
                int(domain.window.height)],
            "buffer": domain.buffer_info,
            "buffer_truncated_sides": domain.truncated_sides,
        }
        thr = resolve_drainage_threshold(p.drainage_threshold_type, p.drainage_threshold_value, cell, warnings)
        log.info("Drainage threshold: %s %g -> %d contributing cells (%.4f km2)",
                 thr["type"], thr["configured_value"], thr["effective_cells"], thr["effective_area_km2"])
        log.info("Spatial preparation finished in %s.", format_duration(prep_seconds))

        # --- shared hydrology stages -----------------------------------------
        paths, work = plan.paths, plan.work_dir
        pilot_sig = (
            {**file_signature(config.inputs.pilot_area), "layer": config.inputs.pilot_layer}
            if config.inputs.pilot_area else None
        )
        wbt_id = parse_version(wbt_version) or wbt_version
        cond_steps = conditioning_plan(p)
        common = {"package": __version__}
        libs = {"numpy": np.__version__}
        fp_ext = fingerprint(
            "dem_reprojection",
            {
                **common,
                "dem": file_signature(config.inputs.dem),
                "processing_crs": mgrid.crs.to_wkt(),
                "grid": {"transform": list(tuple(mgrid.transform))[:6], "width": width, "height": height},
                "resolution": [mgrid.res_x, mgrid.res_y],
                "resampling": "none" if mgrid.identical_to_source else p.dem_resampling,
                "warp": None if mgrid.identical_to_source else warp_settings(),
                "libs": {"gdal": rasterio.__gdal_version__, "rasterio": rasterio.__version__,
                         "proj": pyproj.proj_version_str, **libs},
            },
        )
        fp_cond = fingerprint(
            "conditioning",
            {**common, "method": p.conditioning_method, "steps": cond_steps, "wbt": wbt_id},
            [fp_ext],
        )
        fp_dir = fingerprint("flow_direction", {**common, "wbt": wbt_id}, [fp_cond])
        fp_acc = fingerprint("flow_accumulation", {**common, "wbt": wbt_id}, [fp_dir])
        fp_drain = fingerprint("drainage", {**common, "wbt": wbt_id, "threshold": thr}, [fp_acc, fp_dir])

        manifest = StageManifest(paths["stage_manifest"])
        if config.execution.resume:
            manifest.load()
        executor = StageExecutor(manifest, warnings, config.execution.resume)

        def run_reproject() -> Dict[str, Any]:
            info = reproject_dem(dem, domain, paths["dem_processing_crs"], p.dem_resampling, warnings)
            info["pilot_signature"] = pilot_sig
            return info

        def run_conditioning() -> Dict[str, Any]:
            return condition_dem(runner, p.conditioning_method, cond_steps, paths["dem_processing_crs"],
                                 paths["conditioned_dem"], work, warnings)

        def run_direction() -> Dict[str, Any]:
            return compute_flow_direction(runner, paths["conditioned_dem"], paths["flow_direction"], work, grid,
                                          warnings)

        def run_accumulation() -> Dict[str, Any]:
            return compute_flow_accumulation(runner, paths["flow_direction"], paths["flow_accumulation"], work,
                                             paths["conditioned_dem"], grid, warnings)

        def run_drainage() -> Dict[str, Any]:
            extract_drainage(runner, paths["flow_accumulation"], paths["drainage_network"], work / "drainage_raw.tif",
                             work, thr["effective_cells"], paths["conditioned_dem"], grid, warnings)
            diag = drainage_diagnostics(paths["drainage_network"], paths["flow_direction"], cell)
            log.info("Drainage: %d cells (%.2f%% of the processing area), ~%.1f km.",
                     diag["drainage_cells"], diag["percent_of_processing_area"], diag["approx_length_km"])
            return {"threshold": thr, "diagnostics": diag}

        for spec in (
            StageSpec("dem_reprojection", "DEM on the processing grid", [paths["dem_processing_crs"]],
                      fp_ext, [], run_reproject),
            StageSpec("conditioning", f"hydrological conditioning ({p.conditioning_method})",
                      [paths["conditioned_dem"]], fp_cond, ["dem_reprojection"], run_conditioning),
            StageSpec("flow_direction", "D8 flow direction", [paths["flow_direction"]], fp_dir,
                      ["conditioning"], run_direction),
            StageSpec("flow_accumulation", "D8 flow accumulation", [paths["flow_accumulation"]], fp_acc,
                      ["flow_direction"], run_accumulation),
            StageSpec("drainage", "drainage network", [paths["drainage_network"]], fp_drain,
                      ["flow_accumulation", "flow_direction"], run_drainage),
        ):
            executor.add(spec)

        # --- HAND -------------------------------------------------------------
        if "hand" in config.indices:
            def run_hand() -> Dict[str, Any]:
                return compute_hand(runner, paths["conditioned_dem"], paths["drainage_network"], paths["hand"],
                                    work, grid, warnings)

            fp_hand = fingerprint("hand", {**common, "wbt": wbt_id}, [fp_cond, fp_drain])
            executor.add(StageSpec("hand", "HAND", [paths["hand"]], fp_hand, ["conditioning", "drainage"], run_hand))
            executor.ensure("hand")

            log.info("HAND threshold (%g %s) and clipping.", p.hand_threshold, config.inputs.vertical_units)
            t_mask = time.monotonic()
            final = build_final_mask(paths["hand"], domain.pilot, p.hand_threshold, paths["potential_floodplain"],
                                     config.inputs.vertical_units, cell)
            executor.timings["floodplain"] = {"status": "run", "seconds": round(time.monotonic() - t_mask, 2)}
            log.info("Floodplain mask finished in %s.", format_duration(time.monotonic() - t_mask))
            summary["stages"]["floodplain"] = {
                "title": PRODUCT_TITLE, "hand_threshold": p.hand_threshold,
                "hand_threshold_units": config.inputs.vertical_units, **final,
            }

        # --- REM (independent of HAND) ---------------------------------------
        if "rem" in config.indices:
            rem = p.rem
            fp_basins = fingerprint(
                "basins",
                {**common, "wbt": wbt_id, "tool": BASINS_TOOL, "flags": BASINS_FLAGS,
                 "inputs": ["flow_direction", "drainage_network"], "streams_nodata": STREAMS_INPUT_NODATA},
                [fp_dir, fp_drain],
            )
            fp_samples = fingerprint(
                "rem_samples",
                {**common, "method": SAMPLING_METHOD_ID, "interval": rem.sampling_interval_pixels, "libs": libs,
                 "crs": mgrid.crs.to_wkt(), "resolution": [mgrid.res_x, mgrid.res_y]},
                [fp_basins, fp_drain, fp_ext],
            )
            fp_surface = fingerprint(
                "rem_surface", {**common, "method": IDW_METHOD_ID, "power": rem.idw_power, "libs": libs},
                [fp_samples, fp_basins, fp_ext],
            )
            fp_rem = fingerprint("rem", {**common, "method": REM_METHOD_ID, "libs": libs}, [fp_surface, fp_ext])

            def run_basins() -> Dict[str, Any]:
                return delineate_basins(runner, paths["flow_direction"], paths["drainage_network"], paths["basins"],
                                        work, grid, warnings)

            def run_samples() -> Dict[str, Any]:
                table, stats = sample_drainage(paths["drainage_network"], paths["dem_processing_crs"],
                                               paths["basins"], rem.sampling_interval_pixels)
                save_samples(paths["rem_samples"], table, stats)
                return stats

            def run_surface() -> Dict[str, Any]:
                return interpolate_surface(load_samples(paths["rem_samples"]), paths["basins"],
                                           paths["dem_processing_crs"], paths["rem_drainage_surface"], grid,
                                           rem.idw_power, warnings)

            def run_rem() -> Dict[str, Any]:
                return compute_rem(paths["dem_processing_crs"], paths["rem_drainage_surface"], paths["rem"], grid,
                                   warnings)

            for spec in (
                StageSpec("basins", f"stream-link basins ({BASINS_TOOL})", [paths["basins"]], fp_basins,
                          ["flow_direction", "drainage"], run_basins),
                StageSpec("rem_samples", "REM drainage sampling", [paths["rem_samples"]], fp_samples,
                          ["basins", "drainage", "dem_reprojection"], run_samples),
                StageSpec("rem_surface", "REM IDW surface (per basin)", [paths["rem_drainage_surface"]], fp_surface,
                          ["rem_samples", "basins", "dem_reprojection"], run_surface),
                StageSpec("rem", "REM (DEM - IDW surface)", [paths["rem"]], fp_rem,
                          ["rem_surface", "dem_reprojection"], run_rem),
            ):
                executor.add(spec)
            executor.ensure("rem")

        executor.collect_reused(list(executor.specs))
        executor.timings["spatial_preparation"] = {"status": "run", "seconds": prep_seconds}
        cached = executor.result("dem_reprojection") or {}
        if "dem_reprojection" in executor.reused and cached.get("pilot_signature") != pilot_sig:
            warnings.add("The pilot area changed since the reused DEM stage ran; its pilot-cell statistics refer "
                         "to the previous pilot area (the floodplain mask always uses the current one).")
        for index, keys in INDEX_PRODUCTS.items():
            if index not in config.indices:
                left = [str(paths[k]) for k in keys if paths[k].exists()]
                if left:
                    warnings.add(f"Files of the non-selected index '{index}' from a previous run are still in the "
                                 f"output directory and do NOT belong to this run: {', '.join(left)}")

        cleanup(plan)
        skipped = {k for index, keys in INDEX_PRODUCTS.items() if index not in config.indices for k in keys}
        summary["outputs"] = {k: str(v) for k, v in paths.items()
                              if k not in skipped and (v.exists() or k == "processing_summary")}
        summary["status"] = "success"
    except KeyboardInterrupt:
        summary["status"], summary["error"] = "interrupted", "KeyboardInterrupt"
        log.error("Interrupted. Completed stages are kept; set execution.resume: true and run again to continue.")
        raise
    except Exception as exc:
        summary["status"], summary["error"] = "failed", f"{type(exc).__name__}: {exc}"
        log.error("Processing failed: %s", exc)
        if executor is not None and executor.manifest.entries:
            log.error("Completed stages are kept. Fix the problem and set execution.resume: true to continue.")
        raise
    finally:
        finished = datetime.now(timezone.utc)
        summary["finished_utc"] = finished.isoformat()
        summary["duration_seconds"] = round(time.monotonic() - t_start, 2)
        summary["software_versions"] = collect_versions(wbt_version)
        summary["whitebox_calls"] = runner.calls
        if executor is not None:
            for name in executor.specs:
                result = executor.result(name)
                if result:
                    summary["stages"][name] = result
            summary["stage_timings"] = executor.timings
            summary["stages_reused_from_previous_run"] = list(executor.reused)
        summary["warnings"] = warnings.messages
        summary["limitations"] = LIMITATIONS + [t for i in config.indices for t in INDEX_LIMITATIONS[i]]
        write_summary(plan.paths["processing_summary"], summary)
        log.info("Run %s finished with status '%s' in %s.", summary["run_id"], summary["status"],
                 format_duration(time.monotonic() - t_start))

    return summary

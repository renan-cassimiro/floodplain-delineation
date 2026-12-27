"""HAND index: Height Above Nearest Drainage and the potential-floodplain mask.

HAND(x) = Z(x) - Z_drain(x), with Z_drain the elevation of the nearest drainage cell reached by following the
D8 flow path downslope (WhiteboxTools ``ElevationAboveStream`` on the conditioned DEM). Units are the vertical
units of the DEM. Drainage cells have HAND = 0; cells whose D8 path leaves the extent without reaching the
network are nodata; negative values, if any, are counted and reported, never removed.

The potential-floodplain mask is ``1`` where ``HAND <= threshold`` (inclusive), ``0`` where ``HAND > threshold``
and ``255`` for nodata, clipped to the pilot window. It is a topographic classification, not observed inundation,
a hydraulic simulation or a validated floodplain boundary.

Validation and statistics are computed block by block. HAND percentiles come from a fine histogram (100 000 bins
between the minimum and the maximum), i.e. they are accurate to one bin width, which is reported.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import rasterio
from affine import Affine
from rasterio.features import geometry_mask
from rasterio.windows import Window, from_bounds, transform as window_transform
from shapely.geometry.base import BaseGeometry

from ..configuration.config import Config, check_number, check_section
from ..exceptions import ProcessingError
from ..execution.pipeline import StageSpec, fingerprint
from ..execution.logging import WarningCollector, get_logger
from ..spatial.rasters import (
    HISTOGRAM_BINS, GridInfo, check_product_grid, count_nonfinite, create_raster, ensure_same_grid, histogram_quantile, row_stripes,
    shift_rows, valid_mask,
)
from ..spatial.preprocessing import CellGeometry
from ..wbt import WhiteboxRunner
from . import INTERMEDIATE, PRODUCT, IndexSpec

log = get_logger("hand")


PERCENTILES = (("p05", 0.05), ("p25", 0.25), ("median", 0.50), ("p75", 0.75), ("p95", 0.95))


def compute_hand(
    runner: WhiteboxRunner, cond_dem: Path, drainage: Path, out_path: Path, work_dir: Path,
    grid: GridInfo, warnings: WarningCollector,
) -> Dict[str, Any]:
    """HAND from the conditioned DEM and the drainage network (WhiteboxTools ``ElevationAboveStream``).

    Validates the footprint, that drainage cells are 0, counts negative values and cells without association,
    and returns exact statistics (percentiles from a fine histogram).
    """
    runner.run_raster(
        "ElevationAboveStream", [f"--dem={cond_dem}", f"--streams={drainage}"],
        work_dir=work_dir, output=out_path,
    )
    ensure_same_grid(grid, out_path, "HAND", warnings)

    # ---- pass 1: footprint checks, drainage consistency, count/min/max/mean/variance ----
    n_valid = n_dem_valid = n_extra = n_unassoc = n_neg = 0
    bad_drain = drain_cells = drain_nodata = 0
    lo, hi = np.inf, -np.inf
    mean, m2 = 0.0, 0.0
    with rasterio.open(cond_dem) as ref, rasterio.open(drainage) as dsrc, rasterio.open(out_path) as src:
        for win in row_stripes(src.height, src.width, 32):
            hand = src.read(1, window=win)
            valid = valid_mask(hand, src.nodata)
            dem_valid = valid_mask(ref.read(1, window=win), ref.nodata)
            drain = dsrc.read(1, window=win)
            n_dem_valid += int(dem_valid.sum())
            n_extra += int((valid & ~dem_valid).sum())
            n_unassoc += int((dem_valid & ~valid).sum())
            on_drain = drain == 1
            drain_cells += int(on_drain.sum())
            drain_nodata += int((on_drain & ~valid).sum())
            bad_drain += int((np.abs(hand[on_drain & valid].astype(np.float64)) > 1e-6).sum())
            v = hand[valid].astype(np.float64)
            if v.size:
                n_neg += int((v < -1e-6).sum())
                lo, hi = min(lo, float(v.min())), max(hi, float(v.max()))
                m_b = float(v.mean())
                m2_b = float(((v - m_b) ** 2).sum())
                tot = n_valid + v.size
                delta = m_b - mean
                mean += delta * v.size / tot
                m2 += m2_b + delta * delta * n_valid * v.size / tot
                n_valid = tot
    if n_extra:
        raise ProcessingError("HAND has valid values on cells that are nodata in the conditioned DEM.")
    if n_valid == 0:
        raise ProcessingError(
            "HAND raster has no valid cells (all nodata). Check the drainage threshold and the conditioned DEM."
        )
    if bad_drain or drain_nodata:
        raise ProcessingError(
            f"Unexpected HAND on drainage cells: {bad_drain} non-zero, "
            f"{drain_nodata} nodata. HAND must be 0 on drainage cells."
        )
    if n_unassoc:
        warnings.add(
            f"{n_unassoc} valid DEM cell(s) ({100 * n_unassoc / n_dem_valid:.2f}%) have no associated drainage "
            "cell (their flow path leaves the extent or ends without reaching drainage); HAND is nodata there "
            "and they stay nodata in the final map."
        )
    if n_neg:
        warnings.add(f"{n_neg} cell(s) have negative HAND (terrain below its associated drainage cell).")

    # ---- pass 2: histogram for percentiles ----
    counts = np.zeros(HISTOGRAM_BINS, dtype=np.int64)
    bin_width = (hi - lo) / HISTOGRAM_BINS if hi > lo else 0.0
    if hi > lo:
        with rasterio.open(out_path) as src:
            for win in row_stripes(src.height, src.width, 16):
                hand = src.read(1, window=win)
                v = hand[valid_mask(hand, src.nodata)].astype(np.float64)
                counts += np.histogram(v, bins=HISTOGRAM_BINS, range=(lo, hi))[0]
        pct = {name: histogram_quantile(counts, lo, bin_width, q) for name, q in PERCENTILES}
    else:
        pct = {name: float(lo) for name, _ in PERCENTILES}

    stats = {
        "units": "vertical units of the DEM",
        "valid_cells": n_valid,
        "cells_without_drainage_association": n_unassoc,
        "negative_cells": n_neg,
        "min": float(lo),
        "max": float(hi),
        "mean": float(mean),
        "std": float(np.sqrt(m2 / n_valid)),
        **pct,
        "percentile_method": f"histogram with {HISTOGRAM_BINS} bins (bin width {bin_width:.6g})",
        "association": "nearest downslope drainage cell along the D8 flow path (ElevationAboveStream)",
    }
    log.info("HAND: min %.3f, median %.3f, max %.3f (DEM vertical units) over %d cells.",
             stats["min"], stats["median"], stats["max"], n_valid)
    return stats


# --------------------------------------------------------------------------- #
# Potential-floodplain mask
# --------------------------------------------------------------------------- #
MASK_NODATA = 255
TILE = 512   # tile size of the (large) final raster
PRODUCT_TITLE = "Preliminary potentially inundatable floodplain map (HAND threshold)"
PRODUCT_DESCRIPTION = (
    "Topographic approximation: 1 where HAND <= threshold, 0 where HAND > threshold, 255 = nodata. "
    "Not observed inundation, not a hydraulic simulation, not a validated floodplain boundary."
)


def apply_hand_threshold(hand: np.ndarray, valid: np.ndarray, threshold: float) -> np.ndarray:
    """Binary mask (uint8) from HAND. Invalid cells become ``MASK_NODATA`` (never 0 or 1).

    The comparison is inclusive (``HAND <= threshold``) and done in the HAND array's own
    floating-point precision, so a stored value equal to the threshold is floodplain.
    """
    if hand.shape != valid.shape:
        raise ProcessingError("HAND array and validity mask must have the same shape.")
    if not np.issubdtype(hand.dtype, np.floating):
        hand = hand.astype(np.float64)
    out = np.full(hand.shape, MASK_NODATA, dtype=np.uint8)
    thr = hand.dtype.type(threshold)
    with np.errstate(invalid="ignore"):
        out[valid] = (hand[valid] <= thr).astype(np.uint8)
    return out


def pilot_window(pilot: BaseGeometry, transform: Affine, shape: Tuple[int, int]) -> Window:
    """Smallest integer window (on the processing grid) covering the pilot geometry."""
    w = from_bounds(*pilot.bounds, transform=transform)
    eps = 1e-6
    c0 = max(0, math.floor(w.col_off + eps))
    r0 = max(0, math.floor(w.row_off + eps))
    c1 = min(shape[1], math.ceil(w.col_off + w.width - eps))
    r1 = min(shape[0], math.ceil(w.row_off + w.height - eps))
    if c1 <= c0 or r1 <= r0:
        raise ProcessingError("Pilot area lies outside the processing grid.")
    return Window(c0, r0, c1 - c0, r1 - r0)


def build_final_mask(
    hand_path: Path, pilot: BaseGeometry, threshold: float, out_path: Path,
    vertical_units: str, cell: CellGeometry,
) -> Dict[str, Any]:
    """Create ``potential_floodplain.tif`` from the HAND raster, block by block.

    Only the pilot's bounding window is read and written; a cell belongs to the pilot area when
    its centre lies inside the polygon. The output is tiled (512x512) and DEFLATE-compressed when
    the window is large enough for that to make sense.
    """
    with rasterio.open(hand_path) as src:
        win = pilot_window(pilot, src.transform, (src.height, src.width))
        sub_t = window_transform(win, src.transform)
        height, width = int(win.height), int(win.width)
        tiled = height >= TILE and width >= TILE
        pilot_miny, pilot_maxy = pilot.bounds[1], pilot.bounds[3]
        n_fp = n_non = n_nodata = n_inside = 0
        try:
            with create_raster(
                out_path, height=height, width=width, dtype="uint8", transform=sub_t, crs=src.crs,
                nodata=MASK_NODATA, compress="deflate", tiled=tiled,
                tags={
                    "TITLE": PRODUCT_TITLE,
                    "DESCRIPTION": PRODUCT_DESCRIPTION,
                    "CLASS_VALUES": "1=potential floodplain (HAND<=threshold); 0=outside; 255=nodata",
                    "HAND_THRESHOLD": threshold,
                    "HAND_THRESHOLD_UNITS": vertical_units,
                },
                description="potential_floodplain",
            ) as dst:
                for stripe in row_stripes(height, width, 24, align=TILE if tiled else 1):
                    r0, rows = int(stripe.row_off), int(stripe.height)
                    hand = src.read(1, window=Window(win.col_off, win.row_off + r0, width, rows))
                    mask = apply_hand_threshold(hand, valid_mask(hand, src.nodata), threshold)
                    t = shift_rows(sub_t, r0)
                    if t.f + t.e * rows <= pilot_maxy and t.f >= pilot_miny:
                        inside = ~geometry_mask([pilot], out_shape=mask.shape, transform=t, all_touched=False)
                    else:
                        inside = np.zeros(mask.shape, dtype=bool)
                    mask[~inside] = MASK_NODATA
                    n_inside += int(inside.sum())
                    n_fp += int((mask == 1).sum())
                    n_non += int((mask == 0).sum())
                    n_nodata += int((mask == MASK_NODATA).sum())
                    dst.write(mask, 1, window=stripe)
                if n_inside == 0:
                    raise ProcessingError("The pilot area is smaller than one cell; no cell centre falls inside it.")
                if n_fp + n_non == 0:
                    raise ProcessingError(
                        "No valid HAND cells fall inside the pilot area; the floodplain mask would be entirely nodata."
                    )
        except Exception:
            out_path.unlink(missing_ok=True)
            raise
    area_factor = cell.area_km2
    log.info("Potential floodplain: %d cells (%.3f km2) of %d valid cells in the pilot area.",
             n_fp, n_fp * area_factor, n_fp + n_non)
    return {
        "path": str(out_path),
        "shape": [height, width],
        "dtype": "uint8",
        "nodata": MASK_NODATA,
        "floodplain_cells": n_fp,
        "non_floodplain_cells": n_non,
        "nodata_cells_in_extent": n_nodata,
        "floodplain_fraction_of_valid": n_fp / (n_fp + n_non),
        "floodplain_area_km2": n_fp * area_factor,
        "area_note": "cell-count x nominal cell area" + (" (approximate: geographic CRS)" if cell.geographic else ""),
    }


# --------------------------------------------------------------------------- #
# Registration of the index (configuration, stages, summary, product validation)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HandConfig:
    """HAND index: cells with ``HAND <= threshold`` form the potential-floodplain mask."""

    threshold: float


def parse_params(data: Any) -> HandConfig:
    """Validate ``processing.hand``."""
    section = check_section(data, "processing.hand", ("threshold",))
    return HandConfig(threshold=check_number(section["threshold"], "processing.hand.threshold", minimum=0.0, inclusive=True))


def build_stages(c: Any) -> List[StageSpec]:
    """Resumable stages of the HAND index: the HAND raster and the potential-floodplain mask."""
    cfg, paths = c.config, c.paths
    threshold, units = cfg.processing.index_params["hand"].threshold, cfg.inputs.vertical_units
    c.fp["hand"] = fingerprint("hand", {**c.common, "wbt": c.wbt_id}, [c.fp["conditioning"], c.fp["drainage"]])
    c.fp["potential_floodplain"] = fingerprint(
        "potential_floodplain", {**c.common, "threshold": threshold, "units": units, "pilot": c.pilot_sig}, [c.fp["hand"]])

    def hand() -> Dict[str, Any]:
        return compute_hand(c.runner, paths["conditioned_dem"], paths["drainage_network"], paths["hand"], c.work, c.grid, c.warnings)

    def mask() -> Dict[str, Any]:
        stats = build_final_mask(paths["hand"], c.domain.pilot, threshold, paths["potential_floodplain"], units, c.cell)
        return {"hand_threshold": threshold, "hand_threshold_units": units, **stats}

    return [
        StageSpec("hand", "HAND", [paths["hand"]], c.fp["hand"], ["conditioning", "drainage"], hand),
        StageSpec("potential_floodplain", "potential-floodplain mask", [paths["potential_floodplain"]],
                  c.fp["potential_floodplain"], ["hand"], mask),
    ]


def summarize(config: Config, results: Dict[str, Any]) -> Dict[str, Any]:
    """HAND section of the processing summary (empty when the mask was not produced)."""
    if not results.get("potential_floodplain"):
        return {}
    return {"threshold": config.processing.index_params["hand"].threshold, "units": config.inputs.vertical_units,
            "product": PRODUCT_TITLE}


def validate_products(config: Config, paths: Dict[str, Path], grid: GridInfo) -> Dict[str, Any]:
    """Re-open the HAND products and verify them: types, nodata, grid, finite values and the threshold rule.

    The mask must contain only 0, 1 and 255; every cell it classifies must have a valid HAND; ``1`` implies
    ``HAND <= threshold`` and ``0`` implies ``HAND > threshold`` (the threshold is inclusive).
    """
    threshold = config.processing.index_params["hand"].threshold
    hand_info = check_product_grid(paths["hand"], grid, label="HAND", dtype="float")
    mask_info = check_product_grid(paths["potential_floodplain"], grid, label="potential floodplain mask", dtype="uint8",
                                   nodata=MASK_NODATA, cropped=True)
    bad = count_nonfinite(paths["hand"])
    if bad:
        raise ProcessingError(f"Product validation failed for HAND ({paths['hand']}): {bad} NaN/inf value(s) outside the declared nodata.")
    counts = {0: 0, 1: 0, MASK_NODATA: 0}
    with rasterio.open(paths["hand"]) as h, rasterio.open(paths["potential_floodplain"]) as m:
        for win in row_stripes(m.height, m.width, 16):
            mask = m.read(1, window=win)
            hand = h.read(1, window=Window(mask_info["col_offset"], mask_info["row_offset"] + int(win.row_off), m.width, int(win.height)))
            hv = valid_mask(hand, h.nodata)
            values = {int(v) for v in np.unique(mask)}
            if not values <= set(counts):
                raise ProcessingError(f"Product validation failed for the mask ({paths['potential_floodplain']}): unexpected values {sorted(values - set(counts))}.")
            for v in counts:
                counts[v] += int((mask == v).sum())
            classified = mask != MASK_NODATA
            if (classified & ~hv).any():
                raise ProcessingError("Product validation failed for the mask: cells classified 0/1 have no valid HAND.")
            if ((mask == 1) & hv & (hand > threshold)).any() or ((mask == 0) & hv & (hand <= threshold)).any():
                raise ProcessingError("Product validation failed for the mask: it disagrees with 'HAND <= threshold'.")
    return {"hand": hand_info, "potential_floodplain": {**mask_info, "cells_floodplain": counts[1], "cells_non_floodplain": counts[0],
                                                          "cells_nodata": counts[MASK_NODATA]}}


LIMITATIONS = (
    "The potential-floodplain mask is a preliminary topographic approximation of potentially inundatable terrain; it "
    "is NOT observed inundation, a hydraulic simulation, or a validated floodplain boundary.",
    "The HAND threshold is a user-chosen elevation above drainage, not a measured water level or flood return period.",
)

SPEC = IndexSpec(
    name="hand",
    parse_params=parse_params,
    params_to_dict=lambda p: {"threshold": p.threshold},
    required_hint="threshold",
    files={"hand": (INTERMEDIATE, "hand.tif"), "potential_floodplain": (PRODUCT, "potential_floodplain.tif")},
    products=("hand", "potential_floodplain"),
    tools=lambda params: ["ElevationAboveStream"],
    build_stages=build_stages,
    final_stage="potential_floodplain",
    summarize=summarize,
    validate_products=validate_products,
    limitations=LIMITATIONS,
)

"""D8 flow direction and flow accumulation (WhiteboxTools), validated block by block.

* ``D8Pointer`` -> flow direction (WhiteboxTools default, non-ESRI scheme:
  1=NE, 2=E, 4=SE, 8=S, 16=SW, 32=W, 64=NW, 128=N, 0=no downstream neighbour).
* ``D8FlowAccumulation`` (from that pointer, output type 'cells') -> contributing cells, where each cell counts
  itself (minimum value is 1).

Validations read the rasters block by block (full-width row stripes) and compare their nodata footprint with the
conditioned DEM, which is passed as a *path* (``reference``), so memory use does not depend on the raster size.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import numpy as np
import rasterio

from ..exceptions import ProcessingError
from ..execution.logging import WarningCollector, get_logger
from ..spatial.rasters import GridInfo, ensure_same_grid, row_stripes, valid_mask
from ..wbt import WhiteboxRunner

log = get_logger("flow")

D8_CODES = (0, 1, 2, 4, 8, 16, 32, 64, 128)
D8_CARDINAL_EW = (2, 32)
D8_CARDINAL_NS = (8, 128)
D8_DIAGONAL = (1, 4, 16, 64)

FLOAT32_EXACT_INT_LIMIT = 2 ** 24
#: Relative tolerance for accumulation sanity checks: float32 cannot store cell counts above
#: 2^24 exactly (relative error <= 6e-8), so a strict ``max <= valid_cells`` test could fail by rounding.
ACCUMULATION_RTOL = 1e-6


def compute_flow_direction(
    runner: WhiteboxRunner, cond_dem: Path, out_path: Path, work_dir: Path,
    grid: GridInfo, warnings: WarningCollector,
) -> Dict[str, Any]:
    """D8 flow direction of the conditioned DEM (WhiteboxTools ``D8Pointer``), validated block by block.

    The pointer must share the DEM's nodata footprint and contain only the documented D8 codes.
    """
    runner.run_raster("D8Pointer", [f"--dem={cond_dem}"], work_dir=work_dir, output=out_path)
    ensure_same_grid(grid, out_path, "Flow direction", warnings)
    n_mismatch = n_valid = n_no_dir = 0
    codes = set()
    with rasterio.open(cond_dem) as ref, rasterio.open(out_path) as src:
        for win in row_stripes(src.height, src.width, 16):
            ptr = src.read(1, window=win)
            valid = valid_mask(ptr, src.nodata)
            n_mismatch += int((valid != valid_mask(ref.read(1, window=win), ref.nodata)).sum())
            v = ptr[valid]
            n_valid += int(v.size)
            n_no_dir += int((v == 0).sum())
            codes.update(int(c) for c in np.unique(v))
    if n_mismatch:
        raise ProcessingError(
            f"Flow direction nodata footprint differs from the conditioned DEM in {n_mismatch} cell(s)."
        )
    unexpected = sorted(c for c in codes if c not in D8_CODES)
    if unexpected:
        raise ProcessingError(f"Flow direction contains unexpected D8 codes: {unexpected}.")
    log.info("Flow direction: %d valid cells, %d without a downstream neighbour (edges/outlets/unresolved flats).",
             n_valid, n_no_dir)
    return {"tool": "D8Pointer", "scheme": "WhiteboxTools default (non-ESRI)", "cells_without_direction": n_no_dir}


def compute_flow_accumulation(
    runner: WhiteboxRunner, fdir: Path, out_path: Path, work_dir: Path,
    reference: Path, grid: GridInfo, warnings: WarningCollector,
) -> Dict[str, Any]:
    """D8 flow accumulation in cells (each cell counts itself) from the pointer, validated block by block."""
    runner.run_raster(
        "D8FlowAccumulation", [f"--input={fdir}", "--pntr", "--out_type=cells"],
        work_dir=work_dir, output=out_path,
    )
    ensure_same_grid(grid, out_path, "Flow accumulation", warnings)
    n_mismatch = n_valid = 0
    lo = hi = None
    with rasterio.open(reference) as ref, rasterio.open(out_path) as src:
        dtype = src.dtypes[0]
        for win in row_stripes(src.height, src.width, 16):
            acc = src.read(1, window=win)
            valid = valid_mask(acc, src.nodata)
            n_mismatch += int((valid != valid_mask(ref.read(1, window=win), ref.nodata)).sum())
            v = acc[valid]
            if v.size:
                n_valid += int(v.size)
                lo = float(v.min()) if lo is None else min(lo, float(v.min()))
                hi = float(v.max()) if hi is None else max(hi, float(v.max()))
    if n_mismatch:
        raise ProcessingError(
            f"Flow accumulation nodata footprint differs from the conditioned DEM in {n_mismatch} cell(s)."
        )
    if lo is None or lo < 1 - ACCUMULATION_RTOL or hi > n_valid * (1 + ACCUMULATION_RTOL) + 1:
        raise ProcessingError(
            f"Flow accumulation values out of range (min {lo}, max {hi}, valid cells {n_valid})."
        )
    if hi > FLOAT32_EXACT_INT_LIMIT and dtype == "float32":
        warnings.add("Flow accumulation exceeds 2^24 cells stored as float32; cell counts lose integer precision.")
    return {"tool": "D8FlowAccumulation", "out_type": "cells", "max_accumulation_cells": float(hi)}

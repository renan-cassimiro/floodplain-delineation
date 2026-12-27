"""Shared synthetic fixtures. No real datasets are used anywhere in the test suite."""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path

# The project is not installed as a package: the tests import it from the project root.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

NODATA = -9999.0
X0, Y0, RES = 500000.0, 9000000.0, 30.0
CRS = "EPSG:32720"

def write_dem(path: Path, array, *, crs=CRS, res=RES, x0=X0, y0=Y0, nodata=NODATA, dtype=None, transform=None):
    array = np.asarray(array)
    if dtype is not None:
        array = array.astype(dtype)
    with rasterio.open(
        path, "w", driver="GTiff", height=array.shape[0], width=array.shape[1], count=1,
        dtype=array.dtype, crs=crs, transform=transform or from_origin(x0, y0, res, res), nodata=nodata,
    ) as dst:
        dst.write(array, 1)
    return path

def write_gpkg(path: Path, geoms, *, crs=CRS, layer="pilot"):
    gpd.GeoDataFrame({"id": range(len(geoms))}, geometry=list(geoms), crs=crs).to_file(path, layer=layer, driver="GPKG")
    return path

def valley_terrain(height=120, width=150, seed=1) -> np.ndarray:
    """Smooth synthetic valley draining west->east (float32), without nodata."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:height, 0:width].astype("float64")
    center = height * 0.5 + 8 * np.sin(x / 30.0)
    walls = np.clip(np.abs(y - center) - 8, 0, None) * 0.6
    noise = rng.normal(0, 0.2, (height, width))
    k = 3
    pad = np.pad(noise, k, mode="reflect")
    smooth = sum(pad[i : i + height, j : j + width] for i in range(2 * k + 1) for j in range(2 * k + 1)) / (2 * k + 1) ** 2
    return (30.0 + (width - x) * 0.02 + walls + smooth * 3).astype("float32")

def config_dict(tmp_path: Path, dem: Path, gpkg: Path, **over):
    cfg = {
        "indices": ["hand"],
        "inputs": {"dem": str(dem), "pilot_area": str(gpkg), "pilot_layer": None, "vertical_units": "meters"},
        "processing": {
            "buffer_distance": 600,
            "buffer_units": "meters",
            "crs": CRS,                       # fixtures are already in the processing CRS: window copy, no resampling
            "conditioning": {"method": "breach"},
            "flow": {"algorithm": "d8"},
            "drainage": {"threshold_type": "cells", "threshold_value": 150},
            "hand": {"threshold": 3},
        },
        "outputs": {"directory": str(tmp_path / "out")},
        "execution": {"overwrite": False, "verbose": False},
    }
    indices = over.pop("indices", None)
    if indices is not None:                         # keep the conditional sections consistent with the selection
        cfg["indices"] = list(indices)
        if "rem" in indices:
            cfg["processing"]["rem"] = {"sampling_interval_pixels": 3, "idw_power": 2.0}
        if "hand" not in indices:
            del cfg["processing"]["hand"]
    for dotted, value in over.items():
        node = cfg
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    return cfg

@pytest.fixture
def base_cfg(tmp_path):
    """A valid configuration dict pointing at (not necessarily existing) files."""
    return copy.deepcopy(config_dict(tmp_path, tmp_path / "dem.tif", tmp_path / "pilot.gpkg"))

@pytest.fixture
def valley_dataset(tmp_path):
    """DEM + pilot GPKG on the same CRS; pilot leaves a margin for the buffer."""
    arr = valley_terrain()
    dem = write_dem(tmp_path / "dem.tif", arr)
    h, w = arr.shape
    pilot = box(X0 + 30 * RES, Y0 - (h - 30) * RES, X0 + (w - 30) * RES, Y0 - 30 * RES)
    gpkg = write_gpkg(tmp_path / "pilot.gpkg", [pilot])
    return dem, gpkg, arr

def wbt_executable_available() -> bool:
    try:
        from src.wbt import locate_executable

        locate_executable()
        return True
    except Exception:
        return False

requires_wbt = pytest.mark.skipif(not wbt_executable_available(), reason="WhiteboxTools executable not available")

# The fake WhiteboxTools executable must be executable; archives/zip extraction can drop the bit.
try:
    os.chmod(Path(__file__).parent / "fake_wbt.py", 0o755)
except OSError:  # pragma: no cover
    pass


def clip_to_pilot(mask, pilot, transform, nodata=255):
    """Whole-array REFERENCE for the block-wise final mask: crop to the pilot window, cells outside -> nodata.

    Kept in the tests (not in the package) because production code works block by block; the tests assert that
    both give the same result.
    """
    from rasterio.features import geometry_mask
    from rasterio.windows import transform as window_transform

    from src.indices.hand import pilot_window

    win = pilot_window(pilot, transform, mask.shape)
    sub_t = window_transform(win, transform)
    r0, c0 = int(win.row_off), int(win.col_off)
    sub = mask[r0:r0 + int(win.height), c0:c0 + int(win.width)].copy()
    inside = ~geometry_mask([pilot], out_shape=sub.shape, transform=sub_t, all_touched=False)
    sub[~inside] = nodata
    return sub, sub_t


def pytest_configure(config):
    """Register the marker of the tests that need the real WhiteboxTools executable."""
    config.addinivalue_line("markers", "wbt: integration test that requires the WhiteboxTools executable")

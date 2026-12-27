"""Index selection (hand / rem / both), the output layout, REM correctness and resume invalidation (real WhiteboxTools)."""

import numpy as np
import pytest
import rasterio

from conftest import NODATA, RES, X0, Y0, box, config_dict, requires_wbt, valley_terrain, write_dem, write_gpkg
from src.spatial import rasters
from src.configuration.config import parse_config
from src.indices.rem import load_samples
from src.execution.pipeline import run_pipeline
from src.wbt import WhiteboxRunner

pytestmark = [requires_wbt, pytest.mark.wbt]
SHARED = ["dem_reprojection", "conditioning", "flow_direction", "flow_accumulation", "drainage"]
HAND_STAGES = SHARED + ["hand", "potential_floodplain"]
REM_STAGES = ["basins", "rem_samples", "rem_surface", "rem"]
BOTH = ("hand", "rem")


@pytest.fixture
def dataset(tmp_path):
    arr = valley_terrain()
    arr[20:24, 40:44] = NODATA                                 # a nodata hole inside the processing window, away from the valley
    dem = write_dem(tmp_path / "dem.tif", arr)
    h, w = arr.shape
    gpkg = write_gpkg(tmp_path / "p.gpkg", [box(X0 + 30 * RES, Y0 - (h - 30) * RES, X0 + (w - 30) * RES, Y0 - 30 * RES)])
    return dem, gpkg, arr


def cfg_of(tmp_path, dem, gpkg, indices=BOTH, **over):
    return parse_config(config_dict(tmp_path, dem, gpkg, indices=indices, **over))


def run(tmp_path, dataset, indices=BOTH, **over):
    dem, gpkg, _ = dataset
    return run_pipeline(cfg_of(tmp_path, dem, gpkg, indices=indices, **over))


def tools(summary):
    return [c["tool"] for c in summary["whitebox_calls"]]


def read(path):
    with rasterio.open(path) as r:
        return r.read(1), r.nodata, r


def files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


# --------------------------------------------------------------------------- selection and layout -----------
def test_hand_only_creates_hand_folder_and_never_runs_rem_tools(dataset, tmp_path):
    s = run(tmp_path, dataset, indices=("hand",))
    out = tmp_path / "out"
    assert "Subbasins" not in tools(s) and "ElevationAboveStream" in tools(s)
    assert files(out) == sorted([
        "config_effective.yaml", "intermediate/hand.tif", "hand/potential_floodplain.tif", "intermediate/conditioned_dem.tif",
        "intermediate/dem_processing_crs.tif", "intermediate/drainage_network.tif", "intermediate/flow_accumulation.tif",
        "intermediate/flow_direction.tif", "processing.log", "processing_area.gpkg", "processing_summary.json", "stage_manifest.json"])
    assert not (out / "rem").exists() and s["indices"] == ["hand"] and set(s["products"]) == {"hand", "run_files"}
    assert "rem" not in s and "basins" not in s["stages"] and not any("REM" in x for x in s["limitations"])


def test_rem_only_does_not_compute_hand_and_needs_no_hand_parameter(dataset, tmp_path):
    s = run(tmp_path, dataset, indices=("rem",))
    out = tmp_path / "out"
    assert "ElevationAboveStream" not in tools(s) and "Subbasins" in tools(s)
    assert not (out / "hand").exists() and not (out / "intermediate" / "hand.tif").exists()
    assert files(out) == sorted([
        "config_effective.yaml", "intermediate/basins.tif", "intermediate/conditioned_dem.tif", "intermediate/dem_processing_crs.tif",
        "intermediate/drainage_network.tif", "intermediate/flow_accumulation.tif", "intermediate/flow_direction.tif",
        "intermediate/rem_samples.npz", "processing.log", "processing_area.gpkg", "processing_summary.json", "rem/rem.tif",
        "rem/rem_drainage_surface.tif", "stage_manifest.json"])
    assert set(s["products"]) == {"rem", "run_files"} and "hand" not in s["stages"] and "potential_floodplain" not in s["stages"]
    assert s["run"]["status"] == "success" and not any("potential-floodplain" in x for x in s["limitations"])
    assert "hand" not in s["configuration"]["effective"]["processing"]


def test_both_indices_write_each_product_to_its_own_folder(dataset, tmp_path):
    s = run(tmp_path, dataset)
    out = tmp_path / "out"
    assert {p.name for p in out.iterdir() if p.is_dir()} == {"intermediate", "hand", "rem"}
    assert sorted(p.name for p in (out / "hand").iterdir()) == ["potential_floodplain.tif"]
    assert sorted(p.name for p in (out / "rem").iterdir()) == ["rem.tif", "rem_drainage_surface.tif"]
    assert sorted(p.name for p in (out / "intermediate").iterdir() if p.suffix != ".tif") == ["rem_samples.npz"]
    assert (out / "intermediate" / "hand.tif").is_file()
    assert s["products"]["hand"] == {"hand": str(out / "intermediate/hand.tif"), "potential_floodplain": str(out / "hand/potential_floodplain.tif")}
    assert s["products"]["rem"] == {"rem": str(out / "rem/rem.tif"), "rem_drainage_surface": str(out / "rem/rem_drainage_surface.tif")}
    # shared preparation and hydrology run ONCE when both indices are selected (RF-04)
    for tool in ("D8Pointer", "D8FlowAccumulation", "ExtractStreams", "ElevationAboveStream", "Subbasins"):
        assert tools(s).count(tool) == 1, tool
    assert len([t for t in tools(s) if t.startswith(("Breach", "Fill"))]) == 1
    assert list(s["performance"]["stages"]).count("dem_reprojection") == 1


def test_indices_do_not_influence_each_other(dataset, tmp_path):
    both = run(tmp_path / "both", dataset)
    h = run(tmp_path / "h", dataset, indices=("hand",))
    r = run(tmp_path / "r", dataset, indices=("rem",))
    for rel, other in (("intermediate/hand.tif", "h"), ("hand/potential_floodplain.tif", "h"), ("rem/rem.tif", "r"),
                       ("rem/rem_drainage_surface.tif", "r"), ("intermediate/conditioned_dem.tif", "r")):
        a, _, _ = read(tmp_path / "both" / "out" / rel); b, _, _ = read(tmp_path / other / "out" / rel)
        assert np.array_equal(a, b), rel
    assert both["stages"]["hand"] == h["stages"]["hand"] and both["stages"]["rem"] == r["stages"]["rem"]


def test_run_directory_conflicts_are_checked_for_every_index(dataset, tmp_path):
    run(tmp_path, dataset, indices=("rem",))
    from src.exceptions import OutputError
    with pytest.raises(OutputError, match="already exist"):
        run(tmp_path, dataset, indices=("hand",))               # leftovers of the REM run are a conflict too
    s = run(tmp_path, dataset, indices=("hand",), **{"execution.resume": True})
    assert s["run"]["status"] == "success" and set(s["products"]) == {"hand", "run_files"}    # the REM files stay, untouched, unreported


# --------------------------------------------------------------------------- REM correctness -----------------
def test_rem_products_match_an_independent_brute_force_computation(dataset, tmp_path):
    dem, gpkg, arr = dataset
    s = run(tmp_path, dataset)
    out = tmp_path / "out"
    ref_dem, dnd, rdem = read(out / "intermediate" / "dem_processing_crs.tif")
    basins, bnd, _ = read(out / "intermediate" / "basins.tif")
    surf, snd, rs = read(out / "rem" / "rem_drainage_surface.tif")
    rem, rnd, rr = read(out / "rem" / "rem.tif")
    drain, _, _ = read(out / "intermediate" / "drainage_network.tif")
    table = load_samples(out / "intermediate" / "rem_samples.npz")

    for r in (rs, rr):                                           # same grid / CRS / transform in every product
        assert (r.crs, r.transform, r.shape) == (rdem.crs, rdem.transform, rdem.shape) and r.dtypes[0] == "float32"
    c0, r0, ww, hh = s["spatial"]["source_window"]               # the reference DEM is the unconditioned DEM window
    win = arr[r0:r0 + hh, c0:c0 + ww]
    assert ref_dem.shape == win.shape and np.array_equal(ref_dem[ref_dem != dnd], win[win != NODATA])
    assert len(table) > 0 and (drain[table.row, table.col] == 1).all()
    assert np.array_equal(table.z, ref_dem[table.row, table.col].astype("float64")) and (basins[table.row, table.col] == table.basin).all()

    expect = np.full(ref_dem.shape, np.nan)                      # brute-force IDW per basin, all samples of the basin only
    t = rdem.transform
    for b in np.unique(basins[basins >= 1]):
        m = table.basin == b
        rows, cols = np.nonzero((basins == b) & (ref_dem != dnd))
        x, y = t.c + (cols + 0.5) * t.a, t.f + (rows + 0.5) * t.e
        for k in range(rows.size):
            d = np.hypot(x[k] - table.x[m], y[k] - table.y[m])
            expect[rows[k], cols[k]] = table.z[m][np.argmin(d)] if d.min() == 0 else (table.z[m] / d ** 2).sum() / (1 / d ** 2).sum()
    ok = ~np.isnan(expect)
    assert ((surf != snd) == ok).all()
    assert surf[ok] == pytest.approx(expect[ok].astype("float32"), rel=1e-6, abs=1e-4)
    assert rem[ok] == pytest.approx((ref_dem[ok].astype("float64") - surf[ok].astype("float64")).astype("float32"), abs=1e-4)
    assert ((rem != rnd) == ok).all() and ((win == NODATA) <= (rem == rnd)).all()
    st = s["stages"]["basins"]                                   # exclusive, non-nested units
    assert st["cells_with_id"] + st["cells_without_id"] == int((ref_dem != dnd).sum())
    assert set(np.unique(basins[drain == 1]).tolist()) == set(np.unique(basins[basins >= 1]).tolist()) and st["basins_without_drainage_cells"] == 0
    assert s["rem"]["basins"] == st["basins"] and s["rem"]["samples"] == len(table) and s["stages"]["rem"]["valid_cells"] == int(ok.sum())


def test_hand_is_known_analytically_on_a_v_shaped_valley(tmp_path):
    """z = 100 - 0.1*row + |col - c|: every cell drains sideways to the channel, so HAND = |col - c| exactly."""
    h, w, c = 60, 41, 20
    row, col = np.mgrid[0:h, 0:w]
    arr = (100 - 0.1 * row + np.abs(col - c)).astype("float32")
    dem = write_dem(tmp_path / "dem.tif", arr)
    gpkg = write_gpkg(tmp_path / "p.gpkg", [box(X0, Y0 - h * RES, X0 + w * RES, Y0)])
    s = run_pipeline(cfg_of(tmp_path, dem, gpkg, indices=("hand",), **{"processing.drainage.threshold_value": 60, "processing.hand.threshold": 5,
                                                                       "processing.buffer_distance": 0}))
    out = tmp_path / "out"
    hand, hnd, _ = read(out / "intermediate" / "hand.tif")
    drain, _, _ = read(out / "intermediate" / "drainage_network.tif")
    cond, _, _ = read(out / "intermediate" / "conditioned_dem.tif")
    assert (cond == arr).all()                                   # nothing to condition: the analytical surface is the DEM
    bottom = hand[h - 3:, :]                                     # rows well below the head of the network
    assert (drain[:, c] == 1).sum() > 10 and (bottom == np.abs(np.arange(w) - c)[None, :]).all()
    mask, mnd, _ = read(out / "hand" / "potential_floodplain.tif")
    assert (mask[h - 3:, :] == (np.abs(np.arange(w) - c)[None, :] <= 5)).all()        # threshold is inclusive: |col-c| == 5 -> 1
    assert s["stages"]["potential_floodplain"]["floodplain_cells"] == int((mask == 1).sum())


# --------------------------------------------------------------------------- resume / invalidation -----------
def first(dataset, tmp_path, **over):
    return run(tmp_path, dataset, **over)


def again(dataset, tmp_path, indices=BOTH, **over):
    return run(tmp_path, dataset, indices=indices, **{"execution.resume": True, **over})


def ran(summary):
    return {k for k, v in summary["performance"]["stages"].items() if v["status"] == "run"}


def test_identical_rerun_reuses_every_stage(dataset, tmp_path):
    s1 = first(dataset, tmp_path)
    s2 = again(dataset, tmp_path)
    assert s2["stages_reused_from_previous_run"] == HAND_STAGES + REM_STAGES and tools(s2) == []
    for k in REM_STAGES + ["hand", "potential_floodplain"]:
        assert s2["stages"][k] == s1["stages"][k]


def test_changing_the_sampling_interval_reruns_only_the_rem_sampling_chain(dataset, tmp_path):
    first(dataset, tmp_path)
    s2 = again(dataset, tmp_path, **{"processing.rem": {"sampling_interval_pixels": 5, "idw_power": 2.0}})
    assert tools(s2) == [] and ran(s2) == {"rem_samples", "rem_surface", "rem"}


def test_changing_the_idw_power_reruns_only_surface_and_rem(dataset, tmp_path):
    first(dataset, tmp_path)
    s2 = again(dataset, tmp_path, **{"processing.rem": {"sampling_interval_pixels": 3, "idw_power": 3.0}})
    assert tools(s2) == [] and ran(s2) == {"rem_surface", "rem"}


def test_changing_the_drainage_threshold_invalidates_everything_after_it_in_both_indices(dataset, tmp_path):
    first(dataset, tmp_path)
    s2 = again(dataset, tmp_path, **{"processing.drainage.threshold_value": 400})
    assert sorted(tools(s2)) == ["ElevationAboveStream", "ExtractStreams", "Subbasins"]
    assert ran(s2) == {"drainage", "hand", "potential_floodplain", "basins", "rem_samples", "rem_surface", "rem"}


def test_changing_the_hand_threshold_does_not_touch_the_rem(dataset, tmp_path):
    first(dataset, tmp_path)
    s2 = again(dataset, tmp_path, **{"processing.hand.threshold": 6})
    assert tools(s2) == [] and ran(s2) == {"potential_floodplain"}


def test_changing_the_processing_crs_invalidates_everything(dataset, tmp_path):
    first(dataset, tmp_path)
    s2 = again(dataset, tmp_path, **{"processing.crs": "ESRI:102033"})
    assert s2["stages_reused_from_previous_run"] == [] and "Subbasins" in tools(s2) and len(tools(s2)) == 6
    assert s2["spatial"]["processing_crs"]["authority_code"] == "ESRI:102033"


def test_changing_the_whitebox_version_invalidates_every_whitebox_stage(dataset, tmp_path, monkeypatch):
    first(dataset, tmp_path)
    monkeypatch.setattr(WhiteboxRunner, "version", lambda self: "WhiteboxTools v9.9.9 (test)")
    s2 = again(dataset, tmp_path)
    assert s2["stages_reused_from_previous_run"] == ["dem_reprojection"] and len(tools(s2)) == 6
    assert any("9.9.9" in w and "not covered" in w for w in s2["warnings"])


def test_changing_a_conditioning_parameter_invalidates_conditioning_and_downstream(dataset, tmp_path):
    lc = {"processing.conditioning": {"method": "breach_least_cost", "breach_least_cost": {"max_distance_cells": 20}}}
    first(dataset, tmp_path, **lc)
    assert tools(again(dataset, tmp_path, **lc)) == []
    lc2 = {"processing.conditioning": {"method": "breach_least_cost", "breach_least_cost": {"max_distance_cells": 25}}}
    s3 = again(dataset, tmp_path, **lc2)
    assert s3["stages_reused_from_previous_run"] == ["dem_reprojection"] and len(tools(s3)) == 6


def test_adding_an_index_later_runs_only_its_own_stages(dataset, tmp_path):
    first(dataset, tmp_path, indices=("hand",))
    s2 = again(dataset, tmp_path, indices=BOTH)
    assert tools(s2) == ["Subbasins"] and ran(s2) == set(REM_STAGES)
    s4 = again(dataset, tmp_path, indices=("rem",))
    assert tools(s4) == [] and s4["products"].keys() == {"rem", "run_files"}


def test_adding_hand_to_a_rem_run_computes_only_hand(dataset, tmp_path):
    first(dataset, tmp_path / "x", indices=("rem",))
    s = again(dataset, tmp_path / "x", indices=BOTH)
    assert tools(s) == ["ElevationAboveStream"] and ran(s) == {"hand", "potential_floodplain"}


# --------------------------------------------------------------------------- memory budget / global CRS ------
def test_rem_is_independent_of_the_memory_budget(dataset, tmp_path, monkeypatch):
    run(tmp_path / "a", dataset)
    monkeypatch.setattr(rasters, "BLOCK_BYTES", 1500)
    run(tmp_path / "b", dataset)
    for rel in ("intermediate/basins.tif", "rem/rem_drainage_surface.tif", "rem/rem.tif", "intermediate/hand.tif", "hand/potential_floodplain.tif"):
        a, _, _ = read(tmp_path / "a" / "out" / rel); b, _, _ = read(tmp_path / "b" / "out" / rel)
        assert np.array_equal(a, b), rel


def test_pipeline_in_the_global_crs_keeps_every_product_on_one_grid(dataset, tmp_path):
    s = run(tmp_path, dataset, **{"processing.crs": "ESRI:102033", "processing.target_resolution": 30.0})
    out = tmp_path / "out"
    ref = read(out / "intermediate/dem_processing_crs.tif")[2]
    for rel in ("intermediate/conditioned_dem.tif", "intermediate/flow_direction.tif", "intermediate/flow_accumulation.tif",
                "intermediate/drainage_network.tif", "intermediate/hand.tif", "intermediate/basins.tif", "rem/rem_drainage_surface.tif", "rem/rem.tif"):
        r = read(out / rel)[2]
        assert (r.crs.to_wkt(), r.transform, r.shape) == (ref.crs.to_wkt(), ref.transform, ref.shape), rel
    sp = s["spatial"]
    assert sp["processing_crs"]["authority_code"] == "ESRI:102033" and sp["resolution"]["target_resolution_crs_units"] == [30.0, 30.0]
    assert sp["cell_area_km2"] == pytest.approx(30 * 30 / 1e6, rel=1e-9) and s["stages"]["rem"]["valid_cells"] > 0


# --------------------------------------------------------------------------- shipped example configuration -------
@pytest.mark.parametrize("indices", [("hand", "rem"), ("hand",), ("rem",)])
def test_shipped_example_configuration_runs_end_to_end_for_every_selection(tmp_path, indices):
    import importlib.util
    from dataclasses import replace
    from pathlib import Path

    from src.configuration.config import PROJECT_ROOT, load_config

    spec = importlib.util.spec_from_file_location("make_synthetic_example", PROJECT_ROOT / "scripts" / "make_synthetic_example.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    data = tmp_path / "data"
    import sys
    old_argv = sys.argv
    sys.argv = ["make_synthetic_example.py", "--out-dir", str(data)]
    try:
        helper.main()
    finally:
        sys.argv = old_argv
    cfg = load_config("config/example.yaml")
    params = {k: v for k, v in cfg.processing.index_params.items() if k in indices}
    cfg = replace(cfg, indices=indices, processing=replace(cfg.processing, index_params=params),
                  inputs=replace(cfg.inputs, dem=data / "dem.tif", pilot_area=data / "pilot_area.gpkg"),
                  outputs=replace(cfg.outputs, directory=tmp_path / "out"))
    s = run_pipeline(cfg)
    out = tmp_path / "out"
    assert s["run"]["status"] == "success" and set(s["product_validation"]) == set(indices)
    assert (out / "hand" / "potential_floodplain.tif").exists() == ("hand" in indices)
    assert (out / "rem" / "rem.tif").exists() == ("rem" in indices)
    assert ("Subbasins" in tools(s)) == ("rem" in indices) and ("ElevationAboveStream" in tools(s)) == ("hand" in indices)

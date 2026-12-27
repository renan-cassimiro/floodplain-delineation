# floodplain-delineation

Two DEM-derived topographic indices over one processing grid, from a single YAML configuration:

* **HAND** (Height Above Nearest Drainage) and the **potential-floodplain mask** (`HAND <= threshold`);
* **REM** (Relative Elevation Model): the DEM minus a surface interpolated (IDW) from the elevations of sampled drainage pixels, computed **separately for the exclusive catchment of each stream link**.

You choose which to compute with `indices: [hand]`, `[rem]` or `[hand, rem]`. They are independent: neither feeds the other, and selecting one never runs the other's tools.

> **What the products are not.** The potential-floodplain mask is a preliminary topographic approximation, **not** observed inundation, a hydraulic simulation or a validated floodplain boundary. The REM is a relative elevation product, not a water surface. **No validation against reference data was performed.** See section 8.

## 1. Project layout

```
config/                       amazon_basin.yaml, example.yaml
scripts/
    run_pipeline.py           the single entry point (IDE or terminal)
    make_synthetic_example.py writes a small synthetic DEM and pilot area (a data helper, not an entry point)
src/
    configuration/config.py   YAML -> validated, immutable configuration
    spatial/                  inputs.py (validation), preprocessing.py (processing CRS, extent, grid),
                              reprojection.py (stage 0: DEM -> processing grid), rasters.py (block-wise helpers)
    hydrology/                conditioning.py (breach / fill / least-cost breach [+ fill]), flow.py (D8 direction and
                              accumulation), drainage.py (threshold, drainage network)
    indices/                  hand.py, rem.py: one module per index, registered in __init__.py
    outputs/outputs.py        output layout, directory preparation, run metadata
    execution/                pipeline.py (orchestration and resumable stages), logging.py
    wbt.py, exceptions.py     strict WhiteboxTools runner; exception types
tests/                        pytest suite (section 9)
docs/                         methodology.md, IMPLEMENTATION_REPORT.md, example_output/ (products of the example run)
```

The project is **not installed as a package**: `scripts/run_pipeline.py` adds the project root to the import path.

**Adding an index.** Each module in `indices/` defines an `IndexSpec` (`SPEC`): its configuration section, the files it writes, the tools it needs, its resumable stages, its summary section and the validation of its products. The configuration, the output layout and the pipeline only iterate over the registry (`indices/__init__.py: registered()`), so a new index is a new module plus one line there.

## 2. Environment

```bash
conda env create -f environment.yml
conda activate floodplain-delineation
```

The WhiteboxTools **executable** is located in this order: `execution.whitebox_executable`, the `WBT_EXE` environment variable, the executable downloaded by the `whitebox` package, `whitebox_tools` on `PATH`.

**Versions actually used to run the tests** (`environment.yml` pins only Python 3.12 and the `whitebox` package; the rest is unpinned):

| Component | Version |
|---|---|
| Python | 3.12.3 |
| numpy | 2.5.4 |
| rasterio / GDAL | 1.5.2 / 3.12.2 |
| geopandas | 1.2.1 |
| shapely | 2.2.0 |
| pyproj / PROJ | 3.8.0 / 9.8.1 |
| PyYAML | 6.0.3 |
| pytest | 9.2.0 |
| `whitebox` Python package | 2.3.6 |
| WhiteboxTools **executable** | **2.0.0** |

A run with another WhiteboxTools version works but records a warning; every stage output is validated either way. WhiteboxTools 2.4.0 was **not available** to the tests; see section 8. Every run records the versions it used in `processing_summary.json`.

## 3. Inputs

* **DEM**: one band, a defined CRS, an identifiable nodata value, finite valid values. Geographic or projected. NaN or inf values that are **not** the declared nodata inside the processing extent stop the run with their first location (a declared NaN nodata is fine).
* **Pilot area** (optional, `null` processes the whole DEM): a GeoPackage with one or more polygons (dissolved), any CRS (reprojected to the processing CRS). It must intersect the DEM footprint.

The DEM is reprojected **once**, in stage 0, to a projected processing CRS (default `ESRI:102033`, South America Albers Equal Area Conic: an ESRI code, never relabelled as EPSG) at the configured or GDAL-derived resolution, and everything else runs on that grid. If the DEM already is in that CRS and no resolution is requested it is only cropped (exact copy). The source file is never modified. Resampling changes elevation values; this is recorded and warned. Geographic processing CRSs are rejected (the IDW uses euclidean distances). Nodata is never interpolated across: after bilinear/cubic resampling a cell is valid only if the *nearest* source cell is valid.

## 4. Running

```bash
python scripts/run_pipeline.py                          # uses CONFIG_FILE defined at the top of the script
python scripts/run_pipeline.py config/amazon_basin.yaml
```

From an IDE, edit `CONFIG_FILE` at the top of `scripts/run_pipeline.py` and run the file. At most one argument is accepted (no advanced CLI). **Relative paths, including the configuration file and every path inside it, are resolved from the project root, never from the current directory.**

Exit status: `0` success, `1` expected failure (configuration, input, processing, output), `2` unexpected error. Terminal and `processing.log` receive the same events: run id, stages with their duration, warnings, errors and the total duration.

Quick try with synthetic data:

```bash
python scripts/make_synthetic_example.py                # writes data/input/dem.tif and data/input/pilot_area.gpkg
python scripts/run_pipeline.py config/example.yaml      # about 2 s; products in data/output/example/
```

`docs/example_output/` holds the products and metadata of such a run (its metadata contains the absolute paths of the machine where it ran).

## 5. Configuration

Scientific parameters are required and have no defaults; the few documented defaults are marked. Unknown keys are rejected, values are never altered silently, and a key that was removed from an older schema produces a message saying why.

| Parameter | Required | Values / unit | Notes |
|---|---|---|---|
| `project.name` | no (`potential_floodplain_delineation`) | text | |
| `indices` | yes | non-empty subset of `[hand, rem]` | selects what is computed |
| `inputs.dem` | yes | path | |
| `inputs.pilot_area` | yes | path or `null` | `null`: whole DEM footprint |
| `inputs.pilot_layer` | no | layer name | |
| `inputs.vertical_units` | yes | `meters`, `centimeters`, `decimeters`, `feet`, `us_survey_feet` | unit of HAND and of the HAND threshold |
| `processing.crs` | no (`ESRI:102033`) | projected CRS | validated against the installed PROJ |
| `processing.target_resolution` | no (`null`) | `> 0`, CRS units | `null`: derived by GDAL from the source DEM, recorded |
| `processing.dem_resampling` | no (`bilinear`) | `near`, `bilinear`, `cubic`, `cubic_spline`, `lanczos` | continuous data only |
| `processing.buffer_distance` | yes | `>= 0` | context around the pilot area |
| `processing.buffer_units` | no (`meters`) | `meters`, `cells` | measured in the processing CRS |
| `processing.conditioning.method` | yes | `breach`, `fill`, `breach_least_cost` | |
| `processing.conditioning.breach_least_cost.max_distance_cells` | with `breach_least_cost` | whole number `>= 1` | `--dist`; **no default** (it bounds how much terrain can change) |
| `...breach_least_cost.max_cost` | no | `> 0` or `null` | `--max_cost` |
| `...breach_least_cost.minimize_distance` | no (`false`) | bool | `--min_dist` |
| `...breach_least_cost.flat_increment` | no | `> 0` or `null` | `--flat_increment` |
| `processing.conditioning.fill_remaining` | no (`false`) | bool | `breach_least_cost` only: after the breach, `FillDepressionsWangAndLiu --fix_flats` |
| `processing.flow.algorithm` | yes | `d8` | |
| `processing.drainage.threshold_type` / `threshold_value` | yes | `cells` (whole number) or `area_km2` | `area_km2` uses the cell area of the processing CRS |
| `processing.hand.threshold` | with `hand` | `>= 0`, vertical unit | inclusive: `HAND <= threshold` |
| `processing.rem.sampling_interval_pixels` | with `rem` | whole number `>= 1` | block size N; `1` keeps every drainage pixel |
| `processing.rem.idw_power` | no (`2.0`) | `> 0` | IDW exponent |
| `outputs.directory` | yes | path | |
| `outputs.intermediates` | no (`intermediate`) | one directory name | `hand` and `rem` are reserved |
| `execution.overwrite` | no (`false`) | bool | start from scratch |
| `execution.resume` | no (`false`) | bool | reuse up-to-date stages; **cannot be combined with `overwrite`** |
| `execution.verbose` | no (`true`) | bool | DEBUG messages (including the WhiteboxTools commands) |
| `execution.whitebox_executable` | no | path | |

The sections `processing.hand` and `processing.rem` are **required for a selected index and rejected for one that is not selected**.

## 6. Outputs

`hand/` and `rem/` are created **automatically** inside `outputs.directory` (only for the selected indices); they are not configurable.

```
<outputs.directory>/
├── intermediate/
│   ├── dem_processing_crs.tif   unconditioned DEM on the master grid (float32 for integer DEMs)
│   ├── conditioned_dem.tif, flow_direction.tif, flow_accumulation.tif, drainage_network.tif
│   ├── hand.tif                 HAND, in the vertical unit of the DEM (HAND intermediate)
│   ├── basins.tif               REM: stream-link basin IDs (int32, NoData -9999)
│   └── rem_samples.npz          REM: sampled drainage pixels (basin, row, col, x, y, z)
├── hand/
│   └── potential_floodplain.tif 1 = HAND <= threshold, 0 = above, 255 = nodata; cropped to the pilot window
├── rem/
│   ├── rem_drainage_surface.tif IDW surface of drainage elevations (float32)
│   └── rem.tif                  DEM - surface (float32, negative values kept)
├── processing_summary.json      run metadata (below)
├── config_effective.yaml        effective configuration: defaults applied, absolute paths; itself a valid configuration
├── processing.log, processing_area.gpkg, stage_manifest.json
```

Intermediates are always kept: they back the resume. Delete the folder to free space. The rasters share the processing grid; the mask is that grid cropped to the pilot window. On resume, every stage whose result is a delivered product (including `hand.tif`) is re-checked and recomputed if it is missing or damaged.

Before the run ends, the finished products of every selected index are **re-opened and verified** (data type, declared nodata, CRS and grid alignment, finite values; mask values only 0/1/255 and consistent with `HAND <= threshold`; REM equal to DEM − surface, with nested valid cells). A failed check fails the run; the result is stored under `product_validation`.

`processing_summary.json` records: run id (UTC timestamp + suffix), start/end/duration and status, pipeline version and git commit (and whether the tree was dirty), selected indices, the configuration path, its SHA-256 and the effective copy, inputs, CRS/resolution/transform/dimensions of the grid, reprojection details, conditioning steps and their effect, drainage threshold, per-stage results and durations (run / reused), every WhiteboxTools call with its flags and exit status, versions of Python, the libraries, GDAL, PROJ, the `whitebox` package and the executable, the products, warnings and limitations.

## 7. Resume and overwrite

If any output of the run already exists, the run stops before writing unless you choose:

* `execution.overwrite: true` removes the existing products and starts over;
* `execution.resume: true` reuses a stage when its **fingerprint** (relevant parameters, upstream fingerprints, DEM path/size/mtime, grid, tool versions) matches `stage_manifest.json` and its outputs exist with the recorded size. Changing only the HAND threshold re-runs only the mask; changing the drainage threshold re-runs drainage and what depends on it; changing the DEM, CRS, resolution, resampling or conditioning re-runs everything downstream; changing the sampling interval or the IDW exponent re-runs only the REM stages. A failed or interrupted run keeps its completed stages.

Limits: the DEM is identified by path/size/mtime, not by content hash; products of an index that is not selected in a resumed run are left untouched and are not reported. Use a different `outputs.directory` for each distinct run.

## 8. Scientific limitations and known behaviours

* DEM errors and limited vertical accuracy propagate into both indices; resampling to the processing grid changes elevations.
* Both indices depend on the **derived** drainage network and are sensitive to the drainage threshold; edge effects remain possible even with a buffer.
* HAND follows the D8 path to the nearest downslope drainage cell; the REM uses a euclidean IDW surface per basin, which ignores topographic barriers and longitudinal continuity inside a basin. They use different reference elevations (conditioned DEM for HAND, **unconditioned** DEM for the REM) and are not expected to agree cell by cell.
* A HAND threshold is not a water level or a return period.
* Observed with the WhiteboxTools 2.0.0 executable on small synthetic data (not general statements): `BreachDepressionsLeastCost --fill` and some `FillDepressions` runs end with exit status 101 (`Error unwrapping 'output'`), so the fill after a breach is a separate `FillDepressionsWangAndLiu` step; `BreachDepressionsLeastCost` also raises a few cells slightly (flat-area increment); `FillDepressionsWangAndLiu` and `PlanchonAndDarboux` mishandled an interior nodata hole, which the pipeline's nodata-footprint check reports as an error; `Subbasins` copies the NoData of its streams raster to its output and numbers the units non-contiguously (the pipeline passes an int32 raster with NoData -9999).
* With WhiteboxTools **2.4.0** a run on a 3.7 GB raster failed reading the tool's own output (`Error converting TAG(34737) to ASCII`) although GDAL read it. The cause inside the tool was not confirmed; the pipeline rewrites every tool raster with GDAL before reuse. This workaround has **not** been tested against 2.4.0.
* GDAL chooses the resampling kernel width from the size of the window it warps, so warped values depend slightly on the warp stripe height (about 1e-4 m with one window, centimetres with a few hundred rows). The height is fixed by the grid width, independent of memory, and part of the stage fingerprint.
* Details of every method are in `docs/methodology.md`.

## 9. Tests

```bash
python -m pytest                    # 257 tests
python -m pytest -m "not wbt"       # 210 tests, no WhiteboxTools executable needed (a fake executable simulates failures)
python -m pytest -m wbt             # 47 integration tests with the real executable
```

All tests use synthetic rasters. Tests marked `wbt` skip themselves when no executable is found. Coverage: configuration and index selection, path resolution, inputs, reprojection and nodata handling (including non-finite values), block-wise equivalence, conditioning flags and breach-then-fill, HAND on an analytically known valley (HAND = |column − centre| exactly) and mask semantics, REM (IDW against a brute-force calculation, per-basin separation, sampling rules, `Subbasins` handling), output layout, product validation, resume invalidation, run metadata, the entry point run as a subprocess, and a test that the project layout is exactly the approved tree.

## 10. Scope

Not implemented, by decision: parallelism, memory/RSS monitoring, a CLI beyond one optional argument, mosaicking of regional runs, validation against external data. See `IMPLEMENTATION_REPORT.md`.

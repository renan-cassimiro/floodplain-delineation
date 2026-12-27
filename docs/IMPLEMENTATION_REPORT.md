# Implementation report — v0.4.1

Source of the requirements: `CIDI_floodplain_delineation.md`, plus two instructions from the project owner: (1) the HAND and REM product folders are **created automatically** (`hand/`, `rem/`) and are not configuration parameters (`outputs.final` and `outputs.rem` do not exist); (2) the folder structure of the project (README section 1; enforced by a test).

Technical completion is **not** scientific validation: nothing below says the products are correct for any real area.

## 1. Corrections to the previous delivery (v0.4.0)

The previous report said all acceptance criteria were met. That was overstated. An audit against the CIDI found six gaps; this version closes them.

| # | Gap | Now |
|---|---|---|
| 1 | Folder structure was assumed, not the approved one | The code follows the supplied tree exactly, with the package folder named `src/` (`configuration/`, `spatial/`, `hydrology/`, `indices/`, `outputs/`, `execution/`, `wbt.py`, `exceptions.py`; `scripts/` with both scripts; `config/` with the two YAMLs). `tests/test_entrypoint.py::test_project_layout_is_exactly_the_approved_tree` fails if a file or folder is added or missing |
| 2 | Adding an index meant editing `config`, `outputs` and `pipeline` | Each index module defines an `IndexSpec`; the three shared modules iterate over the registry (`indices/__init__.py`). HAND-specific and REM-specific code no longer appears outside `indices/` |
| 3 | `hand.tif` was written to `hand/` | `hand.tif` is in `intermediate/` (CIDI product table); `hand/` holds `potential_floodplain.tif`, `rem/` holds the two REM products |
| 4 | No verification of the finished products | After the stages, every selected index re-opens and verifies its products (type, declared nodata, CRS, grid alignment, finite values; mask only 0/1/255 and consistent with `HAND <= threshold`; REM = DEM − surface with nested valid cells). Failure fails the run; the report is in `product_validation` |
| 5 | NaN/inf cells that are not the declared nodata were silently turned into nodata | They stop the run before any warping, with the count and the first location (a declared NaN nodata is still accepted) |
| 6 | Tested library versions were not documented | README section 2 lists them |

Two defects were found while closing these: the new product validation initially compared CRS as WKT text, which GDAL reformats (fixed to compare CRS equivalence), and a delivered product (`hand.tif`) that was damaged was not recomputed on resume because the mask was current (now every stage whose result is a delivered product is checked and recomputed).

Not changed, awaiting your decision: the CIDI says no unit may exist without a drainage cell; this is implemented as a **warning**, not a failure.

## 2. Equivalence with the previous implementation

The v0.3.0 code and this version were run on the same synthetic DEM (valley with a nodata hole) in three scenarios — UTM kept as processing CRS with `breach`; reprojection to `ESRI:102033` with least-cost breach + fill; reprojection with `fill` — with HAND and REM enabled. **All 30 rasters compared (10 products × 3 scenarios) are identical** (values, transform, nodata, dtype, CRS), repeated after the folder reorganisation and the registry refactoring. This is a one-off check (it needs the old tree), not part of the suite, and does not extend to real data or other tool versions.

## 3. Requirements

| ID | Status | Evidence / note |
|---|---|---|
| RF-01 YAML, optional pilot, early input validation | Implemented | `test_config`, `test_inputs`; non-finite values rejected (`test_reprojection`) |
| RF-02 single entry point | Implemented | `test_entrypoint` runs the script as a subprocess; hygiene and layout tests |
| RF-03 selection by `indices` | Implemented | conditional sections in both directions (`test_config`); hand / rem / both (`test_indices_pipeline`) |
| RF-04 shared stages once | Implemented | tool-call counts |
| RF-05 common projected grid | Implemented | `test_reprojection`; global-CRS test |
| RF-06 nodata preserved | Implemented | nearest-source rule, conditioning footprint check, per-stage footprints |
| RF-07 conditioning | Implemented, narrower evidence | flags asserted; real tool results only with executable 2.0.0 |
| RF-08 D8 | Implemented, narrower evidence | scheme test, executable 2.0.0 |
| RF-09 threshold, inclusive | Implemented | end-to-end |
| RF-10 HAND | Implemented, narrower evidence | analytical valley (HAND = \|column − centre\| exactly), executable 2.0.0 |
| RF-11 mask `HAND <= threshold` | Implemented | `test_hand_mask`, analytical test, product validation |
| RF-12 mask only with HAND | Implemented | REM-only run has no `hand/`, no mask, no `ElevationAboveStream` call |
| RF-13 REM from the unconditioned DEM | Implemented | brute-force comparison; product validation |
| RF-14 exclusive per-link units | Implemented, narrower evidence | `Subbasins` semantics verified on executable 2.0.0; integrity checks each run |
| RF-15 one pixel per block and unit | Implemented | `test_rem` |
| RF-16 IDW with all samples of the unit | Implemented | `test_rem` |
| RF-17 block processing | Implemented for the Python-side operations | stripe-independence tests; WhiteboxTools itself loads whole rasters |
| RF-18 simplified resume | Implemented | `test_resume`, `test_indices_pipeline` |
| RF-19 one metadata file | Implemented | `test_outputs_metadata` |
| RF-20 operational manifest | Implemented | fingerprints and stage state only |
| RF-21 logs to terminal and file | Implemented | subprocess test |
| RF-22 tool availability | Implemented | verified before the first stage |
| RF-23 overwrite policy | Implemented | existing outputs stop the run; inputs protected; `overwrite` + `resume` rejected |
| RF-24 docstrings, type hints, README | Implemented | automated audit of public functions and classes: 0 findings |
| RF-25 git commit | Implemented | tested with and without git |

CIDI 7.3 (product validation), 7.1 (finite values) and 8.4 (documented versions): implemented as described in section 1.

## 4. Open decisions (CIDI section 13)

| ID | Status |
|---|---|
| DP-01 WhiteboxTools version | **Open.** All verification used executable **2.0.0**; the one in production use (2.4.0) was not available. The version used is recorded in every summary; a run on an untested version records a warning |
| DP-02 scientific validation | Out of scope; none was done |
| DP-03 parameters per study area | Configurable; example values are illustrative |
| DP-04 REM scalability | Cost is Σ(cells × samples), reported in each run. Measured: 1.2×10⁹ evaluations in 16 s (7.5×10⁷/s, one thread) for a 12.7 M-cell grid with 388 basins and 21 688 samples. Not extrapolated |
| DP-05 tool semantics across versions | **Open** until a version is fixed (`Subbasins`, `ExtractStreams`, conditioning, HAND verified on 2.0.0 only) |

## 5. Technical decisions

* `stages` (fingerprints, manifest, executor) lives inside `execution/pipeline.py`: the supplied tree has no file for it.
* `spatial/preprocessing.py` holds the processing-CRS, extent and cell-geometry code (formerly `spatial.py`, whose name now belongs to the package).
* `hydrology/flow.py` and `hydrology/drainage.py` come from splitting the former `hydrology.py`; the shared histogram helper moved to `spatial/rasters.py` so the two indices do not import each other.
* The `save_*` flags were removed (the CIDI example has none; intermediates back the resume). Disk is not freed automatically.
* `processing.hand` / `processing.rem` are required for a selected index and rejected for an unselected one.
* `potential_floodplain` is a manifest stage (a threshold change re-runs only it).
* Kept although not in the CIDI example: `execution.whitebox_executable`, and the GDAL rewrite of WhiteboxTools rasters (WhiteboxTools 2.4.0 failed reading its own 3.7 GB output while GDAL read it; cause unconfirmed, workaround untested on 2.4.0).
* `fill_remaining` runs `FillDepressionsWangAndLiu --fix_flats` after the breach; the tool's own `--fill` panics in 2.0.0 when something is left to fill.
* The effective configuration is itself a valid, idempotent configuration. WhiteboxTools runs from the temporary work directory (it writes a `settings.json` into its current directory).
* The pytest marker `wbt` is registered in `tests/conftest.py` (no `pytest.ini`, which the tree does not list). The IMPLEMENTATION_REPORT is in `docs/`, and the example run's products are in `docs/example_output/`, because the tree has no other place for them.
* Version 0.4.1; it invalidates manifests of earlier versions.

## 6. Differences between the specified method and the implemented behaviour

* Reprojection changes elevations; GDAL's kernel width depends slightly on the warp window size (about 1e-4 m with one window, centimetres with a few hundred rows). The window height is fixed by the grid width and is part of the fingerprint, so runs are reproducible, but values are not identical to an unconstrained one-shot warp.
* RF-17: block processing covers the project's own raster operations; WhiteboxTools tools are not block-wise.

## 7. Tests

**Executed** (Python 3.12.3, WhiteboxTools **2.0.0** executable, 1 CPU, 3 GB RAM): `python -m pytest` → **257 passed** in about 30 s (2 library warnings). 210 run without the executable (a fake executable simulates failures); 47 are integration tests with the real executable.

**Not executed:** any version of WhiteboxTools other than 2.0.0; any real DEM; rasters at the 10⁸–10⁹ cell scale after this version; Windows or macOS; concurrent runs in the same output directory.

**Measured** (previous delivery's code path, unchanged since; synthetic geographic DEM of 16 M cells → Albers grid of 12.7 M cells, HAND and REM): complete run 46 s; Python peak memory 0.78 GiB (WhiteboxTools processes excluded). Not re-measured after this reorganisation.

## 8. Known limitations

* Not validated scientifically; example parameters are illustrative.
* Everything depends on the WhiteboxTools version (DP-01, DP-05); behaviours observed on 2.0.0 are in README section 8.
* The REM cost grows with cells × samples per basin; raise `sampling_interval_pixels` first.
* The DEM is identified for the resume by path, size and modification time, not by content.
* Intermediates are always kept.
* The metadata in `docs/example_output/` contains absolute paths of the machine where it was generated.

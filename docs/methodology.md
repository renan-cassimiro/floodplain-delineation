# Methodology

Scope: a reproducible DEM-derived workflow with two independent products, the **potential floodplain** (HAND) and the **Relative Elevation Model** (REM). It does not validate against external data, classify, use machine learning, run hydraulic models, or map observed inundation.

## 1. Processing grid (stage 0)

* The processing CRS is projected (default `ESRI:102033`, South America Albers Equal Area Conic; ESRI authority, never an EPSG code). Unknown identifiers are errors.
* The processing extent is the pilot area plus the buffer (measured in the processing CRS), intersected with the DEM footprint transformed with densified edges. Sides where the DEM edge truncates the buffer are reported.
* The grid resolution is the configured value or the one GDAL derives from the source DEM (`calculate_default_transform`, square cells) and records. The origin is snapped to a multiple of the resolution.
* A DEM already in the processing CRS with no requested resolution is only cropped to the window (exact copy). Otherwise it is warped to the grid with the configured resampling, in stripes of fixed height. A cell is valid only if the **nearest** source cell is valid, so nodata is never interpolated across. Before/after statistics and the resampling are recorded.
* Reproducibility of the warp: GDAL derives the kernel width from the size of the destination window; with source and target resolutions close to each other, values differ slightly between decompositions (measured on synthetic data: about 1e-4 m with one window, up to a few centimetres with a few hundred rows; `tolerance=0` and an explicit source window did not remove this). The stripe height is therefore a fixed function of the grid width, independent of the memory budget, and is part of the stage fingerprint.

## 2. Shared hydrology

1. **Conditioning** of the unconditioned DEM (the source is never modified):
   * `breach`: `BreachDepressions`.
   * `breach_least_cost`: `BreachDepressionsLeastCost` with `--dist` (required), `--max_cost`, `--min_dist`, `--flat_increment` exactly as configured. With `fill_remaining`, a second step `FillDepressionsWangAndLiu --fix_flats` fills the depressions the bounded breach could not cross. Each step is validated and reported separately.
   * `fill`: `FillDepressionsWangAndLiu --fix_flats`.
   The result must keep the grid, be floating point, and have an **identical nodata footprint**; otherwise the run fails. The summary reports the modified cells and the distribution of elevation decreases (approximate p50/p95/p99 and the number of cells lowered by more than 1, 5, 10, 25 and 50 vertical units).
2. **D8 flow direction** (`D8Pointer`, WhiteboxTools scheme: 1 = NE, 2 = E, 4 = SE, 8 = S, 16 = SW, 32 = W, 64 = NW, 128 = N, 0 = no downstream neighbour) and **flow accumulation** in cells (`D8FlowAccumulation`; each cell counts itself). Both are validated against the conditioned DEM footprint.
3. **Drainage network**: cells with accumulation `>= N`, where `N` is the configured number of cells, or `ceil(area / cell area)` for `area_km2` using the cell area of the processing CRS. WhiteboxTools marks accumulation strictly greater than its threshold, so `N − 0.5` is passed.

Every WhiteboxTools raster is rewritten with GDAL (same grid, dtype, nodata, CRS) before another tool reads it.

## 3. HAND and the potential-floodplain mask

`HAND(x) = Z(x) − Z_drain(x)`: the elevation of the cell minus that of the nearest drainage cell reached by following its D8 path (`ElevationAboveStream`, conditioned DEM), in the vertical unit of the DEM. Drainage cells are 0; cells whose path leaves the extent without reaching drainage are nodata (counted); negative values are counted and kept.

The mask is `1` where `HAND <= threshold` (inclusive), `0` above and `255` for nodata, assigned to cells whose centre lies inside the pilot polygon and cropped to its window.

## 4. REM

1. **Basins**: WhiteboxTools `Subbasins` on the D8 pointer and the drainage network gives **one exclusive, non-nested catchment per stream link** (segment between confluences and heads). Every cell that drains to the network belongs to exactly one unit; the drainage cells of a link carry its ID; cells that reach no stream inside the extent have no ID. IDs are positive but not contiguous. `Basins` was not used: it only delineates basins draining to the DEM edge. The tool copies the NoData of its streams raster to its output, so it receives an int32 copy of the drainage network with NoData −9999 (the pipeline's uint8 raster has 255, which would erase basin 255). Validations: positive integer IDs, every drainage cell has an ID, no ID on a nodata cell, basins without drainage cells are warned. A single unit is used as is. The units are as coarse as the drainage threshold makes the network.
2. **Sampling**: the grid is divided into N×N pixel blocks anchored at its origin; in each block, **for each basin that has valid drainage pixels there**, the pixel closest to the block centre is kept (ties by row, then column; independent of reading order). N = 1 keeps every valid drainage pixel. The per-basin rule guarantees that every basin crossing the network gets at least one sample (two links can meet inside one block). The elevation is that of the **unconditioned** DEM on the processing grid; nodata pixels are never sampled.
3. **IDW per basin**: `Z(x) = Σ w_i z_i / Σ w_i`, `w_i = d(x, x_i)^−p`, euclidean distance in processing-CRS units, using **all samples of the cell's own basin and none from other basins**; no radius, neighbour limit or truncation. A cell on a sample takes its elevation. The computation is exact (float64) and chunked; there is no global distance matrix and no KD-tree (an exact all-sample IDW cannot use neighbour queries). A basin with no samples gives NoData (counted, never invented).
4. **REM** = DEM − surface (float32), **negative values preserved**; NoData where the DEM, the basin or the surface has none.

Cost: the IDW cost is the sum over basins of (cells × samples); it is reported in the summary (`pair_evaluations`) together with the measured throughput. Raising the sampling interval is the first lever.

## 5. Interpretation

The mask is a topographic potential floodplain; the REM is a relative elevation above an interpolated surface. Both depend on DEM quality, the resampling to the processing grid, the conditioning, the drainage threshold and the CRS; the REM also on the basin units, the sampling interval and the IDW exponent. HAND (conditioned DEM, D8 path association) and the REM (unconditioned DEM, per-basin IDW surface) are different constructions and are not expected to agree cell by cell. Neither is validated.

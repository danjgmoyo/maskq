# Changelog

All notable changes to MaskQ are documented here.

## [0.2.0]

### Added
- **Live preview in every mode** — Value Range with a single rule still updates instantly through the colour-ramp shader; Raster Mask, Vector Mask, Canvas Draw and multi-rule Value Range now preview as well, computed on a decimated grid (longest side ≤ 1024 px) by a debounced background worker. The preview is invert-aware, never highlights NoData, and stale results can never replace newer ones
- **Multi-band condition rules** — stack any number of Range/Threshold rules across bands and combine them with AND/OR; a pixel is kept only when every referenced band holds data, so partial stacks fail visibly instead of silently
- **Richer raster-mask conditions** — remove pixels by a single comparison (as before), by a list of values/ranges (`1, 3..7`), or by QA bit-flag rules (`0-1 = 2; 5 set`) with AND/OR logic; bit conditions always resample with nearest neighbour. New Processing parameters: `MASK_CONDITION`, `MASK_VALUES`, `MASK_BIT_RULES`, `MASK_BIT_LOGIC`
- **Multi-band conditions in Processing** — `maskq:maskbyvaluerange` accepts a `CONDITIONS` JSON list of rule objects for Model Builder and the console
- **Batch folder processing** — the new **Batch…** dialog processes a whole folder with the panel's current (frozen) settings: recursive scan with include/exclude globs, output subfolders mirrored (or flattened), skip-existing for resume-friendly re-runs, an N-worker pool with a soft RAM estimate/budget and one-click suggested worker count, per-file failure isolation with a details list, cooperative cancel (partial outputs removed), optional incremental loading of results, and a same-stack QA option that uses each input as its own mask in Raster Mask mode. `GDAL_NUM_THREADS` is pinned to 1 per worker during a batch and restored afterwards
- **Canvas Draw: Undo and Save** — `Undo` removes the most recent shape (LIFO, every method including extent); `Save shapes as layer…` writes all shapes to GeoPackage / Shapefile / GeoJSON with `id` (1..n) and `method` attributes, each reprojected from its capture CRS to the current canvas CRS
- **Non-file vector layers as masks** — scratch/memory, virtual and database layers work in Vector Mask mode (geometries are snapshotted on the UI thread, cached while the layer and definition query are unchanged)
- **Same raster as input and mask** — a QA band inside a multi-band stack can mask its own stack (output-over-input protection still applies)

### Changed
- **QGIS 4 / Qt 6 support** — scoped enums, sip-deletion guards and task-signal compatibility throughout (`compat.py`). Verified on QGIS 3.44 (Qt 5.15) and QGIS 4.4 (Qt 6.11)
- Plugin metadata: `qgisMaximumVersion=4.99` replaces the deprecated `supportsQt6` flag (QGIS 4 compatibility is determined by the version range); all QGIS enums now use fully scoped access (`Qgis.MessageLevel.Warning`, `QgsWkbTypes.GeometryType.PolygonGeometry`, …) as required by the repo's QGIS 4 migration checker
- Raster-mask warping now detects "outside the mask footprint" with a coverage band instead of a sentinel fill value
- The engine and the live preview share one code path for vector/canvas mask building and for mask-condition parsing
- Preview and `Batch…` gating share a single per-mode prerequisites check; the preview checkbox and batch button enable/disable together

### Fixed
- Pixels outside a smaller mask raster could be mistaken for real mask values because the old sentinel fill was clamped (e.g. to 255 on Byte masks); coverage is now tracked explicitly
- The live preview was unavailable (checkbox disabled) outside single-rule Value Range with loaded statistics; it now works in every mode
- Mouse interaction crashed on Qt 6 (QGIS 4): `QMouseEvent.x()/y()` were removed in Qt 6 — the histogram drag handles now read coordinates through a PyQt5/PyQt6-compatible helper (`compat.event_xy`); the canvas draw tools use the same helper instead of the legacy `e.pos()`

## [0.1.2]

### Added
- **Canvas Draw mode** — draw the mask shape directly on the map canvas, no vector layer needed:
  - **Freehand** — drag to trace, release to close
  - **Polygon** — click to place vertices; double-click, Enter or right-click closes; Backspace removes the last vertex
  - **Rectangle** — drag a box on the map
  - **Use Current Extent** — one click captures the visible map extent
  - Esc or right-click cancels any tool; tools arm with a single click
- Multiple shapes can be drawn and combined in a single run; each stays visible on the canvas until cleared
- Canvas Draw supports the same **Mask, Clip and Crop** operations as Vector Mask, plus an All-touched option
- Output names reflect the draw method and shape count (e.g. `dem_masked_canvasdraw_freehand.tif`)
- New Processing Toolbox algorithm **Mask / clip by canvas draw (WKT)** — `maskq:maskbycanvasdraw` — takes polygon WKT (multiple shapes separated by `;`) and an optional CRS; usable from Model Builder and the Python console

### Fixed
- The "output same as input" check now runs in the processing engine, so Processing and Model Builder runs are protected too; it compares files on disk, so relative paths and layer-name suffixes can't bypass it
- Errors that were silently swallowed (teardown and cosmetic code) are now written to the MaskQ tab in the Log Messages panel

### Changed
- New `canvas_draw.py` module holds the interactive map tools, keeping `panel.py` free of canvas-tool logic

## [0.1.1]

### Changed
- Range mode Min/Max boundaries can each be inclusive (`>=`, `<=`) or strict (`>`, `<`), matching Threshold mode
- Histogram handles show solid (inclusive) or dashed (strict) lines for both Range and Threshold modes
- Live preview toggle moved to the top of Output Options; highlight colour picker restored

### Fixed
- Histogram handles stuck disabled until a value was changed manually

### Added
- Confirmation prompt before overwriting an existing output file
- Placeholder text clarifying that a blank output path saves a `.tif` by default

## [0.1.0]

- First public release: mask or clip rasters by value range/threshold, a second raster mask, or a vector polygon boundary

# MaskQ

**A QGIS plugin for masking and clipping rasters by condition, raster mask, polygon boundary, or a shape drawn on the canvas.**

[![QGIS](https://img.shields.io/badge/QGIS-3.16%2B-green)](https://qgis.org)
[![License](https://img.shields.io/badge/License-GPL--2.0%2B-blue)](LICENSE)
[![Status](https://img.shields.io/badge/Status-Experimental-yellow)]()

---

## What it does

MaskQ lets you keep only the pixels that meet a condition and write everything else as NoData — or crop the raster entirely to the boundary of the kept pixels.

Four masking modes:

| Mode | Description |
|---|---|
| **Value Range** | Keep pixels within a min–max range or meeting a threshold (`> 500`, `≤ 0.3`, etc.) |
| **Raster Mask** | Use a second raster (QA band, cloud mask, water mask) to flag pixels for removal |
| **Vector Mask** | Keep pixels inside a polygon layer — respects definition queries and selected features |
| **Canvas Draw** | Draw the shape directly on the map — Freehand, Polygon (click to place vertices), Rectangle (drag a box), or the current map extent. Multiple shapes per run |

Three output operations (Clip and Crop are available for Vector Mask and Canvas Draw):

| Operation | Result |
|---|---|
| **Mask** | Full raster extent, pixels outside condition → NoData |
| **Clip** | Crop to bounding box of kept pixels, outside polygon → NoData |
| **Crop** | Crop to bounding box, all pixel values kept (no masking) |

---

## Features

- **Interactive histogram** with draggable handles — set your range visually
- **Live canvas preview in every mode** — highlights kept pixels on the map as you adjust conditions (instant for single-rule Value Range; a decimated background-computed overlay for the other modes)
- **Multi-band condition rules** — combine several Range/Threshold rules across bands with AND/OR
- **QA bit-flag masks** — remove pixels by comparison, value/range lists, or bit rules (`0-1 = 2; 5 set`)
- **All bands preserved** — condition evaluated on one band, output contains every band
- **Smart output naming** — embeds condition values in the filename (`NDVI_masked_range_0p3to0p8.tif`)
- **Batch folder processing** — run the current settings over a whole folder: recursive scan with include/exclude globs, mirrored subfolders, skip-existing resume, worker pool with RAM budget, failure isolation, cancel
- **Canvas Draw undo & save** — remove the last shape, or save all shapes to GeoPackage / Shapefile / GeoJSON with `id` and `method` attributes
- **QGIS Processing Toolbox** integration — use from the Toolbox, Model Builder, or Python console
- **Respects layer filters** — honours QGIS definition queries on vector layers; scratch/memory and database layers work as masks too
- **QGIS 3.16 – QGIS 4** (Qt 5 and Qt 6)
- Saves next to the input raster by default, or to any path you choose

---

## Installation

### From the QGIS Plugin Repository (recommended)

1. Open QGIS → **Plugins → Manage and Install Plugins**
2. Tick **Show experimental plugins** in Settings
3. Search for **MaskQ**
4. Click **Install**

### Manual install from ZIP

1. Download `maskq.zip` from [Releases](https://github.com/danjgmoyo/maskq/releases)
2. QGIS → **Plugins → Manage and Install Plugins → Install from ZIP**
3. Browse to the downloaded ZIP → **Install Plugin**

---

## Usage

1. Open the panel from **Raster → MaskQ** or the toolbar icon
2. Select your input raster
3. Choose a mask method (Value Range / Raster Mask / Vector Mask / Canvas Draw)
4. Set the condition — or, for Canvas Draw, click Freehand, Polygon or Rectangle and draw on the map (Esc or right-click cancels; Polygon closes on double-click, Enter or right-click, Backspace removes the last vertex), or press Use Current Extent. **Undo** removes the last shape; **Save shapes as layer…** exports them to a vector file
5. Choose an operation (Mask / Clip / Crop)
6. Click **Run** — or **Batch…** to process a whole folder

The output is saved next to the input raster with a descriptive name, or to the path you specify.

---

## Batch folder processing

The **Batch…** button (Run row) opens a dialog that applies the panel's
current settings — frozen at Run time — to every matching raster in a
folder:

- **Input**: folder, recursive scan, include/exclude glob patterns
  (default include `*.tif *.tiff`)
- **Output**: folder with mirrored subfolders (or flattened), results
  written as `<input stem>.tif`; **Skip existing outputs** makes re-runs
  resume-friendly; results are **not** loaded into the project unless you
  tick the box
- **Run**: 1–16 workers (default `min(4, cores)`), a soft RAM estimate
  with a suggested worker count, per-file failure isolation with a details
  list, and cancel that removes partial outputs
- **Raster Mask mode only**: optionally use *each input as its own mask*
  (same-stack QA) instead of a fixed mask raster

The dialog never edits your conditions — adjust them in the panel, then
Run again.

---

## Processing Toolbox

MaskQ registers four algorithms under the **MaskQ** group (`maskbyvaluerange`, `maskbyraster`, `maskbyvector`, `maskbycanvasdraw`):

```python
# Value range mask
processing.run("maskq:maskbyvaluerange", {
    'INPUT': 'path/to/raster.tif',
    'BAND': 1,
    'CONDITION_TYPE': 0,      # 0=Range, 1=Threshold
    'V_MIN': 0.3,
    'V_MAX': 0.8,
    'OPERATION': 0,           # 0=Mask, 1=Clip, 2=Crop
    'OUTPUT': 'path/to/output.tif'
})

# Canvas draw mask — polygon(s) supplied as WKT, separate multiple with ';'
processing.run("maskq:maskbycanvasdraw", {
    'INPUT': 'path/to/raster.tif',
    'GEOMETRY': 'POLYGON((500000 9000000, 501000 9000000, 501000 9001000, 500000 9000000))',
    'GEOMETRY_CRS': 'EPSG:32736',   # optional — defaults to the raster CRS
    'OPERATION': 0,                 # 0=Mask, 1=Clip, 2=Crop
    'OUTPUT': 'path/to/output.tif'
})
```

Since 0.2.0 the value-range algorithm also accepts a `CONDITIONS` JSON
list of multi-band rules, and the raster-mask algorithm accepts
`MASK_CONDITION` (comparison / values / bits), `MASK_VALUES`
(`1, 3..7`), `MASK_BIT_RULES` (`0-1 = 2; 5 set`) and `MASK_BIT_LOGIC`
(`all` / `any`).

---

## Requirements

- QGIS 3.16 or later (QGIS 4 / Qt 6 supported)
- GDAL (bundled with QGIS)

---

## Known limitations

- Local file-based rasters only — XYZ tiles, WMS, and WCS layers are not supported
- Batch runs use the panel settings frozen at Run time — conditions cannot be edited per file or folder
- Canvas Draw shapes are not saved between QGIS sessions (use *Save shapes as layer…* to keep them)
- Raster mask must use a single band as the flag layer

---


## License

GPL-2.0-or-later — see [LICENSE](LICENSE)

---

## Author

Daniel Moyo — [moyodanj@gmail.com](mailto:moyodanj@gmail.com)

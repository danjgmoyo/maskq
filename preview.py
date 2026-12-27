# -*- coding: utf-8 -*-
"""
preview.py — live preview evaluation for MaskQ.

The live preview highlights kept pixels on the map canvas in every mask mode.
Value Range with a single rule uses the instant discrete colour-ramp shader in
``panel.py``; every other case (Raster Mask, Vector Mask, Canvas Draw and
multi-rule Value Range) is evaluated here on a decimated grid (longest side
≤ ``PREVIEW_MAX_SIZE`` pixels) and written to a temporary Byte GeoTIFF
(1 = highlight, 0 = transparent) that the panel displays with a paletted
renderer.

``compute_preview_mask`` mirrors the engine's pixel semantics by reusing its
parsers and helpers (``normalize_conditions`` / ``rule_mask`` /
``combine_rule_masks``, mask value and QA bit rules, ``prepare_vector_layer``
and ``prepare_canvas_layer``); the decimated grid is sampled with nearest
neighbour so each preview pixel holds a real source measurement.  NoData in a
referenced input band is never kept or inverted, matching ``MaskQTask``.
"""
import os
import tempfile
import uuid

import numpy as np
from osgeo import gdal

from qgis.PyQt.QtCore import QObject, pyqtSignal
from qgis.core import QgsMessageLog, Qgis

from .task import (
    _is_nodata, _is_nan, _same_crs, _wkt_to_srs, _source_path,
    _MASK_CONDITIONS, parse_mask_values, parse_mask_bit_rules,
    matches_mask_values, matches_mask_bit_rules, _cmp,
    normalize_conditions, rule_mask, referenced_bands,
    combine_rule_masks, prepare_vector_layer, prepare_canvas_layer,
)

_CAT = 'MaskQ'

PREVIEW_MAX_SIZE = 1024


def _swallow(where, exc):
    """Log an error that is deliberately not raised (best-effort paths)."""
    QgsMessageLog.logMessage(
        f'Suppressed error at {where}: {exc}', _CAT, Qgis.MessageLevel.Warning)


def preview_grid(width, height, max_size=PREVIEW_MAX_SIZE):
    """Decimated ``(w, h)`` for a ``width × height`` raster.

    The longest side is at most *max_size* pixels (aspect ratio preserved, at
    least 1 pixel on each axis).  Returns the input size unchanged when it is
    already within the limit.
    """
    width, height = int(width), int(height)
    max_size = max(1, int(max_size))
    longest = max(width, height)
    if longest <= max_size:
        return width, height
    scale = float(max_size) / float(longest)
    w = max(1, min(width, int(round(width * scale))))
    h = max(1, min(height, int(round(height * scale))))
    return w, h


def _grid_gt(bounds, w, h):
    """GeoTransform for a (w, h) grid covering ``bounds = (minx, miny, maxx, maxy)``."""
    minx, miny, maxx, maxy = bounds
    return (float(minx), (float(maxx) - float(minx)) / float(w), 0.0,
            float(maxy), 0.0, (float(miny) - float(maxy)) / float(h))


def _warp_options(w, h, bounds, prj):
    opts = dict(format='MEM', width=int(w), height=int(h),
                outputBounds=tuple(bounds))
    if prj:
        opts['dstSRS'] = prj
    return opts


def _warp_band(ds, band, w, h, bounds, prj,
               resample=gdal.GRA_NearestNeighbour):
    """Warp one band of *ds* onto the preview grid as Float64.

    Source NoData and pixels outside the source become NaN; real values are
    copied unchanged (nearest neighbour by default).
    """
    opts = _warp_options(w, h, bounds, prj)
    try:
        out = gdal.Warp(
            '', ds,
            srcBands=[int(band)], outputType=gdal.GDT_Float64,
            dstNodata=float('nan'), resampleAlg=resample, **opts)
    except Exception as exc:
        raise ValueError(f'Cannot resample raster band {band}: {exc}')
    if out is None or out.RasterCount < 1:
        raise ValueError(f'Cannot resample raster band {band}.')
    try:
        arr = out.GetRasterBand(1).ReadAsArray()
    finally:
        out = None
    if arr is None:
        raise ValueError(f'Cannot read resampled band {band}.')
    return arr.astype(np.float64, copy=False)


def _warp_coverage(mds, w, h, bounds, prj, resample):
    """Bool (h, w): True where the mask raster has no coverage.

    A sparse constant-1 copy of the mask grid is warped with ``dstAlpha``;
    alpha 0 marks preview pixels outside the mask raster footprint (mirrors
    ``MaskQTask._coverage_source``).
    """
    vsi = '/vsimem/maskq_prev_cov_%s.tif' % uuid.uuid4().hex
    try:
        drv = gdal.GetDriverByName('GTiff')
        src = drv.Create(vsi, mds.RasterXSize, mds.RasterYSize, 1,
                         gdal.GDT_Byte, ['SPARSE_OK=TRUE'])
        if src is None:
            raise ValueError('Cannot prepare the mask raster for preview.')
        try:
            src.SetGeoTransform(mds.GetGeoTransform())
            proj = mds.GetProjection()
            if proj:
                src.SetProjection(proj)
            src.GetRasterBand(1).Fill(1)
            src.FlushCache()
        finally:
            src = None
        opts = _warp_options(w, h, bounds, prj)
        try:
            cov = gdal.Warp(
                '', vsi,
                srcBands=[1], dstAlpha=True, resampleAlg=resample, **opts)
        except Exception as exc:
            raise ValueError(f'Mask coverage warp failed: {exc}')
        if cov is None or cov.RasterCount < 2:
            cov = None
            raise ValueError('Mask coverage warp failed.')
        try:
            alpha = cov.GetRasterBand(cov.RasterCount).ReadAsArray()
        finally:
            cov = None
        if alpha is None:
            raise ValueError('Mask coverage warp failed.')
        return alpha == 0
    finally:
        try:
            gdal.Unlink(vsi)
        except Exception as exc:
            _swallow('preview.py:_warp_coverage', exc)


def _valid_band(ds, band, w, h, bounds, prj):
    """Bool (h, w): True where *band* holds real data on the preview grid."""
    arr = _warp_band(ds, band, w, h, bounds, prj)
    return ~_is_nodata(arr, None)


def _rasterize_layer(ogr_layer, w, h, bounds, prj, all_touched):
    """Burn *ogr_layer* (already in the raster CRS) onto a (h, w) MEM grid."""
    ds = gdal.GetDriverByName('MEM').Create('', int(w), int(h), 1,
                                            gdal.GDT_Byte)
    if ds is None:
        raise ValueError('Cannot create preview grid.')
    try:
        ds.SetGeoTransform(_grid_gt(bounds, w, h))
        if prj:
            ds.SetProjection(prj)
        b = ds.GetRasterBand(1)
        b.Fill(0)
        opts = ['ALL_TOUCHED=TRUE'] if all_touched else []
        gdal.RasterizeLayer(ds, [1], ogr_layer, burn_values=[1],
                            options=opts)
        arr = b.ReadAsArray()
    finally:
        ds = None
    if arr is None:
        raise ValueError('Cannot rasterise preview polygons.')
    return arr == 1


# ── per-mode keep masks (engine-equivalent on the preview grid) ──────────────

def _range_keep(p, ds, w, h, bounds, prj):
    try:
        rules, logic = normalize_conditions(p, ds.RasterCount)
    except ValueError as exc:
        raise ValueError(f'Invalid condition: {exc}')
    bands = referenced_bands(rules)
    arrays = {}
    valid = np.ones((h, w), dtype=bool)
    for b in bands:
        arr = _warp_band(ds, b, w, h, bounds, prj)
        arrays[b] = arr
        valid &= ~_is_nodata(arr, None)
    masks = [rule_mask(arrays[r['band']], r) for r in rules]
    keep = combine_rule_masks(masks, logic)
    return keep, valid


def _raster_keep(p, ds, w, h, bounds, prj):
    mpath = _source_path(p.get('mask_path', ''))
    if mpath:
        mpath = os.path.abspath(mpath)
    if not mpath or not os.path.exists(mpath):
        raise ValueError(f'Mask raster not found:\n{mpath}')

    mcond = str(p.get('mask_condition', 'compare') or 'compare').strip().lower()
    if mcond not in _MASK_CONDITIONS:
        raise ValueError(f'Unknown raster mask condition: {mcond!r}')
    mask_intervals = None
    bit_rules = None
    bit_logic = 'all'
    if mcond == 'values':
        try:
            mask_intervals = parse_mask_values(p.get('mask_values', ''))
        except ValueError as exc:
            raise ValueError(f'Invalid mask values: {exc}')
    elif mcond == 'bits':
        try:
            bit_rules = parse_mask_bit_rules(p.get('mask_bit_rules', ''))
        except ValueError as exc:
            raise ValueError(f'Invalid QA bit rules: {exc}')
        bit_logic = str(p.get('mask_bit_logic', 'all') or 'all').strip().lower()
        if bit_logic not in ('all', 'any'):
            raise ValueError(f'Unknown bit rule logic: {bit_logic!r}')

    mds = gdal.Open(mpath, gdal.GA_ReadOnly)
    if mds is None:
        raise ValueError(f'Cannot open mask raster:\n{mpath}')
    try:
        mb = max(1, min(int(p.get('mask_band', 1) or 1), mds.RasterCount))
        mnd = mds.GetRasterBand(mb).GetNoDataValue()

        # Mirror the engine: when the mask grid/CRS already match the input
        # and the preview is not decimated, read the mask band directly; when
        # the mask grid differs the resample option applies.  Decimating a
        # same-grid mask must use nearest neighbour so every preview cell
        # holds an original mask value (no interpolated QA values).
        W_in, H_in = ds.RasterXSize, ds.RasterYSize
        gt_in = ds.GetGeoTransform()
        mgt = mds.GetGeoTransform()
        same_grid = (mds.RasterXSize == W_in and mds.RasterYSize == H_in and
                     all(abs(mgt[i] - gt_in[i]) <= 1e-10 for i in range(6)) and
                     _same_crs(mds.GetProjection(), prj or ''))
        if same_grid and w == W_in and h == H_in:
            arr = mds.GetRasterBand(mb).ReadAsArray()
            if arr is None:
                raise ValueError('Cannot read mask raster band.')
            arr = arr.astype(np.float64)
            outside = np.zeros((h, w), dtype=bool)
        else:
            algo = (gdal.GRA_Bilinear
                    if (not same_grid and mcond != 'bits' and
                        p.get('mask_resample') == 'bilinear')
                    else gdal.GRA_NearestNeighbour)
            arr = _warp_band(mds, mb, w, h, bounds, prj, resample=algo)
            # Restore the mask's numeric NoData value where the warp wrote
            # NaN so comparisons and "remove mask NoData" behave as unwarped.
            fill_nd = (float(mnd) if (mnd is not None and
                                      not _is_nan(mnd)) else None)
            if fill_nd is not None:
                arr = np.where(np.isnan(arr), fill_nd, arr)
            outside = _warp_coverage(mds, w, h, bounds, prj, algo)
    finally:
        mds = None

    outside_kept = (p.get('mask_outside', 'keep') != 'remove')
    mop = p.get('mask_op', '=')
    mval = p.get('mask_value', 1.0)
    drop_mnd = bool(p.get('mask_nodata', False)) and mnd is not None
    if mcond == 'values':
        rem = matches_mask_values(arr, mask_intervals)
    elif mcond == 'bits':
        rem = matches_mask_bit_rules(arr, bit_rules, bit_logic)
    else:
        rem = _cmp(arr, mop, mval)
    if drop_mnd:
        rem = rem | _is_nodata(arr, mnd)
    if outside_kept:
        rem = rem & ~outside
    else:
        rem = rem | outside
    keep = ~rem
    ref = max(1, min(int(p.get('ref_band', 1) or 1), ds.RasterCount))
    valid = _valid_band(ds, ref, w, h, bounds, prj)
    return keep, valid


def _vector_keep(p, ds, w, h, bounds, prj):
    ref = max(1, min(int(p.get('ref_band', 1) or 1), ds.RasterCount))
    valid = _valid_band(ds, ref, w, h, bounds, prj)

    # Selected-only with nothing selected (or an empty non-file snapshot)
    # is an empty preview, not an error.
    snap = p.get('vector_wkts')
    if snap is not None:
        try:
            snap_list = [snap] if isinstance(snap, str) else list(snap)
        except TypeError:
            snap_list = []
        if not snap_list:
            return np.zeros((h, w), dtype=bool), np.zeros((h, w), dtype=bool)
        sel_wkts = None
    else:
        sel_wkts = p.get('vector_sel_wkts')
        if p.get('vector_selected_only') and not sel_wkts:
            # Nothing selected: an empty preview (also under invert).
            return np.zeros((h, w), dtype=bool), np.zeros((h, w), dtype=bool)

    dst_srs = _wkt_to_srs(prj)
    if dst_srs is None:
        raise ValueError(
            'Input raster has no valid CRS. '
            'Assign a CRS to it in QGIS before using vector mask.')
    out_mem, out_lyr, _n_ok = prepare_vector_layer(p, dst_srs)
    try:
        burned = _rasterize_layer(out_lyr, w, h, bounds, prj,
                                  bool(p.get('all_touched')))
    finally:
        out_lyr = None
        out_mem = None
    return burned, valid


def _canvas_keep(p, ds, w, h, bounds, prj):
    ref = max(1, min(int(p.get('ref_band', 1) or 1), ds.RasterCount))
    valid = _valid_band(ds, ref, w, h, bounds, prj)
    wkts = p.get('canvas_wkts') or []
    if not wkts:
        raise ValueError('No canvas polygon was drawn.')
    dst_srs = _wkt_to_srs(prj)
    if dst_srs is None:
        raise ValueError(
            'Input raster has no valid CRS. '
            'Assign a CRS to it in QGIS before using Canvas Draw.')
    out_mem, out_lyr, _n_ok = prepare_canvas_layer(p, dst_srs)
    try:
        burned = _rasterize_layer(out_lyr, w, h, bounds, prj,
                                  bool(p.get('all_touched')))
    finally:
        out_lyr = None
        out_mem = None
    return burned, valid


def compute_preview_mask(p, w, h, bounds, prj, ds=None):
    """Bool (h, w) highlight mask for the preview grid.

    ``p`` is a params dict with the same keys as a ``MaskQTask`` run (mode,
    input_path, invert, conditions / mask_* / vector_* / canvas_*).  ``bounds``
    is ``(minx, miny, maxx, maxy)`` in the input raster CRS *prj*; ``ds`` may be
    an already-open input dataset (otherwise ``p['input_path']`` is opened).

    True marks a kept pixel after the optional invert.  NoData pixels in the
    referenced input band(s) are never kept or inverted.  Raises
    :class:`ValueError` with a user-readable message on invalid input.
    """
    w, h = int(w), int(h)
    if w < 1 or h < 1:
        raise ValueError('Invalid preview grid size.')
    own_ds = ds is None
    if ds is None:
        in_path = _source_path(p.get('input_path', ''))
        if in_path:
            in_path = os.path.abspath(in_path)
        if not in_path or not os.path.exists(in_path):
            raise ValueError(f'Input raster not found:\n{in_path}')
        ds = gdal.Open(in_path, gdal.GA_ReadOnly)
        if ds is None:
            raise ValueError(f'Cannot open input raster:\n{in_path}')
    try:
        mode = int(p.get('mode', 1) or 1)
        if mode == 1:
            keep, valid = _range_keep(p, ds, w, h, bounds, prj)
        elif mode == 2:
            keep, valid = _raster_keep(p, ds, w, h, bounds, prj)
        elif mode == 3:
            keep, valid = _vector_keep(p, ds, w, h, bounds, prj)
        elif mode == 4:
            keep, valid = _canvas_keep(p, ds, w, h, bounds, prj)
        else:
            raise ValueError(f'Unknown mask mode: {mode}')
        keep = np.asarray(keep, dtype=bool) & valid
        if p.get('invert', False):
            keep = (~keep) & valid
        return keep
    finally:
        if own_ds:
            ds = None


def remove_preview_file(path):
    """Remove a preview GeoTIFF and its GDAL sidecar (never raises)."""
    if not path:
        return
    for victim in (path, path + '.aux.xml'):
        try:
            if os.path.exists(victim):
                os.remove(victim)
        except Exception as exc:
            _swallow('preview.py:remove_preview_file', exc)


def make_preview_temp_path():
    """Create an empty temp file path for a preview GeoTIFF."""
    fd, path = tempfile.mkstemp(prefix='maskq_preview_', suffix='.tif')
    os.close(fd)
    return path


def compute_preview_geotiff(p, out_path, max_size=PREVIEW_MAX_SIZE):
    """Compute the decimated preview and write Byte GeoTIFF *out_path*.

    1 = highlight, 0 = transparent.  Returns the preview grid size ``(w, h)``.
    Removes a partial output and re-raises on failure.
    """
    in_path = _source_path(p.get('input_path', ''))
    if in_path:
        in_path = os.path.abspath(in_path)
    if not in_path or not os.path.exists(in_path):
        raise ValueError(f'Input raster not found:\n{in_path}')
    ds = gdal.Open(in_path, gdal.GA_ReadOnly)
    if ds is None:
        raise ValueError(f'Cannot open input raster:\n{in_path}')
    try:
        W, H = ds.RasterXSize, ds.RasterYSize
        if W < 1 or H < 1:
            raise ValueError('Input raster has no pixels.')
        gt = ds.GetGeoTransform()
        prj = ds.GetProjection() or ''
        w, h = preview_grid(W, H, max_size)
        bounds = (gt[0], gt[3] + H * gt[5],
                  gt[0] + W * gt[1], gt[3])
        keep = compute_preview_mask(p, w, h, bounds, prj, ds=ds)
    finally:
        ds = None

    try:
        drv = gdal.GetDriverByName('GTiff')
        dst = drv.Create(out_path, w, h, 1, gdal.GDT_Byte)
        if dst is None:
            raise ValueError(f'Cannot create preview file:\n{out_path}')
        try:
            dst.SetGeoTransform(_grid_gt(bounds, w, h))
            if prj:
                dst.SetProjection(prj)
            dst.GetRasterBand(1).WriteArray(
                np.where(keep, 1, 0).astype(np.uint8))
            dst.FlushCache()
        finally:
            dst = None
    except Exception:
        remove_preview_file(out_path)
        raise
    return w, h


class PreviewWorker(QObject):
    """Runs :func:`compute_preview_geotiff` on a background QThread.

    Emits ``done`` with a dict ``{'generation', 'path', 'error'}``.  On error
    ``path`` is '' and any partial file has been removed.  The temp file is
    created inside :meth:`run` so a job that never starts leaves nothing
    behind; ``out_path`` records the path for cleanup.
    """

    done = pyqtSignal(object)

    def __init__(self, generation, params, max_size=PREVIEW_MAX_SIZE):
        super().__init__()
        self.generation = int(generation)
        self._params = dict(params)
        self._max_size = int(max_size)
        self.out_path = ''

    def run(self):
        result = {'generation': self.generation, 'path': '', 'error': ''}
        out_path = ''
        try:
            out_path = make_preview_temp_path()
            self.out_path = out_path
            compute_preview_geotiff(self._params, out_path, self._max_size)
            result['path'] = out_path
        except Exception as exc:
            remove_preview_file(out_path)
            result['error'] = str(exc) or exc.__class__.__name__
        self.done.emit(result)

# -*- coding: utf-8 -*-
"""
panel.py  —  MaskQ dock panel.

One class. Inherits only QDockWidget.
Builds its own UI, runs its own stats thread, launches the task.
No base classes. No signal routing between files.
"""
import os, re, math
import numpy as np

from qgis.PyQt.QtCore    import Qt, QThread, QObject, QTimer, pyqtSignal
from qgis.PyQt.QtGui     import QColor
from qgis.PyQt.QtWidgets import (
    QDockWidget, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QFormLayout,
    QLabel, QPushButton, QCheckBox, QDoubleSpinBox, QComboBox, QLineEdit,
    QSpinBox, QProgressBar, QStackedWidget, QScrollArea, QFrame, QGroupBox,
    QSizePolicy, QToolButton, QButtonGroup,
)
from qgis.gui import (
    QgsMapLayerComboBox, QgsRasterBandComboBox,
    QgsFileWidget, QgsColorButton, QgsRubberBand,
)
from qgis.core import (
    QgsMapLayerProxyModel, QgsSettings, QgsApplication, QgsTask,
    QgsMessageLog, Qgis, QgsProject, QgsRasterLayer, QgsVectorLayer,
    QgsRasterShader, QgsColorRampShader,
    QgsSingleBandPseudoColorRenderer,
    QgsPalettedRasterRenderer, QgsProcessingUtils,
    QgsGeometry, QgsWkbTypes,
)
from .task import (
    MaskQTask, output_conflict, _source_path, default_nodata,
    output_format_error, output_driver, _vector_source_parts,
    vector_source_is_file, parse_mask_values, parse_mask_bit_rules,
    format_mask_bit_rules, write_canvas_shapes_layer,
)
from .histogram import HistogramSection
from .compat import sip_is_deleted
from .preview import PreviewWorker, remove_preview_file
from .canvas_draw import (
    MQFreehandCaptureTool, MQLineSegmentCaptureTool, MQRectangleCaptureTool,
)

# Brand green — only hardcoded colour. Everything else is native Qt.
_GREEN       = '#589632'
_GREEN_LIGHT = '#73A843'
_GREEN_DARK  = '#374E11'

# Minimal stylesheet — native widgets render themselves using the system palette.
# We only override the specific elements that carry the brand identity:
#   - checked tab / mode buttons  → green fill
#   - Run button                  → green fill
#   - QCheckBox indicator         → green tick
#   - QProgressBar chunk          → green fill
#   - selection highlight         → green
# Everything else (borders, backgrounds, text, hover) is left to Qt / the OS.
_STYLE = (
    # Run button — always green, white text
    f"#MQPanel QPushButton#run{{background:{_GREEN};color:white;border:none;"
    "font-weight:bold;padding:4px 18px;min-height:26px;border-radius:3px;}"
    f"#MQPanel QPushButton#run:hover{{background:{_GREEN_LIGHT};}}"
    f"#MQPanel QPushButton#run:pressed{{background:{_GREEN_DARK};}}"
    "#MQPanel QPushButton#run:disabled{"
    "background:palette(mid);color:palette(shadow);border:none;}"
    # Mode / condition tab buttons — checked state green
    "#MQPanel QToolButton{"
    "border:1px solid palette(mid);padding:3px 8px;font-size:8.5pt;}"
    f"#MQPanel QToolButton:checked{{background:{_GREEN};color:white;"
    f"border-color:{_GREEN_DARK};}}"
    f"#MQPanel QToolButton:hover{{border-color:{_GREEN_LIGHT};}}"
    # Check box tick — green
    f"#MQPanel QCheckBox::indicator:checked{{background:{_GREEN};"
    f"border:1px solid {_GREEN_DARK};border-radius:2px;}}"
    # Progress bar chunk — green
    f"#MQPanel QProgressBar::chunk{{background:{_GREEN};border-radius:2px;}}"
    "#MQPanel QProgressBar{border:1px solid palette(mid);border-radius:3px;"
    "background:palette(window);font-size:8pt;text-align:center;}"
    # Combo box selection — green
    f"#MQPanel QComboBox QAbstractItemView{{"
    f"selection-background-color:{_GREEN};selection-color:white;}}"
)

def _swallow(where, exc):
    """Log an error that is deliberately not raised (teardown / cosmetic)."""
    QgsMessageLog.logMessage(
        f'Suppressed error at {where}: {exc}', 'MaskQ', Qgis.MessageLevel.Warning)


def _selected_wkts(vl):
    """WKT strings of the selected features of *vl* that have a valid
    (non-null, non-empty) geometry."""
    out = []
    if vl is None:
        return out
    try:
        feats = vl.selectedFeatures()
    except Exception:
        return out
    for f in feats:
        try:
            g = f.geometry()
            if g and not g.isNull() and not g.isEmpty():
                out.append(g.asWkt())
        except Exception as exc:
            _swallow('panel.py:_selected_wkts', exc)
            continue
    return out


def _vector_snapshot(vl, selected_only=False):
    """Snapshot geometries of a non-file vector layer on the UI thread.

    Returns ``(wkts, crs_wkt)``.  The layer's definition query is applied
    automatically by ``getFeatures()``; with *selected_only* only the
    selected features are returned.  The CRS WKT is ``''`` if the layer has
    no valid CRS.
    """
    wkts = []
    if vl is None:
        return wkts, ''
    try:
        feats = (vl.selectedFeatures() if selected_only
                 else vl.getFeatures())
        for f in feats:
            try:
                g = f.geometry()
                if g and not g.isNull() and not g.isEmpty():
                    wkts.append(g.asWkt())
            except Exception as exc:
                _swallow('panel.py:_vector_snapshot', exc)
                continue
    except Exception:
        return wkts, ''
    try:
        crs = vl.crs()
        crs_wkt = crs.toWkt() if crs.isValid() else ''
    except Exception:
        crs_wkt = ''
    return wkts, crs_wkt


def _layer_file_path(lyr):
    """Absolute local file path of a QGIS layer, stripped of URI extras
    (|layername=, |subset=, ...).  '' if there is no layer."""
    if lyr is None:
        return ''
    try:
        src = (lyr.dataProvider().dataSourceUri()
               if lyr.dataProvider() else lyr.source())
    except Exception:
        src = lyr.source()
    src = (src or '').split('|', 1)[0].strip()
    return os.path.abspath(src) if src else ''


def _prev_float(value):
    """Largest float strictly below *value*.

    Used as an exact lower/upper boundary for the discrete colour-ramp
    preview shader: an item at *value* covers everything up to and including
    *value*, so the previous representable float excludes *value* itself.
    """
    return float(np.nextafter(float(value), -np.inf))


def _preview_ramp_items(lo_b, hi_b, dmin, dmax, keep_c, mask_c):
    """Colour-ramp items for the keep interval ``(lo_b, hi_b]``.

    Discrete QgsColorRampShader items apply to values in
    ``(previous_item_value, item_value]``; the final item uses ``+inf``.
    Values below the data range / above it are collapsed so the shader has
    no redundant items.
    """
    INF = float('inf')
    Item = QgsColorRampShader.ColorRampItem
    if lo_b >= hi_b:
        return [Item(INF, mask_c)]
    if lo_b < dmin and hi_b >= dmax:
        return [Item(INF, keep_c)]
    if lo_b < dmin:
        return [Item(hi_b, keep_c), Item(INF, mask_c)]
    if hi_b >= dmax:
        return [Item(lo_b, mask_c), Item(INF, keep_c)]
    return [Item(lo_b, mask_c), Item(hi_b, keep_c), Item(INF, mask_c)]


def _card(title=''):
    """Native QGroupBox — renders with OS border and title, adapts to all themes."""
    gb = QGroupBox(title)
    vl = QVBoxLayout(gb)
    vl.setContentsMargins(8, 8, 8, 8)
    vl.setSpacing(6)
    return gb, vl

def _lbl(text, role=None):
    lbl = QLabel(text)
    if role:
        lbl.setObjectName(role)
    return lbl

def _hbox(*items, spacing=6):
    h = QHBoxLayout()
    h.setSpacing(spacing)
    h.setContentsMargins(0, 0, 0, 0)
    for it in items:
        if it is None:
            h.addStretch()
        elif isinstance(it, int):
            h.addSpacing(it)
        else:
            h.addWidget(it)
    return h

# ── background stats worker ───────────────────────────────────────────────────

class _StatsWorker(QObject):
    # min, max, dtype_name, hist_counts(list), n_samples
    done = pyqtSignal(float, float, str, object, int)

    def __init__(self, path, band, n_bins=128):
        super().__init__()
        self._path   = path
        self._band   = band
        self._n_bins = n_bins
        # Default output NoData derived from the input dataset's band-1 dtype
        # (the dtype the task preserves); read in run() on the worker thread.
        self.nodata_default = float(default_nodata(None))

    def run(self):
        lo, hi, dt, counts, n_samp = 0.0, 1.0, '?', [], 0
        try:
            from osgeo import gdal
            import numpy as np
            # UseExceptions intentionally NOT called — see task.py
            ds = gdal.Open(self._path, gdal.GA_ReadOnly)
            if ds:
                self.nodata_default = float(
                    default_nodata(ds.GetRasterBand(1).DataType))
                nb  = ds.RasterCount
                bi  = max(1, min(self._band, nb))
                b   = ds.GetRasterBand(bi)
                s   = b.GetStatistics(False, True)
                # Accept constant rasters too (min == max): they are valid
                # stats, not a failed/degenerate result.
                if (s and len(s) >= 2 and
                        math.isfinite(s[0]) and math.isfinite(s[1]) and
                        s[1] >= s[0]):
                    lo, hi = float(s[0]), float(s[1])
                dt_map = {1:'Byte',2:'UInt16',3:'Int16',4:'UInt32',
                          5:'Int32',6:'Float32',7:'Float64'}
                dt = dt_map.get(b.DataType, '?')
                # Compute histogram via GDAL (fast, uses overviews if available)
                gdal_hist = None
                if lo < hi:
                    gdal_hist = b.GetHistogram(
                        lo, hi, self._n_bins,
                        include_out_of_range=0, approx_ok=True)
                elif lo == hi:
                    # GDAL rejects min == max for GetHistogram.  A one-bin
                    # histogram over [lo, nextafter(hi, +inf)] counts the
                    # constant pixels (the upper bound is inclusive).
                    hi_edge = math.nextafter(hi, math.inf)
                    if hi_edge > hi:
                        gdal_hist = b.GetHistogram(
                            lo, hi_edge, 1,
                            include_out_of_range=0, approx_ok=True)
                    if not gdal_hist or not sum(gdal_hist):
                        # Spans near zero underflow GDAL's bucket width;
                        # retry with a small relative epsilon.
                        eps = max(abs(hi) * 1e-6, 1e-6)
                        hi_edge = hi + eps
                        if math.isfinite(hi_edge) and hi_edge > hi:
                            gdal_hist = b.GetHistogram(
                                lo, hi_edge, 1,
                                include_out_of_range=0, approx_ok=True)
                if gdal_hist:
                    arr    = np.array(gdal_hist, dtype=np.float64)
                    counts = arr.tolist()
                    n_samp = int(arr.sum())
                elif lo == hi:
                    # GDAL refused to compute the 1-bin histogram; still show
                    # one bar instead of leaving the histogram "Loading…".
                    counts = [1.0]
                ds = None
        except Exception as exc:
            _swallow("panel.py:144", exc)
        self.done.emit(lo, hi, dt, counts, n_samp)


class _MaskInfoWorker(QObject):
    """Reads mask-raster statistics off the UI thread."""

    done = pyqtSignal(object)   # dict with dtype/min/max/nodata or {'error': ...}

    def __init__(self, path, band):
        super().__init__()
        self._path = path
        self._band = band

    def run(self):
        info = None
        try:
            from osgeo import gdal
            # UseExceptions intentionally NOT called — see task.py
            ds = gdal.Open(self._path, gdal.GA_ReadOnly)
            if ds is None:
                info = {'error': 'Cannot read mask raster'}
            elif ds.RasterCount < 1:
                info = {'error': 'Cannot read mask raster'}
            else:
                mb = max(1, min(self._band, ds.RasterCount))
                b  = ds.GetRasterBand(mb)
                nd = b.GetNoDataValue()
                st = b.GetStatistics(False, True)
                dt_map = {1:'Byte',2:'UInt16',3:'Int16',4:'UInt32',
                          5:'Int32',6:'Float32',7:'Float64'}
                dt = dt_map.get(b.DataType, '?')
                ds = None
                if not st or len(st) < 2:
                    info = {'error': 'Could not read mask stats'}
                else:
                    info = {'dtype': dt, 'min': float(st[0]),
                            'max': float(st[1]), 'nodata': nd}
        except Exception as exc:
            _swallow("panel.py:_MaskInfoWorker", exc)
            info = {'error': f'Could not read mask stats: {exc}'}
        self.done.emit(info)


class _VecCountWorker(QObject):
    """Counts vector features off the UI thread using OGR.

    Only file-based vector layers are counted here; QGIS layer objects are
    not thread-safe, so the worker opens the data source itself with the
    layer name and attribute filter (definition query) resolved on the UI
    thread.
    """

    done = pyqtSignal(object)   # {'total': int} or {'error': ...}

    def __init__(self, path, layer_name, subset):
        super().__init__()
        self._path       = path
        self._layer_name = layer_name
        self._subset     = subset

    def run(self):
        result = None
        try:
            from osgeo import ogr
            ds = ogr.Open(self._path)
            if ds is None:
                result = {'error': 'Cannot open vector layer'}
            else:
                lyr = None
                if self._layer_name:
                    lyr = ds.GetLayerByName(self._layer_name)
                if lyr is None and ds.GetLayerCount() > 0:
                    lyr = ds.GetLayer(0)
                if lyr is None:
                    result = {'error': 'Layer not found'}
                else:
                    if self._subset:
                        lyr.SetAttributeFilter(self._subset)
                    n = lyr.GetFeatureCount()
                    if n is None or n < 0:
                        n = sum(1 for _ in lyr)
                    result = {'total': int(n)}
            ds = None
        except Exception as exc:
            _swallow("panel.py:_VecCountWorker", exc)
            result = {'error': str(exc)}
        self.done.emit(result)

# ── main panel ────────────────────────────────────────────────────────────────

class MaskQPanel(QDockWidget):

    def __init__(self, iface):
        super().__init__('MaskQ', iface.mainWindow())
        self.iface = iface
        self.setObjectName('MaskQDock')
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)

        # Instance state — all None/empty until first use
        self._stats_thread  = None
        self._stats_worker  = None
        self._mask_thread   = None
        self._mask_worker   = None
        self._vec_thread    = None
        self._vec_worker    = None
        self._vec_conn_layer = None
        self._vec_total     = None
        self._retired_workers = []   # detached (worker, thread) still finishing
        self._task          = None
        self._prev_layer    = None   # QgsRasterLayer for live preview
        self._prev_fnc      = None   # QgsColorRampShader for preview
        # Computed preview overlay (preview.py worker + debounced refresh).
        self._prev_timer    = None   # single-shot debounce QTimer
        self._prev_worker   = None   # active PreviewWorker (None when idle)
        self._prev_thread   = None
        self._prev_gen      = 0      # generation counter — stale results dropped
        self._prev_path     = ''     # temp GeoTIFF behind the overlay layer
        self._prev_vec_snap = None   # cached (key, snapshot) for non-file vectors
        self._batch_dialog  = None   # BatchDialog, created on first "Batch…"
        self._data_min      = 0.0
        self._data_max      = 1.0
        self._stats_loaded  = False  # True once _on_stats_done fired
        # Mirrors of the ACTIVE Value Range rule's exact state (per-rule
        # copies live in the rule dicts; see _rule_rows).  The spin boxes
        # display at most 6 decimals, which must not round the default range
        # and drop edge pixels from the output.
        self._range_defaults = None   # (data_min, data_max) | None
        self._nodata_auto   = True    # NoData still follows the dtype default
        self._histogram     = None   # HistogramSection, created lazily
        self._unloaded_sources = []   # layer descriptors saved before overwrite unload

        self._build_ui()

    # =========================================================================
    # UI CONSTRUCTION  (called once from __init__)
    # =========================================================================

    def _build_ui(self):
        # Outer wrapper — scroll area so the panel works in a narrow dock
        outer = QWidget()
        self.setWidget(outer)
        outer_vl = QVBoxLayout(outer)
        outer_vl.setContentsMargins(0, 0, 0, 0)
        outer_vl.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer_vl.addWidget(scroll)

        # Inner panel — stylesheet applied here only (scoped to #MQPanel)
        inner = QWidget()
        inner.setObjectName('MQPanel')
        inner.setStyleSheet(_STYLE)
        inner.setMinimumWidth(280)
        scroll.setWidget(inner)

        root = QVBoxLayout(inner)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        root.addWidget(self._build_input_card())
        root.addWidget(self._build_method_card())
        root.addWidget(self._build_options_card())
        root.addLayout(self._build_run_row())
        root.addWidget(self._build_progress())
        root.addStretch()

        self._connect_signals()
        self._set_tab_order()
        self._switch_mode(0)
        self._refresh_layer()
        # Populate the secondary-mode controls for layers already in the
        # project when the panel is first opened.
        self._on_mask_layer_changed(self.cmb_mask_lyr.currentLayer())
        self._refresh_vec()

    # ── input card ────────────────────────────────────────────────────────────

    def _build_input_card(self):
        card, vl = _card('Input / Output')

        # Layer combo
        self.cmb_layer = QgsMapLayerComboBox()
        try:
            self.cmb_layer.setFilters(Qgis.LayerFilter.RasterLayer)
        except AttributeError:
            self.cmb_layer.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
        self.cmb_layer.setToolTip(
            'Local file-based raster only.\n'
            'XYZ/WMS/WCS tile services cannot be processed.')

        # Layer picker spans full width — putting QgsMapLayerComboBox
        # inside a QFormLayout label+field row collapses it to just the
        # dropdown arrow because the label column eats most of the width.
        # Standard QGIS convention: layer picker is always full-width.
        vl.addWidget(QLabel('Layer'))
        vl.addWidget(self.cmb_layer)

        # Value Range rules carry their own band choosers; keep a little
        # spacing before the info line and output row.
        form = QFormLayout()
        form.setContentsMargins(0, 4, 0, 0)
        form.setSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        vl.addLayout(form)

        # Shows raster dtype, CRS, and value range after statistics load.
        self.lbl_info = _lbl('', 'dim')
        self.lbl_info.setWordWrap(True)
        vl.addWidget(self.lbl_info)

        # Output path
        self.file_out = QgsFileWidget()
        self.file_out.setStorageMode(QgsFileWidget.StorageMode.SaveFile)
        self.file_out.setToolTip(
            'Output file path.\n'
            'Leave blank to auto-save as .tif next to the input raster '
            '(named from the operation and condition).\n'
            'If the input folder is not writable, QGIS\'s temp folder is used.\n'
            'Use the Browse (…) button to pick a folder — '
            'the path must be absolute.')
        # Use QGIS native raster format filter — includes all formats
        # that the installed GDAL build actually supports.
        # This is QGIS's job, not the plugin's.
        try:
            from qgis.core import QgsProviderRegistry
            filt = QgsProviderRegistry.instance().fileRasterFilters()
            if filt:
                self.file_out.setFilter(filt)
        except Exception as exc:
            _swallow("panel.py:274", exc)   # leave QgsFileWidget with its default filter
        # QGIS native filter starts with VRT — placeholder clarifies
        # that leaving the field blank auto-saves as .tif
        try:
            self.file_out.lineEdit().setPlaceholderText(
                'Leave blank to auto-save as .tif next to input')
        except Exception as exc:
            _swallow("panel.py:281", exc)
        last_dir = QgsSettings().value('MaskQ/last_dir', '')
        if last_dir:
            self.file_out.setDefaultRoot(last_dir)

        form.addRow('Output', self.file_out)

        return card

    # ── method card ───────────────────────────────────────────────────────────

    def _build_method_card(self):
        card, vl = _card('Mask Method')
        tab_row          = QHBoxLayout()
        tab_row.setSpacing(2)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_btns  = []
        for i, label in enumerate(['Value Range', 'Raster Mask', 'Vector Mask',
                                    'Canvas Draw']):
            b = QToolButton()
            b.setText(label)
            b.setCheckable(True)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self._mode_group.addButton(b, i)
            self._mode_btns.append(b)
            tab_row.addWidget(b)
        self._mode_group.idClicked.connect(self._switch_mode)
        vl.addLayout(tab_row)
        self._mode_stack = QStackedWidget()
        self._mode_stack.addWidget(self._build_value_range_page())
        self._mode_stack.addWidget(self._build_raster_mask_page())
        self._mode_stack.addWidget(self._build_vector_mask_page())
        self._mode_stack.addWidget(self._build_canvas_draw_page())
        vl.addWidget(self._mode_stack)
        return card

    def _build_value_range_page(self):
        w  = QWidget()
        vl = QVBoxLayout(w)
        vl.setContentsMargins(0, 4, 0, 0)
        vl.setSpacing(6)

        # One card per condition rule (band + Range/Threshold + values).
        self._rule_rows = []
        self._active_rule_row = None
        self._next_rule_id = 1
        self._rule_group = QButtonGroup(self)
        self._rule_group.setExclusive(True)
        self._rule_group.idClicked.connect(self._on_rule_header_clicked)
        self._rules_holder = QWidget()
        self._rules_layout = QVBoxLayout(self._rules_holder)
        self._rules_layout.setContentsMargins(0, 0, 0, 0)
        self._rules_layout.setSpacing(6)
        vl.addWidget(self._rules_holder)

        self._add_rule(band=1, rtype='range', load_stats=False)

        # Global rule logic + Add rule
        logic_row = QHBoxLayout()
        logic_row.setSpacing(6)
        self.cmb_cond_logic = QComboBox()
        self.cmb_cond_logic.addItem('ALL (AND)', 'all')
        self.cmb_cond_logic.addItem('ANY (OR)', 'any')
        self.cmb_cond_logic.setToolTip(
            'How multiple rules are combined:\n'
            'ALL (AND) — a pixel must satisfy every rule.\n'
            'ANY (OR) — a pixel must satisfy at least one rule.\n'
            'A pixel is only eligible if every band used by any rule '
            'has data (not NoData).')
        self.btn_add_rule = QPushButton('+ Add rule')
        self.btn_add_rule.setToolTip(
            'Add another condition rule (a Range rule on the next band, '
            'defaulting to that band\'s full data range)')
        logic_row.addWidget(_lbl('Combine'))
        logic_row.addWidget(self.cmb_cond_logic)
        logic_row.addStretch()
        logic_row.addWidget(self.btn_add_rule)
        vl.addLayout(logic_row)

        # Condition summary label
        self.lbl_cond = _lbl('', 'ok')
        self.lbl_cond.setWordWrap(True)
        vl.addWidget(self.lbl_cond)

        # Collapsible histogram section
        self._histogram = HistogramSection()
        self._histogram.range_changed.connect(self._on_histogram_range)
        vl.addWidget(self._histogram)

        return w

    def _make_rule_row(self):
        """Build the widgets for one Value Range condition rule card."""
        rid = self._next_rule_id
        self._next_rule_id += 1
        card = QFrame()
        card.setObjectName('rule_card')
        card.setFrameShape(QFrame.Shape.StyledPanel)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(6, 4, 6, 6)
        cl.setSpacing(4)

        header = QToolButton()
        header.setCheckable(True)
        header.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Fixed)
        header.setToolTip('Make this the active rule — it drives the '
                          'histogram and input info bar')
        btn_rm = QPushButton('✕')
        btn_rm.setToolTip('Remove this rule')
        btn_rm.setFixedSize(22, 22)
        hdr = QHBoxLayout()
        hdr.setSpacing(4)
        hdr.addWidget(header)
        hdr.addWidget(btn_rm)
        cl.addLayout(hdr)

        band = QgsRasterBandComboBox()
        band.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Fixed)
        band.setToolTip(
            'Band this rule evaluates.\n'
            'The OUTPUT always contains ALL bands of the raster:\n'
            'every band is masked wherever the combined condition fails.')
        cmb_type = QComboBox()
        cmb_type.addItem('Range', 'range')
        cmb_type.addItem('Threshold', 'threshold')
        cmb_type.setToolTip(
            'Range: Min/Max boundaries (inclusive or strict).\n'
            'Threshold: single value comparison.')
        top = QHBoxLayout()
        top.setSpacing(4)
        top.addWidget(_lbl('Band'))
        top.addWidget(band, 1)
        top.addWidget(cmb_type)
        cl.addLayout(top)

        stack = QStackedWidget()

        # Page 0: range
        rp = QWidget()
        rg = QGridLayout(rp)
        rg.setContentsMargins(0, 0, 0, 0)
        rg.setHorizontalSpacing(4)
        rg.setVerticalSpacing(4)
        cmb_min_op = QComboBox()
        for sym in ['≥', '>']:
            cmb_min_op.addItem(sym)
        cmb_min_op.setToolTip(
            'Comparison applied to the Min boundary.\n'
            '≥ includes the Min value itself, > excludes it.')
        spn_min = QDoubleSpinBox()
        spn_min.setDecimals(6)
        spn_min.setRange(-1e15, 1e15)
        spn_min.setSizePolicy(QSizePolicy.Policy.Expanding,
                              QSizePolicy.Policy.Fixed)
        cmb_max_op = QComboBox()
        for sym in ['≤', '<']:
            cmb_max_op.addItem(sym)
        cmb_max_op.setToolTip(
            'Comparison applied to the Max boundary.\n'
            '≤ includes the Max value itself, < excludes it.')
        spn_max = QDoubleSpinBox()
        spn_max.setDecimals(6)
        spn_max.setRange(-1e15, 1e15)
        spn_max.setValue(1.0)
        spn_max.setSizePolicy(QSizePolicy.Policy.Expanding,
                              QSizePolicy.Policy.Fixed)
        btn_reset = QPushButton('↺')
        btn_reset.setObjectName('reset_btn')
        btn_reset.setToolTip('Reset Min and Max to the full data range')
        btn_reset.setFixedSize(26, 26)
        rg.addWidget(_lbl('Min'), 0, 0)
        rg.addWidget(cmb_min_op, 0, 1)
        rg.addWidget(spn_min, 0, 2)
        rg.addWidget(btn_reset, 0, 3, 2, 1)
        rg.addWidget(_lbl('Max'), 1, 0)
        rg.addWidget(cmb_max_op, 1, 1)
        rg.addWidget(spn_max, 1, 2)
        rg.setColumnStretch(2, 1)
        stack.addWidget(rp)

        # Page 1: threshold
        tp = QWidget()
        tl = QHBoxLayout(tp)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(4)
        cmb_op = QComboBox()
        for sym in ['>', '≥', '<', '≤', '=', '≠']:
            cmb_op.addItem(sym)
        spn_thr = QDoubleSpinBox()
        spn_thr.setDecimals(6)
        spn_thr.setRange(-1e15, 1e15)
        spn_thr.setSizePolicy(QSizePolicy.Policy.Expanding,
                              QSizePolicy.Policy.Fixed)
        spn_thr.setToolTip(
            'Threshold value — clamped to the data range of the '
            'selected band')
        tl.addWidget(_lbl('v'))
        tl.addWidget(cmb_op)
        tl.addWidget(spn_thr, 1)
        stack.addWidget(tp)
        cl.addWidget(stack)

        rule = {
            'rid': rid, 'widget': card, 'header': header, 'remove': btn_rm,
            'band': band, 'type': cmb_type, 'stack': stack,
            'cmb_min_op': cmb_min_op, 'spn_min': spn_min,
            'cmb_max_op': cmb_max_op, 'spn_max': spn_max,
            'btn_reset': btn_reset, 'cmb_op': cmb_op, 'spn_thr': spn_thr,
            'data_min': 0.0, 'data_max': 1.0, 'range_defaults': None,
            'stats_loaded': False, 'min_pristine': True,
            'max_pristine': True,
            'dtype': None, 'hist_counts': [], 'n_samp': 0,
        }
        self._rule_group.addButton(header, rid)
        btn_rm.clicked.connect(
            lambda _checked=False, r=rule: self._remove_rule(r))
        band.bandChanged.connect(
            lambda *_, r=rule: self._on_rule_band_changed(r))
        cmb_type.currentIndexChanged.connect(
            lambda _i, r=rule: self._on_rule_type_changed(r))
        cmb_min_op.currentIndexChanged.connect(
            lambda _i, r=rule: self._on_rule_edited(r))
        cmb_max_op.currentIndexChanged.connect(
            lambda _i, r=rule: self._on_rule_edited(r))
        cmb_op.currentIndexChanged.connect(
            lambda _i, r=rule: self._on_rule_edited(r))
        spn_min.valueChanged.connect(
            lambda _v, r=rule: self._on_rule_spin_edited(r, 'min'))
        spn_max.valueChanged.connect(
            lambda _v, r=rule: self._on_rule_spin_edited(r, 'max'))
        spn_thr.valueChanged.connect(
            lambda _v, r=rule: self._on_rule_edited(r))
        btn_reset.clicked.connect(
            lambda _checked=False, r=rule: self._reset_range(r))
        return rule

    def _build_raster_mask_page(self):
        w  = QWidget()
        gl = QGridLayout(w)
        gl.setContentsMargins(0, 4, 0, 0)
        gl.setSpacing(6)
        gl.setColumnStretch(1, 3)
        gl.setColumnStretch(3, 2)

        try:
            rf = Qgis.LayerFilter.RasterLayer
        except AttributeError:
            rf = QgsMapLayerProxyModel.Filter.RasterLayer
        self.cmb_mask_lyr  = QgsMapLayerComboBox()
        self.cmb_mask_lyr.setFilters(rf)
        self.cmb_mask_band = QgsRasterBandComboBox()
        self.cmb_mask_band.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        # Condition type: single comparison / values & ranges / QA bits
        self.cmb_mask_condition = QComboBox()
        self.cmb_mask_condition.addItem('Comparison', 'compare')
        self.cmb_mask_condition.addItem('Values & ranges', 'values')
        self.cmb_mask_condition.addItem('QA bit flags', 'bits')
        self.cmb_mask_condition.setToolTip(
            'How mask raster values decide which pixels to remove:\n'
            '• Comparison — one operator and value (e.g. mask = 1)\n'
            '• Values & ranges — list of values/inclusive ranges\n'
            '• QA bit flags — decode bit fields (bit 0 = LSB)')
        self._mask_cond_stack = QStackedWidget()
        self._mask_cond_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        # ── Page 0: single comparison ────────────────────────────────────────
        self.cmb_mask_op = QComboBox()
        for sym in ['=', '≠', '>', '≥', '<', '≤']:
            self.cmb_mask_op.addItem(sym)
        self.spn_mask_val = QDoubleSpinBox()
        self.spn_mask_val.setDecimals(4)
        self.spn_mask_val.setRange(-1e9, 1e9)
        self.spn_mask_val.setValue(1.0)
        self.spn_mask_val.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        pg_cmp = QWidget()
        hl_cmp = QHBoxLayout(pg_cmp)
        hl_cmp.setContentsMargins(0, 0, 0, 0)
        hl_cmp.setSpacing(4)
        hl_cmp.addWidget(_lbl('mask'))
        hl_cmp.addWidget(self.cmb_mask_op)
        hl_cmp.addWidget(self.spn_mask_val)
        hl_cmp.addStretch()
        self._mask_cond_stack.addWidget(pg_cmp)

        # ── Page 1: values and inclusive ranges ──────────────────────────────
        pg_vals = QWidget()
        vl_vals = QVBoxLayout(pg_vals)
        vl_vals.setContentsMargins(0, 0, 0, 0)
        vl_vals.setSpacing(3)
        val_row = QHBoxLayout()
        val_row.setSpacing(4)
        self.edt_mask_values = QLineEdit()
        self.edt_mask_values.setPlaceholderText('e.g. 1, 3..7; 10')
        self.edt_mask_values.setToolTip(
            'Values or inclusive ranges to remove, separated by commas '
            'or semicolons.\nExamples: 1, 2, 5   ·   3..7   ·   0, 4..8; 255')
        self.edt_mask_values.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        val_row.addWidget(_lbl('mask in'))
        val_row.addWidget(self.edt_mask_values, 1)
        vl_vals.addLayout(val_row)
        self.lbl_mask_values = _lbl('', 'dim')
        self.lbl_mask_values.setWordWrap(True)
        vl_vals.addWidget(self.lbl_mask_values)
        self._mask_cond_stack.addWidget(pg_vals)

        # ── Page 2: QA bit-flag rules ────────────────────────────────────────
        pg_bits = QWidget()
        vl_bits = QVBoxLayout(pg_bits)
        vl_bits.setContentsMargins(0, 0, 0, 0)
        vl_bits.setSpacing(4)
        logic_row = QHBoxLayout()
        logic_row.setSpacing(4)
        self.cmb_mask_bit_logic = QComboBox()
        self.cmb_mask_bit_logic.addItem('All rules (AND)', 'all')
        self.cmb_mask_bit_logic.addItem('Any rule (OR)', 'any')
        self.cmb_mask_bit_logic.setToolTip(
            'Whether a pixel is removed when ALL bit rules match (AND) '
            'or when ANY one rule matches (OR).')
        logic_row.addWidget(_lbl('Remove if'))
        logic_row.addWidget(self.cmb_mask_bit_logic)
        logic_row.addStretch()
        vl_bits.addLayout(logic_row)
        self._bit_rules_holder = QWidget()
        self._bit_rules_layout = QVBoxLayout(self._bit_rules_holder)
        self._bit_rules_layout.setContentsMargins(0, 0, 0, 0)
        self._bit_rules_layout.setSpacing(3)
        vl_bits.addWidget(self._bit_rules_holder)
        self._bit_rule_rows = []
        add_row = QHBoxLayout()
        add_row.setSpacing(4)
        self.btn_add_bit_rule = QPushButton('+ Add rule')
        self.btn_add_bit_rule.setToolTip('Add another QA bit-field rule')
        add_row.addWidget(self.btn_add_bit_rule)
        add_row.addStretch()
        vl_bits.addLayout(add_row)
        self._mask_cond_stack.addWidget(pg_bits)
        self._add_bit_rule_row(0, 0, 'set', 0)

        self.chk_mask_nd = QCheckBox('Also remove mask NoData pixels')
        self.chk_mask_nd.setChecked(False)   # default OFF — see tooltip
        self.chk_mask_nd.setToolTip(
            'Tick this if pixels where the mask raster is NoData\n'
            'should also be removed from the output.\n\n'
            'Leave unticked (default) for binary masks where 0 means\n'
            '"clear" and 1 means "masked" — otherwise 0 gets treated\n'
            'as NoData and removes all clear pixels too.')
        self.cmb_resample = QComboBox()
        self.cmb_resample.addItem('Nearest neighbour', 'near')
        self.cmb_resample.addItem('Bilinear', 'bilinear')
        self.cmb_mask_outside = QComboBox()
        self.cmb_mask_outside.addItem('Keep unchanged (warn)', 'keep')
        self.cmb_mask_outside.addItem('Remove (set to NoData)', 'remove')
        self.cmb_mask_outside.setToolTip(
            'What to do with input pixels that lie outside the mask\n'
            'raster\'s coverage (e.g. the mask only covers part of the\n'
            'input).\n\n'
            'Keep unchanged (default): only pixels the mask raster\n'
            'actually covers can be removed; a warning reports how\n'
            'many pixels were kept this way.\n'
            'Remove: uncovered pixels are set to NoData.')

        gl.addWidget(_lbl('Mask raster'), 0, 0, Qt.AlignmentFlag.AlignRight)
        gl.addWidget(self.cmb_mask_lyr, 0, 1)
        lbl_mband = _lbl('Mask band', 'dim')
        lbl_mband.setToolTip(
            'Which band of the mask raster contains the flag values.\n'
            'A mask raster should be single-band (e.g. a QA band,\n'
            'cloud mask, or water mask). If your mask raster is\n'
            'multi-band, pick the one band that holds the flags.')
        gl.addWidget(lbl_mband, 0, 2, Qt.AlignmentFlag.AlignRight)
        gl.addWidget(self.cmb_mask_band, 0, 3)

        gl.addWidget(_lbl('Condition'), 1, 0, Qt.AlignmentFlag.AlignRight)
        gl.addWidget(self.cmb_mask_condition, 1, 1, 1, 3)
        gl.addWidget(self._mask_cond_stack, 2, 0, 1, 4)

        # Info bar: shows mask raster value range and NoData
        # so the user knows what value to put in 'Remove where mask = ?'
        self.lbl_mask_info = _lbl('', 'dim')
        self.lbl_mask_info.setWordWrap(True)
        gl.addWidget(self.lbl_mask_info, 3, 0, 1, 4)
        gl.addWidget(self.chk_mask_nd, 4, 0, 1, 4)
        gl.addWidget(_lbl('Resample'), 5, 0, Qt.AlignmentFlag.AlignRight)
        gl.addWidget(self.cmb_resample, 5, 1)
        gl.addWidget(_lbl('Outside coverage'), 6, 0, Qt.AlignmentFlag.AlignRight)
        gl.addWidget(self.cmb_mask_outside, 6, 1, 1, 3)

        self._update_mask_condition_ui()
        return w

    def _build_vector_mask_page(self):
        w  = QWidget()
        gl = QGridLayout(w)
        gl.setContentsMargins(0, 4, 0, 0)
        gl.setSpacing(6)
        gl.setColumnStretch(1, 3)

        try:
            # Accept all vector layers — GPKG/SHP/GeoJSON/KML etc.
            # Polygon geometry is preferred but not enforced here;
            # rasterisation works on any closed geometry.
            pf = Qgis.LayerFilter.VectorLayer
        except AttributeError:
            pf = QgsMapLayerProxyModel.Filter.VectorLayer
        self.cmb_vec = QgsMapLayerComboBox()
        self.cmb_vec.setFilters(pf)
        self.chk_sel  = QCheckBox('Selected features only')
        self.lbl_feat = _lbl('', 'dim')
        self.chk_all_touched = QCheckBox('All touched pixels')
        self.spn_buf  = QDoubleSpinBox()
        self.spn_buf.setDecimals(6)
        self.spn_buf.setRange(0, 1e6)
        self.spn_buf.setSingleStep(0.1)
        self.spn_buf.setValue(0.0)
        self.spn_buf.setSuffix(' m')
        self.spn_buf.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        gl.addWidget(_lbl('Layer'), 0, 0, Qt.AlignmentFlag.AlignRight)
        gl.addWidget(self.cmb_vec, 0, 1)
        gl.addWidget(self.chk_sel, 1, 0, 1, 2)
        gl.addWidget(self.lbl_feat, 2, 0, 1, 2)
        gl.addWidget(self.chk_all_touched, 3, 0, 1, 2)
        gl.addWidget(_lbl('Buffer'), 4, 0, Qt.AlignmentFlag.AlignRight)
        gl.addWidget(self.spn_buf, 4, 1)

        return w

    def _build_canvas_draw_page(self):
        w  = QWidget()
        vl = QVBoxLayout(w)
        vl.setContentsMargins(0, 4, 0, 0)
        vl.setSpacing(6)

        # Runtime state for this mode — lists, not None, so _on_run can
        # check truthiness without a hasattr guard everywhere.
        self._canvas_wkts    = []     # captured shapes, WKT, in canvas CRS
        self._canvas_crs_wkts = []    # CRS WKT at capture time, one per shape
        self._canvas_methods = []     # how each shape was made (for naming)
        self._canvas_bands   = []     # persistent QgsRubberBand per shape
        self._draw_tool      = None   # active QgsMapTool while drawing
        self._tool_cache     = {}     # idx -> tool, built once and reused
        self._draw_method    = ''     # method of the active tool
        self._prev_map_tool  = None   # canvas tool to restore afterwards

        # One click arms a drawing tool straight away — no separate
        # "choose method, then press Draw" step.
        self._draw_tools = [
            ('freehand',  'Freehand',  MQFreehandCaptureTool,
             'Freehand: press and drag on the map, release to close. '
             'Right-click or Esc to cancel.'),
            ('polygon',   'Polygon',   MQLineSegmentCaptureTool,
             'Polygon: click to place vertices. Double-click, Enter or '
             'right-click closes the shape. Backspace removes the last '
             'vertex. Esc cancels.'),
            ('rectangle', 'Rectangle', MQRectangleCaptureTool,
             'Rectangle: press and drag a box on the map, release to '
             'close. Right-click or Esc to cancel.'),
        ]
        tool_row = QHBoxLayout()
        tool_row.setSpacing(2)
        self._draw_btns = []
        for i, (_key, label, _cls, _hint) in enumerate(self._draw_tools):
            b = QToolButton()
            b.setText(label)
            b.setCheckable(True)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.clicked.connect(lambda checked, idx=i: self._on_draw_tool_clicked(idx, checked))
            self._draw_btns.append(b)
            tool_row.addWidget(b)
        vl.addLayout(tool_row)

        btn_row = QHBoxLayout()
        self.btn_extent = QPushButton('Use Current Extent')
        self.btn_undo   = QPushButton('Undo')
        self.btn_clear  = QPushButton('Clear')
        self.btn_undo.setEnabled(False)
        self.btn_clear.setEnabled(False)
        btn_row.addWidget(self.btn_extent)
        btn_row.addWidget(self.btn_undo)
        btn_row.addWidget(self.btn_clear)
        vl.addLayout(btn_row)
        self.btn_extent.clicked.connect(self._on_use_extent)
        self.btn_undo.clicked.connect(self._on_draw_undo)
        self.btn_clear.clicked.connect(self._on_draw_clear)

        self.lbl_draw_status = _lbl('No shape drawn yet.', 'dim')
        vl.addWidget(self.lbl_draw_status)

        self.chk_all_touched_cv = QCheckBox('All touched pixels')
        vl.addWidget(self.chk_all_touched_cv)

        self.btn_save_shapes = QPushButton('Save shapes as layer…')
        self.btn_save_shapes.setEnabled(False)
        self.btn_save_shapes.setToolTip(
            'Write the drawn shapes to a GeoPackage / Shapefile / GeoJSON '
            'layer with id and method attributes, reprojected to the current '
            'canvas CRS.  The shapes stay in the panel.')
        vl.addWidget(self.btn_save_shapes)
        self.btn_save_shapes.clicked.connect(self._on_draw_save)

        return w

    # ── canvas draw handlers ─────────────────────────────────────────────────

    def _reset_draw_buttons(self):
        for b in self._draw_btns:
            try:
                b.blockSignals(True)
                b.setChecked(False)
                b.blockSignals(False)
            except RuntimeError:      # widget already destroyed (unload)
                return

    def _on_draw_tool_clicked(self, idx, checked):
        """A tool button was clicked: arm that tool, or disarm if it was
        already active. Always starts from a clean state so tools never
        stack on top of each other."""
        self._deactivate_draw_tool()
        if not checked:
            return
        key, label, cls, hint = self._draw_tools[idx]
        canvas = self.iface.mapCanvas()
        self._prev_map_tool = canvas.mapTool()
        self._draw_method = key
        if idx not in self._tool_cache:
            self._tool_cache[idx] = cls(canvas)
        self._draw_tool = self._tool_cache[idx]
        self._draw_tool.captured.connect(self._on_shape_captured)
        self._draw_tool.cancelled.connect(self._on_draw_cancelled)
        self._draw_tool.deactivated.connect(self._on_draw_tool_lost)
        canvas.setMapTool(self._draw_tool)
        for i, b in enumerate(self._draw_btns):     # only this button checked
            b.blockSignals(True)
            b.setChecked(i == idx)
            b.blockSignals(False)
        QgsMessageLog.logMessage(
            f'Canvas Draw tool armed: {key}', 'MaskQ', Qgis.MessageLevel.Info)
        self._bar(hint, Qgis.MessageLevel.Info, dur=8)

    def _on_use_extent(self):
        """Capture the current map canvas extent as a rectangle shape."""
        self._deactivate_draw_tool()
        self._draw_method = 'extent'
        self._on_shape_captured(
            QgsGeometry.fromRect(self.iface.mapCanvas().extent()))

    def _on_shape_captured(self, geom):
        if geom is None or geom.isEmpty() or geom.area() <= 0:
            self._on_draw_cancelled()
            return
        method = self._draw_method or 'draw'
        self._canvas_wkts.append(geom.asWkt())
        # Record the CRS the shape was drawn in, not the CRS active at Run
        # time: the user may switch project CRS between drawing and running.
        try:
            crs_wkt = self.iface.mapCanvas().mapSettings() \
                .destinationCrs().toWkt()
        except Exception:
            crs_wkt = ''
        self._canvas_crs_wkts.append(crs_wkt)
        self._canvas_methods.append(method)

        canvas = self.iface.mapCanvas()
        band = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
        band.setColor(QColor(220, 80, 20, 60))
        band.setStrokeColor(QColor(220, 80, 20))
        band.setWidth(2)
        band.setToGeometry(geom, None)
        self._canvas_bands.append(band)

        self._deactivate_draw_tool()
        n = self._refresh_draw_actions()
        self.lbl_draw_status.setText(
            f'{n} shape{"s" if n != 1 else ""} drawn. '
            'Click a tool again to add another.')
        self._update_preview_enabled()

    def _on_draw_cancelled(self):
        self._deactivate_draw_tool()

    def _on_draw_tool_lost(self):
        """The user switched to another canvas tool (Pan, Zoom, ...) while
        ours was armed. Drop our state but don't touch the canvas tool."""
        tool = self._draw_tool
        if tool is not None:
            for sig, slot in ((tool.captured, self._on_shape_captured),
                              (tool.cancelled, self._on_draw_cancelled),
                              (tool.deactivated, self._on_draw_tool_lost)):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
        self._draw_tool = None
        self._reset_draw_buttons()

    def _deactivate_draw_tool(self):
        """Detach the active capture tool, if any, restore whatever map tool
        the user had before, and un-check the tool buttons."""
        self._reset_draw_buttons()
        tool = self._draw_tool
        if tool is None:
            return
        for sig, slot in ((tool.captured, self._on_shape_captured),
                          (tool.cancelled, self._on_draw_cancelled),
                          (tool.deactivated, self._on_draw_tool_lost)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        canvas = self.iface.mapCanvas()
        if canvas.mapTool() is tool:
            if self._prev_map_tool is not None:
                canvas.setMapTool(self._prev_map_tool)
            else:
                canvas.unsetMapTool(tool)
        self._draw_tool = None

    def _on_draw_clear(self):
        self._deactivate_draw_tool()
        for band in self._canvas_bands:
            band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        self._canvas_bands    = []
        self._canvas_wkts     = []
        self._canvas_crs_wkts = []
        self._canvas_methods  = []
        self.lbl_draw_status.setText('No shape drawn yet.')
        self._refresh_draw_actions()
        self._update_preview_enabled()

    def _refresh_draw_actions(self):
        """Enable Undo / Clear / Save according to how many shapes exist.
        Returns the current shape count."""
        n = len(self._canvas_wkts)
        has = n > 0
        for b in (self.btn_undo, self.btn_clear, self.btn_save_shapes):
            try:
                b.setEnabled(has)
            except RuntimeError:      # widget already destroyed (unload)
                pass
        return n

    def _on_draw_undo(self):
        """Remove the most recently drawn shape (LIFO, every method incl.
        extent).  Cancels an armed tool first so nothing keeps drawing."""
        if not self._canvas_wkts:
            return
        self._deactivate_draw_tool()
        self._canvas_wkts.pop()
        if self._canvas_crs_wkts:
            self._canvas_crs_wkts.pop()
        if self._canvas_methods:
            self._canvas_methods.pop()
        if self._canvas_bands:
            try:
                self._canvas_bands.pop().reset(
                    QgsWkbTypes.GeometryType.PolygonGeometry)
            except RuntimeError:
                pass
        n = self._refresh_draw_actions()
        self.lbl_draw_status.setText(
            'No shape drawn yet.' if n == 0 else
            f'{n} shape{"s" if n != 1 else ""} drawn. '
            'Click a tool again to add another.')
        self._update_preview_enabled()

    def _on_draw_save(self):
        """Save the drawn canvas shapes to a GPKG / SHP / GeoJSON layer."""
        if not self._canvas_wkts:
            return
        from qgis.PyQt.QtWidgets import QFileDialog, QMessageBox
        try:
            canvas_crs = self.iface.mapCanvas().mapSettings() \
                .destinationCrs()
            dst_crs_wkt = canvas_crs.toWkt() if canvas_crs.isValid() else ''
        except Exception:
            dst_crs_wkt = ''
        if not dst_crs_wkt:
            self._bar('The map canvas has no valid CRS.\n'
                      'Set the project CRS before saving canvas shapes.',
                      Qgis.MessageLevel.Critical, dur=10)
            return

        last_dir = QgsSettings().value('MaskQ/last_dir', '')
        default_path = (os.path.join(last_dir, 'maskq_shapes.gpkg')
                        if last_dir else 'maskq_shapes.gpkg')
        path, _flt = QFileDialog.getSaveFileName(
            self, 'Save canvas shapes as layer', default_path,
            'GeoPackage (*.gpkg);;Shapefile (*.shp);;GeoJSON (*.geojson)')
        if not path:
            return
        path = os.path.abspath(path)
        if not os.path.splitext(path)[1]:
            path += '.gpkg'
        if os.path.exists(path):
            ans = QMessageBox.question(
                self, 'MaskQ — overwrite?',
                f'"{os.path.basename(path)}" already exists.\nOverwrite it?',
                QMessageBox.StandardButton.Yes |
                QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                return
        try:
            n = write_canvas_shapes_layer(
                path, self._canvas_wkts, self._canvas_crs_wkts,
                self._canvas_methods, dst_crs_wkt)
        except ValueError as exc:
            self._bar(f'Could not save shapes:\n{exc}', Qgis.MessageLevel.Critical, dur=10)
            return
        except Exception as exc:
            self._bar(f'Could not save shapes: {exc}', Qgis.MessageLevel.Critical, dur=10)
            return

        QgsSettings().setValue('MaskQ/last_dir', os.path.dirname(path))
        name = os.path.splitext(os.path.basename(path))[0]
        vl = QgsVectorLayer(path, name, 'ogr')
        if vl.isValid():
            QgsProject.instance().addMapLayer(vl)
            self._bar(f'Saved {n} shape{"s" if n != 1 else ""} to '
                      f'{os.path.basename(path)}', Qgis.MessageLevel.Info, dur=6)
        else:
            self._bar(f'Saved {n} shape(s) to {os.path.basename(path)}, but '
                      'QGIS could not load the new layer.',
                      Qgis.MessageLevel.Warning, dur=8)
        # The drawn shapes stay in the panel — do not clear them.

    # ── options card ──────────────────────────────────────────────────────────

    def _build_options_card(self):
        card, vl = _card('Output Options')

        # ── Live preview row — placed first so it's immediately visible ───────
        self.chk_preview  = QCheckBox('Live preview on map')
        self.chk_preview.setEnabled(False)
        self.chk_preview.setToolTip(
            'Highlights kept pixels on the map canvas.\n'
            'Updates as you change the conditions.\n'
            'Value Range with one rule updates instantly; every other mode '
            'is computed on a background thread and may take a moment.')

        self.btn_color = QgsColorButton()
        self.btn_color.setColor(
            QColor(QgsSettings().value('MaskQ/color', '#DC5014')))
        self.btn_color.setToolTip(
            'Preview / binary output highlight colour')
        self.btn_color.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.btn_color.setFixedWidth(48)

        preview_row = QHBoxLayout()
        preview_row.setSpacing(6)
        preview_row.addWidget(self.chk_preview)
        preview_row.addStretch()
        preview_row.addWidget(_lbl('Colour', 'dim'))
        preview_row.addWidget(self.btn_color)
        vl.addLayout(preview_row)

        # Operation
        self.cmb_operation = QComboBox()
        # Output type
        self.cmb_out_type = QComboBox()
        self.cmb_out_type.addItem('Real values  (preserve pixel values)', 0)
        self.cmb_out_type.addItem('Binary  (1 = kept,  255 = masked)',    1)

        # NoData value
        self.spn_nodata = QDoubleSpinBox()
        self.spn_nodata.setDecimals(4)
        self.spn_nodata.setRange(-1e15, 1e15)   # no artificial limit
        self.spn_nodata.setSingleStep(1.0)
        self.spn_nodata.setStepType(
            QDoubleSpinBox.StepType.AdaptiveDecimalStepType)  # smarter scrolling
        self.spn_nodata.setKeyboardTracking(False)  # apply only on Enter/focus-out
        self.spn_nodata.setToolTip(
            'Value written to masked pixels in the output.\n'
            'By default it is chosen to fit the input data type '
            '(255 for Byte, 65535 for UInt16, -32768 for Int16, -9999 for '
            'floating point) so "Preserve input dtype" keeps the type.\n'
            'Type any value directly, or use the arrow buttons.\n'
            'Common values: -9999 (float), -32768 (Int16 DEM), 0, 255.\n'
            'The ↺ button sets this to match the input raster NoData.')
        _qs = QgsSettings()
        _auto_raw = _qs.value('MaskQ/nodata_auto', 'true')
        self._nodata_auto = str(_auto_raw).lower() not in ('false', '0')
        try:
            _saved_nd = float(_qs.value('MaskQ/nodata', default_nodata(None)))
        except (TypeError, ValueError):
            _saved_nd = float(default_nodata(None))
        if self._nodata_auto:
            # Until the input dtype is known, show the float fallback; the
            # dtype-specific default is applied when statistics load.
            _saved_nd = float(default_nodata(None))
        self.spn_nodata.setValue(_saved_nd)
        self.spn_nodata.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        # Button to copy the input raster's own NoData value
        self.btn_nd_match = QPushButton('↺')
        self.btn_nd_match.setFixedWidth(26)
        self.btn_nd_match.setFixedHeight(26)
        self.btn_nd_match.setToolTip(
            'Set NoData to match the input raster\'s own NoData value.\n'
            'Shown in the info bar above (e.g. NoData=-32768).')

        self.lbl_nd_note = _lbl('Binary mode: masked pixels = 255', 'dim')
        self.lbl_nd_note.hide()

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        nd_row = QHBoxLayout()
        nd_row.setSpacing(4)
        nd_row.addWidget(self.spn_nodata, 3)
        nd_row.addWidget(self.btn_nd_match)

        form.addRow('Operation', self.cmb_operation)
        form.addRow('Output type', self.cmb_out_type)
        form.addRow('NoData out', nd_row)
        form.addRow(self.lbl_nd_note)
        vl.addLayout(form)

        # Checkboxes — each on its own row for clarity
        self.chk_invert   = QCheckBox('Invert  (swap kept ↔ removed pixels)')
        self.chk_preserve = QCheckBox('Preserve input dtype')
        self.chk_preserve.setChecked(True)
        self.chk_excl_nd  = QCheckBox('Exclude existing NoData pixels')
        self.chk_excl_nd.setChecked(True)
        self.chk_load     = QCheckBox('Load result into QGIS')
        self.chk_load.setChecked(True)

        for chk in (self.chk_invert, self.chk_preserve, self.chk_excl_nd,
                    self.chk_load):
            vl.addWidget(chk)

        return card

    # ── run row + progress ────────────────────────────────────────────────────

    def _build_run_row(self):
        self.btn_run    = QPushButton('Run')
        self.btn_run.setObjectName('run')
        self.btn_run.setFixedHeight(30)
        self.btn_run.setToolTip('Run the mask/clip operation  (Enter)')

        self.btn_cancel = QPushButton('Cancel')
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setFixedHeight(30)

        self.btn_batch  = QPushButton('Batch…')
        self.btn_batch.setEnabled(False)
        self.btn_batch.setFixedHeight(30)
        self.btn_batch.setToolTip(
            'Batch-process a whole folder of rasters with the current '
            'settings.\nNeeds a valid file-based input layer and the '
            'active mode\'s prerequisites.')

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.btn_batch)
        row.addStretch()
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_run)
        return row

    def _build_progress(self):
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(16)
        self.progress.setTextVisible(True)
        self.progress.hide()
        return self.progress

    # =========================================================================
    # SIGNAL WIRING  (called once after all widgets exist)
    # =========================================================================

    def _set_tab_order(self):
        """Set logical keyboard tab order through the main controls."""
        pairs = [(self.cmb_layer, self.file_out),
                 (self.file_out, self.spn_nodata),
                 (self.spn_nodata, self.btn_run)]
        first = self._rule_rows[0] if getattr(self, '_rule_rows', []) else None
        if first is not None:
            pairs = [
                (self.cmb_layer,   first['header']),
                (first['header'],  first['band']),
                (first['band'],    first['type']),
                (first['type'],    first['cmb_min_op']),
                (first['cmb_min_op'], first['spn_min']),
                (first['spn_min'], first['cmb_max_op']),
                (first['cmb_max_op'], first['spn_max']),
                (first['spn_max'], self.file_out),
                (self.file_out,    self.spn_nodata),
                (self.spn_nodata,  self.btn_run),
            ]
        for a, b in pairs:
            try:
                self.setTabOrder(a, b)
            except Exception as exc:
                _swallow("panel.py:841", exc)

    def _connect_signals(self):
        self.cmb_layer.layerChanged.connect(self._refresh_layer)
        self.btn_add_rule.clicked.connect(
            lambda _checked=False: self._on_add_rule())
        self.cmb_cond_logic.currentIndexChanged.connect(
            lambda _: self._on_range_change())
        self.cmb_mask_lyr.layerChanged.connect(self._on_mask_layer_changed)
        self.cmb_mask_band.bandChanged.connect(self._on_mask_band_changed)
        self.cmb_mask_condition.currentIndexChanged.connect(
            lambda _: self._update_mask_condition_ui())
        self.edt_mask_values.textChanged.connect(self._on_mask_values_changed)
        self.btn_add_bit_rule.clicked.connect(
            lambda _checked=False: self._on_add_bit_rule())
        self.cmb_mask_bit_logic.currentIndexChanged.connect(
            lambda _: self._on_bit_rules_changed())

        self.cmb_vec.layerChanged.connect(self._refresh_vec)
        self.chk_sel.stateChanged.connect(lambda _: self._refresh_vec())
        self.spn_nodata.valueChanged.connect(self._on_nodata_edited)

        self.chk_invert.stateChanged.connect(self._on_range_change)
        self.btn_nd_match.clicked.connect(self._match_nodata)

        self.cmb_out_type.currentIndexChanged.connect(self._on_out_type_change)
        self.btn_color.colorChanged.connect(lambda _: self._on_preview_colour())

        # Raster Mask condition widgets — every change re-renders the preview.
        self.cmb_mask_op.currentIndexChanged.connect(
            lambda _: self._update_preview())
        self.spn_mask_val.valueChanged.connect(
            lambda _v: self._update_preview())
        self.chk_mask_nd.stateChanged.connect(
            lambda _: self._update_preview())
        self.cmb_mask_outside.currentIndexChanged.connect(
            lambda _: self._update_preview())
        self.cmb_resample.currentIndexChanged.connect(
            lambda _: self._update_preview())

        # Vector Mask widgets that change the rasterised result.
        self.chk_all_touched.stateChanged.connect(
            lambda _: self._update_preview())
        self.spn_buf.valueChanged.connect(
            lambda _v: self._update_preview())
        # Canvas Draw: all-touched changes the rasterised result.
        self.chk_all_touched_cv.stateChanged.connect(
            lambda _: self._update_preview())

        self.chk_preview.stateChanged.connect(self._on_preview_toggle)

        self.btn_run.clicked.connect(self._on_run)
        self.btn_cancel.clicked.connect(self._on_cancel)
        self.btn_batch.clicked.connect(self._on_batch_clicked)

        QgsApplication.taskManager().allTasksFinished.connect(
            self._fallback_reenable)

    # =========================================================================
    # MODE / CONDITION SWITCHING
    # =========================================================================

    def _switch_mode(self, idx):
        if not hasattr(self, '_mode_stack') or not hasattr(self, '_mode_group'):
            return
        # Leaving Canvas Draw mode — stop any in-progress capture so the
        # tool doesn't stay attached to the canvas while another mode
        # (or the user's own map tool) is meant to be active.
        if self._mode_stack.currentIndex() == 3 and idx != 3:
            self._deactivate_draw_tool()
        self._mode_stack.setCurrentIndex(idx)
        b = self._mode_group.button(idx)
        if b and not b.isChecked(): b.setChecked(True)
        self._update_preview_enabled()
        self._rebuild_operation_combo(idx)
        self._on_range_change()   # refresh condition label for the active mode

    def _rebuild_operation_combo(self, mode_idx):
        """Rebuild the Operation dropdown based on the active mode.

        Clip and Crop only make sense for Vector and Canvas Draw modes —
        they produce a physically smaller file by cropping to the polygon
        bounding box. For Value Range and Raster Mask, kept pixels are
        scattered across the whole raster so cropping never reduces the
        file size. Rather than showing unclickable greyed items (confusing),
        we simply remove them from the list when they don't apply.
        """
        if not hasattr(self, 'cmb_operation'):
            return
        # 0=ValueRange 1=RasterMask 2=VectorMask 3=CanvasDraw
        is_vector = mode_idx in (2, 3)

        # Remember what was selected so we can restore it if still valid
        prev = self.cmb_operation.currentData()

        self.cmb_operation.blockSignals(True)
        self.cmb_operation.clear()

        self.cmb_operation.addItem(
            'Mask  — keep extent, outside condition → NoData', 'mask')

        if is_vector:
            # Clip and Crop only appear for vector mode
            self.cmb_operation.addItem(
                'Clip  — crop to extent, outside polygon → NoData', 'clip')
            self.cmb_operation.addItem(
                'Crop  — crop to extent, keep ALL pixel values', 'crop')

        # Restore previous selection if it still exists, else default to Mask
        for i in range(self.cmb_operation.count()):
            if self.cmb_operation.itemData(i) == prev:
                self.cmb_operation.setCurrentIndex(i)
                break

        self.cmb_operation.blockSignals(False)

    def _preview_prerequisites_ok(self):
        """True when the active mode has everything the preview needs.

        Value Range: a valid input layer; the instant shader path also needs
        loaded statistics for the single rule, multi-rule uses the computed
        overlay (no statistics required).  Raster Mask: valid input + mask.
        Vector Mask: valid input + vector layer (an empty selection simply
        previews empty).  Canvas Draw: valid input + at least one shape.
        """
        lyr = self.cmb_layer.currentLayer()
        if lyr is None or not lyr.isValid():
            return False
        idx = self._mode_stack.currentIndex()
        if idx == 0:
            rows = getattr(self, '_rule_rows', [])
            if not rows:
                return False
            if len(rows) == 1:
                return bool(self._stats_loaded)
            return True
        if idx == 1:
            ml = self.cmb_mask_lyr.currentLayer()
            return ml is not None and ml.isValid()
        if idx == 2:
            vl = self.cmb_vec.currentLayer()
            return vl is not None and vl.isValid()
        return len(getattr(self, '_canvas_wkts', [])) > 0

    def _update_preview_enabled(self):
        """Single source of truth for chk_preview enabled state.

        Enables the checkbox when the active mode's prerequisites are met
        (see ``_preview_prerequisites_ok``) and keeps the running preview in
        sync: unchecked or newly disabled → destroy; checked → re-route.
        """
        if not hasattr(self, 'chk_preview'):
            return
        can = self._preview_prerequisites_ok()
        self.chk_preview.setEnabled(can)
        if not can:
            if self.chk_preview.isChecked():
                self.chk_preview.blockSignals(True)
                self.chk_preview.setChecked(False)
                self.chk_preview.blockSignals(False)
            self._destroy_preview()
        elif self.chk_preview.isChecked():
            self._update_preview()
        self._update_batch_button()

    # =========================================================================
    # LAYER / BAND / STATS
    # =========================================================================

    def _refresh_layer(self):
        self._stop_stats()
        self._destroy_preview()
        self._apply_layer_to_rules(self.cmb_layer.currentLayer())
        self._update_preview_enabled()
        lyr = self.cmb_layer.currentLayer()
        if lyr is None or not lyr.isValid():
            self._stats_loaded = False
            self.lbl_info.setText('')
            self._update_preview_enabled()
            return
        self._start_stats(lyr)

    def _refresh_band(self):
        lyr = self.cmb_layer.currentLayer()
        if lyr and lyr.isValid():
            self._stop_stats()
            self._update_preview_enabled()
            # Keep current spinbox range until new stats arrive
            self._start_stats(lyr)

    def _start_stats(self, lyr):
        band = self._active_band()
        self._stats_worker = _StatsWorker(
            (lyr.dataProvider().dataSourceUri().split('|')[0].strip()
             if lyr.dataProvider() else lyr.source()),
            band)
        self._stats_thread = QThread(self)
        self._stats_worker.moveToThread(self._stats_thread)
        self._stats_thread.started.connect(self._stats_worker.run)
        self._stats_worker.done.connect(self._on_stats_done)
        self._stats_worker.done.connect(self._stats_thread.quit)
        self.lbl_info.setText('Loading statistics…')
        if self._histogram is not None:
            self._histogram.set_loading()
        self._stats_thread.start()

    def _wait_thread(self, thread):
        """Quit and wait for *thread*; terminate as a last resort."""
        try:
            if thread.isRunning():
                thread.quit()
                if not thread.wait(1500):
                    thread.terminate()
                    thread.wait(500)
        except RuntimeError:
            pass

    def _end_worker(self, worker, thread, block=False):
        """Disconnect *worker* and stop its *thread*.

        With block=False the UI thread never waits for a running GDAL/OGR
        call: the pair is retired and kept alive until its thread finishes.
        """
        if worker is not None:
            try:
                if not sip_is_deleted(worker):
                    worker.done.disconnect()
            except Exception as exc:
                _swallow("panel.py:_end_worker", exc)
        if thread is None:
            return
        try:
            if sip_is_deleted(thread):
                return
            if not thread.isRunning():
                thread.deleteLater()
                return
            thread.quit()
            if block:
                self._wait_thread(thread)
                thread.deleteLater()
            else:
                self._retire_thread(worker, thread)
        except RuntimeError:
            pass

    def _retire_thread(self, worker, thread):
        """Keep a finishing worker/thread alive until its thread has stopped."""
        if thread is None:
            return
        try:
            if thread.isRunning():
                self._retired_workers.append((worker, thread))
                thread.finished.connect(self._prune_retired)
            else:
                thread.deleteLater()
        except RuntimeError:
            pass

    def _prune_retired(self):
        """Forget retired workers whose threads have finished."""
        alive = []
        for worker, thread in self._retired_workers:
            try:
                if thread.isFinished():
                    thread.deleteLater()
                else:
                    alive.append((worker, thread))
            except RuntimeError:
                pass
        self._retired_workers = alive

    def _drain_workers(self):
        """Block until every retired worker thread has stopped (unload)."""
        for worker, thread in list(self._retired_workers):
            self._wait_thread(thread)
            try:
                thread.deleteLater()
            except RuntimeError:
                pass
        self._retired_workers = []

    def _cancel_stats_worker(self, block=False):
        worker = self._stats_worker
        thread = self._stats_thread
        self._stats_worker = None
        self._stats_thread = None
        self._end_worker(worker, thread, block)

    def _stop_stats(self, block=False):
        # Statistics for the current layer/band are no longer valid; do not
        # keep exact default Min/Max values from a previous layer/band.
        # The pristine flags are kept: user-edited Min/Max values survive a
        # band/layer change, untouched sides follow the new statistics.
        self._range_defaults = None
        self._stats_loaded = False
        rule = (self._active_rule()
                if hasattr(self, '_rule_rows') else None)
        if rule is not None:
            rule['range_defaults'] = None
            rule['stats_loaded'] = False
        self._cancel_stats_worker(block)

    def _update_info_bar(self, dtype, lo, hi):
        """Show dtype, CRS, data range and native NoData of the active band."""
        lyr = self.cmb_layer.currentLayer()
        crs = '?'
        try:
            if lyr is not None and not sip_is_deleted(lyr) and lyr.isValid():
                crs = lyr.crs().authid()
        except Exception as exc:
            _swallow("panel.py:1062", exc)
        nd_txt = ''
        try:
            from osgeo import gdal
            if lyr is not None and not sip_is_deleted(lyr) and lyr.isValid():
                _src = os.path.abspath(
                    (lyr.dataProvider().dataSourceUri().split('|')[0].strip()
                     if lyr.dataProvider() else lyr.source()))
                _ds = gdal.Open(_src, gdal.GA_ReadOnly)
                if _ds is not None:
                    _nd = _ds.GetRasterBand(
                        self._active_band()).GetNoDataValue()
                    _ds = None
                    if _nd is not None:
                        nd_txt = f'  ·  NoData={_nd:.4g}'
        except Exception as exc:
            _swallow("panel.py:1079", exc)
        self.lbl_info.setText(
            f'{dtype}  ·  {crs}  ·  {lo:.4g} – {hi:.4g}{nd_txt}')

    def _on_stats_done(self, lo, hi, dtype, hist_counts, n_samp):
        # Ignore a late result from a worker that has already been retired.
        # (Direct calls from tests have sender() == None.)
        sender = self.sender()
        if sender is not None and sender is not self._stats_worker:
            return
        thread = self._stats_thread
        worker = self._stats_worker or sender
        self._stats_thread = None
        self._stats_worker = None
        self._retire_thread(worker, thread)
        self._data_min = lo
        self._data_max = hi
        self._stats_loaded = True
        # Remember the exact stats range; while the Min/Max spinboxes still
        # show these defaults, the exact values are used (the spin boxes only
        # display 6 decimals and would otherwise round edge pixels away).
        self._range_defaults = (lo, hi)

        rule = self._active_rule()
        if rule is not None:
            rule['data_min'] = lo
            rule['data_max'] = hi
            rule['stats_loaded'] = True
            rule['range_defaults'] = (lo, hi)
            rule['dtype'] = dtype
            rule['hist_counts'] = list(hist_counts) if hist_counts else []
            rule['n_samp'] = n_samp

            # Keep user-edited Min/Max values across band/layer changes.  A
            # side that is still pristine takes the new band's data range.
            # The spin ranges are widened when needed so a preserved value
            # outside the new data range is not clamped away.
            smin, smax = rule['spn_min'], rule['spn_max']
            cur_min = smin.value()
            cur_max = smax.value()
            new_min = lo if rule['min_pristine'] else cur_min
            new_max = hi if rule['max_pristine'] else cur_max
            r_lo = min(lo, new_min, new_max)
            r_hi = max(hi, new_min, new_max)

            # Clamp spinboxes to the raster data range so histogram handles
            # always map on-screen and extreme conditions are visible to the
            # user (widened only to keep a user-edited value).
            smin.blockSignals(True)
            smax.blockSignals(True)
            smin.setRange(r_lo, r_hi)
            smax.setRange(r_lo, r_hi)
            smin.setValue(new_min)
            smax.setValue(new_max)
            smin.blockSignals(False)
            smax.blockSignals(False)

            # Clamp threshold spinbox to data range too
            sthr = rule['spn_thr']
            sthr.blockSignals(True)
            sthr.setRange(lo, hi)
            cur_thr = sthr.value()
            if not (lo <= cur_thr <= hi):
                sthr.setValue((lo + hi) / 2.0)
            sthr.blockSignals(False)

        # Default NoData follows the input data type while it is untouched,
        # so Byte/UInt16 rasters are not forced to Float32 output.  Prefer the
        # worker's band-1 default (what the task preserves) when available.
        if self._nodata_auto:
            nd_val = getattr(sender, 'nodata_default', None)
            if nd_val is None:
                nd_val = float(default_nodata(dtype))
            else:
                nd_val = float(nd_val)
            if self.spn_nodata.value() != nd_val:
                self.spn_nodata.blockSignals(True)
                self.spn_nodata.setValue(nd_val)
                self.spn_nodata.blockSignals(False)

        # Info bar (also show native nodata so user knows what to avoid)
        self._update_info_bar(dtype, lo, hi)

        # Re-evaluate preview enabled state now that stats are loaded
        self._update_preview_enabled()

        self._on_range_change()

        # Feed histogram (set_range not needed here — _on_range_change handles it)
        if self._histogram is not None and hist_counts:
            self._histogram.set_data(hist_counts, lo, hi, n_samp)

        # If preview was already on, refresh it for the new layer
        self._update_preview()

    def _on_nodata_edited(self, _value=None):
        """Any user edit of the NoData spinbox makes the value custom."""
        self._nodata_auto = False

    def _match_nodata(self):
        """Set the output NoData spinbox to match the input raster's NoData.
        The value is already shown in the info bar — this just copies it
        into the spinbox so the user doesn't have to type it manually.
        """
        lyr = self.cmb_layer.currentLayer()
        if lyr is None or not lyr.isValid():
            return
        try:
            from osgeo import gdal
            src_path = os.path.abspath(
                (lyr.dataProvider().dataSourceUri().split('|')[0].strip()
                 if lyr.dataProvider() else lyr.source()))
            ds = gdal.Open(src_path, gdal.GA_ReadOnly)
            if ds is None:
                return
            band = self._active_band()
            nd   = ds.GetRasterBand(band).GetNoDataValue()
            ds   = None
            if nd is not None:
                self._nodata_auto = False
                self.spn_nodata.setValue(float(nd))
            else:
                self._bar(
                    'Input raster has no NoData value set — '
                    'assign one in Layer Properties first.',
                    Qgis.MessageLevel.Warning, dur=6)
        except Exception as e:
            self._bar(f'Could not read NoData: {e}', Qgis.MessageLevel.Warning, dur=5)

    # ── multi-band condition rules ────────────────────────────────────────────

    def _active_rule(self):
        rows = getattr(self, '_rule_rows', [])
        if not rows:
            return None
        for r in rows:
            if r is getattr(self, '_active_rule_row', None):
                return r
        self._active_rule_row = rows[0]
        return self._active_rule_row

    def _rule_index(self, rule):
        for i, r in enumerate(getattr(self, '_rule_rows', [])):
            if r is rule:
                return i
        return -1

    def _rule_band(self, rule):
        try:
            return max(1, int(rule['band'].currentBand() or 1))
        except Exception:
            return 1

    def _active_band(self):
        rule = self._active_rule()
        return self._rule_band(rule) if rule is not None else 1

    def _refresh_rule_headers(self):
        rows = getattr(self, '_rule_rows', [])
        for i, r in enumerate(rows, 1):
            r['header'].setText(f'Rule {i}')
            r['remove'].setEnabled(len(rows) > 1)
            r['remove'].setToolTip(
                'Remove this rule' if len(rows) > 1
                else 'At least one rule is required')

    def _apply_layer_to_rules(self, lyr):
        """Point every rule's band combo at *lyr* without firing signals.

        Statistics defaults of all rules become stale for the new layer.
        """
        valid = lyr is not None and lyr.isValid()
        for r in getattr(self, '_rule_rows', []):
            combo = r['band']
            combo.blockSignals(True)
            if valid:
                combo.setLayer(lyr)
            combo.blockSignals(False)
            self._clear_rule_stats(r)

    def _clear_rule_stats(self, rule):
        rule['range_defaults'] = None
        rule['stats_loaded'] = False
        rule['dtype'] = None
        rule['hist_counts'] = []
        rule['n_samp'] = 0

    def _set_active_rule(self, rule, load_stats=True):
        """Make *rule* active: it drives histogram, info bar and legacy params."""
        rows = getattr(self, '_rule_rows', [])
        if not any(r is rule for r in rows):
            return
        changed = rule is not getattr(self, '_active_rule_row', None)
        self._active_rule_row = rule
        rule['header'].setChecked(True)
        self._data_min = rule['data_min']
        self._data_max = rule['data_max']
        self._stats_loaded = rule['stats_loaded']
        self._range_defaults = rule['range_defaults']
        if not changed:
            return
        # Any in-flight statistics belong to the previously active rule now.
        self._cancel_stats_worker()
        lyr = (self.cmb_layer.currentLayer()
               if hasattr(self, 'cmb_layer') else None)
        if rule['stats_loaded'] and rule.get('dtype'):
            # Cached stats for this rule's band: restore info bar + histogram
            # immediately instead of reloading in the background.
            if hasattr(self, 'lbl_info'):
                self._update_info_bar(rule['dtype'], rule['data_min'],
                                      rule['data_max'])
                if (self._histogram is not None and
                        rule.get('hist_counts')):
                    self._histogram.set_data(
                        rule['hist_counts'], rule['data_min'],
                        rule['data_max'], rule.get('n_samp') or 0)
        elif load_stats and lyr is not None and lyr.isValid():
            self._clear_rule_stats(rule)
            self._data_min = rule['data_min']
            self._data_max = rule['data_max']
            self._stats_loaded = False
            self._range_defaults = None
            self._start_stats(lyr)
        if hasattr(self, 'lbl_cond'):
            self._update_preview_enabled()
            self._on_range_change()

    def _add_rule(self, band=None, rtype='range', load_stats=True):
        """Append a rule card; with *band* None use the next band after the
        last rule (clamped to the layer's band count; first rule = band 1)."""
        lyr = (self.cmb_layer.currentLayer()
               if hasattr(self, 'cmb_layer') else None)
        lyr_ok = lyr is not None and lyr.isValid()
        rule = self._make_rule_row()
        if lyr_ok:
            rule['band'].blockSignals(True)
            rule['band'].setLayer(lyr)
            rule['band'].blockSignals(False)
        if band is None:
            nb = max(1, lyr.bandCount()) if lyr_ok else 1
            prev = (self._rule_band(self._rule_rows[-1])
                    if self._rule_rows else 0)
            band = min(prev + 1, nb) if prev else 1
        rule['band'].blockSignals(True)
        rule['band'].setBand(max(1, int(band)))
        rule['band'].blockSignals(False)
        rule['type'].blockSignals(True)
        idx = rule['type'].findData(rtype)
        rule['type'].setCurrentIndex(idx if idx >= 0 else 0)
        rule['type'].blockSignals(False)
        rule['stack'].setCurrentIndex(1 if rtype == 'threshold' else 0)
        self._rule_rows.append(rule)
        self._rules_layout.addWidget(rule['widget'])
        self._refresh_rule_headers()
        self._set_active_rule(rule, load_stats=load_stats)
        return rule

    def _on_add_rule(self):
        if not hasattr(self, '_rule_rows'):
            return
        self._add_rule(band=None, rtype='range', load_stats=True)
        self._update_preview_enabled()
        self._on_range_change()

    def _remove_rule(self, rule):
        rows = getattr(self, '_rule_rows', [])
        idx = self._rule_index(rule)
        if len(rows) <= 1 or idx < 0:
            return
        was_active = (rule is self._active_rule_row)
        rows.pop(idx)
        try:
            self._rule_group.removeButton(rule['header'])
        except Exception as exc:
            _swallow("panel.py:_remove_rule", exc)
        w = rule['widget']
        self._rules_layout.removeWidget(w)
        w.setParent(None)
        w.deleteLater()
        self._refresh_rule_headers()
        if was_active:
            self._active_rule_row = None
            self._set_active_rule(rows[min(idx, len(rows) - 1)])
        else:
            self._update_preview_enabled()
            self._on_range_change()

    def _on_rule_header_clicked(self, rid):
        for r in getattr(self, '_rule_rows', []):
            if r['rid'] == rid:
                if r is not getattr(self, '_active_rule_row', None):
                    self._set_active_rule(r)
                return

    def _on_rule_band_changed(self, rule):
        self._clear_rule_stats(rule)
        if rule is not getattr(self, '_active_rule_row', None):
            self._set_active_rule(rule)
            return
        self._data_min, self._data_max = rule['data_min'], rule['data_max']
        self._range_defaults = None
        self._stats_loaded = False
        self._refresh_band()

    def _on_rule_type_changed(self, rule):
        rtype = rule['type'].currentData() or 'range'
        rule['stack'].setCurrentIndex(1 if rtype == 'threshold' else 0)
        if rule is not getattr(self, '_active_rule_row', None):
            self._set_active_rule(rule)
        else:
            self._on_range_change()

    def _on_rule_edited(self, rule):
        if rule is not getattr(self, '_active_rule_row', None):
            self._set_active_rule(rule)
        else:
            self._on_range_change()

    def _on_rule_spin_edited(self, rule, which=None):
        if which in (None, 'min'):
            rule['min_pristine'] = False
        if which in (None, 'max'):
            rule['max_pristine'] = False
        if rule is not getattr(self, '_active_rule_row', None):
            self._set_active_rule(rule)
        else:
            self._on_range_change()

    def _range_values(self, rule=None):
        """Exact Min/Max values of *rule* (default: the active rule).

        Until the user edits a side, return that side's exact data-range
        value from the statistics instead of the 6-decimal-rounded spinbox
        display.
        """
        if rule is None:
            rule = self._active_rule()
        if rule is None:
            return 0.0, 1.0
        lo = rule['spn_min'].value()
        hi = rule['spn_max'].value()
        if rule['range_defaults'] is not None:
            dlo, dhi = rule['range_defaults']
            if rule['min_pristine']:
                lo = dlo
            if rule['max_pristine']:
                hi = dhi
        return lo, hi

    def _reset_range(self, rule=None):
        if rule is None:
            rule = self._active_rule()
        if rule is None:
            return
        d = (rule['data_min'], rule['data_max'])
        rule['range_defaults'] = d
        rule['min_pristine'] = True
        rule['max_pristine'] = True
        smin, smax = rule['spn_min'], rule['spn_max']
        smin.blockSignals(True)
        smax.blockSignals(True)
        smin.setValue(d[0])
        smax.setValue(d[1])
        smin.blockSignals(False)
        smax.blockSignals(False)
        if rule is getattr(self, '_active_rule_row', None):
            self._range_defaults = rule['range_defaults']
        self._on_range_change()

    # =========================================================================
    # VECTOR
    # =========================================================================

    def _on_mask_layer_changed(self, lyr):
        """Mask raster changed: repopulate the band combo, then refresh."""
        try:
            was_blocked = self.cmb_mask_band.blockSignals(True)
            try:
                self.cmb_mask_band.setLayer(lyr)
            finally:
                self.cmb_mask_band.blockSignals(was_blocked)
        except Exception as exc:
            _swallow("panel.py:_on_mask_layer_changed", exc)
        self._refresh_mask_info()
        self._update_preview_enabled()

    def _on_mask_band_changed(self):
        """Mask band changed: refresh the info bar and the preview."""
        self._refresh_mask_info()
        self._update_preview()

    def _stop_mask_info(self, block=False):
        worker = self._mask_worker
        thread = self._mask_thread
        self._mask_worker = None
        self._mask_thread = None
        self._end_worker(worker, thread, block)

    def _refresh_mask_info(self):
        """Update the mask raster info bar off the UI thread.

        This tells the user exactly what values exist in the mask raster
        so they know what to enter in the 'Remove where mask = ?' field.
        E.g. 'Float32 · values: 0 – 1 · NoData: none' tells them to use 0 or 1.
        """
        if not hasattr(self, 'lbl_mask_info'):
            return
        self._stop_mask_info()
        ml = self.cmb_mask_lyr.currentLayer()
        if ml is None or not ml.isValid():
            self.lbl_mask_info.setText('')
            return
        mpath = _layer_file_path(ml)
        if not mpath:
            self.lbl_mask_info.setText('Cannot read mask raster')
            return
        band = max(1, self.cmb_mask_band.currentBand() or 1)
        self.lbl_mask_info.setText('Loading mask statistics…')
        worker = _MaskInfoWorker(mpath, band)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self._on_mask_info_done)
        worker.done.connect(thread.quit)
        self._mask_worker = worker
        self._mask_thread = thread
        thread.start()

    def _on_mask_info_done(self, info):
        sender = self.sender()
        if sender is not None and sender is not self._mask_worker:
            return
        thread = self._mask_thread
        worker = self._mask_worker or sender
        self._mask_thread = None
        self._mask_worker = None
        self._retire_thread(worker, thread)
        if not hasattr(self, 'lbl_mask_info'):
            return
        if not info:
            self.lbl_mask_info.setText('Could not read mask stats')
            return
        if info.get('error'):
            self.lbl_mask_info.setText(info['error'])
            return
        nd = info.get('nodata')
        nd_str = f'{nd:.4g}' if nd is not None else 'none'
        self.lbl_mask_info.setText(
            f"{info.get('dtype', '?')}  ·  "
            f"values: {info.get('min', 0.0):.4g} – {info.get('max', 0.0):.4g}"
            f"  ·  NoData: {nd_str}")

    # =========================================================================
    # RASTER MASK CONDITION CONTROLS
    # =========================================================================

    def _mask_condition_kind(self):
        if not hasattr(self, 'cmb_mask_condition'):
            return 'compare'
        return self.cmb_mask_condition.currentData() or 'compare'

    def _update_mask_condition_ui(self):
        """Show the page for the selected mask condition type and keep the
        Resample control locked to Nearest neighbour for QA bit flags."""
        if not hasattr(self, '_mask_cond_stack'):
            return
        kind = self._mask_condition_kind()
        idx = {'compare': 0, 'values': 1, 'bits': 2}.get(kind, 0)
        self._mask_cond_stack.setCurrentIndex(idx)
        bits = (kind == 'bits')
        if bits:
            near_idx = self.cmb_resample.findData('near')
            if near_idx >= 0:
                self.cmb_resample.blockSignals(True)
                self.cmb_resample.setCurrentIndex(near_idx)
                self.cmb_resample.blockSignals(False)
        self.cmb_resample.setEnabled(not bits)
        self.cmb_resample.setToolTip(
            'QA bit flags are decoded from exact integer values, so '
            'Nearest neighbour is always used.'
            if bits else
            'Resampling used when the mask raster grid or CRS differs '
            'from the input.')
        if kind == 'values':
            self._on_mask_values_changed()
        else:
            self._update_preview()

    def _on_mask_values_changed(self, *args):
        """Validate the values/ranges field and show a summary or error."""
        if not hasattr(self, 'lbl_mask_values'):
            return
        if self._mask_condition_kind() != 'values':
            return
        try:
            intervals = parse_mask_values(self.edt_mask_values.text())
        except ValueError as exc:
            self.lbl_mask_values.setObjectName('err')
            self.lbl_mask_values.setText(f'⚠  {exc}')
        else:
            parts = []
            for lo, hi in intervals:
                if lo == hi:
                    parts.append(f'{lo:.12g}')
                else:
                    parts.append(f'{lo:.12g}..{hi:.12g}')
            self.lbl_mask_values.setObjectName('ok')
            self.lbl_mask_values.setText('Removes values: ' + ', '.join(parts))
        self.lbl_mask_values.style().unpolish(self.lbl_mask_values)
        self.lbl_mask_values.style().polish(self.lbl_mask_values)
        self._update_preview()

    def _add_bit_rule_row(self, start=0, end=0, op='set', value=0):
        row_w = QWidget()
        hl = QHBoxLayout(row_w)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(4)
        sp_start = QSpinBox()
        sp_start.setRange(0, 31)
        sp_start.setValue(int(start))
        sp_start.setToolTip('Start bit (0 = least significant bit)')
        sp_end = QSpinBox()
        sp_end.setRange(0, 31)
        sp_end.setValue(max(int(end), int(start)))
        sp_end.setToolTip('End bit (must be ≥ start bit)')
        cmb_op = QComboBox()
        for label, data in (('is set', 'set'), ('is clear', 'clear'),
                            ('=', '='), ('≠', '≠'), ('>', '>'),
                            ('≥', '≥'), ('<', '<'), ('≤', '≤')):
            cmb_op.addItem(label, data)
        op_idx = cmb_op.findData(op)
        if op_idx >= 0:
            cmb_op.setCurrentIndex(op_idx)
        sp_val = QDoubleSpinBox()
        sp_val.setDecimals(0)
        sp_val.setRange(0.0, 4294967295.0)
        sp_val.setSingleStep(1.0)
        sp_val.setValue(float(value))
        sp_val.setMinimumWidth(92)
        sp_val.setAlignment(Qt.AlignmentFlag.AlignRight)
        sp_val.setToolTip('Integer value to compare the extracted bit field with')
        btn_rm = QPushButton('✕')
        btn_rm.setToolTip('Remove this bit rule')
        btn_rm.setFixedSize(22, 22)
        hl.addWidget(_lbl('Bits'))
        hl.addWidget(sp_start)
        hl.addWidget(_lbl('to'))
        hl.addWidget(sp_end)
        hl.addWidget(cmb_op)
        hl.addWidget(sp_val)
        hl.addStretch()
        hl.addWidget(btn_rm)
        row = {'widget': row_w, 'start': sp_start, 'end': sp_end,
               'op': cmb_op, 'value': sp_val, 'remove': btn_rm}
        self._bit_rule_rows.append(row)
        self._bit_rules_layout.addWidget(row_w)
        sp_start.valueChanged.connect(
            lambda _v, r=row: self._on_bit_row_bits_changed(r))
        sp_end.valueChanged.connect(
            lambda _v, r=row: self._on_bit_row_bits_changed(r))
        cmb_op.currentIndexChanged.connect(
            lambda _i, r=row: self._on_bit_row_op_changed(r))
        sp_val.valueChanged.connect(lambda _v: self._on_bit_rules_changed())
        btn_rm.clicked.connect(
            lambda _checked=False, r=row: self._remove_bit_rule_row(r))
        self._on_bit_row_op_changed(row)
        self._refresh_bit_row_buttons()
        return row

    def _on_bit_row_bits_changed(self, row):
        s = row['start'].value()
        if row['end'].value() < s:
            row['end'].blockSignals(True)
            row['end'].setValue(s)
            row['end'].blockSignals(False)
        self._on_bit_rules_changed()

    def _on_bit_row_op_changed(self, row):
        op = row['op'].currentData() or 'set'
        needs_value = op not in ('set', 'clear')
        row['value'].setEnabled(needs_value)
        row['value'].setVisible(needs_value)
        self._on_bit_rules_changed()

    def _on_bit_rules_changed(self):
        if not hasattr(self, '_update_preview'):
            return
        self._update_preview()

    def _refresh_bit_row_buttons(self):
        rows = getattr(self, '_bit_rule_rows', [])
        for r in rows:
            r['remove'].setEnabled(len(rows) > 1)

    def _on_add_bit_rule(self):
        if not hasattr(self, '_bit_rule_rows'):
            return
        nxt = 0
        if self._bit_rule_rows:
            last_end = int(self._bit_rule_rows[-1]['end'].value())
            nxt = min(31, last_end + 1)
        self._add_bit_rule_row(nxt, nxt, 'set', 0)

    def _remove_bit_rule_row(self, row):
        rows = getattr(self, '_bit_rule_rows', [])
        if len(rows) <= 1 or row not in rows:
            return
        rows.remove(row)
        w = row['widget']
        self._bit_rules_layout.removeWidget(w)
        w.setParent(None)
        w.deleteLater()
        self._refresh_bit_row_buttons()
        self._on_bit_rules_changed()

    def _bit_rules_list(self):
        out = []
        for r in getattr(self, '_bit_rule_rows', []):
            out.append((int(r['start'].value()), int(r['end'].value()),
                        r['op'].currentData() or 'set',
                        int(round(r['value'].value()))))
        return out

    def _bit_rules_string(self):
        return format_mask_bit_rules(self._bit_rules_list())

    def _stop_vec_count(self, block=False):
        worker = self._vec_worker
        thread = self._vec_thread
        self._vec_worker = None
        self._vec_thread = None
        self._end_worker(worker, thread, block)

    def _bind_vec_layer(self, vl):
        """Keep the layer's selection / definition-query signals connected."""
        old = self._vec_conn_layer
        if old is not None and old is not vl:
            self._disconnect_vec_layer(old)
            self._vec_conn_layer = None
        if vl is not None and vl.isValid() and old is not vl:
            try:
                vl.selectionChanged.connect(self._on_vec_selection_changed)
                vl.subsetStringChanged.connect(self._on_vec_subset_changed)
                self._vec_conn_layer = vl
            except Exception as exc:
                _swallow("panel.py:_bind_vec_layer(connect)", exc)

    def _disconnect_vec_layer(self, vl):
        """Disconnect both tracked slots; ignore signals never connected."""
        try:
            if not sip_is_deleted(vl):
                vl.selectionChanged.disconnect(
                    self._on_vec_selection_changed)
        except (TypeError, RuntimeError):
            pass
        except Exception as exc:
            _swallow("panel.py:_disconnect_vec_layer", exc)
        try:
            if not sip_is_deleted(vl):
                vl.subsetStringChanged.disconnect(
                    self._on_vec_subset_changed)
        except (TypeError, RuntimeError):
            pass
        except Exception as exc:
            _swallow("panel.py:_disconnect_vec_layer", exc)

    def _unbind_vec_layer(self):
        old = self._vec_conn_layer
        self._vec_conn_layer = None
        if old is None:
            return
        self._disconnect_vec_layer(old)

    def _on_vec_subset_changed(self, *args):
        """Definition query changed — the rasterised result changes too."""
        self._update_preview()

    def _on_vec_selection_changed(self, *args):
        """Live selection count while 'Selected features only' is ticked."""
        vl = self.cmb_vec.currentLayer()
        if vl is None or not vl.isValid():
            return
        if self.chk_sel.isChecked():
            self._update_vec_label(vl)
        self._update_preview()

    def _refresh_vec(self):
        vl = self.cmb_vec.currentLayer()
        self._bind_vec_layer(vl)
        self._stop_vec_count()
        self._vec_total = None
        if vl is None or not vl.isValid():
            self.lbl_feat.setText('')
            self.spn_buf.setSuffix('')
            self._update_preview_enabled()
            return
        self._update_buf_suffix(vl)
        if self.chk_sel.isChecked():
            self._update_vec_label(vl)
            self._update_preview_enabled()
            return
        # Count features off the UI thread.  Use the OGR data source when
        # the layer is file-based; memory / service layers fall back to the
        # QGIS provider on the UI thread.
        raw_uri = (vl.dataProvider().dataSourceUri()
                   if vl.dataProvider() else vl.source())
        path, lname, uri_subset = _vector_source_parts(raw_uri)
        if not lname:
            _, lname, _ = _vector_source_parts(vl.source())
        lname = lname or vl.name()
        subset = vl.subsetString() or uri_subset
        if path and os.path.isfile(path):
            self.lbl_feat.setObjectName('dim')
            self.lbl_feat.setStyleSheet('')
            self.lbl_feat.setText('Counting features…')
            worker = _VecCountWorker(os.path.abspath(path), lname, subset)
            thread = QThread(self)
            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.done.connect(self._on_vec_count_done)
            worker.done.connect(thread.quit)
            self._vec_worker = worker
            self._vec_thread = thread
            thread.start()
        else:
            self._vec_total_fallback(vl)
        self._update_preview_enabled()

    def _on_vec_count_done(self, result):
        sender = self.sender()
        if sender is not None and sender is not self._vec_worker:
            return
        thread = self._vec_thread
        worker = self._vec_worker or sender
        self._vec_thread = None
        self._vec_worker = None
        self._retire_thread(worker, thread)
        vl = self.cmb_vec.currentLayer()
        if vl is None or not vl.isValid() or self.chk_sel.isChecked():
            return
        if result and 'total' in result:
            self._vec_total = int(result['total'])
            self._update_vec_label(vl)
        else:
            # OGR could not count it (virtual layer, unusual source, ...):
            # fall back to the QGIS provider.
            self._vec_total_fallback(vl)

    def _vec_total_fallback(self, vl):
        try:
            if vl.subsetString():
                try:
                    vl.updateExtents()
                except Exception as exc:
                    _swallow("panel.py:_vec_total_fallback", exc)
                # featureCount() ignores the definition query.
                tot = sum(1 for _ in vl.getFeatures())
            else:
                tot = vl.featureCount()
                if tot is None or tot < 0:
                    tot = sum(1 for _ in vl.getFeatures())
            self._vec_total = int(tot)
        except Exception:
            self._vec_total = None
        self._update_vec_label(vl)

    def _update_vec_label(self, vl):
        if vl is None or not vl.isValid():
            self.lbl_feat.setText('')
            return
        try:
            sel = vl.selectedFeatureCount()
            if self.chk_sel.isChecked():
                if sel == 0:
                    self.lbl_feat.setObjectName('err')
                    self.lbl_feat.setStyleSheet('')
                    self.lbl_feat.setText(
                        '⚠  0 features selected — uncheck or select features')
                else:
                    self.lbl_feat.setObjectName('dim')
                    self.lbl_feat.setStyleSheet('')
                    self.lbl_feat.setText(f'{sel:,} selected')
            else:
                tot = self._vec_total
                self.lbl_feat.setObjectName('dim')
                self.lbl_feat.setStyleSheet('')
                if tot is None:
                    self.lbl_feat.setText('Counting features…')
                else:
                    self.lbl_feat.setText(
                        f'{tot:,} feature{"s" if tot != 1 else ""}')
        except Exception:
            self.lbl_feat.setText('')

    def _update_buf_suffix(self, vl):
        # Update buffer distance suffix to reflect the vector layer's CRS units
        try:
            from qgis.core import QgsUnitTypes
            unit = vl.crs().mapUnits()
            unit_str = QgsUnitTypes.encodeUnit(unit)
            short = {'degrees': '°', 'degree': '°', 'meters': 'm', 'metres': 'm',
                     'feet': 'ft', 'foot': 'ft', 'kilometers': 'km',
                     'kilometres': 'km'}.get(unit_str.lower(), unit_str)
            self.spn_buf.setSuffix(f' {short}')
        except Exception:
            self.spn_buf.setSuffix('')

    # =========================================================================
    # RANGE / CONDITION LABEL
    # =========================================================================

    def _conditions_list(self):
        """All Value Range rule cards as engine condition dicts."""
        out = []
        for rule in getattr(self, '_rule_rows', []):
            band = self._rule_band(rule)
            if rule['type'].currentData() == 'threshold':
                out.append({
                    'band': band, 'type': 'threshold',
                    'min_op': '≥', 'v_min': 0.0,
                    'max_op': '≤', 'v_max': 0.0,
                    'operator': rule['cmb_op'].currentText(),
                    'threshold': float(rule['spn_thr'].value()),
                })
            else:
                v_lo, v_hi = self._range_values(rule)
                out.append({
                    'band': band, 'type': 'range',
                    'min_op': rule['cmb_min_op'].currentText(),
                    'v_min': float(v_lo),
                    'max_op': rule['cmb_max_op'].currentText(),
                    'v_max': float(v_hi),
                    'operator': '>', 'threshold': 0.0,
                })
        return out

    def _rule_summary(self, rule):
        """Return ``(text, problem)`` for one Value Range rule.

        ``problem`` is None, ``'gt'`` (Min > Max) or ``'strict'`` (equal
        Min/Max with a strict operator); both mean the rule matches nothing.
        """
        band = self._rule_band(rule)
        if rule['type'].currentData() == 'threshold':
            op = rule['cmb_op'].currentText()
            thr = rule['spn_thr'].value()
            return f'Band {band}:  value  {op}  {thr:.6g}', None
        lo, hi = self._range_values(rule)
        min_op = rule['cmb_min_op'].currentText()
        max_op = rule['cmb_max_op'].currentText()
        text = f'Band {band}:  {lo:.6g}  {min_op}  value  {max_op}  {hi:.6g}'
        if lo > hi:
            return text, 'gt'
        if lo == hi and (min_op == '>' or max_op == '<'):
            return text, 'strict'
        return text, None

    def _on_range_change(self):
        if not hasattr(self, 'lbl_cond') or not hasattr(self, '_rules_layout'):
            return
        rows = getattr(self, '_rule_rows', [])
        if not rows:
            return
        inv = (self.chk_invert.isChecked()
               if hasattr(self, 'chk_invert') else False)
        act = 'Remove' if inv else 'Keep'
        summaries = []
        first_problem = None
        for i, rule in enumerate(rows, 1):
            text, problem = self._rule_summary(rule)
            summaries.append((i, rule, text, problem))
            if problem is not None and first_problem is None:
                first_problem = (i, problem)
        if first_problem is not None:
            i, problem = first_problem
            self.lbl_cond.setObjectName('err')
            prefix = f'Rule {i}: ' if len(rows) > 1 else ''
            tail = ('all pixels will be masked' if len(rows) == 1
                    else 'that rule matches no pixels')
            if problem == 'gt':
                msg = f'⚠  {prefix}Min > Max — {tail}'
            else:
                msg = (f'⚠  {prefix}Strict operator on equal Min/Max — '
                       f'{tail}')
            self.lbl_cond.setText(msg)
        else:
            self.lbl_cond.setObjectName('ok')
            if len(rows) == 1:
                # Preserve the original single-rule wording.
                body = summaries[0][2].split(':  ', 1)[-1]
                self.lbl_cond.setText(f'{act}:  {body}')
            else:
                logic = self.cmb_cond_logic.currentData() or 'all'
                joiner = '  OR  ' if logic == 'any' else '  AND  '
                body = joiner.join(f'({s[2]})' for s in summaries)
                self.lbl_cond.setText(f'{act}:  {body}')
        # Force style refresh after objectName change
        self.lbl_cond.style().unpolish(self.lbl_cond)
        self.lbl_cond.style().polish(self.lbl_cond)
        # Active rule drives the histogram: range -> handles, threshold -> line
        rule = self._active_rule()
        if self._histogram is not None and rule is not None:
            if rule['type'].currentData() == 'threshold':
                self._histogram.set_threshold(
                    rule['cmb_op'].currentText(), rule['spn_thr'].value())
            else:
                self._histogram.set_range_mode()
                lo, hi = self._range_values(rule)
                self._histogram.set_range(lo, hi)
                self._histogram.set_range_ops(
                    rule['cmb_min_op'].currentText(),
                    rule['cmb_max_op'].currentText())
        self._update_preview()

    def _on_out_type_change(self):
        binary = (self.cmb_out_type.currentData() == 1)
        self.spn_nodata.setEnabled(not binary)
        self.lbl_nd_note.setVisible(binary)
        # Binary output always writes Byte — preserve_dtype is meaningless
        self.chk_preserve.setEnabled(not binary)
        if binary:
            self.chk_preserve.setToolTip(
                'Not applicable for Binary output — output is always Byte (uint8).')
        else:
            self.chk_preserve.setToolTip('')

    # =========================================================================
    # LIVE PREVIEW
    # =========================================================================

    def _on_preview_toggle(self):
        if self.chk_preview.isChecked():
            self._update_preview()
        else:
            self._destroy_preview()

    def _create_preview(self):
        """Build the instant colour-ramp shader preview layer (VR single rule)."""
        lyr = self.cmb_layer.currentLayer()
        if lyr is None or not lyr.isValid():
            return
        self._destroy_preview()

        self._prev_layer = QgsRasterLayer(lyr.source(), 'MaskQ — preview')
        if not self._prev_layer.isValid():
            self._prev_layer = None
            return

        # Insert above source layer in layer tree
        QgsProject.instance().addMapLayer(self._prev_layer, False)
        root = QgsProject.instance().layerTreeRoot()
        src_node = root.findLayer(lyr.id())
        if src_node:
            idx = list(src_node.parent().children()).index(src_node)
            src_node.parent().insertLayer(idx, self._prev_layer)
        else:
            root.insertLayer(0, self._prev_layer)

        # Build colour ramp shader (updated in _update_preview)
        self._prev_fnc = QgsColorRampShader()
        self._prev_fnc.setColorRampType(QgsColorRampShader.Type.Discrete)
        shader = QgsRasterShader()
        shader.setRasterShaderFunction(self._prev_fnc)
        band = self._active_band()
        self._prev_layer.setRenderer(
            QgsSingleBandPseudoColorRenderer(
                self._prev_layer.dataProvider(), band, shader))

        self._update_preview()

    def _update_preview(self):
        """Route the live preview to the right representation after a change.

        • A shader layer is showing and still matches (Value Range, single
          rule) → update it in place.
        • A shader layer is showing but the mode/rules changed → replace it
          with the computed overlay.
        • A computed overlay is showing and the shader path became available
          → replace the overlay with the shader; otherwise queue a debounced
          recomputation (the current overlay stays until the new result).
        • Nothing is showing → create whichever representation applies.
        """
        if (not hasattr(self, 'chk_preview') or
                not self.chk_preview.isChecked()):
            return
        in_vr_single = (self._mode_stack.currentIndex() == 0 and
                        len(getattr(self, '_rule_rows', [])) == 1)
        shader_ok = in_vr_single and bool(self._stats_loaded)
        if self._prev_layer is not None and not self._prev_path:
            # Instant shader layer is showing.
            if not in_vr_single:
                self._destroy_preview()
                self._schedule_preview()
                return
            self._update_shader_preview()
            return
        if self._prev_path:
            # Computed overlay is showing.
            if shader_ok:
                self._destroy_preview()
                self._create_preview()
                self._update_shader_preview()
                return
            self._schedule_preview()
            return
        # Nothing is showing.
        if shader_ok:
            self._create_preview()
            self._update_shader_preview()
        else:
            self._schedule_preview()

    def _update_shader_preview(self):
        """Rebuild the instant shader colour ramp from the active rule."""
        if (self._prev_layer is None or
                not self._prev_layer.isValid() or
                not self.chk_preview.isChecked()):
            return
        rule = self._active_rule()
        if rule is None or len(getattr(self, '_rule_rows', [])) != 1:
            return
        try:
            inv = self.chk_invert.isChecked()
            col = self.btn_color.color()
            t   = QColor(0, 0, 0, 0)   # transparent

            keep_c = t   if inv else col
            mask_c = col if inv else t

            dmin, dmax = self._data_min, self._data_max

            if rule['type'].currentData() == 'threshold':
                op  = rule['cmb_op'].currentText()
                thr = rule['spn_thr'].value()
                INF = float('inf')
                if op == '≠':
                    # Keep everything except the exact threshold value.
                    Item = QgsColorRampShader.ColorRampItem
                    items = [Item(_prev_float(thr), keep_c),
                             Item(thr, mask_c),
                             Item(INF, keep_c)]
                else:
                    if op == '>':
                        lo_b, hi_b = thr, INF
                    elif op == '≥':
                        lo_b, hi_b = _prev_float(thr), INF
                    elif op == '<':
                        lo_b, hi_b = -INF, _prev_float(thr)
                    elif op == '≤':
                        lo_b, hi_b = -INF, thr
                    else:          # '='
                        lo_b, hi_b = _prev_float(thr), thr
                    items = _preview_ramp_items(
                        lo_b, hi_b, dmin, dmax, keep_c, mask_c)
            else:
                lo, hi = self._range_values(rule)
                min_op = rule['cmb_min_op'].currentText()
                max_op = rule['cmb_max_op'].currentText()
                # Exact boundaries for the discrete shader, whose items
                # cover (previous_value, item_value].  Inclusive ≥ / ≤ keep
                # the boundary value; strict > / < exclude it.
                lo_b = _prev_float(lo) if min_op == '≥' else lo
                hi_b = _prev_float(hi) if max_op == '<' else hi
                items = _preview_ramp_items(
                    lo_b, hi_b, dmin, dmax, keep_c, mask_c)

            self._prev_fnc.setColorRampItemList(items)
            self._prev_layer.triggerRepaint()
        except Exception as exc:
            _swallow("panel.py:_update_shader_preview", exc)

    # ── computed preview overlay (background worker) ─────────────────────────

    def _on_preview_colour(self):
        """Highlight colour changed: recolour the overlay, else shader update."""
        if self._prev_layer is not None and self._prev_path:
            self._apply_overlay_renderer()
        else:
            self._update_preview()

    def _apply_overlay_renderer(self, layer=None):
        """Paletted renderer for the computed overlay: 0 transparent, 1 colour."""
        if layer is None:
            layer = self._prev_layer if self._prev_path else None
        if layer is None:
            return
        try:
            dp = layer.dataProvider()
            if dp is None:
                return
            colour = self.btn_color.color()
            transparent = QColor(0, 0, 0, 0)
            Class = QgsPalettedRasterRenderer.Class
            layer.setRenderer(QgsPalettedRasterRenderer(
                dp, 1,
                [Class(0, transparent, ''), Class(1, colour, '')]))
            layer.triggerRepaint()
        except Exception as exc:
            _swallow("panel.py:_apply_overlay_renderer", exc)

    def _show_preview_overlay(self, path):
        """Display a computed preview GeoTIFF above the input layer."""
        lyr = self.cmb_layer.currentLayer()
        if lyr is None or not lyr.isValid():
            remove_preview_file(path)
            return
        # Replace whatever is showing (old layer + old temp file removed).
        self._destroy_preview()

        prev_layer = QgsRasterLayer(path, 'MaskQ — preview')
        if not prev_layer.isValid():
            remove_preview_file(path)
            return

        # Insert above the source layer in the layer tree
        QgsProject.instance().addMapLayer(prev_layer, False)
        root = QgsProject.instance().layerTreeRoot()
        src_node = root.findLayer(lyr.id())
        if src_node:
            idx = list(src_node.parent().children()).index(src_node)
            src_node.parent().insertLayer(idx, prev_layer)
        else:
            root.insertLayer(0, prev_layer)

        self._apply_overlay_renderer(prev_layer)
        self._prev_layer = prev_layer
        self._prev_path  = path
        try:
            self.iface.mapCanvas().refresh()
        except Exception as exc:
            _swallow("panel.py:_show_preview_overlay", exc)

    def _schedule_preview(self):
        """Queue a computed preview update (debounced, generation-guarded)."""
        if (not hasattr(self, 'chk_preview') or
                not self.chk_preview.isChecked() or
                not self.chk_preview.isEnabled()):
            return
        # Bumping the generation makes any in-flight result stale: it is
        # dropped (and its temp file removed) when it arrives.
        self._prev_gen += 1
        if self._prev_timer is None:
            self._prev_timer = QTimer(self)
            self._prev_timer.setSingleShot(True)
            self._prev_timer.setInterval(200)
            self._prev_timer.timeout.connect(self._run_preview_job)
        self._prev_timer.start()

    def _run_preview_job(self):
        """Timer fired: start one computed preview worker (if still wanted)."""
        if (not self.chk_preview.isChecked() or
                not self.chk_preview.isEnabled()):
            return
        # Only one worker at a time; a running one is retired and its result
        # discarded (its temp file is cleaned up by _discard_preview_result).
        self._stop_preview_worker()
        params = self._preview_params()
        if params is None:
            return
        gen = self._prev_gen
        worker = PreviewWorker(gen, params)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self._on_preview_done)
        worker.done.connect(thread.quit)
        self._prev_worker = worker
        self._prev_thread = thread
        thread.start()

    def _stop_preview_worker(self, block=False):
        """Stop the running preview worker; its result is discarded cleanly."""
        worker = self._prev_worker
        thread = self._prev_thread
        self._prev_worker = None
        self._prev_thread = None
        if worker is not None:
            try:
                if not sip_is_deleted(worker):
                    worker.done.disconnect(self._on_preview_done)
                    # Any result that still arrives is dropped and its temp
                    # file removed — no orphan files, no stale overlays.
                    worker.done.connect(self._discard_preview_result)
            except (TypeError, RuntimeError):
                pass
            except Exception as exc:
                _swallow("panel.py:_stop_preview_worker", exc)
        if thread is None:
            return
        try:
            if sip_is_deleted(thread):
                return
            if not thread.isRunning():
                if block and worker is not None:
                    remove_preview_file(worker.out_path)
                thread.deleteLater()
                return
            thread.quit()
            if block:
                self._wait_thread(thread)
                # The queued done-event cannot be delivered while we block,
                # so remove the temp file here; the discard slot no-ops later.
                remove_preview_file(worker.out_path)
                thread.deleteLater()
            else:
                self._retire_thread(worker, thread)
        except RuntimeError:
            pass

    def _discard_preview_result(self, result):
        """Remove the temp file of a dropped (stale or unwanted) result."""
        remove_preview_file((result or {}).get('path', ''))

    def _on_preview_done(self, result):
        """Worker finished: show the overlay unless the result is stale."""
        result = result or {}
        if int(result.get('generation', -1)) != self._prev_gen:
            # Parameters changed while this was computing — drop it.
            remove_preview_file(result.get('path', ''))
            return
        worker = self._prev_worker
        thread = self._prev_thread
        self._prev_thread = None
        self._prev_worker = None
        self._retire_thread(worker, thread)
        if (not self.chk_preview.isChecked() or
                not self.chk_preview.isEnabled()):
            remove_preview_file(result.get('path', ''))
            return
        if result.get('error'):
            # Keep the last good preview on screen; log the reason.
            QgsMessageLog.logMessage(
                f'Live preview: {result["error"]}', 'MaskQ', Qgis.MessageLevel.Warning)
            return
        path = result.get('path', '')
        if not path or not os.path.exists(path):
            return
        self._show_preview_overlay(path)

    def _vector_snapshot_cached(self, vl, sel_only):
        """Geometry snapshot of a non-file vector layer for the preview.

        Taken on the UI thread.  The all-features snapshot is cached while
        the layer identity and definition query stay the same (buffer /
        all-touched edits must not re-read every feature); the selected-only
        snapshot is always re-read because the selection changes often.
        """
        if sel_only:
            try:
                return _vector_snapshot(vl, selected_only=True)
            except Exception:
                return None
        try:
            key = (vl.id(), vl.subsetString() or '')
        except RuntimeError:
            return None
        cache = self._prev_vec_snap
        if cache is not None and cache[0] == key:
            return cache[1]
        snap = _vector_snapshot(vl)
        self._prev_vec_snap = (key, snap)
        return snap

    def _preview_params(self):
        """Params dict for the computed preview path, or None.

        Mirrors the mode-specific params of ``_on_run`` (no output path —
        the preview writes to its own temp file).  Returns None when the
        prerequisites are missing or the input is not a local file.
        """
        lyr = self.cmb_layer.currentLayer()
        if lyr is None or not lyr.isValid():
            return None
        in_path = _layer_file_path(lyr)
        if not in_path or not os.path.exists(in_path):
            return None
        mode = self._mode_stack.currentIndex() + 1
        p = {
            'input_path': in_path,
            'mode': mode,
            'invert': self.chk_invert.isChecked(),
            'ref_band': (self._active_band() if mode == 1 else 1),
        }
        if mode == 1:
            rows = getattr(self, '_rule_rows', [])
            if not rows:
                return None
            p['conditions'] = self._conditions_list()
            p['condition_logic'] = self.cmb_cond_logic.currentData() or 'all'
        elif mode == 2:
            ml = self.cmb_mask_lyr.currentLayer()
            if ml is None or not ml.isValid():
                return None
            mpath = _layer_file_path(ml)
            if not mpath or not os.path.exists(mpath):
                return None
            mcond = self._mask_condition_kind()
            p.update({
                'mask_path'    : mpath,
                'mask_band'    : max(1, self.cmb_mask_band.currentBand() or 1),
                'mask_op'      : self.cmb_mask_op.currentText(),
                'mask_value'   : self.spn_mask_val.value(),
                'mask_nodata'  : self.chk_mask_nd.isChecked(),
                'mask_outside' : self.cmb_mask_outside.currentData() or 'keep',
                'mask_resample': ('near' if mcond == 'bits'
                                  else (self.cmb_resample.currentData()
                                        or 'near')),
                'mask_condition': mcond,
                'mask_values'  : self.edt_mask_values.text().strip(),
                'mask_bit_rules': self._bit_rules_string(),
                'mask_bit_logic': (self.cmb_mask_bit_logic.currentData()
                                   or 'all'),
            })
        elif mode == 3:
            vl = self.cmb_vec.currentLayer()
            if vl is None or not vl.isValid():
                return None
            sel_only = self.chk_sel.isChecked()
            raw_uri = (vl.dataProvider().dataSourceUri()
                       if vl.dataProvider() else vl.source())
            if vector_source_is_file(raw_uri):
                # For GPKG and other multi-layer formats the OGR layer name
                # comes from the URI (|layername=...) — same as _on_run.
                ogr_lname = ''
                for part in raw_uri.split('|')[1:]:
                    if part.lower().startswith('layername='):
                        ogr_lname = part.split('=', 1)[1].strip()
                        break
                p.update({
                    'vector_path'         : _layer_file_path(vl),
                    'vector_layer_name'   : ogr_lname or vl.name(),
                    'vector_subset'       : vl.subsetString(),
                    'vector_sel_wkts'     : (_selected_wkts(vl)
                                             if sel_only else None),
                    'vector_selected_only': sel_only,
                })
            else:
                snap = self._vector_snapshot_cached(vl, sel_only)
                if snap is None:
                    return None
                p.update({
                    'vector_path'    : '',
                    'vector_wkts'    : list(snap[0]),
                    'vector_crs_wkt' : snap[1],
                })
            p.update({
                'all_touched': self.chk_all_touched.isChecked(),
                'buffer_dist': self.spn_buf.value(),
            })
        else:  # mode == 4 — Canvas Draw
            if not self._canvas_wkts:
                return None
            p.update({
                'canvas_wkts'    : list(self._canvas_wkts),
                'canvas_crs_wkts': list(self._canvas_crs_wkts),
                'all_touched'    : self.chk_all_touched_cv.isChecked(),
            })
        return p

    def _destroy_preview(self):
        """Remove the preview layer, pending job and temp files."""
        if self._prev_timer is not None:
            self._prev_timer.stop()
        # Invalidate any in-flight result so it is dropped on arrival.
        self._prev_gen += 1
        self._stop_preview_worker()
        if self._prev_layer is not None:
            try:
                if self._prev_layer.isValid():
                    QgsProject.instance().removeMapLayer(
                        self._prev_layer.id())
                    self.iface.mapCanvas().refresh()
            except Exception as exc:
                _swallow("panel.py:_destroy_preview", exc)
        remove_preview_file(self._prev_path)
        self._prev_layer = None
        self._prev_fnc   = None
        self._prev_path  = ''

    # =========================================================================
    # BATCH FOLDER PROCESSING  (Phase 4.5 — see BATCH_DESIGN.md)
    # =========================================================================

    def _update_batch_button(self):
        """Batch… enablement: the preview prerequisites plus a local
        file-based gdal input (services cannot be batch-processed)."""
        if not hasattr(self, 'btn_batch'):
            return
        can = False
        lyr = self.cmb_layer.currentLayer()
        if lyr is not None and lyr.isValid():
            try:
                dp = lyr.dataProvider()
            except Exception:
                dp = None
            if dp is not None and dp.name() == 'gdal':
                can = self._preview_prerequisites_ok()
        try:
            self.btn_batch.setEnabled(can)
        except RuntimeError:
            pass    # widget already destroyed (unload)

    def _on_batch_clicked(self):
        from .batch_dialog import BatchDialog
        dlg = self._batch_dialog
        if dlg is None or sip_is_deleted(dlg):
            dlg = self._batch_dialog = BatchDialog(self)
        dlg.refresh_summary()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def batch_base_params(self):
        """Frozen settings snapshot for a batch run (design §4.1).

        The mode-specific params come from the same widgets
        ``_preview_params`` reads; the batch adds the output options and
        forces ``load_output`` off (the dialog loads results explicitly,
        if asked at all).  Returns None when prerequisites are missing.
        """
        p = self._preview_params()
        if p is None:
            return None
        p.update({
            'output_type'   : self.cmb_out_type.currentData(),
            'operation'     : self.cmb_operation.currentData() or 'mask',
            'nodata_out'    : self.spn_nodata.value(),
            'nodata_auto'   : self._nodata_auto,
            'preserve_dtype': self.chk_preserve.isChecked(),
            'load_output'   : False,
        })
        return p

    def batch_settings_summary(self):
        """(label, text) rows describing what a batch run will apply."""
        mode = self._mode_stack.currentIndex() + 1
        rows = []
        if mode == 1:
            rows.append(('Mode', 'Value Range'))
            txt = (self.lbl_cond.text()
                   if hasattr(self, 'lbl_cond') else '')
            rows.append(('Conditions', txt or '(see panel)'))
        elif mode == 2:
            rows.append(('Mode', 'Raster Mask'))
            kind = self._mask_condition_kind()
            if kind == 'values':
                cond = ('remove where mask in ['
                        f'{self.edt_mask_values.text().strip()}]')
            elif kind == 'bits':
                cond = (f'remove where QA bits '
                        f'{self._bit_rules_string()} '
                        f'({self.cmb_mask_bit_logic.currentData() or "all"})')
            else:
                cond = (f'remove where mask '
                        f'{self.cmb_mask_op.currentText()} '
                        f'{self.spn_mask_val.value():g}')
            rows.append(('Mask condition', cond))
            mpath = _layer_file_path(self.cmb_mask_lyr.currentLayer())
            rows.append(('Mask raster',
                         os.path.basename(mpath) if mpath else '(none)'))
            rows.append(('Mask band',
                         str(max(1, self.cmb_mask_band.currentBand() or 1))))
            outside = (self.cmb_mask_outside.currentData() or 'keep')
            rows.append(('Outside coverage',
                         'keep unchanged' if outside == 'keep'
                         else 'remove'))
        elif mode == 3:
            rows.append(('Mode', 'Vector Mask'))
            vl = self.cmb_vec.currentLayer()
            rows.append(('Vector layer', vl.name() if vl is not None
                         else '(none)'))
            if vl is not None and self.chk_sel.isChecked():
                rows.append(('Selection', 'selected features only'))
            buf = self.spn_buf.value()
            if buf:
                rows.append(('Buffer', f'{buf:g}'))
            if self.chk_all_touched.isChecked():
                rows.append(('Rasterise', 'all touched pixels'))
        else:
            rows.append(('Mode', 'Canvas Draw'))
            rows.append(('Shapes',
                         f'{len(self._canvas_wkts)} drawn in the panel'))
            if self.chk_all_touched_cv.isChecked():
                rows.append(('Rasterise', 'all touched pixels'))
        rows.append(('Invert',
                     'on' if self.chk_invert.isChecked() else 'off'))
        rows.append(('Output',
                     'Binary (1 = kept, 255 = masked)'
                     if self.cmb_out_type.currentData() == 1
                     else 'Real values'))
        nd = self.spn_nodata.value()
        rows.append(('NoData',
                     f'{nd:g}' + (' (auto)' if self._nodata_auto else '')))
        rows.append(('Operation',
                     self.cmb_operation.currentData() or 'mask'))
        rows.append(('Preserve dtype',
                     'on' if self.chk_preserve.isChecked() else 'off'))
        return rows

    # =========================================================================
    # RUN / CANCEL / TASK CALLBACKS
    # =========================================================================

    def _on_run(self):
        # Guard: don't start a new task while one is already running
        if self._task is not None:
            self._bar('Already running — wait for the current task to finish '
                      'or click Cancel.', Qgis.MessageLevel.Warning, dur=4)
            return
        # 1. Validate input layer
        lyr = self.cmb_layer.currentLayer()
        if lyr is None or not lyr.isValid():
            self._bar('Select a valid raster layer.', Qgis.MessageLevel.Warning)
            return
        dp = lyr.dataProvider()
        if dp is None or dp.name() != 'gdal':
            pname = dp.name() if dp else 'unknown'
            self._bar(
                f'"{lyr.name()}" is a {pname} layer — '
                'only local file-based rasters are supported.\n'
                'XYZ tiles, WMS, and WCS services cannot be processed.',
                Qgis.MessageLevel.Critical, dur=10)
            return

        # 2. Validate output path (unless temp)
        # QGIS native: empty path = save to temp file
        use_temp = not bool(self.file_out.filePath())
        out_path, out_fmt = '', 'GTiff'
        mode     = self._mode_stack.currentIndex() + 1
        mask_lyr = self.cmb_mask_lyr.currentLayer() if mode == 2 else None
        vec_lyr  = self.cmb_vec.currentLayer() if mode == 3 else None
        vec_is_file = (vector_source_is_file(
            (vec_lyr.dataProvider().dataSourceUri()
             if vec_lyr is not None and vec_lyr.dataProvider()
             else vec_lyr.source()) if vec_lyr is not None else '')
            if mode == 3 else False)

        if not use_temp:
            path = self.file_out.filePath()
            # Guard: never overwrite the input, mask raster or vector file.
            # Checked BEFORE the overwrite prompt and before any layer is
            # unloaded, so the user's data and QGIS layers stay untouched.
            conflict = output_conflict(
                path,
                input_path=_layer_file_path(lyr),
                mask_path=_layer_file_path(mask_lyr),
                vector_path=(_layer_file_path(vec_lyr)
                             if (vec_lyr is not None and vec_is_file) else ''))
            if conflict:
                self._bar(conflict, Qgis.MessageLevel.Critical, dur=10)
                return
            ok, err = self._validate_path(path)
            if not ok:
                self._bar(err, Qgis.MessageLevel.Warning, dur=8)
                return
            out_path = path
            out_fmt  = output_driver({'output_path': path})
            QgsSettings().setValue(
                'MaskQ/last_dir', os.path.dirname(path))

        # 3. Validate mode-specific params
        v_lo, v_hi = self._range_values()
        active_rule = self._active_rule()
        vec_snapshot = None
        if mode == 1:
            rows = self._rule_rows
            if not rows:
                self._bar('Add at least one condition rule.', Qgis.MessageLevel.Warning)
                return
            equal_warn = False
            for i, rule in enumerate(rows, 1):
                if rule['type'].currentData() != 'range':
                    continue
                r_lo, r_hi = self._range_values(rule)
                prefix = f'Rule {i}: ' if len(rows) > 1 else ''
                if r_lo > r_hi:
                    self._bar(
                        prefix + 'Min must be ≤ Max — no pixels would be kept.',
                        Qgis.MessageLevel.Warning)
                    return
                if r_lo == r_hi:
                    strict = (rule['cmb_min_op'].currentText() == '>' or
                              rule['cmb_max_op'].currentText() == '<')
                    if strict:
                        self._bar(
                            prefix + 'Min equals Max with a strict (>/<) '
                            'operator — no pixels would be kept.',
                            Qgis.MessageLevel.Warning)
                        return
                    equal_warn = True
            if equal_warn:
                if len(rows) == 1:
                    self._bar(
                        'Min equals Max — only pixels with exactly that value '
                        'would be kept. Is that intentional?',
                        Qgis.MessageLevel.Warning, dur=6)
                else:
                    self._bar(
                        'A rule has Min equals Max — only pixels with exactly '
                        'that value would satisfy that rule. Is that '
                        'intentional?', Qgis.MessageLevel.Warning, dur=6)
                # Don't block — just warn. User may want exactly one value.
        elif mode == 2:
            ml = mask_lyr
            if ml is None or not ml.isValid():
                self._bar('Select a valid mask raster.', Qgis.MessageLevel.Warning)
                return
            # Validate the selected mask condition before anything is unloaded.
            mcond = self._mask_condition_kind()
            if mcond == 'values':
                try:
                    parse_mask_values(self.edt_mask_values.text())
                except ValueError as exc:
                    self._bar(f'Invalid mask values: {exc}',
                              Qgis.MessageLevel.Warning, dur=8)
                    return
            elif mcond == 'bits':
                try:
                    parse_mask_bit_rules(self._bit_rules_string())
                except ValueError as exc:
                    self._bar(f'Invalid QA bit rules: {exc}',
                              Qgis.MessageLevel.Warning, dur=8)
                    return
            # The same raster file may be used as both input and mask (e.g.
            # a QA band inside a multi-band stack).  output_conflict() above
            # still blocks writing the output over that file.
            # Warn on CRS mismatch (task reprojects, but user should know)
            if (lyr.crs().isValid() and ml.crs().isValid()
                    and lyr.crs().authid() != ml.crs().authid()):
                self._bar(
                    f'Mask raster CRS ({ml.crs().authid()}) differs from '
                    f'input ({lyr.crs().authid()}). '
                    'The mask will be reprojected automatically. '
                    'Check the result if edges look wrong.',
                    Qgis.MessageLevel.Warning, dur=8)
                # Don't block — reprojection is handled correctly by the task
        elif mode == 3:
            vl = vec_lyr
            if vl is None or not vl.isValid():
                self._bar('Select a valid polygon layer.', Qgis.MessageLevel.Warning)
                return
            sel_only = self.chk_sel.isChecked()
            # "Selected features only" with nothing selected must stop here,
            # not silently rasterise the whole layer.
            if sel_only and not _selected_wkts(vl):
                self._bar(
                    '"Selected features only" is ticked, but no features '
                    'with a valid geometry are selected.\n'
                    'Select at least one feature, or untick "Selected '
                    'features only".', Qgis.MessageLevel.Critical, dur=10)
                return
            # Non-file layers (scratch/memory, virtual, database providers)
            # cannot be opened by OGR from a path: snapshot their geometries
            # here on the UI thread and let the task build an in-memory layer.
            if not vec_is_file:
                snap_wkts, snap_crs = _vector_snapshot(
                    vl, selected_only=sel_only)
                if not snap_wkts:
                    self._bar(
                        'The selected vector layer has no features to '
                        'rasterise.\nCheck its definition query or '
                        'selection.', Qgis.MessageLevel.Critical, dur=10)
                    return
                if not snap_crs:
                    self._bar(
                        'The selected vector layer has no valid CRS.\n'
                        'Assign a CRS in Layer Properties before using '
                        'vector mask.', Qgis.MessageLevel.Critical, dur=10)
                    return
                vec_snapshot = (snap_wkts, snap_crs)
        elif mode == 4:
            if not self._canvas_wkts:
                self._bar('Draw a shape on the canvas before running.',
                          Qgis.MessageLevel.Warning)
                return

        # Warn if NoData value falls inside the data range (real values mode)
        if self.cmb_out_type.currentData() == 0:
            nd = self.spn_nodata.value()
            if self._data_min < nd < self._data_max:
                self._bar(
                    f'NoData value {nd:.4g} falls inside the data range '
                    f'({self._data_min:.4g}–{self._data_max:.4g}). '
                    'Masked pixels may be confused with real data. '
                    'Consider using a value outside the data range.',
                    Qgis.MessageLevel.Warning, dur=10)
                # Don't block — advanced users may have a reason

        # Windows locks open files — unload any QGIS layer using the output
        # path before GDAL tries to overwrite it.  Done only after every
        # validation check passed, so a rejected run never unloads layers.
        if not use_temp:
            self._unload_layers_at(out_path)

        # 4. Build output path if none given
        if use_temp:
            out_path = self._build_output_name(lyr, mode)
            out_fmt  = 'GTiff'

        # 5. Build params dict
        params = {
            # Always resolve to absolute path.
            # dataSourceUri() can return relative paths when a QGIS project
            # is open, and background threads have undefined CWD on Windows.
            'input_path'    : os.path.abspath(
                (lyr.dataProvider().dataSourceUri().split('|')[0]
                 if lyr.dataProvider() else lyr.source()).strip()),
            'output_path'   : out_path,
            'output_format' : out_fmt,
            'mode'          : mode,
            'ref_band'      : (self._active_band() if mode == 1 else 1),
            'invert'        : self.chk_invert.isChecked(),
            'output_type'   : self.cmb_out_type.currentData(),
            'operation'     : self.cmb_operation.currentData() or 'mask',
            'nodata_out'    : self.spn_nodata.value(),
            'nodata_auto'   : self._nodata_auto,
            'input_crs_wkt' : (lyr.crs().toWkt()
                               if lyr.crs().isValid() else ''),
            'preserve_dtype': self.chk_preserve.isChecked(),
            'load_output'   : (True if use_temp
                               else self.chk_load.isChecked()),
            'exclude_nodata': self.chk_excl_nd.isChecked(),
            'condition_type': (1 if (active_rule is not None and
                                     active_rule['type'].currentData() ==
                                     'threshold') else 0),
            'v_min'         : v_lo,
            'v_max'         : v_hi,
            'min_op'        : (active_rule['cmb_min_op'].currentText()
                               if active_rule is not None else '≥'),
            'max_op'        : (active_rule['cmb_max_op'].currentText()
                               if active_rule is not None else '≤'),
            'operator'      : (active_rule['cmb_op'].currentText()
                               if active_rule is not None else '>'),
            'threshold'     : (active_rule['spn_thr'].value()
                               if active_rule is not None else 0.0),
            'condition_logic': self.cmb_cond_logic.currentData() or 'all',
            'conditions'    : self._conditions_list(),
        }

        if mode == 2:
            mcond = self._mask_condition_kind()
            params.update({
                'mask_path'    : _layer_file_path(mask_lyr),
                'mask_band'    : max(1, self.cmb_mask_band.currentBand() or 1),
                'mask_op'      : self.cmb_mask_op.currentText(),
                'mask_value'   : self.spn_mask_val.value(),
                'mask_nodata'  : self.chk_mask_nd.isChecked(),
                'mask_outside' : self.cmb_mask_outside.currentData() or 'keep',
                'mask_resample': ('near' if mcond == 'bits'
                                  else (self.cmb_resample.currentData()
                                        or 'near')),
                'mask_condition': mcond,
                'mask_values'  : self.edt_mask_values.text().strip(),
                'mask_bit_rules': self._bit_rules_string(),
                'mask_bit_logic': self.cmb_mask_bit_logic.currentData() or 'all',
            })

        if mode == 3:
            vl = vec_lyr
            # Get the clean file path (strip QGIS URI params after '|')
            raw_uri  = (vl.dataProvider().dataSourceUri()
                        if vl and vl.dataProvider() else '')
            vec_path = _layer_file_path(vl)
            # subsetString is the SQL WHERE clause QGIS applies to the layer.
            # It must be passed to the task so OGR applies the same filter.
            # Without this, ALL features are rasterised even if the layer
            # shows only a subset (e.g. loaded with a definition query).
            subset   = vl.subsetString() if vl else ''
            # For GPKG and other multi-layer formats, get the OGR layer name
            # from the URI (|layername=...) so OGR opens the right layer.
            ogr_lname = ''
            for part in raw_uri.split('|')[1:]:
                if part.lower().startswith('layername='):
                    ogr_lname = part.split('=', 1)[1].strip()
                    break
            # Selected features: export their geometries as WKT to avoid
            # QGIS-FID / OGR-FID mismatch. Task uses these directly.
            sel_only = self.chk_sel.isChecked()
            sel_wkts = _selected_wkts(vl) if (sel_only and vl) else None
            vec_params = {
                'vector_layer_name'   : ogr_lname or (vl.name() if vl else ''),
                'vector_subset'       : subset,
                'vector_sel_wkts'     : sel_wkts,
                'vector_selected_only': sel_only,
                'all_touched'         : self.chk_all_touched.isChecked(),
                'buffer_dist'         : self.spn_buf.value(),
            }
            if vec_is_file:
                vec_params['vector_path'] = vec_path
            else:
                if vec_snapshot is None:
                    vec_snapshot = _vector_snapshot(vl, selected_only=sel_only)
                vec_params.update({
                    'vector_path'      : '',
                    'vector_layer_name': '',
                    'vector_subset'    : '',
                    'vector_sel_wkts'  : None,
                    'vector_wkts'      : list(vec_snapshot[0]),
                    'vector_crs_wkt'   : vec_snapshot[1],
                })
            params.update(vec_params)

        if mode == 4:
            params.update({
                'canvas_wkts'    : list(self._canvas_wkts),
                'canvas_crs_wkts': list(self._canvas_crs_wkts),
                'all_touched'    : self.chk_all_touched_cv.isChecked(),
            })

        mode_lbl = {1: 'value range', 2: 'raster mask', 3: 'vector mask',
                    4: 'canvas draw'}
        op       = params['operation']
        desc     = (f"MaskQ {op.replace('_','+')} "
                    f"({mode_lbl[mode]})")

        task = MaskQTask(desc, params)
        self._task = task
        # Pass task explicitly so the lambda holds a strong reference.
        # If we only captured self._task, it could be None by the time
        # the signal fires (e.g. if the user clicks Run again).
        task.taskCompleted.connect(lambda t=task: self._on_done(t, True))
        task.taskTerminated.connect(lambda t=task: self._on_done(t, False))
        task.progressChanged.connect(self._on_progress)

        QgsMessageLog.logMessage(
            f'Starting: {os.path.basename(lyr.source())} '
            f'→ {os.path.basename(out_path)}',
            'MaskQ', Qgis.MessageLevel.Info)

        self._set_busy(True)
        QgsApplication.taskManager().addTask(self._task)

    def _on_histogram_range(self, lo, hi):
        """Called when histogram handles/line are dragged — update spinboxes.

        Range mode emits (lo, hi) with lo < hi.
        Threshold mode emits (val, val) with lo == hi.
        We route to the correct spinbox(es) based on which condition tab is active.
        """
        rule = self._active_rule()
        if rule is None:
            return
        if rule['type'].currentData() == 'threshold':
            # Threshold mode — lo==hi==threshold value
            sthr = rule['spn_thr']
            sthr.blockSignals(True)
            sthr.setValue(lo)
            sthr.blockSignals(False)
        else:
            # Range mode — user-chosen values replace the default range
            rule['min_pristine'] = False
            rule['max_pristine'] = False
            smin, smax = rule['spn_min'], rule['spn_max']
            smin.blockSignals(True)
            smax.blockSignals(True)
            smin.setValue(lo)
            smax.setValue(hi)
            smin.blockSignals(False)
            smax.blockSignals(False)
        self._on_range_change()  # sync condition label and preview

    def _unload_layers_at(self, path):
        """Remove layers at *path* from QGIS (Windows file-lock workaround).

        Saves a descriptor (name, source, kind, provider) of every removed
        layer into self._unloaded_sources so _on_done() can restore them if
        the task fails or is cancelled.
        """
        norm = os.path.normcase(os.path.abspath(path))
        self._unloaded_sources = []
        to_remove = []
        for lid, layer in QgsProject.instance().mapLayers().items():
            if not hasattr(layer, 'source'):
                continue
            try:
                lsrc = _source_path(layer.source())
                if not lsrc:
                    continue
                lsrc = os.path.normcase(os.path.abspath(lsrc))
            except Exception as exc:
                _swallow("panel.py:_unload_layers_at", exc)
                continue
            if lsrc == norm:
                if isinstance(layer, QgsVectorLayer):
                    kind = 'vector'
                elif isinstance(layer, QgsRasterLayer):
                    kind = 'raster'
                else:
                    kind = 'other'
                try:
                    prov = layer.providerType()
                except Exception:
                    prov = ''
                self._unloaded_sources.append(
                    (layer.name(), layer.source(), kind, prov))
                to_remove.append(lid)
        if to_remove:
            QgsProject.instance().removeMapLayers(to_remove)

    def _restore_unloaded_layers(self):
        """Re-create layers removed by _unload_layers_at() after a failed
        or cancelled task, then clear the saved list."""
        for item in getattr(self, '_unloaded_sources', []):
            try:
                lname, lsource, kind, prov = item
                if kind == 'vector':
                    layer = QgsVectorLayer(lsource, lname, prov or 'ogr')
                else:
                    layer = QgsRasterLayer(lsource, lname)
                if layer.isValid():
                    QgsProject.instance().addMapLayer(layer)
            except Exception as exc:
                _swallow("panel.py:_restore_unloaded_layers", exc)
        self._unloaded_sources = []

    def _validate_path(self, path):
        if not path:
            return False, ('No output path set.\n'
                           'Use Browse or tick "Save to temporary file".')
        if not os.path.isabs(path):
            return False, (f'Path must be absolute — got:\n{path}\n\n'
                           'Use the Browse button to pick a folder.')
        ext = os.path.splitext(path)[1].lower()
        if not ext:
            return False, (
                'No file extension — add an extension like .tif\n'
                'GDAL uses the extension to determine the output format.')
        fmt_err = output_format_error(path)
        if fmt_err:
            return False, fmt_err
        d = os.path.dirname(path)
        if not os.path.isdir(d):
            return False, f'Directory does not exist:\n{d}'
        if not os.access(d, os.W_OK):
            return False, f'Directory is not writable:\n{d}'

        # Confirm before silently overwriting an existing file
        if os.path.exists(path):
            from qgis.PyQt.QtWidgets import QMessageBox
            ans = QMessageBox.question(
                self, 'MaskQ — File exists',
                f'Output file already exists:\n{path}\n\nOverwrite it?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                return False, ''

        return True, ''

    def _build_output_name(self, lyr, mode):
        """
        Build a descriptive output filename when no output path is specified.
        Saves next to the input raster, named after the operation AND values used.
        Uses QgsProcessingUtils.generateTempFilename() as fallback so the
        directory is always guaranteed to exist (QGIS native temp system).

        Naming convention:
          {input_stem}_{operation}_{mode}_{condition_values}.tif

        Examples:
          NDVI_masked_range_0.3to0.8.tif       (range mode, min=0.3 max=0.8)
          DEM_clipped_threshold_gt500.tif       (threshold mode, value > 500)
          Sentinel_cropped_vector_boundary.tif  (vector mask, layer name)
          NDVI_masked_range_0.3to0.8_binary.tif (binary output)
        """
        def _clean(s):
            """Remove characters that are illegal in filenames."""
            return re.sub(r'[^\w\-.]', '_', str(s)).strip('_')

        def _fmt_val(v):
            """Format a numeric value compactly for a filename.
            1000.0 → '1000', 0.3 → '0.3', -9999.0 → 'n9999'
            """
            # No decimal point if whole number
            s = f'{v:.6g}'
            # Replace minus with 'n' (minus is illegal on Windows)
            s = s.replace('-', 'n')
            # Replace decimal point with 'p' for clarity
            s = s.replace('.', 'p')
            return s

        # ── Input stem ────────────────────────────────────────────────────────
        src_path = (lyr.dataProvider().dataSourceUri().split('|')[0].strip()
                    if lyr.dataProvider() else lyr.source())
        stem = _clean(os.path.splitext(os.path.basename(src_path))[0])

        # ── Operation ─────────────────────────────────────────────────────────
        op     = self.cmb_operation.currentData() or 'mask'
        op_str = {'mask': 'masked', 'clip': 'clipped',
                  'crop': 'cropped', 'mask_clip': 'clipped'}.get(op, op)

        # ── Mode + condition values ───────────────────────────────────────────
        if mode == 1:
            # Value Range / Threshold — include the actual values in the name
            def _rule_tag(r):
                if r['type'].currentData() == 'threshold':
                    # Threshold mode: DEM_masked_threshold_gt500
                    op_sym = r['cmb_op'].currentText()
                    thr    = r['spn_thr'].value()
                    # Convert operator symbol to a filename-safe word
                    op_word = {
                        '>': 'gt', '≥': 'gte', '>=': 'gte',
                        '<': 'lt', '≤': 'lte', '<=': 'lte',
                        '=': 'eq', '≠': 'neq', '!=': 'neq',
                    }.get(op_sym, 'op')
                    return f'threshold_{op_word}{_fmt_val(thr)}'
                # Range mode: NDVI_masked_range_0p3to0p8
                lo, hi = self._range_values(r)
                min_tag = '' if r['cmb_min_op'].currentText() == '≥' else 'x'
                max_tag = '' if r['cmb_max_op'].currentText() == '≤' else 'x'
                return (f'range_{min_tag}{_fmt_val(lo)}'
                        f'to{_fmt_val(hi)}{max_tag}')

            rows = getattr(self, '_rule_rows', [])
            active = self._active_rule()
            tag = _rule_tag(active) if active is not None else 'range'
            if len(rows) > 1:
                logic = self.cmb_cond_logic.currentData() or 'all'
                mode_str = f'multi_{len(rows)}_{logic}_{tag}'
            else:
                mode_str = tag

        elif mode == 2:
            # Raster mask — include the mask layer name
            ml = self.cmb_mask_lyr.currentLayer()
            if ml:
                mask_stem = _clean(os.path.splitext(
                    os.path.basename(ml.source().split('|')[0]))[0])[:20]
                mode_str = f'raster_{mask_stem}'
            else:
                mode_str = 'raster'

        elif mode == 3:
            # Vector mask — include the vector layer name
            vl = self.cmb_vec.currentLayer()
            if vl:
                vec_stem = _clean(vl.name())[:20]
                mode_str = f'vector_{vec_stem}'
            else:
                mode_str = 'vector'

        elif mode == 4:
            # Canvas Draw — name after the draw method and shape count
            methods = set(self._canvas_methods)
            how = methods.pop() if len(methods) == 1 else 'mixed'
            n = len(self._canvas_wkts)
            mode_str = (f'canvasdraw_{how}'
                        f'{f"_{n}shapes" if n > 1 else ""}')
        else:
            mode_str = 'filter'

        # ── Optional suffixes ─────────────────────────────────────────────────
        inv_str = '_inv'    if self.chk_invert.isChecked()          else ''
        bin_str = '_binary' if self.cmb_out_type.currentData() == 1 else ''

        filename = f'{stem}_{op_str}_{mode_str}{inv_str}{bin_str}.tif'

        # Try to save next to the input raster (like SGTOOLS)
        src_dir = os.path.dirname(os.path.abspath(src_path))
        candidate = os.path.join(src_dir, filename)

        # Check write permission on that directory
        if os.path.isdir(src_dir) and os.access(src_dir, os.W_OK):
            # Avoid overwriting — append _2, _3 etc. if needed
            base, ext = os.path.splitext(candidate)
            counter = 1
            while os.path.exists(candidate):
                counter += 1
                candidate = f'{base}_{counter}{ext}'
            return candidate

        # Fallback: QGIS native temp system — directory always exists
        return QgsProcessingUtils.generateTempFilename(filename)

    def _on_cancel(self):
        if self._task:
            self._task.cancel()

    def _fallback_reenable(self):
        # Safety net: if taskTerminated never fires, re-enable the UI.
        # allTasksFinished fires for ALL tasks — only act if OUR task
        # is still pending (signals never fired for some reason).
        # QgsTask status: 3=Complete, 4=Terminated (task finished either way)
        DONE_STATUSES = (QgsTask.TaskStatus.Complete,
                         QgsTask.TaskStatus.Terminated)
        if self._task is not None and self._task.status() not in DONE_STATUSES:
            self._on_done(self._task, False)

    def _on_progress(self, val):
        self.progress.setValue(int(val))
        self.progress.setFormat(f'{int(val)} %')

    def _on_done(self, task, success):
        self._set_busy(False)
        # Clear self._task (may already be None if user ran again)
        if self._task is task:
            self._task = None

        if not success or task.result_path is None:
            tb  = getattr(task, '_traceback', '')
            exc = task.exception
            try:
                canceled = bool(task.isCanceled())
            except Exception:
                canceled = False
            # A user cancel is not a failure: report it as cancelled, restore
            # any layers unloaded for the overwrite, and skip error logging.
            if exc is None and (canceled or 'isCanceled=True' in tb):
                QgsMessageLog.logMessage(
                    'Task cancelled by user.', 'MaskQ', Qgis.MessageLevel.Info)
                self._bar('Task cancelled — no output was written.',
                          Qgis.MessageLevel.Info, dur=6)
                self._restore_unloaded_layers()
                return
            if exc is not None:
                # Grab last meaningful line from traceback for the bar
                lines = [ln.strip() for ln in tb.splitlines()
                         if ln.strip()
                         and not ln.strip().startswith(
                             ('Traceback', 'File ', '  File '))]
                detail = lines[-1] if lines else str(exc)
                msg    = f'{type(exc).__name__}: {detail}'
            else:
                # No Python exception — silent failure
                if tb:
                    msg = ('Task returned False with no error details.\n'
                           'Check Log Messages › MaskQ — the full '
                           'stack trace has been logged there.')
                else:
                    msg = ('Task failed — no exception captured.\n'
                           'See Log Messages › MaskQ for details.')
            if tb:
                QgsMessageLog.logMessage(
                    f'Full traceback:\n{tb}', 'MaskQ', Qgis.MessageLevel.Critical)
                # Open the Log Messages panel so the user can see the full trace
                try:
                    self.iface.openMessageLog()
                except Exception as exc:
                    _swallow("panel.py:1865", exc)
            self._bar(msg, Qgis.MessageLevel.Critical, dur=12)
            # Restore layers that were unloaded before task launch (Windows lock)
            self._restore_unloaded_layers()
            return

        # ── success ───────────────────────────────────────────────────────────
        s   = task.result_stats
        p   = task.params
        out = task.result_path

        if p.get('load_output', True):
            name = os.path.splitext(os.path.basename(out))[0]
            ol   = QgsRasterLayer(out, name)
            if ol.isValid():
                if s.get('output_type') == 1:
                    col = self.btn_color.color()
                    transparent = QColor(0, 0, 0, 0)
                    ol.setRenderer(QgsPalettedRasterRenderer(
                        ol.dataProvider(), 1, [
                            QgsPalettedRasterRenderer.Class(
                                1, col, '1 — kept'),
                            QgsPalettedRasterRenderer.Class(
                                255, transparent, '255 — masked'),
                        ]))
                QgsProject.instance().addMapLayer(ol)

        # Persist colour + nodata (and whether NoData was automatic)
        QgsSettings().setValue('MaskQ/nodata',
                               self.spn_nodata.value())
        QgsSettings().setValue('MaskQ/nodata_auto',
                               'true' if self._nodata_auto else 'false')
        QgsSettings().setValue('MaskQ/color',
                               self.btn_color.color().name())

        pct = s.get('pct_valid', 0)
        el  = s.get('elapsed', 0)
        self._bar(
            f"Done in {el:.1f}s  ·  "
            f"{s.get('n_valid', 0):,} px kept ({pct:.1f}%)  ·  "
            f"{s.get('cols_out')}×{s.get('rows_out')} px",
            Qgis.MessageLevel.Success, dur=8)
        # Non-fatal warnings from the engine (e.g. input pixels outside the
        # mask raster's coverage that were kept unchanged).
        for warning in getattr(task, 'warnings', []):
            self._bar(warning, Qgis.MessageLevel.Warning, dur=12)
        # Layers unloaded for this overwrite are gone for good after success.
        self._unloaded_sources = []

    # =========================================================================
    # HELPERS
    # =========================================================================

    def _bar(self, text, level=Qgis.MessageLevel.Info, dur=5):
        self.iface.messageBar().pushMessage(
            'MaskQ', text, level=level, duration=dur)

    def _set_busy(self, on):
        self.btn_run.setText('Processing…' if on else 'Run')
        self.btn_run.setEnabled(not on)
        self.btn_cancel.setEnabled(on)
        self.progress.setVisible(on)
        if not on:
            self.progress.setValue(0)

    def has_active_task(self):
        return self._task is not None

    def cleanup(self):
        """Called by plugin.unload() — stop threads, disconnect signals, remove preview.

        allTasksFinished is a global QGIS signal. Disconnecting it here prevents
        Qt from calling _fallback_reenable on a destroyed panel after reload.
        """
        # Disconnect global signal first — before any partial destruction
        try:
            QgsApplication.taskManager().allTasksFinished.disconnect(
                self._fallback_reenable)
        except (TypeError, RuntimeError):
            pass
        # Cancel any running task
        if self._task is not None:
            try:
                self._task.cancel()
            except Exception as exc:
                _swallow("panel.py:1949", exc)
            self._task = None
        # Stop any running batch and close its dialog (cancel + wait for
        # every job to account before the panel/runner objects die).
        dlg = getattr(self, '_batch_dialog', None)
        if dlg is not None and not sip_is_deleted(dlg):
            try:
                dlg.shutdown_and_close()
            except Exception as exc:
                _swallow("panel.py:cleanup(batch dialog)", exc)
        self._batch_dialog = None
        # Stop all background workers.  Unload waits for running GDAL/OGR
        # calls (terminating as a last resort) before the panel is destroyed.
        self._stop_stats(block=True)
        self._stop_mask_info(block=True)
        self._stop_vec_count(block=True)
        if self._prev_timer is not None:
            self._prev_timer.stop()
        self._stop_preview_worker(block=True)
        self._drain_workers()
        self._unbind_vec_layer()
        self._destroy_preview()
        self._deactivate_draw_tool()
        for band in getattr(self, '_canvas_bands', []):
            band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        self._canvas_bands = []

    def changeEvent(self, event):
        """Re-apply the stylesheet when the system palette changes.
        Qt evaluates palette() expressions in QSS only at application time,
        not dynamically. Re-applying on PaletteChange ensures the panel
        updates correctly when the user switches QGIS between light and dark.
        """
        from qgis.PyQt.QtCore import QEvent
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange:
            inner = self.findChild(QWidget, 'MQPanel')
            if inner:
                inner.setStyleSheet(_STYLE)

    def closeEvent(self, event):
        # Closing the dock with X only hides it; the panel stays reusable and
        # cleanup() runs on plugin unload.  Do not cancel a running task via
        # the window X (matches the toolbar toggle guard).
        if self.has_active_task():
            event.ignore()
            self._bar('A task is running — please wait or click Cancel.',
                      Qgis.MessageLevel.Warning, dur=4)
            return
        super().closeEvent(event)

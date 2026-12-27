# -*- coding: utf-8 -*-
"""
task.py  —  Background computation task.

This file is the computation engine. It knows nothing about Qt widgets,
the QGIS panel, or the histogram. It only reads a params dict and writes
a GeoTIFF. All four mask modes live here as separate methods.

─────────────────────────────────────────────────────────────────────────────
HOW TO ADD A NEW MASK MODE
─────────────────────────────────────────────────────────────────────────────
A "mask mode" is any method that decides which pixels to keep.
It receives the raster dimensions and returns a bool numpy array
(True = keep that pixel, False = mask it to NoData).

Step 1 — Write the builder method in this file:

    def _mymode_mask(self, p, W, H, gt, prj):
        \"\"\"
        p   = params dict (everything the panel sent)
        W,H = raster width, height in pixels
        gt  = GDAL GeoTransform tuple  (origin, pixel size)
        prj = WKT projection string

        Return: np.ndarray of shape (H, W), dtype bool
                True  = pixel is kept
                False = pixel becomes NoData
                None  = something went wrong (set self.exception first)
        \"\"\"
        keep = np.ones((H, W), dtype=bool)   # example: keep everything
        # ... your logic here ...
        return keep

Step 2 — Register it in _execute() (one new elif, that's all):

    elif mode == 5:
        keep = self._mymode_mask(p, W, H, gt, prj)

Step 3 — Add a UI page in panel.py:
    • New tab button in _build_method_card()
    • New page widget in _build_mymode_page()
    • New params block in _on_run() under "if mode == 5:"

Step 4 — Add a Processing algorithm in provider.py:
    • New class AlgoMyMode(_MQAlgoBase)
    • Register it in MaskQProvider.loadAlgorithms()

─────────────────────────────────────────────────────────────────────────────
HOW TO ADD A NEW OUTPUT FORMAT
─────────────────────────────────────────────────────────────────────────────
Add one entry to EXT_DRIVER below. The panel's file filter picker and the
task's format-conversion path both read from this dict automatically.
No other changes needed.

─────────────────────────────────────────────────────────────────────────────
WHY gdal.UseExceptions() IS NOT CALLED HERE
─────────────────────────────────────────────────────────────────────────────
Inside QgsTask.run(), GDAL C++ exceptions bypass Python's try/except.
They go straight to the C++ QgsTask wrapper, which marks the task as
terminated and fires taskTerminated with exception=None — a silent failure
with no traceback. We avoid this by checking every GDAL return value
explicitly (if ds is None: ...) instead of relying on exceptions.
"""
import os, re, time, datetime, tempfile, math, json
import numpy as np
from osgeo import gdal, ogr, osr
from qgis.core import QgsTask, QgsMessageLog, Qgis

# ── module-level constants ────────────────────────────────────────────────────

# Maps file extension → GDAL driver name.
# Used by: panel.py (file filter), task.py (format conversion).
# To support a new format: add one line here.
EXT_DRIVER = {
    '.tif':  'GTiff',  '.tiff': 'GTiff',
    '.jp2':  'JP2OpenJPEG',
    '.img':  'HFA',
    '.bil':  'ENVI',   '.bip':  'ENVI',  '.bsq': 'ENVI',
    '.nc':   'netCDF',
    '.gpkg': 'GPKG',
    '.sdat': 'SAGA',
    '.asc':  'AAIGrid',
}

_CAT    = 'MaskQ'   # Log Messages tab name

_STRIP  = 512              # Rows read per loop iteration.
                           # Keeps memory use bounded for very large rasters.

_BIN_ND = 255              # NoData value for binary (Byte) output.
                           # 1 = kept pixel, 255 = masked pixel.

# GTiff creation options applied to every output file.
# LZW compression + tiling makes files smaller and faster to display in QGIS.
_GTIFF = [
    'COMPRESS=LZW',
    'BLOCKXSIZE=512', 'BLOCKYSIZE=512',
    'TILED=YES',
    'BIGTIFF=IF_SAFER',   # auto-switch to BigTIFF if file would exceed 4 GB
]

# Maps GDAL data type integer → (numpy dtype, min valid value, max valid value).
# Used to decide whether the user's chosen NoData value fits in the output dtype.
_DTYPES = {
    gdal.GDT_Byte:    (np.uint8,    0,            255),
    gdal.GDT_UInt16:  (np.uint16,   0,            65535),
    gdal.GDT_Int16:   (np.int16,   -32768,        32767),
    gdal.GDT_UInt32:  (np.uint32,   0,            4294967295),
    gdal.GDT_Int32:   (np.int32,   -2147483648,   2147483647),
    gdal.GDT_Float32: (np.float32, -3.4e38,       3.4e38),
    gdal.GDT_Float64: (np.float64, -1.8e308,      1.8e308),
}


# ── module-level helper functions ─────────────────────────────────────────────

def _swallow(where, exc):
    """Log an error that is deliberately not raised (teardown / cosmetic)."""
    QgsMessageLog.logMessage(
        f'Suppressed error at {where}: {exc}', 'MaskQ', Qgis.MessageLevel.Warning)


def _is_nan(value):
    """True if *value* is a NaN number (None and non-numbers give False)."""
    try:
        return math.isnan(float(value))
    except (TypeError, ValueError):
        return False


def _is_nodata(array, nodata):
    """Bool array: True where *array* holds missing data.

    A pixel is NoData when it equals the band's NoData value, or when it is
    NaN.  NaN counts as missing whether the band's NoData tag is NaN or not:
    NaN is never a real measurement, and writing it into an output whose
    NoData tag is some other number would turn missing data into valid data.
    """
    arr = np.asarray(array)
    if np.issubdtype(arr.dtype, np.floating):
        missing = np.isnan(arr)
    else:
        missing = np.zeros(arr.shape, dtype=bool)
    if nodata is not None and not _is_nan(nodata):
        missing = missing | (arr == float(nodata))
    return missing


def _cmp(array, op, value):
    """Apply a comparison operator to a numpy array.
    Returns a bool array: True where the condition holds.
    Supports both ASCII (>=) and unicode (≥) operators.

    NaN is NoData, not a value: a NaN pixel never satisfies a comparison,
    even '≠'.  If *value* itself is NaN, only '=' (matches NaN pixels) and
    '≠' (matches every non-NaN pixel) are meaningful; other operators match
    nothing.
    """
    arr    = np.asarray(array)
    finite = (~np.isnan(arr)
              if np.issubdtype(arr.dtype, np.floating) else None)
    if _is_nan(value):
        if finite is None:
            return np.zeros(arr.shape, dtype=bool)
        if op in ('≠', '!='):
            return finite.copy()
        if op == '=':
            return ~finite
        return np.zeros(arr.shape, dtype=bool)
    result = {
        '=':  arr == value,  '≠': arr != value,  '!=': arr != value,
        '>':  arr >  value,  '≥': arr >= value,  '>=': arr >= value,
        '<':  arr <  value,  '≤': arr <= value,  '<=': arr <= value,
    }.get(op, arr == value)
    if finite is not None:
        # np.nan != x is True; a NoData pixel must not satisfy '≠' either.
        result = result & finite
    return result


# ── Raster mask conditions (shared with the live preview) ─────────────────────

_MASK_CONDITIONS = ('compare', 'values', 'bits')
_MASK_BIT_LOGIC = ('all', 'any')
_BIT_OPS = ('set', 'clear', '=', '≠', '>', '≥', '<', '≤')
_BIT_OP_ALIASES = {
    'set': 'set', 'is set': 'set',
    'clear': 'clear', 'is clear': 'clear',
    '=': '=', '==': '=',
    '≠': '≠', '!=': '≠', '<>': '≠',
    '>': '>', '≥': '≥', '>=': '≥',
    '<': '<', '≤': '≤', '<=': '≤',
}


def parse_mask_values(text):
    """Parse raster-mask values/ranges like ``1, 3..7; 10``.

    Returns a list of inclusive ``(low, high)`` float pairs.  Numbers may be
    separated by commas, semicolons or newlines; ``a..b`` is an inclusive
    range.  Raises :class:`ValueError` with a user-readable message.
    """
    raw = (text or '').strip()
    if not raw:
        raise ValueError('Enter at least one value or range, e.g. 1, 3..7.')
    intervals = []
    for token in re.split(r'[;,\n]+', raw):
        tok = token.strip()
        if not tok:
            continue
        if '..' in tok:
            parts = tok.split('..')
            if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
                raise ValueError(
                    f'Invalid range "{tok}" — use a..b, e.g. 3..7.')
            try:
                lo = float(parts[0].strip())
                hi = float(parts[1].strip())
            except ValueError:
                raise ValueError(
                    f'Invalid range "{tok}" — use numbers like 3..7.')
            if not (math.isfinite(lo) and math.isfinite(hi)):
                raise ValueError(
                    f'Invalid range "{tok}" — values must be finite.')
            if lo > hi:
                raise ValueError(
                    f'Range start is greater than end: "{tok}".')
            intervals.append((lo, hi))
        else:
            try:
                v = float(tok)
            except ValueError:
                raise ValueError(
                    f'Invalid value "{tok}" — use numbers or a..b ranges.')
            if not math.isfinite(v):
                raise ValueError(
                    f'Invalid value "{tok}" — values must be finite.')
            intervals.append((v, v))
    if not intervals:
        raise ValueError('Enter at least one value or range, e.g. 1, 3..7.')
    return intervals


def matches_mask_values(array, intervals):
    """Bool array: True where *array* falls in any inclusive (lo, hi) pair.

    NaN values never match.  An empty interval list matches nothing.
    """
    arr = np.asarray(array, dtype=np.float64)
    out = np.zeros(arr.shape, dtype=bool)
    for lo, hi in intervals or ():
        out |= (arr >= float(lo)) & (arr <= float(hi))
    return out


def parse_mask_bit_rules(text):
    """Parse QA bit rules like ``0-1 = 2; 5 set``.

    Returns a list of ``(start_bit, end_bit, op, value)`` tuples.  Bits are
    0..31 (0 = LSB) with ``end_bit >= start_bit``; *op* is one of
    ``set``, ``clear``, ``=``, ``≠``, ``>``, ``≥``, ``<``, ``≤``; *value* is
    an integer for comparison operators and ``None`` for set/clear.
    Raises :class:`ValueError` with a user-readable message.
    """
    raw = (text or '').strip()
    if not raw:
        raise ValueError('Add at least one bit rule, e.g. "0-1 = 2; 5 set".')
    rule_re = re.compile(
        r'^\s*(\d+)(?:\s*-\s*(\d+))?\s+'
        r'(is\s+set|is\s+clear|set|clear|==|=|!=|<>|≠|>=|≥|<=|≤|>|<)'
        r'(?:\s+([+-]?\d+))?\s*$', re.IGNORECASE)
    rules = []
    for part in re.split(r'[;\n]+', raw):
        entry = part.strip()
        if not entry:
            continue
        m = rule_re.match(entry)
        if not m:
            raise ValueError(
                f'Invalid bit rule "{entry}" — use e.g. "0-1 = 2", "5 set" '
                'or "3 clear".')
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) is not None else start
        if start > 31 or end > 31:
            raise ValueError(
                f'Bit indices must be between 0 and 31: "{entry}".')
        if end < start:
            raise ValueError(f'End bit must be ≥ start bit: "{entry}".')
        op_txt = re.sub(r'\s+', ' ', m.group(3).strip().lower())
        op = _BIT_OP_ALIASES.get(op_txt)
        if op is None:
            raise ValueError(f'Unknown bit operator in "{entry}".')
        val_txt = m.group(4)
        if op in ('set', 'clear'):
            if val_txt is not None:
                raise ValueError(
                    f'"{op}" does not take a value: "{entry}".')
            value = None
        else:
            if val_txt is None:
                raise ValueError(
                    f'Operator "{op}" needs an integer value: "{entry}".')
            value = int(val_txt)
            if not (0 <= value <= 0xFFFFFFFF):
                raise ValueError(
                    f'Bit comparison value must be between 0 and '
                    f'{0xFFFFFFFF}: "{entry}".')
        rules.append((start, end, op, value))
    if not rules:
        raise ValueError('Add at least one bit rule, e.g. "0-1 = 2; 5 set".')
    return rules


def format_mask_bit_rules(rules):
    """Canonical string for parsed bit rules, e.g. ``0-1 = 2; 5 set``."""
    parts = []
    for start, end, op, value in rules or ():
        bits = (str(int(start)) if int(start) == int(end)
                else f'{int(start)}-{int(end)}')
        if op in ('set', 'clear'):
            parts.append(f'{bits} {op}')
        else:
            parts.append(f'{bits} {op} {int(value)}')
    return '; '.join(parts)


def matches_mask_bit_rules(array, rules, logic='all'):
    """Bool array: True where the QA bit rules match *array*.

    Each rule extracts ``field = (value >> start) & ((1 << width) - 1)`` and
    tests it with its operator: ``set`` = field != 0, ``clear`` = field == 0,
    otherwise the comparison against the rule's integer value.  Non-integer
    and negative pixel values never match (under either AND or OR logic).
    """
    rule_list = list(rules or ())
    if not rule_list:
        raise ValueError('No bit rules given.')
    if logic not in _MASK_BIT_LOGIC:
        raise ValueError(f'Unknown bit rule logic: {logic!r}')
    arr = np.asarray(array, dtype=np.float64)
    finite = np.isfinite(arr)
    # Float64 represents integers exactly up to 2**53; bit extraction only
    # makes sense for non-negative whole numbers.
    valid = finite & (arr >= 0) & (arr == np.floor(arr)) & \
        (arr <= 9007199254740992.0)
    ints = np.where(valid, arr, 0.0).astype(np.int64)
    result = np.zeros(arr.shape, dtype=bool) if logic == 'any' else None
    for start, end, op, value in rule_list:
        width = int(end) - int(start) + 1
        field = (ints >> int(start)) & ((1 << width) - 1)
        if op == 'set':
            m = field != 0
        elif op == 'clear':
            m = field == 0
        else:
            v = int(value)
            if op == '=':
                m = field == v
            elif op == '≠':
                m = field != v
            elif op == '>':
                m = field > v
            elif op == '≥':
                m = field >= v
            elif op == '<':
                m = field < v
            elif op == '≤':
                m = field <= v
            else:
                raise ValueError(f'Unknown bit operator: {op!r}')
        m = m & valid
        if logic == 'any':
            result |= m
        else:
            result = m if result is None else (result & m)
    return result


# ── Multi-band value-range conditions (shared with Processing and preview) ────

_COND_LOGIC = ('all', 'any')
_RANGE_MIN_OPS = ('≥', '>')
_RANGE_MAX_OPS = ('≤', '<')
_THRESHOLD_OPS = ('>', '≥', '<', '≤', '=', '≠')
_OP_ALIASES = {'>=': '≥', '<=': '≤', '!=': '≠', '<>': '≠', '==': '='}


def parse_conditions_json(text):
    """Parse the Processing ``CONDITIONS`` JSON string.

    Returns ``None`` for blank input, otherwise the raw list of rule dicts
    (a single dict is accepted as a one-rule list).  Raises
    :class:`ValueError` with a user-readable message on malformed JSON.
    """
    raw = (text or '').strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'Invalid JSON: {exc}')
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not data:
        raise ValueError('Expected a JSON list of rule objects, e.g. '
                         '[{"band": 1, "type": "range", "v_min": 0, '
                         '"v_max": 1}].')
    for i, rule in enumerate(data, 1):
        if not isinstance(rule, dict):
            raise ValueError(f'Rule {i} must be a JSON object.')
    return data


def normalize_conditions(p, nb=None):
    """Return ``(rules, logic)`` for a value-range mask.

    ``p['conditions']`` (a list of rule dicts) is used when present; otherwise
    the legacy flat params (``ref_band``, ``condition_type``, ``v_min``, ...)
    define a single rule.  Each returned rule is a complete dict with keys
    ``band`` (1-based), ``type`` (``'range'`` / ``'threshold'``), ``min_op``,
    ``v_min``, ``max_op``, ``v_max``, ``operator`` and ``threshold``.  When
    *nb* is given, band numbers are clamped to ``1..nb``.  Raises
    :class:`ValueError` on malformed input.
    """
    raw = p.get('conditions')
    if raw is None:
        ctype = p.get('condition_type', 0)
        if ctype in (0, 'range', 'Range'):
            ctype = 'range'
        elif ctype in (1, 'threshold', 'Threshold'):
            ctype = 'threshold'
        else:
            raise ValueError(
                f'Unknown condition type {ctype!r} (use 0/Range or '
                '1/Threshold).')
        raw = [{
            'band': p.get('ref_band', 1),
            'type': ctype,
            'min_op': p.get('min_op', '≥'),
            'v_min': p.get('v_min', 0.0),
            'max_op': p.get('max_op', '≤'),
            'v_max': p.get('v_max', 1.0),
            'operator': p.get('operator', '>'),
            'threshold': p.get('threshold', 0.0),
        }]
    elif isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError('At least one condition rule is required.')

    logic = str(p.get('condition_logic', 'all') or 'all').strip().lower()
    if logic not in _COND_LOGIC:
        raise ValueError(
            f'Unknown condition logic {logic!r} (use "all" or "any").')

    rules = []
    for i, r in enumerate(raw, 1):
        if not isinstance(r, dict):
            raise ValueError(f'Rule {i}: condition rule must be an object.')
        try:
            band = int(r.get('band', 1))
        except (TypeError, ValueError):
            raise ValueError(f'Rule {i}: band must be an integer.')
        if nb is not None:
            band = max(1, min(band, int(nb)))
        elif band < 1:
            raise ValueError(f'Rule {i}: band must be ≥ 1.')
        rtype = r.get('type', 'range')
        if rtype in (0, 'range', 'Range'):
            rtype = 'range'
        elif rtype in (1, 'threshold', 'Threshold'):
            rtype = 'threshold'
        else:
            raise ValueError(
                f'Rule {i}: unknown type {rtype!r} (use "range" or '
                '"threshold").')

        def _op(value, allowed, what, default):
            text = default if value is None else str(value).strip()
            text = _OP_ALIASES.get(text, text)
            if text not in allowed:
                raise ValueError(
                    f'Rule {i}: invalid {what} operator {value!r}.')
            return text

        def _num(value, what, default):
            if value is None:
                value = default
            try:
                v = float(value)
            except (TypeError, ValueError):
                raise ValueError(f'Rule {i}: {what} must be a number.')
            if not math.isfinite(v):
                raise ValueError(f'Rule {i}: {what} must be finite.')
            return v

        rule = {'band': band, 'type': rtype}
        if rtype == 'range':
            rule.update({
                'min_op': _op(r.get('min_op'), _RANGE_MIN_OPS, 'Min', '≥'),
                'v_min' : _num(r.get('v_min'), 'v_min', 0.0),
                'max_op': _op(r.get('max_op'), _RANGE_MAX_OPS, 'Max', '≤'),
                'v_max' : _num(r.get('v_max'), 'v_max', 1.0),
                'operator': '>',
                'threshold': 0.0,
            })
        else:
            rule.update({
                'min_op'  : '≥',
                'v_min'   : 0.0,
                'max_op'  : '≤',
                'v_max'   : 0.0,
                'operator': _op(r.get('operator'), _THRESHOLD_OPS,
                                'comparison', '>'),
                'threshold': _num(r.get('threshold'), 'threshold', 0.0),
            })
        rules.append(rule)
    return rules, logic


def rule_mask(array, rule):
    """Bool array: True where *array* (the rule's band values) matches *rule*.

    *rule* is a normalized rule dict from :func:`normalize_conditions`.
    """
    if rule['type'] == 'threshold':
        return _cmp(array, rule['operator'], rule['threshold'])
    return (_cmp(array, rule['min_op'], rule['v_min']) &
            _cmp(array, rule['max_op'], rule['v_max']))


def referenced_bands(rules):
    """Sorted list of 1-based band numbers referenced by *rules*."""
    return sorted({int(r['band']) for r in rules or ()})


def combine_rule_masks(masks, logic='all'):
    """Combine a sequence of bool arrays with AND ('all') or OR ('any')."""
    result = None
    for m in masks:
        if result is None:
            result = np.array(m, dtype=bool, copy=True)
        elif logic == 'any':
            result |= m
        else:
            result &= m
    if result is None:
        raise ValueError('No condition rules given.')
    return result


def _out_dtype(input_gdt, nodata_value, preserve):
    """Choose the output GDAL data type and numpy dtype.

    If preserve=True and the NoData value fits in the input dtype,
    keep the same type (no unnecessary precision loss).
    Otherwise fall back to Float32 (safe for any value).
    """
    if not preserve:
        return gdal.GDT_Float32, np.float32
    info = _DTYPES.get(input_gdt)
    if not info:
        return gdal.GDT_Float32, np.float32
    npt, lo, hi = info
    try:
        if _is_nan(nodata_value):
            # NaN NoData fits only in a floating-point output.  Float32 and
            # Float64 keep their precision; integer inputs become Float32.
            if input_gdt in (gdal.GDT_Float32, gdal.GDT_Float64):
                return input_gdt, npt
            return gdal.GDT_Float32, np.float32
        nd = float(nodata_value)
        fits = lo <= nd <= hi
        # Integer types need the NoData to be a whole number too
        if input_gdt not in (gdal.GDT_Float32, gdal.GDT_Float64):
            fits = fits and (nd == int(nd))
        return (input_gdt, npt) if fits else (gdal.GDT_Float32, np.float32)
    except Exception:
        return gdal.GDT_Float32, np.float32


# GDAL data type integer → the short name used in the panel's info bar.
_GDAL_TYPE_NAMES = {
    gdal.GDT_Byte:    'Byte',
    gdal.GDT_UInt16:  'UInt16',
    gdal.GDT_Int16:   'Int16',
    gdal.GDT_UInt32:  'UInt32',
    gdal.GDT_Int32:   'Int32',
    gdal.GDT_Float32: 'Float32',
    gdal.GDT_Float64: 'Float64',
}

# Default output NoData value per data type.  Each value fits in its type so
# that "Preserve input dtype" keeps the input type instead of silently
# falling back to Float32 (which -9999 would force for Byte/UInt16/UInt32).
_DEFAULT_NODATA = {
    'Byte':   255.0,
    'UInt16': 65535.0,
    'Int16':  -32768.0,
    'UInt32': 4294967295.0,
}
_DEFAULT_NODATA_FALLBACK = -9999.0


def default_nodata(input_gdt):
    """Default output NoData value for a GDAL type (int) or type name (str)."""
    if isinstance(input_gdt, str):
        name = input_gdt
    else:
        name = _GDAL_TYPE_NAMES.get(input_gdt, '')
    return _DEFAULT_NODATA.get(name, _DEFAULT_NODATA_FALLBACK)


def output_format_error(output_path):
    """Return an error message if *output_path* has an unsupported extension.

    VRT is a read-only virtual format and must not be silently replaced by a
    GeoTIFF with a .vrt name; unknown extensions are rejected instead of
    falling back to GeoTIFF as well.  Empty extensions return '' (the caller
    decides the default format).
    """
    ext = os.path.splitext(output_path or '')[1].lower()
    if not ext:
        return ''
    if ext == '.vrt':
        return ('VRT output is not supported.\n'
                'VRT is a virtual metadata format, not a writable raster. '
                'Choose .tif or another supported format.')
    if ext not in EXT_DRIVER:
        supported = ', '.join(sorted(EXT_DRIVER))
        return (f'Unsupported output format "{ext}".\n'
                f'Supported formats: {supported}.')
    return ''


def output_driver(params):
    """GDAL driver name for a task's output.

    Uses the explicit 'output_format' when given, else derives it from the
    output path's extension, defaulting to GTiff.
    """
    fmt = (params.get('output_format') or '').strip()
    if fmt:
        return fmt
    ext = os.path.splitext(params.get('output_path') or '')[1].lower()
    return EXT_DRIVER.get(ext, 'GTiff')


def _same_file(a, b):
    """True if two paths refer to the same file on disk (follows symlinks)."""
    if os.path.exists(a) and os.path.exists(b):
        return os.path.samefile(a, b)
    return os.path.normcase(os.path.realpath(a)) == \
        os.path.normcase(os.path.realpath(b))


def _source_path(value):
    """File path part of a layer source, without QGIS URI extras
    (|layername=, |subset=, ...)."""
    return (value or '').split('|', 1)[0].strip()


def _vector_source_parts(value):
    """Split a QGIS vector layer source into (file_path, layer_name, subset).

    QGIS appends OGR URI extras to the file path, e.g.
    ``data.gpkg|layername=roads|subset="class" = 1``.  OGR itself does not
    understand that QGIS URI syntax, so the task must pull out the layer
    name and definition query before opening the file.
    """
    raw = value or ''
    parts = raw.split('|')
    path = parts[0].strip()
    layer_name = ''
    subset = ''
    for part in parts[1:]:
        low = part.lower()
        if low.startswith('layername='):
            layer_name = part.split('=', 1)[1].strip()
        elif low.startswith('subset='):
            subset = part.split('=', 1)[1].strip()
    return path, layer_name, subset


def vector_source_is_file(value):
    """True if a QGIS vector layer source refers to an existing local file.

    Non-file providers (scratch/memory, virtual, database connections) are
    not backed by a local file path OGR can open; callers snapshot their
    geometries instead.  Also handles QGIS URI extras (``|layername=...``).
    """
    path, _layer_name, _subset = _vector_source_parts(value)
    if not path:
        return False
    try:
        return os.path.isfile(path) or os.path.isfile(os.path.abspath(path))
    except Exception:
        return False
    

def output_conflict(out_path, input_path='', mask_path='', vector_path=''):
    """Return an error message if *out_path* is one of the source files,
    otherwise ''.

    Shared by the engine (all routes: GUI, Processing, Model Builder,
    console) and by the panel, which checks before it unloads layers.
    """
    out_abs = os.path.abspath(out_path.strip()) \
        if out_path and out_path.strip() else ''
    if not out_abs:
        return ''
    for role, src in (('input raster', input_path),
                      ('mask raster',  mask_path),
                      ('vector mask',  vector_path)):
        src_clean = _source_path(src)
        if src_clean and _same_file(out_abs, os.path.abspath(src_clean)):
            return (f'Output path is the same as the {role}:\n{out_abs}\n\n'
                    'Choose a different output file to avoid destroying '
                    'your data.')
    return ''


def _same_crs(wkt_a, wkt_b):
    """Semantic CRS comparison. A missing or invalid CRS never counts as
    equal to anything — callers then reproject/warp instead of guessing."""
    sa = _wkt_to_srs(wkt_a)
    sb = _wkt_to_srs(wkt_b)
    if sa is None or sb is None:
        return False
    try:
        return bool(sa.IsSame(sb))
    except Exception:
        return False


def _wkt_to_srs(wkt):
    """Parse a WKT string into an osr.SpatialReference.
    Returns None if the string is empty or invalid.
    Sets axis mapping to traditional GIS order (lon, lat) which is
    required for GDAL geometry operations on geographic CRS.
    """
    if not wkt:
        return None
    srs = osr.SpatialReference()
    try:
        if srs.ImportFromWkt(wkt) != 0:
            return None
    except Exception:
        return None
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


# Extra files each driver may write next to the output.  They are removed
# together with a partial output so no orphaned sidecars are left behind.
# Placeholders: {path} = full output path, {stem} = path without extension.
_OUTPUT_SIDECARS = {
    'GTiff':       ('{path}.aux.xml', '{path}.ovr'),
    'ENVI':        ('{stem}.hdr', '{path}.hdr', '{path}.aux.xml'),
    'AAIGrid':     ('{stem}.prj', '{path}.prj', '{path}.aux.xml'),
    'SAGA':        ('{stem}.sgrd', '{stem}.prj', '{path}.aux.xml'),
    'HFA':         ('{path}.aux.xml',),
    'JP2OpenJPEG': ('{path}.aux.xml',),
    'netCDF':      ('{path}.aux.xml',),
    'GPKG':        ('{path}.aux.xml',),
}


def _remove_output_files(path, fmt):
    """Delete an output raster and the known sidecar files of its format.

    Used to remove partial outputs after a cancel or failure.  Only the
    given path and that format's own sidecars are touched.
    """
    if not path:
        return
    stem    = os.path.splitext(path)[0]
    victims = [path]
    for tpl in _OUTPUT_SIDECARS.get(fmt, ('{path}.aux.xml',)):
        victim = tpl.format(path=path, stem=stem)
        if victim not in victims:
            victims.append(victim)
    for victim in victims:
        try:
            if os.path.exists(victim):
                os.remove(victim)
        except Exception as exc:
            _swallow("task.py:_remove_output_files", exc)


# ── feature-layer preparation (shared by engine and live preview) ─────────────

def prepare_vector_layer(p, dst_srs):
    """Build an in-memory OGR layer of vector-mask polygons in *dst_srs*.

    Handles file-based layers (OGR layer name + definition query) and
    non-file snapshot layers (``vector_wkts`` / ``vector_crs_wkt``),
    "selected features only" (``vector_sel_wkts``), optional buffer
    (``buffer_dist``) and reprojection from the layer CRS to *dst_srs*.

    Returns ``(out_mem, out_lyr, n_ok)``.  Raises :class:`ValueError` with a
    user-readable message when nothing usable can be produced.
    """
    if dst_srs is None:
        raise ValueError(
            'Input raster has no valid CRS. '
            'Assign a CRS to it in QGIS before using vector mask.')
    snapshot_wkts = p.get('vector_wkts')
    is_snapshot = snapshot_wkts is not None
    sel_wkts = p.get('vector_sel_wkts')
    uri_lname = ''
    uri_subset = ''

    if is_snapshot:
        # Non-file vector layers are snapshotted on the UI thread and
        # passed as WKT + CRS.  The snapshot already honours the layer's
        # definition query and selection, so neither OGR attribute
        # filtering nor ``vector_sel_wkts`` applies here.
        if isinstance(snapshot_wkts, str):
            snapshot_wkts = [snapshot_wkts]
        try:
            snapshot_wkts = list(snapshot_wkts)
        except TypeError:
            snapshot_wkts = []
        if not snapshot_wkts:
            raise ValueError(
                'Vector layer snapshot is empty — no features to '
                'rasterise.\nThe layer may have a definition query or '
                'selection that matches no features.')
        snap_wkt = (p.get('vector_crs_wkt') or '').strip()
        src_srs = _wkt_to_srs(snap_wkt)
        if src_srs is None:
            raise ValueError(
                'Vector layer has no valid CRS. '
                'Assign a CRS to it in QGIS before using vector mask.')
        ds_v = ogr.GetDriverByName('Memory').CreateDataSource('snap')
        lyr = ds_v.CreateLayer('snap', srs=src_srs,
                               geom_type=ogr.wkbPolygon)
        if lyr is None:
            raise ValueError(
                'Cannot create in-memory layer for vector snapshot.')
        n_snap = 0
        for wkt in snapshot_wkts:
            try:
                g = ogr.CreateGeometryFromWkt(str(wkt))
            except Exception:
                g = None
            if g is None:
                continue
            nf = ogr.Feature(lyr.GetLayerDefn())
            nf.SetGeometry(g)
            if lyr.CreateFeature(nf) == 0:
                n_snap += 1
        if n_snap == 0:
            raise ValueError(
                'Vector layer snapshot contains no usable geometries.')
        src_srs = lyr.GetSpatialRef()
        sel_wkts = None
        QgsMessageLog.logMessage(
            f'Using {n_snap} snapshot feature geometries',
            _CAT, Qgis.MessageLevel.Info)
    else:
        vpath, uri_lname, uri_subset = _vector_source_parts(
            p.get('vector_path', ''))
        if vpath:
            vpath = os.path.abspath(vpath)
        if not vpath or not os.path.exists(vpath):
            raise ValueError(f'Vector file not found:\n{vpath}')

        # "Selected features only" with nothing selected must block the run,
        # not silently fall back to rasterising every feature in the layer.
        if p.get('vector_selected_only') and not sel_wkts:
            raise ValueError(
                '"Selected features only" is ticked but the vector layer has '
                'no selected features.\nSelect at least one feature, or '
                'untick "Selected features only".')

        ds_v = ogr.Open(vpath, 0)   # 0 = read-only
        if ds_v is None:
            raise ValueError(f'Cannot open vector:\n{vpath}')

        # Get the right layer — prefer the OGR layer name embedded in the
        # source URI (authoritative, e.g. for multi-layer GeoPackages), then
        # the explicit parameter, else layer 0.
        lname = p.get('vector_layer_name', '').strip()
        lyr   = ds_v.GetLayerByName(uri_lname) if uri_lname else None
        if lyr is None and lname and lname != uri_lname:
            lyr = ds_v.GetLayerByName(lname)
        if lyr is None:
            lyr = ds_v.GetLayer(0)
        if lyr is None:
            raise ValueError('No usable layer in vector file.')

        src_srs = lyr.GetSpatialRef()

    # ── Apply QGIS definition query ───────────────────────────────────────
    # When a QGIS layer has a definition query (e.g. set via Layer Properties
    # or loaded with a |subset=... URI), that WHERE clause is stored in
    # vl.subsetString(). OGR ignores it when opening the file — we must
    # apply it manually via SetAttributeFilter() so only filtered features
    # are rasterised, not the full shapefile.
    subset = p.get('vector_subset', '').strip() or uri_subset
    if subset and not is_snapshot:
        if lyr.SetAttributeFilter(subset) != 0:
            raise ValueError(
                f'Could not apply definition query:\n{subset}\n\n'
                'The expression may use QGIS syntax that OGR does not support.\n'
                'Alternative: select the features manually in QGIS and tick '
                '"Selected features only" in the plugin.')
        QgsMessageLog.logMessage(
            f'Applied definition query: {subset}', _CAT, Qgis.MessageLevel.Info)

    # ── Apply selected features ───────────────────────────────────────────
    # Geometries are passed as WKT strings (not QGIS FIDs) because QGIS
    # feature IDs and OGR feature IDs are not guaranteed to match,
    # especially for filtered or reprojected layers.
    if sel_wkts and not is_snapshot:
        mem  = ogr.GetDriverByName('Memory').CreateDataSource('sel')
        mlyr = mem.CreateLayer('sel', srs=src_srs, geom_type=ogr.wkbPolygon)
        for wkt in sel_wkts:
            g = ogr.CreateGeometryFromWkt(wkt)
            if g:
                nf = ogr.Feature(mlyr.GetLayerDefn())
                nf.SetGeometry(g)
                mlyr.CreateFeature(nf)
        lyr     = mlyr
        ds_v    = mem
        src_srs = lyr.GetSpatialRef()
        QgsMessageLog.logMessage(
            f'Using {len(sel_wkts)} selected feature geometries',
            _CAT, Qgis.MessageLevel.Info)

    # ── Apply buffer ──────────────────────────────────────────────────────
    buf = p.get('buffer_dist', 0.0)
    if buf and buf > 0:
        bmem = ogr.GetDriverByName('Memory').CreateDataSource('buf')
        blyr = bmem.CreateLayer('buf', srs=src_srs, geom_type=ogr.wkbPolygon)
        lyr.ResetReading()
        for feat in lyr:
            g = feat.GetGeometryRef()
            if g:
                nf = ogr.Feature(blyr.GetLayerDefn())
                nf.SetGeometry(g.Buffer(buf))   # OGR Buffer in CRS units
                blyr.CreateFeature(nf)
        lyr     = blyr
        ds_v    = bmem
        src_srs = lyr.GetSpatialRef()

    # ── Reproject features to raster CRS ─────────────────────────────────
    # We always reproject — even if the CRS looks the same.
    # String-based WKT comparison is unreliable: two WKTs can describe
    # identical projections but differ in parameter order or authority name.
    # osr.IsSame() does a proper semantic comparison.
    # We use feature-by-feature transformation (not VectorTranslate or
    # a GPKG temp file) to avoid the "file already exists" crash.
    needs_transform = True
    if src_srs is not None:
        src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        needs_transform = not bool(src_srs.IsSame(dst_srs))

    QgsMessageLog.logMessage(
        f'Vector: {lyr.GetFeatureCount()} features, '
        f'needs_reproject={needs_transform}',
        _CAT, Qgis.MessageLevel.Info)

    # Write reprojected (or copied) features into an in-memory OGR layer
    out_mem = ogr.GetDriverByName('Memory').CreateDataSource('out')
    out_lyr = out_mem.CreateLayer('out', srs=dst_srs, geom_type=ogr.wkbPolygon)

    ct = osr.CoordinateTransformation(src_srs, dst_srs) \
         if (needs_transform and src_srs is not None) else None

    lyr.ResetReading()
    n_ok = 0
    for feat in lyr:
        g = feat.GetGeometryRef()
        if g is None:
            continue
        g2 = g.Clone()
        if ct is not None and g2.Transform(ct) != 0:
            continue    # skip features where reprojection fails
        nf = ogr.Feature(out_lyr.GetLayerDefn())
        nf.SetGeometry(g2)
        out_lyr.CreateFeature(nf)
        n_ok += 1

    if n_ok == 0:
        raise ValueError(
            f'No features could be rasterised.\n'
            f'The layer has {lyr.GetFeatureCount()} feature(s) but none '
            f'produced valid geometries after reprojection.\n'
            f'Check that the vector layer has a CRS assigned.')
    return out_mem, out_lyr, n_ok


def prepare_canvas_layer(p, dst_srs):
    """Build an in-memory OGR layer of canvas-drawn polygons in *dst_srs*.

    Each shape is reprojected from the CRS recorded when it was captured
    (``canvas_crs_wkts``) or ``canvas_crs_wkt``; empty source CRS assumes the
    geometry is already in the raster CRS.  Returns ``(out_mem, out_lyr,
    n_ok)`` or raises :class:`ValueError` with a user-readable message.
    """
    wkts = p.get('canvas_wkts') or []
    if not wkts:
        raise ValueError(
            'No canvas polygon was drawn.\n'
            'Use Freehand, Polygon, Rectangle, or Use Current Extent to draw a '
            'shape before running, or supply a GEOMETRY value if using '
            'the Processing algorithm.')
    if dst_srs is None:
        raise ValueError(
            'Input raster has no valid CRS. '
            'Assign a CRS to it in QGIS before using Canvas Draw.')

    crs_list = p.get('canvas_crs_wkts') or []
    default_wkt = p.get('canvas_crs_wkt', '')

    out_mem = ogr.GetDriverByName('Memory').CreateDataSource('canvas')
    out_lyr = out_mem.CreateLayer(
        'canvas', srs=dst_srs, geom_type=ogr.wkbPolygon)

    n_ok = 0
    n_reproj = 0
    for i, wkt in enumerate(wkts):
        g = ogr.CreateGeometryFromWkt(wkt)
        if g is None:
            continue
        src_wkt = (crs_list[i] if i < len(crs_list) and crs_list[i]
                   else default_wkt)
        src_srs = _wkt_to_srs(src_wkt) if src_wkt else None
        if src_srs is not None:
            src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            if not src_srs.IsSame(dst_srs):
                ct = osr.CoordinateTransformation(src_srs, dst_srs)
                if ct is None or g.Transform(ct) != 0:
                    continue    # skip shapes where reprojection fails
                n_reproj += 1
        nf = ogr.Feature(out_lyr.GetLayerDefn())
        nf.SetGeometry(g)
        out_lyr.CreateFeature(nf)
        n_ok += 1

    if n_ok == 0:
        raise ValueError(
            f'No valid canvas polygon could be rasterised.\n'
            f'{len(wkts)} shape(s) were supplied but none produced '
            f'valid geometry after reprojection.\n'
            f'Check that the project (or GEOMETRY parameter) has a '
            f'valid CRS assigned.')
    QgsMessageLog.logMessage(
        f'Canvas Draw: {n_ok} shape(s), '
        f'needs_reproject={n_reproj > 0}',
        _CAT, Qgis.MessageLevel.Info)
    return out_mem, out_lyr, n_ok


# ── canvas-drawn shapes → vector layer (Mode 4 "Save shapes as layer") ────────

# Output extensions accepted by write_canvas_shapes_layer() → OGR driver.
_VECTOR_DRIVERS = {
    '.gpkg':    'GPKG',
    '.shp':     'ESRI Shapefile',
    '.geojson': 'GeoJSON',
    '.json':    'GeoJSON',
}


def _delete_ogr_source(drv, path):
    """Remove an OGR data source and its sidecars.  Never raises."""
    try:
        if path and os.path.exists(path):
            drv.DeleteDataSource(path)
    except Exception as exc:
        _swallow("task.py:_delete_ogr_source", exc)


def write_canvas_shapes_layer(out_path, wkts, crs_wkts, methods,
                              dst_crs_wkt):
    """Write canvas-drawn polygons to a GeoPackage / Shapefile / GeoJSON layer.

    Each shape is reprojected from the CRS recorded when it was captured
    (``crs_wkts[i]``) to *dst_crs_wkt*; an empty or invalid source CRS assumes
    the geometry is already in the target CRS.  The output layer carries two
    attribute fields — ``id`` (1-based order of the shapes written) and
    ``method`` (how each shape was made: freehand / polygon / rectangle /
    extent).  Only polygons are written; shapes that fail to parse or
    reproject are skipped.

    Returns the number of features written.  Raises :class:`ValueError` with a
    user-readable message when nothing usable can be written, removing any
    partial output first.  The caller (panel) confirms an overwrite with the
    user before calling; any existing data source at *out_path* is removed.
    """
    wkts = list(wkts or [])
    if not wkts:
        raise ValueError('No canvas polygon to save.')
    dst_srs = _wkt_to_srs(dst_crs_wkt or '')
    if dst_srs is None:
        raise ValueError(
            'The map canvas has no valid CRS.\n'
            'Set the project CRS before saving canvas shapes.')
    ext = os.path.splitext(out_path)[1].lower()
    drv_name = _VECTOR_DRIVERS.get(ext)
    if drv_name is None:
        raise ValueError(
            f'Unsupported format "{ext or "(none)"}" — choose GeoPackage '
            '(.gpkg), Shapefile (.shp) or GeoJSON (.geojson).')
    drv = ogr.GetDriverByName(drv_name)
    if drv is None:
        raise ValueError(f'The {drv_name} OGR driver is not available.')

    # OGR refuses to overwrite an existing data source — remove any old file
    # first (the panel has already confirmed the overwrite with the user).
    _delete_ogr_source(drv, out_path)

    ds = drv.CreateDataSource(out_path)
    if ds is None:
        raise ValueError(f'Cannot create:\n{out_path}')
    n = 0
    try:
        name = os.path.splitext(os.path.basename(out_path))[0] or 'shapes'
        lyr = ds.CreateLayer(name, srs=dst_srs, geom_type=ogr.wkbPolygon)
        if lyr is None:
            raise ValueError('Cannot create the output layer.')
        lyr.CreateField(ogr.FieldDefn('id', ogr.OFTInteger))
        lyr.CreateField(ogr.FieldDefn('method', ogr.OFTString))
        crs_list  = list(crs_wkts or [])
        meth_list = list(methods or [])
        for i, wkt in enumerate(wkts):
            g = ogr.CreateGeometryFromWkt(str(wkt))
            if g is None:
                continue
            src_wkt = (crs_list[i]
                       if i < len(crs_list) and crs_list[i] else '')
            if src_wkt:
                src_srs = _wkt_to_srs(src_wkt)
                if src_srs is not None:
                    src_srs.SetAxisMappingStrategy(
                        osr.OAMS_TRADITIONAL_GIS_ORDER)
                    if not src_srs.IsSame(dst_srs):
                        ct = osr.CoordinateTransformation(src_srs, dst_srs)
                        if ct is None or g.Transform(ct) != 0:
                            continue    # skip a shape that will not transform
            if g.GetGeometryType() not in (ogr.wkbPolygon,
                                           ogr.wkbMultiPolygon):
                continue                # polygons only
            feat = ogr.Feature(lyr.GetLayerDefn())
            feat.SetField('id', n + 1)
            feat.SetField('method',
                          str(meth_list[i]) if i < len(meth_list) else 'draw')
            feat.SetGeometry(g)
            if lyr.CreateFeature(feat) == 0:
                n += 1
            feat = None
    except Exception:
        ds = None
        _delete_ogr_source(drv, out_path)
        raise
    ds = None                           # flush + close
    if n == 0:
        _delete_ogr_source(drv, out_path)
        raise ValueError(
            'No valid canvas polygon could be saved.\n'
            'Check that the shapes have a valid CRS and geometry.')
    return n


# ── task class ────────────────────────────────────────────────────────────────

class MaskQTask(QgsTask):
    """Background task that reads a raster, builds a mask, and writes output.

    Public attributes set after run() completes:
        result_path  (str | None)  — absolute path to the output file
        result_stats (dict)        — pixel counts, timing, dimensions
        exception    (Exception | None) — set if the task failed
        _traceback   (str)         — full Python traceback on failure
    """

    def __init__(self, description, params):
        # CanCancel flag: shows the Cancel button in the QGIS task manager.
        # The Flag enum path changed in QGIS 3.22 (older QGIS carries the
        # value directly on QgsTask); getattr keeps both working without a
        # static unscoped enum reference.
        flags = getattr(QgsTask, 'Flag', QgsTask).CanCancel
        super().__init__(description, flags)

        self.params       = params  # dict from panel._on_run()
        self.result_path  = None
        self.result_stats = {}
        self.exception    = None
        self._traceback   = ''
        self._temps       = []      # temp files to delete in finally block
        self.warnings     = []      # non-fatal messages for the user/feedback
        self._created_output = ''   # output file this task has written to
        self._created_format = ''   # driver name of that output file
        # Optional callbacks used by the Processing provider: progress_callback
        # receives 0-100 floats, cancel_callback is polled by isCanceled().
        self.progress_callback = None
        self.cancel_callback   = None

    # ── QgsTask interface ─────────────────────────────────────────────────────

    def setProgress(self, value):
        """Report progress to QgsTask and to an optional Processing callback."""
        try:
            super().setProgress(value)
        except Exception as exc:
            _swallow("task.py:setProgress", exc)
        cb = self.progress_callback
        if cb is not None:
            try:
                cb(value)
            except Exception as exc:
                _swallow("task.py:setProgress(callback)", exc)

    def isCanceled(self):
        """True if QgsTask was cancelled or the Processing feedback was."""
        # B110 is deliberate here: isCanceled() is a hot defensive path
        # (called per strip); a silent best-effort False is the only safe
        # fallback, and logging it would spam the MaskQ log tab.
        try:
            if super().isCanceled():
                return True
        except Exception:  # nosec B110
            pass
        cb = self.cancel_callback
        if cb is not None:
            try:
                return bool(cb())
            except Exception:
                return False
        return False

    def run(self):
        """Entry point called by QgsTaskManager on a background thread.
        Must return True on success, False on failure.
        Never raises — all exceptions are caught and stored in self.exception.
        """
        p = self.params
        QgsMessageLog.logMessage(
            f'MaskQ run: mode={p.get("mode")} '
            f'op={p.get("operation")} '
            f'input={p.get("input_path", "?")[:80]}',
            _CAT, Qgis.MessageLevel.Info)
        try:
            ok = self._execute()
            if ok and self.isCanceled():
                # Cancel arrived after the last strip/conversion finished.
                # The run was cancelled, so it did not succeed: hand the
                # output back so the finally block deletes it.
                self._created_output = self.result_path or ''
                self._created_format = output_driver(p)
                self.result_path  = None
                self.result_stats = {}
                ok = False
            # If _execute returned False without setting self.exception,
            # something unexpected happened. Create a bug-report message.
            # A user cancel is not an unexpected failure.
            if not ok and self.exception is None and not self.isCanceled():
                import traceback as _tb
                self.exception  = RuntimeError(
                    'Task returned False without an exception. '
                    'This is a bug — please report it.')
                self._traceback = ''.join(_tb.format_stack())
                QgsMessageLog.logMessage(
                    f'Unexpected False return.\n{self._traceback}',
                    _CAT, Qgis.MessageLevel.Critical)
            return ok
        except Exception as exc:
            import traceback as _tb
            self.exception  = exc
            self._traceback = _tb.format_exc()
            QgsMessageLog.logMessage(
                f'Exception:\n{self._traceback}', _CAT, Qgis.MessageLevel.Critical)
            return False
        finally:
            try:
                if self._created_output:
                    # Failure or cancel after the output was created: never
                    # leave a partial raster behind.
                    _remove_output_files(self._created_output,
                                         self._created_format)
                self._created_output = ''
                self._created_format = ''
            finally:
                self._cleanup()   # always delete temp files, even on crash

    def finished(self, result):
        """Called by QgsTask after run() completes (on the main thread).
        We don't use this — panel._on_done() handles completion via signals.
        """
        pass

    # ── temp file helpers ─────────────────────────────────────────────────────

    def _tmp(self, suffix):
        """Create a temp file, register it for cleanup, return its path.
        The file is created empty (so the name is guaranteed unique on disk).
        IMPORTANT: if you pass this path to a GDAL driver that refuses to
        overwrite an existing file (e.g. GPKG), delete it first:
            path = self._tmp('.gpkg')
            os.remove(path)   # remove the empty placeholder
            gdal.CreateCopy(path, ...)   # now GDAL can create it fresh
        """
        t = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        t.close()
        self._temps.append(t.name)
        return t.name

    def _cleanup(self):
        """Delete all temp files registered via _tmp().
        Called in the finally block of run() so this always executes.
        """
        for path in self._temps:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception as exc:
                _swallow("task.py:264", exc)
        self._temps.clear()

    # ── main execution pipeline ───────────────────────────────────────────────

    def _execute(self):
        """Full pipeline: open raster → build mask → write output.

        Returns True on success, False on any failure or cancellation.
        On failure, self.exception is always set before returning.
        On a user cancel, self.exception stays None and isCanceled() is True.
        """
        p  = self.params
        t0 = time.time()

        # ── Guard: never write the output over an input file ─────────────────
        # Runs for every route (GUI, Processing, Model Builder, console).
        # Overwriting an input while GDAL still has it open corrupts it.
        conflict = output_conflict(p.get('output_path'), p.get('input_path'),
                                   p.get('mask_path'), p.get('vector_path'))
        if conflict:
            self.exception = RuntimeError(conflict)
            return False

        # ── Guard: output format must be a writable, supported raster format ──
        # .vrt and unknown extensions must never be silently written as GTiff.
        fmt_err = output_format_error(p.get('output_path'))
        if not fmt_err and output_driver(p) == 'VRT':
            fmt_err = ('VRT output is not supported.\n'
                       'VRT is a virtual metadata format, not a writable '
                       'raster. Choose .tif or another supported format.')
        if fmt_err:
            self.exception = RuntimeError(fmt_err)
            return False

        # ── Step 1: Open input raster ─────────────────────────────────────────
        # Always resolve to absolute path. dataSourceUri() can return a path
        # relative to the QGIS project file, and background threads on Windows
        # have an undefined working directory.
        src = os.path.abspath(p['input_path'].strip())
        ds  = gdal.Open(src, gdal.GA_ReadOnly)
        if ds is None:
            self.exception = RuntimeError(
                f'Cannot open raster:\n{src}\n\n'
                'Only local file-based rasters are supported.\n'
                'XYZ tiles, WMS, and WCS service layers cannot be processed.\n'
                'Check the file path is correct and the file is not corrupted.')
            return False

        # Read raster metadata — used throughout the pipeline
        nb  = ds.RasterCount          # number of bands
        W   = ds.RasterXSize          # width in pixels
        H   = ds.RasterYSize          # height in pixels
        gt  = ds.GetGeoTransform()    # (originX, pixelW, 0, originY, 0, pixelH)
        prj = ds.GetProjection()      # WKT CRS string
        idt = ds.GetRasterBand(1).DataType                                 # GDAL type int
        nds = [ds.GetRasterBand(i).GetNoDataValue() for i in range(1, nb+1)]  # per-band NoData
        dsc = [ds.GetRasterBand(i).GetDescription() or '' for i in range(1, nb+1)]

        self.setProgress(5)
        if self.isCanceled():
            return False

        # ── Step 2: Build the keep-mask ───────────────────────────────────────
        # Each mask builder returns a (H × W) bool array.
        # True  = this pixel passes the condition → keep it
        # False = this pixel fails the condition → replace with NoData
        # None  = an error occurred (self.exception is already set)
        mode = p['mode']
        valid_bands = None
        if mode == 1:
            try:
                cond_rules, _cond_logic = normalize_conditions(p, nb)
            except ValueError as exc:
                self.exception = RuntimeError(f'Invalid condition: {exc}')
                return False
            valid_bands = referenced_bands(cond_rules)
        if   mode == 1: keep = self._range_mask(ds, p, W, H, nds)
        elif mode == 2: keep = self._raster_mask(p, W, H, gt, prj)
        elif mode == 3: keep = self._vector_mask(p, W, H, gt, prj)
        elif mode == 4: keep = self._canvas_mask(p, W, H, gt, prj)
        else:
            self.exception = ValueError(
                f'Unknown mode {mode}. '
                'Valid modes are 1 (value range), 2 (raster mask), '
                '3 (vector mask), 4 (canvas draw).')
            return False

        if keep is None:
            if self.isCanceled():
                return False          # user cancel — not an error
            # Mask builder already set self.exception
            if self.exception is None:
                self.exception = RuntimeError(
                    'Mask builder returned None without setting an exception.')
            return False

        # Pixels holding NoData in any referenced band are never "kept":
        # not by the condition and not by inverting it.  For modes 2-4 the
        # reference band is p['ref_band'] (band 1 by default); for Value Range
        # it is every band referenced by any condition rule.  They also must
        # not stretch a Clip/Crop window.  (The writer repeats this per band.)
        ref   = max(0, min(p.get('ref_band', 1) - 1, nb - 1))
        if mode == 1:
            valid = self._valid_mask_bands(ds, valid_bands, nds, W, H)
        else:
            valid = self._valid_mask(
                ds.GetRasterBand(ref + 1), nds[ref], W, H)
        if valid is None:
            return False              # cancelled or read error (exception set)
        keep &= valid

        self.setProgress(55)
        if self.isCanceled():
            return False

        # Invert: swap kept ↔ masked among valid pixels only
        if p.get('invert', False):
            keep = (~keep) & valid

        # Log pixel statistics for debugging
        n_keep = int(np.sum(keep))
        QgsMessageLog.logMessage(
            f'Mask built: {n_keep:,} / {keep.size:,} px kept '
            f'({100 * n_keep / keep.size:.1f}%)',
            _CAT, Qgis.MessageLevel.Info)

        # ── Step 3: Determine output window ───────────────────────────────────
        # Mask  → output covers the full input extent  (rs, cs = slice(None))
        # Clip  → output is cropped to the tight bounding box of kept pixels.
        #         This is equivalent to QGIS "Clip raster by mask layer".
        #         The GeoTransform origin is shifted to the bbox corner.
        op      = p.get('operation', 'mask')
        do_clip = op in ('clip', 'mask_clip', 'crop')  # mask_clip kept for back-compat
        do_mask = op != 'crop'   # 'crop' keeps ALL pixel values inside bbox

        if do_clip:
            ri = np.where(np.any(keep, axis=1))[0]  # rows that have ≥1 True pixel
            ci = np.where(np.any(keep, axis=0))[0]  # cols that have ≥1 True pixel
            if len(ri) == 0:
                self.exception = RuntimeError(
                    'No valid pixels after masking — nothing to clip to.\n'
                    'Try Mask instead of Clip, or check your condition/polygon.')
                return False
            rm, rM = int(ri[0]), int(ri[-1])   # first and last kept row
            cm, cM = int(ci[0]), int(ci[-1])   # first and last kept col
            # Shift GeoTransform origin to top-left corner of the bounding box
            new_gt = (gt[0] + cm * gt[1], gt[1], gt[2],
                      gt[3] + rm * gt[5], gt[4], gt[5])
            oW, oH = cM - cm + 1, rM - rm + 1  # output pixel dimensions
            rs = slice(rm, rM + 1)              # row slice into keep / input
            cs = slice(cm, cM + 1)              # col slice into keep / input
        else:
            new_gt = gt
            oW, oH = W, H
            rs = cs = slice(None)   # full extent

        self.setProgress(60)
        if self.isCanceled():
            return False

        # ── Step 4: Choose output data type ──────────────────────────────────
        binary = (p.get('output_type') == 1)
        nd_out = float(p.get('nodata_out', -9999))
        if binary:
            # Binary output: always Byte, 1 = kept, 255 = masked
            o_gdt, o_np, nd_out, n_out = gdal.GDT_Byte, np.uint8, float(_BIN_ND), 1
        else:
            # Real-values output: keep original dtype if NoData fits in it.
            # 'nodata_auto' means the NoData value is still the default (not
            # chosen by the user): use a value that fits the input dtype so
            # the default does not force a Float32 output.
            preserve = p.get('preserve_dtype', True)
            if p.get('nodata_auto') and preserve:
                nd_out = default_nodata(idt)
            o_gdt, o_np = _out_dtype(idt, nd_out, preserve)
            n_out = nb

        self.setProgress(65)

        # ── Step 5: Create output file ────────────────────────────────────────
        out_path = p['output_path']
        out_fmt  = output_driver(p)
        is_tiff  = (out_fmt == 'GTiff')
        # For non-GTiff formats, write to a temp GTiff first then convert
        write_to = out_path if is_tiff else self._tmp('_rf_work.tif')

        drv    = gdal.GetDriverByName('GTiff')
        if is_tiff:
            # From here on the output file is ours: if the run is cancelled
            # or fails, run() deletes it instead of leaving a partial raster.
            self._created_output = out_path
            self._created_format = out_fmt
        ds_out = drv.Create(write_to, oW, oH, n_out, o_gdt, _GTIFF)
        if ds_out is None:
            self.exception = RuntimeError(
                f'Cannot create output file:\n{write_to}\n\n'
                'Check the directory exists and is writable.\n'
                'Leave the path blank to auto-save next to the input raster.')
            return False

        ds_out.SetGeoTransform(new_gt)
        ds_out.SetProjection(prj)

        # ── Step 6: Write pixel data ──────────────────────────────────────────
        # We read in horizontal strips of _STRIP rows to keep memory bounded.
        # For each strip:
        #   data = original pixel values from input
        #   msk  = True where pixel is kept AND holds real data (not NoData)
        #   output = data where msk=True, NoData where msk=False
        # Input NoData is always written as the output NoData value — in Crop
        # too, and even with "exclude NoData" off — otherwise missing pixels
        # would silently turn into valid-looking data.
        canceled = False
        if binary:
            b     = ds_out.GetRasterBand(1)
            b.SetNoDataValue(float(_BIN_ND))
            b.SetDescription('binary_mask')
            for y0 in range(0, oH, _STRIP):
                if self.isCanceled():
                    canceled = True
                    break
                h  = min(_STRIP, oH - y0)
                sy = y0 + (rs.start or 0)   # row offset in the full input
                sx = cs.start or 0
                if do_mask:
                    row_bin = np.where(
                        keep[sy:sy + h, cs], 1, _BIN_ND).astype(np.uint8)
                else:
                    row_bin = np.ones((h, oW), dtype=np.uint8)  # crop: all=1
                # Input NoData is never "kept" — not even in a binary mask
                row_bin[~valid[sy:sy + h, cs]] = _BIN_ND
                b.WriteArray(row_bin, 0, y0)
                self.setProgress(65 + int(25 * (y0 + h) / oH))
            b.FlushCache()
        else:
            for bi in range(nb):
                b_in  = ds.GetRasterBand(bi + 1)
                b_out = ds_out.GetRasterBand(bi + 1)
                b_out.SetNoDataValue(nd_out)
                if dsc[bi]:
                    b_out.SetDescription(dsc[bi])  # preserve band name
                nd_b = nds[bi]                      # input NoData for this band
                for y0 in range(0, oH, _STRIP):
                    if self.isCanceled():
                        canceled = True
                        break
                    h    = min(_STRIP, oH - y0)
                    sy   = y0 + (rs.start or 0)
                    sx   = cs.start or 0
                    data = b_in.ReadAsArray(sx, sy, oW, h).astype(np.float64)
                    missing = _is_nodata(data, nd_b)
                    if do_mask:
                        # Mask or Clip: pixels outside condition → NoData
                        msk = keep[sy:sy + h, cs] & ~missing
                    else:
                        # Crop: rectangular crop — keep every real pixel value
                        # as-is; input NoData stays NoData.
                        msk = ~missing
                    row_out = np.where(msk, data, nd_out).astype(o_np)
                    b_out.WriteArray(row_out, 0, y0)
                b_out.FlushCache()
                if canceled:
                    break
                self.setProgress(65 + int(25 * (bi + 1) / nb))

        ds_out.FlushCache()
        ds_out = None
        ds     = None

        if canceled or self.isCanceled():
            # A partial output is on disk; run() deletes it and the task
            # reports "cancelled", never success.
            return False

        # ── Step 7: Convert format if not GTiff ───────────────────────────────
        if not is_tiff:
            self.setProgress(92)
            if self.isCanceled():
                return False
            fdrv = gdal.GetDriverByName(out_fmt)
            if fdrv is None:
                self.exception = RuntimeError(
                    f'GDAL driver "{out_fmt}" is not available in this build.\n'
                    'Install the matching GDAL plugin or choose a different format.')
                return False
            tmp_ds = gdal.Open(write_to, gdal.GA_ReadOnly)
            if tmp_ds is None:
                self.exception = RuntimeError(
                    f'Cannot re-open intermediate GTiff: {write_to}')
                return False
            self._created_output = out_path
            self._created_format = out_fmt
            res = fdrv.CreateCopy(out_path, tmp_ds)
            tmp_ds = None
            if res is None:
                self.exception = RuntimeError(
                    f'Format conversion to {out_fmt} failed.\nOutput: {out_path}')
                return False
            res = None
            if self.isCanceled():
                return False

        # ── Step 8: Record result statistics ─────────────────────────────────
        nk = int(np.sum(keep))
        nt = keep.size
        if self.isCanceled():
            return False
        # Success: the output belongs to the caller, cleanup must keep it.
        self._created_output = ''
        self._created_format = ''
        self.result_path  = out_path
        self.result_stats = {
            'n_valid'    : nk,
            'n_masked'   : nt - nk,
            'pct_valid'  : round(nk / nt * 100, 2) if nt else 0.0,
            'cols_out'   : oW,
            'rows_out'   : oH,
            'elapsed'    : round(time.time() - t0, 2),
            'mode'       : mode,
            'operation'  : op,
            'output_type': p.get('output_type', 0),
            'timestamp'  : datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        self.setProgress(100)
        return True

    # ── input-data helpers ────────────────────────────────────────────────────

    def _valid_mask(self, band, nodata, W, H):
        """Bool (H, W) array: True where *band* holds real (non-NoData) data.

        Handles numeric NoData values and NaN alike.  Returns None when the
        task is cancelled (self.exception stays None) or the band cannot be
        read (self.exception set).
        """
        valid = np.ones((H, W), dtype=bool)
        for y0 in range(0, H, _STRIP):
            if self.isCanceled():
                return None
            h   = min(_STRIP, H - y0)
            arr = band.ReadAsArray(0, y0, W, h)
            if arr is None:
                self.exception = RuntimeError(
                    'Failed to read the reference band of the input raster.')
                return None
            valid[y0:y0 + h, :] = ~_is_nodata(arr.astype(np.float64), nodata)
        return valid

    def _valid_mask_bands(self, ds, bands, nds, W, H):
        """Bool (H, W) array: True where every band in *bands* has real data.

        Returns None when cancelled or a band cannot be read.
        """
        valid = np.ones((H, W), dtype=bool)
        for b in bands:
            v = self._valid_mask(ds.GetRasterBand(b), nds[b - 1], W, H)
            if v is None:
                return None
            valid &= v
        return valid

    def _coverage_source(self, src_ds, path):
        """Write a constant-1 band with the same grid/CRS as *src_ds*.

        Warped with dstAlpha, this gives the mask raster's footprint only:
        alpha 0 means the input pixel lies outside the mask raster.  Warping
        the mask band itself cannot separate "outside" from "mask NoData" —
        both produce alpha 0 and the fill value.  The source is sparse, so
        the temp file is tiny even for large mask rasters.
        """
        w, h = src_ds.RasterXSize, src_ds.RasterYSize
        drv  = gdal.GetDriverByName('GTiff')
        dst  = drv.Create(path, w, h, 1, gdal.GDT_Byte,
                          ['SPARSE_OK=TRUE', 'BIGTIFF=IF_SAFER'])
        if dst is None:
            return False
        try:
            dst.SetGeoTransform(src_ds.GetGeoTransform())
            dst.SetProjection(src_ds.GetProjection())
            dst.GetRasterBand(1).Fill(1)
            dst.FlushCache()
        finally:
            dst = None
        return True

    # ═════════════════════════════════════════════════════════════════════════
    # MASK BUILDERS
    # Each method returns a (H × W) bool array, or None on error.
    # On None: self.exception must be set before returning (unless cancelled).
    # ═════════════════════════════════════════════════════════════════════════

    def _range_mask(self, ds, p, W, H, nds):
        """Mode 1 — multi-band Value Range / Threshold mask.

        Rules come from ``p['conditions']`` (a list of rule dicts) or, when
        absent, from the legacy flat params (ref_band, condition_type,
        v_min, v_max, min_op, max_op, operator, threshold).

        Each rule evaluates one band:
          range:     value <min_op> v_min  AND  value <max_op> v_max
          threshold: value <operator> threshold

        Rules are combined with ``p['condition_logic']``: ``'all'`` (AND,
        default) or ``'any'`` (OR).  There is no nested precedence.  Each
        referenced band is read once per horizontal strip.  NoData handling
        (a pixel is eligible only if every referenced band has data) is
        applied by the caller through the combined validity mask.
        """
        try:
            rules, logic = normalize_conditions(p, ds.RasterCount)
        except ValueError as exc:
            self.exception = RuntimeError(f'Invalid condition: {exc}')
            return None
        bands = referenced_bands(rules)
        band_objs = {b: ds.GetRasterBand(b) for b in bands}
        keep = np.zeros((H, W), dtype=bool)
        for y0 in range(0, H, _STRIP):
            if self.isCanceled():
                return None
            h = min(_STRIP, H - y0)
            arrays = {}
            for b in bands:
                arr = band_objs[b].ReadAsArray(0, y0, W, h)
                if arr is None:
                    self.exception = RuntimeError(
                        f'Failed to read band {b} of the input raster.')
                    return None
                arrays[b] = arr.astype(np.float64)
            masks = [rule_mask(arrays[r['band']], r) for r in rules]
            keep[y0:y0 + h, :] = combine_rule_masks(masks, logic)
            self.setProgress(5 + int(45 * (y0 + h) / H))
        return keep

    def _raster_mask(self, p, W, H, gt, prj):
        """Mode 2 — Raster mask (e.g. QA band, cloud mask, water mask).

        Opens a second raster and removes pixels where its values satisfy
        a condition (e.g. "remove where mask = 1" removes cloudy pixels).
        If the mask raster has a different grid OR CRS than the input, it is
        warped to match using gdal.Warp before pixel comparison.

        Input pixels the mask raster does not cover are never compared with a
        fill value: they are kept (p['mask_outside'] default) or removed, and
        a warning records how many there were.
        """
        mpath = _source_path(p.get('mask_path', ''))
        if mpath:
            mpath = os.path.abspath(mpath)
        if not mpath or not os.path.exists(mpath):
            self.exception = RuntimeError(f'Mask raster not found:\n{mpath}')
            return None

        # Condition mode: compare (legacy single comparison), values/ranges,
        # or QA bit flags.  Parse/validate before opening the mask so bad
        # input fails fast with a clear message.
        mcond = str(p.get('mask_condition', 'compare') or 'compare').strip().lower()
        if mcond not in _MASK_CONDITIONS:
            self.exception = RuntimeError(
                f'Unknown raster mask condition: {mcond!r}')
            return None
        mask_intervals = None
        bit_rules = None
        bit_logic = 'all'
        if mcond == 'values':
            try:
                mask_intervals = parse_mask_values(p.get('mask_values', ''))
            except ValueError as exc:
                self.exception = RuntimeError(f'Invalid mask values: {exc}')
                return None
        elif mcond == 'bits':
            try:
                bit_rules = parse_mask_bit_rules(p.get('mask_bit_rules', ''))
            except ValueError as exc:
                self.exception = RuntimeError(f'Invalid QA bit rules: {exc}')
                return None
            bit_logic = str(p.get('mask_bit_logic', 'all') or 'all').strip().lower()
            if bit_logic not in _MASK_BIT_LOGIC:
                self.exception = RuntimeError(
                    f'Unknown bit rule logic: {bit_logic!r}')
                return None

        mds = gdal.Open(mpath, gdal.GA_ReadOnly)
        if mds is None:
            self.exception = RuntimeError(f'Cannot open mask raster:\n{mpath}')
            return None

        mb  = max(1, min(p.get('mask_band', 1), mds.RasterCount))
        mnd = mds.GetRasterBand(mb).GetNoDataValue()

        # Check if the mask grid matches the input grid: same pixel count,
        # same geotransform (to floating-point tolerance) AND the same CRS.
        # Identical pixel counts and geotransform numbers in a different CRS
        # describe a different place on the ground.
        need_warp = (mds.RasterXSize != W or mds.RasterYSize != H)
        if not need_warp:
            mgt       = mds.GetGeoTransform()
            need_warp = any(abs(mgt[i] - gt[i]) > 1e-10 for i in range(6))
        if not need_warp:
            need_warp = not _same_crs(mds.GetProjection(), prj)

        alpha_band = None          # warped coverage band: 0 = no mask coverage
        cds        = None          # coverage dataset after warping
        if need_warp:
            # Warp the mask twice to exactly match the input grid:
            #   1. the selected mask band → Float64, mask NoData becomes NaN
            #      (so it is never compared as a numeric mask value);
            #   2. a constant-1 band with dstAlpha → its alpha band marks the
            #      mask raster's footprint (0 = outside coverage).
            # The old sentinel fill (mval + 1e9) was clamped to 255 on Byte
            # masks, so uncovered pixels could be mistaken for mask values.
            cov_src_path = self._tmp('_rf_cov_src.tif')
            if not self._coverage_source(mds, cov_src_path):
                self.exception = RuntimeError(
                    'Cannot prepare the mask raster for warping.')
                mds = None
                return None

            tmp_val = self._tmp('_rf_mask.tif')
            tmp_cov = self._tmp('_rf_cov.tif')
            ulx, uly = gt[0], gt[3]
            lrx, lry = gt[0] + W * gt[1], gt[3] + H * gt[5]
            algo = (gdal.GRA_Bilinear
                    if (mcond != 'bits' and
                        p.get('mask_resample') == 'bilinear')
                    else gdal.GRA_NearestNeighbour)
            base = dict(
                format='GTiff',
                width=W, height=H,
                outputBounds=(ulx, lry, lrx, uly),
                resampleAlg=algo,
            )
            if prj:
                base['dstSRS'] = prj
            try:
                gdal.Warp(
                    tmp_val, mds,
                    options=gdal.WarpOptions(
                        srcBands=[mb], outputType=gdal.GDT_Float64,
                        dstNodata=float('nan'), **base))
            except Exception as exc:
                QgsMessageLog.logMessage(
                    f'Warp of mask values failed: {exc}', _CAT, Qgis.MessageLevel.Warning)
            cov_src = gdal.Open(cov_src_path, gdal.GA_ReadOnly)
            try:
                if cov_src is not None:
                    gdal.Warp(
                        tmp_cov, cov_src,
                        options=gdal.WarpOptions(srcBands=[1], dstAlpha=True,
                                                 **base))
            except Exception as exc:
                QgsMessageLog.logMessage(
                    f'Warp of mask coverage failed: {exc}', _CAT, Qgis.MessageLevel.Warning)
            cov_src = None
            mds = None
            mds = gdal.Open(tmp_val, gdal.GA_ReadOnly)
            cds = gdal.Open(tmp_cov, gdal.GA_ReadOnly)
            if (mds is None or mds.RasterCount < 1 or
                    cds is None or cds.RasterCount < 2):
                mds = None
                cds = None
                self.exception = RuntimeError('Warp of mask raster failed.')
                return None
            mb         = 1
            alpha_band = cds.GetRasterBand(cds.RasterCount)

        bnd = mds.GetRasterBand(mb)

        outside_kept = (p.get('mask_outside', 'keep') != 'remove')
        mop          = p.get('mask_op', '=')
        mval         = p.get('mask_value', 1.0)
        drop_mnd     = bool(p.get('mask_nodata', False)) and mnd is not None
        # After warping, mask NoData pixels are NaN.  Put the original NoData
        # value back so they compare exactly as in the unwarped case (and
        # 'Also remove mask NoData pixels' still finds them).
        fill_nd = (float(mnd)
                   if (mnd is not None and not _is_nan(mnd)) else None)

        # Start with all pixels kept; remove where condition holds
        keep      = np.ones((H, W), dtype=bool)
        n_outside = 0
        for y0 in range(0, H, _STRIP):
            if self.isCanceled():
                mds = cds = None
                return None
            h   = min(_STRIP, H - y0)
            arr = bnd.ReadAsArray(0, y0, W, h).astype(np.float64)
            if fill_nd is not None:
                arr = np.where(np.isnan(arr), fill_nd, arr)
            if alpha_band is not None:
                outside = alpha_band.ReadAsArray(0, y0, W, h) == 0
            else:
                outside = np.zeros(arr.shape, dtype=bool)
            n_outside += int(np.count_nonzero(outside))

            # Pixels to REMOVE (note: we remove, not keep, so logic is inverted)
            if mcond == 'values':
                rem = matches_mask_values(arr, mask_intervals)
            elif mcond == 'bits':
                rem = matches_mask_bit_rules(arr, bit_rules, bit_logic)
            else:
                rem = _cmp(arr, mop, mval)
            # Also remove pixels that are NoData in the mask raster.
            # Default is False — only apply when the user explicitly ticks it.
            # If mask nodata=0 and we default True, all 0-valued (clear) pixels
            # get removed along with the flagged pixels — everything gets masked.
            if drop_mnd:
                rem |= _is_nodata(arr, mnd)
            # Areas outside mask coverage are decided by mask_outside alone;
            # the warped fill value there is ignored.
            if outside_kept:
                rem &= ~outside
            else:
                rem |= outside
            keep[y0:y0 + h, :] &= ~rem   # keep = keep AND NOT remove
            self.setProgress(5 + int(45 * (y0 + h) / H))

        mds = None
        cds = None

        if n_outside:
            pct = 100.0 * n_outside / float(W * H)
            if outside_kept:
                msg = (f'Raster mask does not cover {n_outside:,} input '
                       f'pixel(s) ({pct:.1f}%). They were kept unchanged '
                       'because the mask raster has no data there.')
            else:
                msg = (f'Raster mask does not cover {n_outside:,} input '
                       f'pixel(s) ({pct:.1f}%). They were removed (outside '
                       'mask coverage = remove).')
            self.warnings.append(msg)
            QgsMessageLog.logMessage(msg, _CAT, Qgis.MessageLevel.Warning)

        return keep

    def _vector_mask(self, p, W, H, gt, prj):
        """Mode 3 — Vector polygon mask.

        Burns polygon features onto the raster grid and returns a bool array
        where True = pixel centre is inside a polygon.

        Processing pipeline:
          1. Open the vector file with OGR (or build an in-memory layer from
             the ``vector_wkts`` / ``vector_crs_wkt`` snapshot for non-file
             layers such as scratch, virtual or database layers).
          2. Apply the QGIS definition query (subsetString) if the layer was
             loaded with a filter (e.g. NAME_2 = 'TA Mwamlowe').
          3. Apply selected-features filter if the user ticked "Selected only".
          4. Apply buffer if requested.
          5. Reproject features to the raster CRS using osr (feature-by-feature,
             no temp files — avoids the GPKG driver "file already exists" error).
          6. Rasterise with gdal.RasterizeLayer.
          7. Log extents and pixel counts for debugging.
        """
        dst_srs = _wkt_to_srs(prj)
        if dst_srs is None:
            self.exception = RuntimeError(
                'Input raster has no valid CRS. '
                'Assign a CRS to it in QGIS before using vector mask.')
            return None
        try:
            out_mem, out_lyr, n_ok = prepare_vector_layer(p, dst_srs)
        except ValueError as exc:
            self.exception = RuntimeError(str(exc))
            return None
        lyr = out_lyr

        # Log extents for debugging — these appear in the Log Messages panel
        env       = out_lyr.GetExtent()     # (minX, maxX, minY, maxY)
        rast_minX = gt[0]
        rast_maxX = gt[0] + W * gt[1]
        rast_minY = gt[3] + H * gt[5]
        rast_maxY = gt[3]
        QgsMessageLog.logMessage(
            f'Vector extent (in raster CRS): '
            f'X={env[0]:.1f}–{env[1]:.1f}  Y={env[2]:.1f}–{env[3]:.1f}\n'
            f'Raster extent:                 '
            f'X={rast_minX:.1f}–{rast_maxX:.1f}  Y={rast_minY:.1f}–{rast_maxY:.1f}\n'
            f'Features written: {n_ok}',
            _CAT, Qgis.MessageLevel.Info)

        # Check overlap — if the extents don't intersect, result would be 0%
        overlap = (env[0] < rast_maxX and env[1] > rast_minX and
                   env[2] < rast_maxY and env[3] > rast_minY)
        if not overlap:
            self.exception = RuntimeError(
                'Vector polygon does not overlap the raster extent.\n'
                f'Vector:  X {env[0]:.1f}–{env[1]:.1f},  '
                f'Y {env[2]:.1f}–{env[3]:.1f}\n'
                f'Raster:  X {rast_minX:.1f}–{rast_maxX:.1f},  '
                f'Y {rast_minY:.1f}–{rast_maxY:.1f}\n\n'
                'Both layers must be in the same projected CRS.\n'
                'Check Layer Properties → CRS for both layers.')
            return None

        # ── Rasterise ─────────────────────────────────────────────────────────
        self.setProgress(20)
        if self.isCanceled():
            return None

        burn = self._tmp('_rf_burn.tif')
        bds  = gdal.GetDriverByName('GTiff').Create(
            burn, W, H, 1, gdal.GDT_Byte)
        if bds is None:
            self.exception = RuntimeError(
                'Cannot create rasterisation temp file.')
            return None
        bds.SetGeoTransform(gt)
        bds.SetProjection(prj)
        bb = bds.GetRasterBand(1)
        bb.Fill(0)                  # default = 0 (outside polygon)
        bb.SetNoDataValue(255)
        opts = ['ALL_TOUCHED=TRUE'] if p.get('all_touched') else []
        gdal.RasterizeLayer(bds, [1], out_lyr, burn_values=[1], options=opts)
        bds.FlushCache()
        bds     = None
        out_lyr = None
        out_mem = None

        rds  = gdal.Open(burn, gdal.GA_ReadOnly)
        if rds is None:
            self.exception = RuntimeError('Cannot read rasterisation result.')
            return None
        data = rds.GetRasterBand(1).ReadAsArray()
        rds  = None

        n_burned = int(np.sum(data == 1))
        QgsMessageLog.logMessage(
            f'Rasterised: {n_burned:,} / {W*H:,} px inside polygon '
            f'({100 * n_burned / (W*H):.1f}%)',
            _CAT, Qgis.MessageLevel.Info)

        return data == 1    # True where pixel is inside a polygon

    def _canvas_mask(self, p, W, H, gt, prj):
        """Mode 4 — Canvas Draw mask.

        Rasterises one or more polygons captured on the map canvas — via
        Freehand, Polygon, Rectangle, or the current map extent
        — onto the raster grid. Same reproject/rasterise approach as
        _vector_mask, but geometries come directly as WKT (from the panel's
        map tool, or the 'GEOMETRY' parameter when run headlessly from the
        Processing Toolbox) instead of an external vector file.

        p['canvas_wkts']     = list of WKT polygon strings
        p['canvas_crs_wkts'] = optional list of CRS WKTs, one per shape,
                               recorded when each shape was captured
        p['canvas_crs_wkt']  = CRS WKT for all shapes when no per-shape list
                               is given (empty/absent means "assume raster
                               CRS", used by Processing with raw coordinates)
        """
        dst_srs = _wkt_to_srs(prj)
        if dst_srs is None:
            self.exception = RuntimeError(
                'Input raster has no valid CRS. '
                'Assign a CRS to it in QGIS before using Canvas Draw.')
            return None
        try:
            out_mem, out_lyr, n_ok = prepare_canvas_layer(p, dst_srs)
        except ValueError as exc:
            self.exception = RuntimeError(str(exc))
            return None

        # Check overlap — same logic as _vector_mask
        env       = out_lyr.GetExtent()
        rast_minX = gt[0]
        rast_maxX = gt[0] + W * gt[1]
        rast_minY = gt[3] + H * gt[5]
        rast_maxY = gt[3]
        overlap = (env[0] < rast_maxX and env[1] > rast_minX and
                   env[2] < rast_maxY and env[3] > rast_minY)
        if not overlap:
            self.exception = RuntimeError(
                'Drawn shape does not overlap the raster extent.\n'
                f'Shape:   X {env[0]:.1f}–{env[1]:.1f},  '
                f'Y {env[2]:.1f}–{env[3]:.1f}\n'
                f'Raster:  X {rast_minX:.1f}–{rast_maxX:.1f},  '
                f'Y {rast_minY:.1f}–{rast_maxY:.1f}\n\n'
                'Both must be in the same projected CRS.')
            return None

        # ── Rasterise ─────────────────────────────────────────────────────────
        self.setProgress(20)
        if self.isCanceled():
            return None

        burn = self._tmp('_cv_burn.tif')
        bds  = gdal.GetDriverByName('GTiff').Create(
            burn, W, H, 1, gdal.GDT_Byte)
        if bds is None:
            self.exception = RuntimeError(
                'Cannot create rasterisation temp file.')
            return None
        bds.SetGeoTransform(gt)
        bds.SetProjection(prj)
        bb = bds.GetRasterBand(1)
        bb.Fill(0)
        bb.SetNoDataValue(255)
        opts = ['ALL_TOUCHED=TRUE'] if p.get('all_touched') else []
        gdal.RasterizeLayer(bds, [1], out_lyr, burn_values=[1], options=opts)
        bds.FlushCache()
        bds     = None
        out_lyr = None
        out_mem = None

        rds  = gdal.Open(burn, gdal.GA_ReadOnly)
        if rds is None:
            self.exception = RuntimeError('Cannot read rasterisation result.')
            return None
        data = rds.GetRasterBand(1).ReadAsArray()
        rds  = None

        n_burned = int(np.sum(data == 1))
        QgsMessageLog.logMessage(
            f'Canvas Draw rasterised: {n_burned:,} / {W*H:,} px inside shape '
            f'({100 * n_burned / (W*H):.1f}%)',
            _CAT, Qgis.MessageLevel.Info)

        return data == 1    # True where pixel is inside a drawn shape

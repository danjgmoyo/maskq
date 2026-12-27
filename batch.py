# -*- coding: utf-8 -*-
"""
batch.py — folder batch processing for MaskQ (Phase 4.5, step B1 core).

The GUI-free core of the "Batch…" feature: folder scanning, per-file
params building, memory estimation and a fixed-size worker pool that runs
one :class:`~maskq.task.MaskQTask` per file with failure isolation and
cooperative cancellation.  The dialog UI (``batch_dialog.py``, step B2) is
a thin layer on top of this module.  Design: ``BATCH_DESIGN.md``.

Threading model
───────────────
  • ``BatchRunner`` lives on the GUI thread and owns a dedicated
    ``QThreadPool`` with at most N threads (N = workers).
  • Each file is a :class:`BatchFileRunnable` (QRunnable) that runs
    entirely on a pool thread: skip/pre-checks → ``MaskQTask(...).run()``
    → ``FileResult``.  Tasks are created *and* run on their pool thread
    and are never touched from the GUI thread.
  • ``cancel()`` is the only cross-thread call into running tasks
    (QgsTask is built for it); it is cooperative — the engine aborts at
    the next strip boundary and removes its partial output.
  • Results/progress/summary reach the GUI thread only via queued
    signals (``fileDone`` / ``progress`` / ``finished``).
  • ``GDAL_NUM_THREADS`` is set to '1' for the batch duration and
    restored afterwards: total GDAL parallelism = N workers × 1 thread.
"""
import fnmatch
import os
import re
import sys
import threading
import time

from osgeo import gdal

from qgis.PyQt.QtCore import QObject, QRunnable, QThreadPool, pyqtSignal
from qgis.core import QgsMessageLog, Qgis

from .task import (
    MaskQTask, _source_path, normalize_conditions, referenced_bands,
    parse_mask_values, parse_mask_bit_rules,
)

_CAT = 'MaskQ'


def _swallow(where, exc):
    """Log an error that is deliberately not raised (best-effort paths)."""
    QgsMessageLog.logMessage(
        f'Suppressed error at {where}: {exc}', _CAT, Qgis.MessageLevel.Warning)


# Rows read per strip by the engine (task._STRIP) — used by the RAM model.
_STRIP = 512

# GDAL block-cache allowance folded into the per-worker RAM estimate.
_GDAL_CACHE_ALLOWANCE = 64 * 1024 * 1024


# ═════════════════════════════════════════════════════════════════════════════
# file discovery (scan)
# ═════════════════════════════════════════════════════════════════════════════

def parse_patterns(text):
    """Split a user pattern field on commas/whitespace → list of globs."""
    if not text:
        return []
    return [p for p in re.split(r'[,\s]+', str(text).strip()) if p]


def _matches(patterns, rel_path, name):
    """True when any pattern matches.  A pattern containing a path
    separator matches the relative path; otherwise the file name."""
    for pat in patterns:
        target = rel_path if re.search(r'[/\\]', pat) else name
        if fnmatch.fnmatchcase(target.lower(), pat.lower()):
            return True
    return False


def _under(child, parent):
    """True when *child* is *parent* or lives inside it (path-safe)."""
    child = os.path.normpath(os.path.abspath(child))
    parent = os.path.normpath(os.path.abspath(parent))
    parent = parent.rstrip(os.sep) or parent
    return child == parent or child.startswith(parent + os.sep)


def output_target(output_root, rel_path, mirror=True):
    """Output file for one input: mirrored subfolder (default) + stem + .tif."""
    rel = str(rel_path).replace('\\', '/')
    stem = os.path.splitext(os.path.basename(rel))[0]
    if mirror:
        d = os.path.dirname(rel).replace('/', os.sep)
        base = os.path.join(output_root, d) if d else output_root
    else:
        base = output_root
    return os.path.join(base, stem + '.tif')


class ScanResult:
    """Outcome of :func:`scan_input_folder`.

    ``files``    — sorted list of ``(rel_path, abs_path, size_bytes)``.
    ``errors``   — non-fatal scan problems (unreadable folder, ...).
    ``conflicts``— ``(dropped_rel, kept_rel)`` pairs: two inputs mapping
                   to the same output target (same stem, different ext).
    """

    def __init__(self):
        self.files = []
        self.errors = []
        self.conflicts = []
        self.total_bytes = 0
        self.subfolders = 0

    @property
    def count(self):
        return len(self.files)


def scan_input_folder(root, recursive=True, include_pats=None,
                      exclude_pats=None, output_root='', mirror=True):
    """Collect the rasters a batch should process.

    ``include_pats`` / ``exclude_pats`` are glob lists (see
    :func:`parse_patterns`); an empty include list matches every file.
    Hidden files/dirs are always skipped, and everything under
    ``output_root`` is excluded so re-runs never re-ingest own outputs.
    Results are sorted by relative path (deterministic ETA and logs).
    """
    res = ScanResult()
    if not root:
        res.errors.append('No input folder selected.')
        return res
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        res.errors.append(f'Input folder not found:\n{root}')
        return res
    out_root = os.path.abspath(output_root) if output_root else ''
    include = list(include_pats or [])
    exclude = list(exclude_pats or [])

    candidates = []

    def consider(full, rel):
        rel = rel.replace(os.sep, '/')
        name = os.path.basename(full)
        if name.startswith('.'):
            return
        if include and not _matches(include, rel, name):
            return
        if _matches(exclude, rel, name):
            return
        try:
            size = os.path.getsize(full)
        except OSError as exc:
            res.errors.append(f'{rel}: {exc}')
            return
        candidates.append((rel, full, size))

    if recursive:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames
                                 if not d.startswith('.'))
            if out_root and _under(dirpath, out_root):
                dirnames[:] = []
                del filenames[:]
                continue
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                consider(full, os.path.relpath(full, root))
    else:
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError as exc:
            res.errors.append(f'Cannot read folder:\n{root}\n{exc}')
            return res
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    continue
                if not e.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            consider(e.path, os.path.relpath(e.path, root))

    # Deterministic order, then drop output-target collisions (§5).
    candidates.sort(key=lambda c: c[0])
    seen = {}
    for rel, full, size in candidates:
        if out_root:
            target = os.path.normcase(
                os.path.abspath(output_target(out_root, rel, mirror)))
            if target in seen:
                res.conflicts.append((rel, seen[target]))
                continue
            seen[target] = rel
        res.files.append((rel, full, size))

    res.total_bytes = sum(c[2] for c in res.files)
    res.subfolders = len({os.path.dirname(c[0])
                          for c in res.files} - {'', '.'})
    return res


def plan_jobs(scan, output_root, mirror=True):
    """Map a :class:`ScanResult` to per-file ``(rel, in_abs, out_abs)``."""
    return [(rel, full, output_target(output_root, rel, mirror))
            for rel, full, _size in scan.files]


# ═════════════════════════════════════════════════════════════════════════════
# per-file params
# ═════════════════════════════════════════════════════════════════════════════

def build_file_params(base, in_path, out_path, self_mask=False):
    """Per-file copy of the frozen base params (see design §4.1/§6).

    ``load_output`` is always False — the batch never loads results
    implicitly; the dialog adds layers explicitly when asked.
    """
    p = dict(base)
    p['input_path'] = in_path
    p['output_path'] = out_path
    p['output_format'] = 'GTiff'      # Q3: stem + .tif for every file
    p['load_output'] = False
    if self_mask:
        # Same-stack QA mask: each input is its own mask (Item 2 allows
        # input == mask; output_conflict still guards the output path).
        p['mask_path'] = in_path
    return p


# ═════════════════════════════════════════════════════════════════════════════
# memory estimate & budget (soft — design §8)
# ═════════════════════════════════════════════════════════════════════════════

def estimate_job_bytes(width, height, itemsize, bands_read=1,
                       cache_allowance=_GDAL_CACHE_ALLOWANCE):
    """Soft peak-memory estimate for ONE worker (bytes).

    Model (design §8.1): keep mask + valid mask (1 byte each) plus strip
    read/conversion temps plus a GDAL block-cache allowance.
    """
    w, h = int(width), int(height)
    if w < 1 or h < 1:
        return int(cache_allowance)
    masks = w * h * 2
    strip = _STRIP * w * max(1, int(itemsize)) * max(1, int(bands_read)) * 3
    return int(masks + strip + int(cache_allowance))


def free_memory_bytes():
    """Approximate available RAM in bytes, or None when undetectable.

    Stdlib only (no new dependencies): Windows ``GlobalMemoryStatusEx``,
    Linux ``/proc/meminfo`` (MemAvailable).  Other platforms → None.
    """
    try:
        if sys.platform == 'win32':
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ('dwLength', ctypes.c_ulong),
                    ('dwMemoryLoad', ctypes.c_ulong),
                    ('ullTotalPhys', ctypes.c_ulonglong),
                    ('ullAvailPhys', ctypes.c_ulonglong),
                    ('ullTotalPageFile', ctypes.c_ulonglong),
                    ('ullAvailPageFile', ctypes.c_ulonglong),
                    ('ullTotalVirtual', ctypes.c_ulonglong),
                    ('ullAvailVirtual', ctypes.c_ulonglong),
                    ('ullAvailExtendedVirtual', ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(
                    ctypes.byref(stat)):
                return int(stat.ullAvailPhys)
            return None
        if sys.platform.startswith('linux'):
            with open('/proc/meminfo', 'r') as f:
                for line in f:
                    if line.startswith('MemAvailable:'):
                        return int(line.split()[1]) * 1024
        return None
    except Exception:
        return None


def default_workers():
    """Default worker count: min(4, ideal thread count) (Q4)."""
    try:
        from qgis.PyQt.QtCore import QThread
        cores = int(QThread.idealThreadCount())
    except Exception:
        cores = 0
    return max(1, min(4, cores if cores > 0 else 4))


def suggest_workers(n_user, est_per_job, budget_bytes):
    """Largest worker count ≤ *n_user* whose total estimate fits *budget*.

    Soft (design §8.3): always returns ≥ 1 even when a single job exceeds
    the budget — the dialog warns, the user decides.
    """
    try:
        n_user = max(1, int(n_user))
        est = int(est_per_job)
        budget = int(budget_bytes)
    except (TypeError, ValueError):
        return max(1, int(n_user or 1))
    if est <= 0 or budget <= 0:
        return n_user
    return max(1, min(n_user, budget // est))


# ═════════════════════════════════════════════════════════════════════════════
# pre-checks — clear per-file / per-batch failures (design §7.4)
# ═════════════════════════════════════════════════════════════════════════════

def precheck_base(base_params, self_mask=False):
    """Validate settings once for the whole batch.  Returns an error
    string, or None.  Bad settings must never produce N identical
    per-file failures."""
    mode = int(base_params.get('mode', 1) or 1)
    if mode == 1:
        try:
            normalize_conditions(base_params, None)
        except ValueError as exc:
            return str(exc)
    elif mode == 2:
        mcond = str(base_params.get('mask_condition', 'compare')
                    or 'compare').strip().lower()
        try:
            if mcond == 'values':
                parse_mask_values(base_params.get('mask_values', ''))
            elif mcond == 'bits':
                parse_mask_bit_rules(base_params.get('mask_bit_rules', ''))
        except ValueError as exc:
            return str(exc)
        if not self_mask:
            return _precheck_mask_file(base_params)
    elif mode == 3:
        vpath = _source_path(base_params.get('vector_path', ''))
        if vpath:
            vpath = os.path.abspath(vpath)
            if not os.path.exists(vpath):
                return f'Vector file not found:\n{vpath}'
    return None


def _precheck_mask_file(base_params):
    mpath = _source_path(base_params.get('mask_path', ''))
    if not mpath:
        return 'No mask raster selected'
    mpath = os.path.abspath(mpath)
    if not os.path.exists(mpath):
        return f'Mask raster not found:\n{mpath}'
    mds = gdal.Open(mpath, gdal.GA_ReadOnly)
    if mds is None:
        return f'Cannot open mask raster:\n{mpath}'
    try:
        mb = max(1, int(base_params.get('mask_band', 1) or 1))
        if mb > mds.RasterCount:
            return (f'Mask band {mb} — the mask raster has '
                    f'{mds.RasterCount} band(s)')
    finally:
        mds = None
    return None


def precheck_input(path, base_params, self_mask=False):
    """Header-only checks for one input file.  Returns a failure reason
    or None.  The band-count check exists because the engine *clamps*
    out-of-range rule bands (normalize_conditions) — on a heterogeneous
    folder that would silently produce wrong results instead of failing."""
    ds = gdal.Open(path, gdal.GA_ReadOnly)
    if ds is None:
        return 'Cannot open raster'
    try:
        nb = ds.RasterCount
        if nb < 1:
            return 'Raster has no bands'
        mode = int(base_params.get('mode', 1) or 1)
        if mode == 1:
            try:
                rules, _logic = normalize_conditions(base_params, None)
            except ValueError as exc:
                return str(exc)
            need = max(referenced_bands(rules), default=1)
            if nb < need:
                return f'Needs ≥{need} bands — file has {nb}'
        elif mode == 2 and self_mask:
            mb = max(1, int(base_params.get('mask_band', 1) or 1))
            if mb > nb:
                return f'Mask band {mb} — file has {nb} band(s)'
    finally:
        ds = None
    return None


# ═════════════════════════════════════════════════════════════════════════════
# runner
# ═════════════════════════════════════════════════════════════════════════════

class FileResult:
    """Outcome of one batch file.

    ``status`` is one of:
      ``ok``          — written successfully (``stats``/``warnings`` set)
      ``failed``      — engine or pre-check failure (``message`` = reason)
      ``skipped``     — skip-existing hit (§6.3)
      ``not_started`` — cancelled before the file began
      ``cancelled``   — cancelled while the file was running (the engine
                        removed its partial output)
    """

    __slots__ = ('rel_path', 'status', 'message', 'stats', 'warnings',
                 'out_path')

    def __init__(self, rel_path, status, message='', stats=None,
                 warnings=None, out_path=''):
        self.rel_path = rel_path
        self.status = status
        self.message = message
        self.stats = stats or {}
        self.warnings = warnings or []
        self.out_path = out_path

    @property
    def ok(self):
        return self.status == 'ok'


class BatchFileRunnable(QRunnable):
    """One file's job; runs entirely on a pool thread."""

    def __init__(self, runner, rel_path, in_path, out_path):
        super().__init__()
        self._runner = runner
        self.rel_path = rel_path
        self.in_path = in_path
        self.out_path = out_path
        self.setAutoDelete(True)

    def run(self):
        result = self._runner._execute_one(
            self.rel_path, self.in_path, self.out_path)
        self._runner._account(result)


class BatchRunner(QObject):
    """Runs a planned file list through a fixed-size QThreadPool.

    Signals (queued to the GUI thread):
      ``jobStarted(str)``     — a file's job began (relative path)
      ``fileDone(object)``    — one :class:`FileResult`
      ``progress(int, int)``  — (files accounted for, total)
      ``finished(object)``    — summary dict when every file is accounted
                                for, or immediately with ``{'error': ...}``
                                when the batch settings are unusable.
    """

    jobStarted = pyqtSignal(str)
    fileDone = pyqtSignal(object)
    progress = pyqtSignal(int, int)
    finished = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pool = None
        self._lock = threading.Lock()
        self._running = {}          # id(task) -> task (for cancel)
        self._cancel = False
        self._jobs = []
        self._base = {}
        self._self_mask = False
        self._skip_existing = True
        self._task_factory = MaskQTask
        self._total = 0
        self._accounted = 0
        self._counts = {'ok': 0, 'failed': 0, 'skipped': 0,
                        'not_started': 0, 'cancelled': 0}
        self._t0 = 0.0
        self._gdal_saved = None
        self._gdal_set = False
        self._started = False

    # ── state ────────────────────────────────────────────────────────────────

    def is_running(self):
        return self._started and self._accounted < self._total

    # ── control ──────────────────────────────────────────────────────────────

    def start(self, jobs, base_params, workers, skip_existing=True,
              self_mask=False, task_factory=None):
        """Queue ``jobs`` = ``[(rel_path, in_abs, out_abs), ...]``.

        Returns False (and emits ``finished`` with ``{'error': ...}``)
        when the settings/mask are unusable — nothing is queued then.
        """
        if self._started and self._accounted < self._total:
            raise RuntimeError('Batch already running')
        self._t0 = time.time()
        err = precheck_base(base_params, self_mask=self_mask)
        if err:
            self.finished.emit(self._summary(error=err))
            return False
        self._cancel = False
        self._jobs = [(rel, os.path.abspath(inp), os.path.abspath(out))
                      for rel, inp, out in jobs]
        self._base = dict(base_params)
        self._self_mask = bool(self_mask)
        self._skip_existing = bool(skip_existing)
        self._task_factory = task_factory or MaskQTask
        self._total = len(self._jobs)
        self._accounted = 0
        self._counts = {'ok': 0, 'failed': 0, 'skipped': 0,
                        'not_started': 0, 'cancelled': 0}
        # Release the previous (idle) pool; a new one is created below.
        old, self._pool = self._pool, None
        if old is not None:
            try:
                old.deleteLater()
            except RuntimeError:
                pass
        if not self._jobs:
            self._started = False
            self.finished.emit(self._summary())
            return True
        self._started = True
        # §7.3: one GDAL thread per worker.  GDAL_NUM_THREADS is
        # process-global — saved here, restored when the batch ends.
        try:
            self._gdal_saved = gdal.GetConfigOption('GDAL_NUM_THREADS')
            gdal.SetConfigOption('GDAL_NUM_THREADS', '1')
            self._gdal_set = True
        except Exception:
            self._gdal_set = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, int(workers)))
        for rel, inp, out in self._jobs:
            self._pool.start(BatchFileRunnable(self, rel, inp, out))
        return True

    def cancel(self):
        """Cooperatively cancel: queued files are not started; running
        tasks abort at the next strip boundary (partials removed)."""
        self._cancel = True
        with self._lock:
            tasks = list(self._running.values())
        for t in tasks:
            try:
                t.cancel()
            except Exception as exc:
                _swallow('batch.py:cancel', exc)

    def shutdown(self, block=True, timeout_ms=15000):
        """Cancel + (optionally) wait for every job to account, then
        restore the GDAL thread config.  Safe to call when idle."""
        self.cancel()
        pool = self._pool
        self._pool = None
        done_ok = False
        if pool is not None and block:
            try:
                done_ok = bool(pool.waitForDone(int(timeout_ms)))
            except RuntimeError:
                pass
            if not done_ok:
                QgsMessageLog.logMessage(
                    'MaskQ batch: shutdown timed out waiting for jobs to '
                    'abort.', _CAT, Qgis.MessageLevel.Warning)
        if pool is not None and done_ok:
            # Only delete an idle pool — never one with jobs in flight.
            try:
                pool.deleteLater()
            except RuntimeError:
                pass
        self._restore_gdal_threads()

    # ── internals ────────────────────────────────────────────────────────────

    def _execute_one(self, rel, in_path, out_path):
        """Run one file's job on a pool thread.  Never raises.

        The last-resort wrapper guarantees every job is accounted for:
        an unexpected exception becomes an isolated ``failed`` result
        instead of a missing count that would hang the batch (no
        ``finished`` would ever fire).
        """
        try:
            return self._run_one(rel, in_path, out_path)
        except Exception as exc:      # pragma: no cover — safety net
            return FileResult(rel, 'failed',
                              f'{type(exc).__name__}: {exc}',
                              out_path=out_path)

    def _run_one(self, rel, in_path, out_path):
        self.jobStarted.emit(rel)
        if self._cancel:
            return FileResult(rel, 'not_started',
                              'Batch cancelled before this file started',
                              out_path=out_path)
        if self._skip_existing and os.path.exists(out_path):
            return FileResult(rel, 'skipped', 'Output already exists',
                              out_path=out_path)
        try:
            d = os.path.dirname(out_path)
            if d:
                os.makedirs(d, exist_ok=True)
        except OSError as exc:
            return FileResult(rel, 'failed',
                              f'Cannot create output folder: {exc}',
                              out_path=out_path)
        err = precheck_input(in_path, self._base, self._self_mask)
        if err:
            return FileResult(rel, 'failed', err, out_path=out_path)

        params = build_file_params(self._base, in_path, out_path,
                                   self_mask=self._self_mask)
        task = self._task_factory(
            f'MaskQ batch: {os.path.basename(rel)}', params)
        with self._lock:
            self._running[id(task)] = task
        try:
            ok = task.run()
        finally:
            with self._lock:
                self._running.pop(id(task), None)
        if task.isCanceled():
            # Cooperative cancel — the engine removes partial outputs.
            return FileResult(rel, 'cancelled',
                              'Batch cancelled during this file',
                              out_path=out_path)
        if ok:
            return FileResult(rel, 'ok', '',
                              stats=task.result_stats,
                              warnings=list(getattr(task, 'warnings', [])
                                            or []),
                              out_path=out_path)
        exc = getattr(task, 'exception', None)
        msg = str(exc) if exc else 'Unknown error'
        return FileResult(rel, 'failed', msg, out_path=out_path)

    def _account(self, result):
        """Thread-safe accounting; emits the queued UI signals."""
        with self._lock:
            self._counts[result.status] = \
                self._counts.get(result.status, 0) + 1
            self._accounted += 1
            done, total = self._accounted, self._total
            counts = dict(self._counts)
        self.fileDone.emit(result)
        self.progress.emit(done, total)
        if done >= total and total > 0:
            summary = self._summary(**counts)
            self._log_summary(summary)
            self.finished.emit(summary)
            self._restore_gdal_threads()

    def _summary(self, **counts):
        s = {'total': self._total,
             'elapsed_s': time.time() - self._t0 if self._t0 else 0.0,
             'was_cancelled': bool(self._cancel)}
        s.update({'ok': 0, 'failed': 0, 'skipped': 0,
                  'not_started': 0, 'cancelled': 0})
        s.update(counts)
        return s

    def _log_summary(self, summary):
        QgsMessageLog.logMessage(
            'MaskQ batch finished: {ok} ok · {failed} failed · '
            '{skipped} skipped · {not_started} not started · '
            '{cancelled} cancelled'.format(**summary),
            _CAT, Qgis.MessageLevel.Info)

    def _restore_gdal_threads(self):
        if not self._gdal_set:
            return
        self._gdal_set = False
        try:
            gdal.SetConfigOption('GDAL_NUM_THREADS', self._gdal_saved)
        except Exception as exc:
            _swallow('batch.py:_restore_gdal_threads', exc)
        self._gdal_saved = None
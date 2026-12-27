# -*- coding: utf-8 -*-
"""
batch_dialog.py — MaskQ batch processing dialog (Phase 4.5, step B2).

A thin UI over ``maskq/batch.py`` and the panel's frozen settings
snapshot (design: ``BATCH_DESIGN.md`` §3).  All heavy lifting — scanning,
the worker pool, cancel, the memory model — lives in ``batch.py``; this
file only builds widgets and routes signals.

Lifecycle: the panel owns one dialog (``panel._batch_dialog``), created
on the first "Batch…" click and reused afterwards.  ``cleanup()`` calls
``shutdown_and_close()`` so a running batch is always cancelled and
waited for before the panel/runner objects die.
"""
import os

from qgis.PyQt.QtCore import Qt, QThread, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog,
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QMessageBox, QProgressBar, QPushButton, QRadioButton,
    QSpinBox, QVBoxLayout,
)
from qgis.core import (
    QgsMessageLog, Qgis, QgsProject, QgsRasterLayer, QgsSettings,
)

from . import batch
from .task import normalize_conditions, referenced_bands

_CAT = 'MaskQ'
_SET = 'MaskQ/batch/'

# GDAL data type → bytes per pixel (for the RAM estimate).
_ITEMSIZE = {1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 8}

# The file-list dialog caps its rows (design §3.2).
_LIST_CAP = 5000

# "Load outputs into project" warns above this many files (Q6).
_LOAD_WARN_COUNT = 100


def _swallow(where, exc):
    """Log an error that is deliberately not raised (best-effort paths)."""
    QgsMessageLog.logMessage(
        f'Suppressed error at {where}: {exc}', _CAT, Qgis.MessageLevel.Warning)


def _human_bytes(n):
    """1234567 → '1.2 MB' (never raises on junk input)."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return '?'
    for unit in ('B', 'KB', 'MB', 'GB'):
        if abs(n) < 1024.0 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024.0
    return f'{n:.1f} TB'


def _elapsed_hms(seconds):
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return ''
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f'{h:d}:{m:02d}:{sec:02d}' if h else f'{m:d}:{sec:02d}'


def _settings_bool(qs, key, default):
    v = qs.value(key, None)
    if v is None:
        return bool(default)
    return str(v).lower() not in ('false', '0', 'no', '')


class BatchDialog(QDialog):
    """The "Batch…" dialog (design §3.2)."""

    def __init__(self, panel, parent=None):
        super().__init__(parent or panel.iface.mainWindow())
        self.panel = panel
        self.setWindowTitle('MaskQ — Batch processing')
        self.setMinimumWidth(520)
        self.resize(580, 700)

        self._runner = None
        self._scan = None          # last ScanResult
        self._jobs = []            # planned (rel, in_abs, out_abs)
        self._out_root = ''
        self._failures = []        # FileResults worth listing
        self._running = False
        self._suggested = None     # suggested worker count, or None

        self._build_ui()
        self._load_settings()
        self._update_scan_enabled()

    # ── UI construction ──────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # ── settings (read-only summary of the panel state) ──────────────
        grp = QGroupBox('Settings from panel (read-only)')
        gl = QVBoxLayout(grp)
        self.lbl_summary = QLabel('')
        self.lbl_summary.setWordWrap(True)
        self.lbl_summary.setTextFormat(Qt.TextFormat.PlainText)
        gl.addWidget(self.lbl_summary)
        hint = QLabel('Conditions are fixed for this run — '
                      'change them in the main panel.')
        hint.setWordWrap(True)
        hint.setStyleSheet('color: palette(mid);')
        gl.addWidget(hint)
        root.addWidget(grp)

        # ── input ─────────────────────────────────────────────────────────
        grp = QGroupBox('Input')
        gl = QGridLayout(grp)
        gl.setContentsMargins(8, 8, 8, 8)
        gl.addWidget(QLabel('Folder'), 0, 0)
        self.edt_in = QLineEdit()
        self.edt_in.setToolTip('Folder to scan for input rasters')
        gl.addWidget(self.edt_in, 0, 1)
        self.btn_in_browse = QPushButton('Browse…')
        self.btn_in_browse.clicked.connect(self._browse_in)
        gl.addWidget(self.btn_in_browse, 0, 2)

        self.chk_recursive = QCheckBox('Recursive')
        self.chk_recursive.setChecked(True)
        gl.addWidget(self.chk_recursive, 1, 0, 1, 2)

        gl.addWidget(QLabel('Include'), 2, 0)
        self.edt_include = QLineEdit()
        self.edt_include.setText('*.tif *.tiff')
        self.edt_include.setToolTip(
            'Glob patterns (comma/space separated) selecting input files.\n'
            'A pattern with a slash matches the relative path, '
            'otherwise the file name.')
        gl.addWidget(self.edt_include, 2, 1, 1, 2)

        gl.addWidget(QLabel('Exclude'), 3, 0)
        self.edt_exclude = QLineEdit()
        self.edt_exclude.setToolTip(
            'Glob patterns to skip, e.g. *quicklook* or sub/*_mask.tif')
        gl.addWidget(self.edt_exclude, 3, 1, 1, 2)

        row = QHBoxLayout()
        self.btn_scan = QPushButton('Scan')
        self.btn_scan.clicked.connect(self._on_scan)
        row.addWidget(self.btn_scan)
        self.lbl_scan = QLabel('Select both folders, then Scan.')
        self.lbl_scan.setWordWrap(True)
        row.addWidget(self.lbl_scan, 1)
        self.btn_show_list = QPushButton('Show list…')
        self.btn_show_list.setEnabled(False)
        self.btn_show_list.clicked.connect(self._on_show_list)
        row.addWidget(self.btn_show_list)
        gl.addLayout(row, 4, 0, 1, 3)
        root.addWidget(grp)

        # ── output ────────────────────────────────────────────────────────
        grp = QGroupBox('Output')
        gl = QGridLayout(grp)
        gl.setContentsMargins(8, 8, 8, 8)
        gl.addWidget(QLabel('Folder'), 0, 0)
        self.edt_out = QLineEdit()
        self.edt_out.setToolTip('Results are written here')
        gl.addWidget(self.edt_out, 0, 1)
        self.btn_out_browse = QPushButton('Browse…')
        self.btn_out_browse.clicked.connect(self._browse_out)
        gl.addWidget(self.btn_out_browse, 0, 2)

        self.chk_mirror = QCheckBox('Mirror subfolders')
        self.chk_mirror.setChecked(True)
        self.chk_mirror.setToolTip(
            'input/a/b/x.tif → output/a/b/x.tif (always stem + .tif)')
        gl.addWidget(self.chk_mirror, 1, 0, 1, 3)

        self.chk_skip = QCheckBox('Skip existing outputs')
        self.chk_skip.setChecked(True)
        self.chk_skip.setToolTip(
            'Never touch a file that already exists at the output path — '
            'makes re-runs resume-friendly. Skipped files are not checked '
            'against the current settings.')
        gl.addWidget(self.chk_skip, 2, 0, 1, 3)

        self.chk_load = QCheckBox('Load outputs into project')
        self.chk_load.setToolTip(
            'Off by default — a batch never loads hundreds of rasters '
            'unless you ask for it.')
        self.chk_load.stateChanged.connect(self._update_load_warning)
        gl.addWidget(self.chk_load, 3, 0, 1, 3)

        self.lbl_load_warn = QLabel('')
        self.lbl_load_warn.setWordWrap(True)
        self.lbl_load_warn.hide()
        gl.addWidget(self.lbl_load_warn, 4, 0, 1, 3)

        # Mask source (Raster Mask mode only) — design §4.3.
        self.grp_mask_source = QGroupBox('Mask source')
        ml = QVBoxLayout(self.grp_mask_source)
        ml.setContentsMargins(8, 4, 8, 4)
        self.rb_fixed_mask = QRadioButton('Fixed mask raster (panel setting)')
        self.rb_self_mask = QRadioButton(
            'Use each input as its own mask (same-stack QA)')
        self.rb_self_mask.setToolTip(
            'For multi-band stacks with an embedded QA/cloud band: the '
            'input file is also the mask. The output is never written '
            'over the input.')
        # Same parent → automatically mutually exclusive; no QButtonGroup
        # needed (avoids its Qt5/Qt6 constructor differences).
        self.rb_fixed_mask.setChecked(True)
        ml.addWidget(self.rb_fixed_mask)
        ml.addWidget(self.rb_self_mask)
        self.grp_mask_source.hide()
        gl.addWidget(self.grp_mask_source, 5, 0, 1, 3)
        root.addWidget(grp)

        # ── run ───────────────────────────────────────────────────────────
        grp = QGroupBox('Run')
        gl = QGridLayout(grp)
        gl.setContentsMargins(8, 8, 8, 8)
        gl.addWidget(QLabel('Workers'), 0, 0)
        self.spn_workers = QSpinBox()
        self.spn_workers.setRange(1, 16)
        self.spn_workers.setValue(batch.default_workers())
        self.spn_workers.setToolTip(
            'Parallel jobs. GDAL runs with 1 thread per worker during a '
            'batch (GDAL_NUM_THREADS=1, restored afterwards).')
        self.spn_workers.valueChanged.connect(
            self._update_estimate_label)
        gl.addWidget(self.spn_workers, 0, 1)
        self.lbl_cores = QLabel('')
        gl.addWidget(self.lbl_cores, 0, 2)
        self.btn_use_suggested = QPushButton('Use suggested')
        self.btn_use_suggested.hide()
        self.btn_use_suggested.clicked.connect(self._use_suggested)
        gl.addWidget(self.btn_use_suggested, 0, 3)

        self.lbl_est = QLabel('')
        self.lbl_est.setWordWrap(True)
        gl.addWidget(self.lbl_est, 1, 0, 1, 4)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setFormat('%v / %m files')
        gl.addWidget(self.bar, 2, 0, 1, 4)

        self.lbl_current = QLabel('')
        self.lbl_current.setWordWrap(True)
        gl.addWidget(self.lbl_current, 3, 0, 1, 4)

        row = QHBoxLayout()
        self.btn_run = QPushButton('Run')
        self.btn_run.setEnabled(False)
        self.btn_run.clicked.connect(self._on_run)
        self.btn_cancel = QPushButton('Cancel')
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._on_cancel)
        row.addStretch()
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_run)
        gl.addLayout(row, 4, 0, 1, 4)
        root.addWidget(grp)

        # ── result ────────────────────────────────────────────────────────
        grp = QGroupBox('Result')
        gl = QHBoxLayout(grp)
        self.lbl_result = QLabel('')
        self.lbl_result.setWordWrap(True)
        gl.addWidget(self.lbl_result, 1)
        self.btn_details = QPushButton('Details…')
        self.btn_details.setEnabled(False)
        self.btn_details.clicked.connect(self._on_details)
        gl.addWidget(self.btn_details)
        self.btn_open_out = QPushButton('Open output folder')
        self.btn_open_out.setEnabled(False)
        self.btn_open_out.clicked.connect(self._on_open_out)
        gl.addWidget(self.btn_open_out)
        root.addWidget(grp)

        # ── close ─────────────────────────────────────────────────────────
        row = QHBoxLayout()
        row.addStretch()
        self.btn_close = QPushButton('Close')
        self.btn_close.clicked.connect(self.close)
        row.addWidget(self.btn_close)
        root.addLayout(row)

        # Field changes re-check the Scan/Run gating; pattern/folder
        # edits void the previous scan until the user scans again.
        for w in (self.edt_in, self.edt_out):
            w.textChanged.connect(self._update_scan_enabled)
        self.chk_recursive.toggled.connect(self._invalidate_scan)
        self.chk_mirror.toggled.connect(self._invalidate_scan)
        self.edt_include.textChanged.connect(self._invalidate_scan)
        self.edt_exclude.textChanged.connect(self._invalidate_scan)

    # ── settings persistence ─────────────────────────────────────────────────

    def _load_settings(self):
        qs = QgsSettings()
        self.chk_recursive.setChecked(
            _settings_bool(qs, _SET + 'recursive', True))
        self.edt_include.setText(
            str(qs.value(_SET + 'include', '*.tif *.tiff')))
        self.edt_exclude.setText(str(qs.value(_SET + 'exclude', '')))
        self.chk_mirror.setChecked(_settings_bool(qs, _SET + 'mirror',
                                                  True))
        self.chk_skip.setChecked(_settings_bool(qs, _SET + 'skip', True))
        self.chk_load.setChecked(_settings_bool(qs, _SET + 'load', False))
        self.rb_self_mask.setChecked(
            _settings_bool(qs, _SET + 'self_mask', False))
        try:
            self.spn_workers.setValue(
                int(qs.value(_SET + 'workers', batch.default_workers())))
        except (TypeError, ValueError):
            pass
        ind = str(qs.value(_SET + 'in_dir', ''))
        outd = str(qs.value(_SET + 'out_dir', ''))
        if ind:
            self.edt_in.setText(ind)
        if outd:
            self.edt_out.setText(outd)

    def _save_settings(self):
        try:
            qs = QgsSettings()
            qs.setValue(_SET + 'recursive', self.chk_recursive.isChecked())
            qs.setValue(_SET + 'include', self.edt_include.text())
            qs.setValue(_SET + 'exclude', self.edt_exclude.text())
            qs.setValue(_SET + 'mirror', self.chk_mirror.isChecked())
            qs.setValue(_SET + 'skip', self.chk_skip.isChecked())
            qs.setValue(_SET + 'load', self.chk_load.isChecked())
            qs.setValue(_SET + 'workers', self.spn_workers.value())
            qs.setValue(_SET + 'self_mask',
                        self.rb_self_mask.isChecked())
            if self.edt_in.text().strip():
                qs.setValue(_SET + 'in_dir', self.edt_in.text().strip())
            if self.edt_out.text().strip():
                qs.setValue(_SET + 'out_dir', self.edt_out.text().strip())
        except Exception as exc:
            # cosmetic — never block the UI over settings
            _swallow('batch_dialog.py:_save_settings', exc)

    # ── summary / mode-dependent UI ──────────────────────────────────────────

    def refresh_summary(self):
        """Re-read the panel: settings rows, mask-source option, cores."""
        try:
            rows = self.panel.batch_settings_summary()
            self.lbl_summary.setText(
                '\n'.join(f'{k}:  {v}' for k, v in rows))
        except Exception:
            self.lbl_summary.setText('(panel settings unavailable)')
        try:
            is_rm = self.panel._mode_stack.currentIndex() == 1
        except RuntimeError:
            is_rm = False
        self.grp_mask_source.setVisible(is_rm)
        try:
            cores = int(QThread.idealThreadCount())
        except Exception:
            cores = 0
        self.lbl_cores.setText(
            f'{cores} core{"s" if cores != 1 else ""} detected'
            if cores > 0 else '')
        self._update_estimate_label()

    # ── browse ───────────────────────────────────────────────────────────────

    def _browse_in(self):
        d = QFileDialog.getExistingDirectory(
            self, 'Input folder', self.edt_in.text().strip() or os.getcwd())
        if d:
            self.edt_in.setText(d)

    def _browse_out(self):
        d = QFileDialog.getExistingDirectory(
            self, 'Output folder', self.edt_out.text().strip() or os.getcwd())
        if d:
            self.edt_out.setText(d)

    # ── scan ─────────────────────────────────────────────────────────────────

    def _invalidate_scan(self):
        """Folder/pattern edits void the previous scan until re-scanned."""
        self._scan = None
        self._jobs = []
        self.btn_show_list.setEnabled(False)
        self._update_scan_enabled()
        self._update_estimate_label()

    def _update_scan_enabled(self):
        both = bool(self.edt_in.text().strip()) and \
            bool(self.edt_out.text().strip())
        self.btn_scan.setEnabled(both and not self._running)
        has_files = bool(self._scan) and self._scan.count > 0
        self.btn_run.setEnabled(has_files and not self._running)
        self.btn_show_list.setEnabled(has_files and not self._running)

    def _on_scan(self):
        self._do_scan()

    def _do_scan(self):
        """(Re-)scan the input folder.  Returns the ScanResult or None."""
        in_root = self.edt_in.text().strip()
        out_root = self.edt_out.text().strip()
        self._out_root = out_root
        if not in_root or not out_root:
            self._set_scan_label('Select both an input and an output '
                                 'folder.')
            self._scan = None
            self._jobs = []
            self._update_scan_enabled()
            return None
        if os.path.normcase(os.path.normpath(in_root)) == \
                os.path.normcase(os.path.normpath(out_root)):
            self._set_scan_label('Input and output folders must differ.')
            self._scan = None
            self._jobs = []
            self._update_scan_enabled()
            return None

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            scan = batch.scan_input_folder(
                in_root,
                recursive=self.chk_recursive.isChecked(),
                include_pats=batch.parse_patterns(self.edt_include.text()),
                exclude_pats=batch.parse_patterns(self.edt_exclude.text()),
                output_root=out_root,
                mirror=self.chk_mirror.isChecked())
        finally:
            QApplication.restoreOverrideCursor()
        self._scan = scan
        self._jobs = batch.plan_jobs(scan, out_root,
                                     self.chk_mirror.isChecked())
        parts = [f'{scan.count} file{"s" if scan.count != 1 else ""}',
                 _human_bytes(scan.total_bytes)]
        if scan.subfolders:
            parts.append(f'{scan.subfolders} subfolder'
                         f'{"s" if scan.subfolders != 1 else ""}')
        notes = []
        if scan.conflicts:
            notes.append(f'{len(scan.conflicts)} output-name '
                         'conflict(s) skipped')
        if scan.errors:
            notes.append(f'{len(scan.errors)} scan error(s)')
        if notes:
            parts.append('; '.join(notes))
        self._set_scan_label(' · '.join(parts))
        self.btn_show_list.setEnabled(scan.count > 0)
        if scan.conflicts or scan.errors:
            for rel, kept in scan.conflicts[:10]:
                QgsMessageLog.logMessage(
                    f'Batch scan: skipped "{rel}" — same output name as '
                    f'"{kept}" (stem + .tif)', _CAT, Qgis.MessageLevel.Warning)
            for err in scan.errors[:10]:
                QgsMessageLog.logMessage(
                    f'Batch scan: {err}', _CAT, Qgis.MessageLevel.Warning)
        self._update_estimate_label()
        self._update_load_warning()
        self._update_scan_enabled()
        self._save_settings()
        return scan

    def _set_scan_label(self, text):
        self.lbl_scan.setText(text)

    def _on_show_list(self):
        if not self._scan:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle('Batch — input files')
        dlg.resize(620, 480)
        vl = QVBoxLayout(dlg)
        lw = QListWidget()
        for rel, _full, size in self._scan.files[:_LIST_CAP]:
            lw.addItem(f'{rel}   ({_human_bytes(size)})')
        if self._scan.count > _LIST_CAP:
            lw.addItem(f'… and {self._scan.count - _LIST_CAP} more')
        vl.addWidget(lw)
        row = QHBoxLayout()
        row.addStretch()
        btn = QPushButton('Close')
        btn.clicked.connect(dlg.accept)
        row.addWidget(btn)
        vl.addLayout(row)
        # Non-modal + delete-on-close: avoids the exec()/exec_() name
        # difference between PyQt5 and PyQt6 and never blocks tests.
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dlg.show()

    # ── memory estimate ──────────────────────────────────────────────────────

    def _est_bytes(self):
        """Per-worker RAM estimate from the first openable scanned file.

        Tries up to 5 jobs so one corrupt/unreadable file at the top of
        the list does not blank the estimate.
        """
        if not self._jobs:
            return 0
        from osgeo import gdal
        try:
            base = self.panel.batch_base_params()
        except Exception:
            base = None
        for _rel, in_path, _out in self._jobs[:5]:
            ds = None
            try:
                ds = gdal.Open(in_path, gdal.GA_ReadOnly)
                if ds is None or ds.RasterCount < 1:
                    continue
                itemsize = _ITEMSIZE.get(
                    ds.GetRasterBand(1).DataType, 4)
                bands = 1
                if base and int(base.get('mode', 1) or 1) == 1:
                    try:
                        rules, _logic = normalize_conditions(
                            base, ds.RasterCount)
                        bands = max(1, len(referenced_bands(rules)))
                    except Exception:
                        bands = 1
                return batch.estimate_job_bytes(
                    ds.RasterXSize, ds.RasterYSize, itemsize, bands)
            except Exception as exc:
                _swallow('batch_dialog.py:_est_bytes', exc)
                continue
            finally:
                ds = None
        return 0

    def _update_estimate_label(self):
        est = self._est_bytes() if self._jobs else 0
        self._suggested = None
        if est <= 0:
            self.lbl_est.setText('')
            self.btn_use_suggested.hide()
            return
        n = max(1, self.spn_workers.value())
        text = (f'est. {_human_bytes(est)}/file · '
                f'{_human_bytes(est * n)} total ({n} worker'
                f'{"s" if n != 1 else ""})')
        free = batch.free_memory_bytes()
        if free:
            budget = free // 2
            sugg = batch.suggest_workers(n, est, budget)
            if sugg < n:
                text += (f' · RAM budget {_human_bytes(budget)} — '
                         f'suggest {sugg}')
                self._suggested = sugg
        self.lbl_est.setText(text)
        if self._suggested is not None and not self._running:
            self.btn_use_suggested.show()
        else:
            self.btn_use_suggested.hide()

    def _use_suggested(self):
        if self._suggested:
            self.spn_workers.setValue(self._suggested)

    def _update_load_warning(self):
        n = self._scan.count if self._scan else 0
        if self.chk_load.isChecked() and n > _LOAD_WARN_COUNT:
            self.lbl_load_warn.setText(
                f'⚠  Loading {n} rasters into the project may slow QGIS '
                'down considerably.')
            self.lbl_load_warn.show()
        else:
            self.lbl_load_warn.hide()

    # ── run ──────────────────────────────────────────────────────────────────

    def _on_run(self):
        if self._running:
            return
        scan = self._do_scan()
        if scan is None:
            return
        if scan.count == 0:
            self.lbl_result.setText(
                'No matching input files — adjust the folders/patterns.')
            return
        base = self.panel.batch_base_params()
        if base is None:
            self.lbl_result.setText(
                'Panel settings are incomplete — fix the panel, then '
                'press Run again.')
            return
        self._failures = []
        self.lbl_result.setText('')
        self.btn_details.setEnabled(False)

        self._runner = batch.BatchRunner(self)
        self._runner.jobStarted.connect(self._on_job_started)
        self._runner.fileDone.connect(self._on_file_done)
        self._runner.progress.connect(self._on_progress)
        self._runner.finished.connect(self._on_finished)

        self._set_running(True)
        self.bar.setMaximum(max(1, scan.count))
        self.bar.setValue(0)
        self.lbl_current.setText('Starting…')
        self_mask = (self.rb_self_mask.isChecked() and
                     int(base.get('mode', 1) or 1) == 2)
        self._runner.start(
            self._jobs, base, self.spn_workers.value(),
            skip_existing=self.chk_skip.isChecked(),
            self_mask=self_mask)
        # A precheck failure emits finished() synchronously and has
        # already restored the UI via _on_finished.

    def _set_running(self, on):
        self._running = bool(on)
        for w in (self.edt_in, self.btn_in_browse, self.edt_out,
                  self.btn_out_browse, self.chk_recursive,
                  self.edt_include, self.edt_exclude, self.btn_scan,
                  self.btn_show_list, self.chk_mirror, self.chk_skip,
                  self.chk_load, self.spn_workers, self.btn_run,
                  self.rb_fixed_mask, self.rb_self_mask):
            try:
                w.setEnabled(not on)
            except RuntimeError:
                return
        if not on:
            self._update_scan_enabled()
        self.btn_cancel.setEnabled(on)
        self.btn_use_suggested.hide()
        self.bar.setVisible(True)

    def _on_job_started(self, rel):
        if self._running:
            self.lbl_current.setText(f'Current: {rel}')

    def _on_progress(self, done, total):
        self.bar.setMaximum(max(1, total))
        self.bar.setValue(done)

    def _on_file_done(self, res):
        if res.status == 'ok':
            if res.warnings:
                for w in res.warnings:
                    QgsMessageLog.logMessage(
                        f'{res.rel_path}: {w}', _CAT, Qgis.MessageLevel.Warning)
            if self.chk_load.isChecked():
                self._load_result(res)
        else:
            self._failures.append(res)

    def _load_result(self, res):
        try:
            name = os.path.splitext(os.path.basename(res.out_path))[0]
            lyr = QgsRasterLayer(res.out_path, name)
            if lyr.isValid():
                QgsProject.instance().addMapLayer(lyr)
        except Exception as exc:
            # loading is a convenience — never fail a job over it
            _swallow('batch_dialog.py:_load_result', exc)

    def _on_finished(self, summary):
        self._set_running(False)
        summary = summary or {}
        if summary.get('error'):
            self.lbl_result.setText(
                f'Batch not started: {summary["error"]}')
            return
        parts = [f'{summary.get("ok", 0)} succeeded']
        for key, word in (('skipped', 'skipped'), ('failed', 'failed'),
                          ('not_started', 'not started'),
                          ('cancelled', 'cancelled')):
            if summary.get(key):
                parts.append(f'{summary[key]} {word}')
        prefix = 'Cancelled — ' if summary.get('was_cancelled') else ''
        el = _elapsed_hms(summary.get('elapsed_s', 0.0))
        self.lbl_result.setText(
            prefix + ' · '.join(parts) + (f'   ({el})' if el else ''))
        self.btn_details.setEnabled(bool(self._failures))
        self.btn_open_out.setEnabled(
            bool(self._out_root) and os.path.isdir(self._out_root))
        self.lbl_current.setText('')

    def _on_cancel(self):
        if self._runner is not None:
            self._runner.cancel()
            self.btn_cancel.setEnabled(False)
            self.lbl_current.setText('Cancelling…')

    # ── result helpers ───────────────────────────────────────────────────────

    def _on_details(self):
        dlg = QDialog(self)
        dlg.setWindowTitle('MaskQ batch — details')
        dlg.resize(640, 420)
        vl = QVBoxLayout(dlg)
        lw = QListWidget()
        for res in self._failures:
            lw.addItem(f'[{res.status}]  {res.rel_path}')
            if res.message:
                lw.addItem(f'      {res.message}')
        if not lw.count():
            lw.addItem('No failures.')
        vl.addWidget(lw)
        row = QHBoxLayout()
        row.addStretch()
        btn = QPushButton('Close')
        btn.clicked.connect(dlg.accept)
        row.addWidget(btn)
        vl.addLayout(row)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dlg.show()

    def _on_open_out(self):
        if self._out_root and os.path.isdir(self._out_root):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._out_root))

    # ── close / shutdown ─────────────────────────────────────────────────────

    def closeEvent(self, event):
        runner = self._runner
        if runner is not None and runner.is_running():
            ans = QMessageBox.question(
                self, 'MaskQ — batch running',
                'A batch is still running.\nCancel it and close?',
                QMessageBox.StandardButton.Yes |
                QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            runner.shutdown(block=True, timeout_ms=15000)
        self._save_settings()
        event.accept()

    def shutdown_and_close(self):
        """Cancel + wait for any running batch, then close (panel unload)."""
        runner = self._runner
        if runner is not None:
            runner.shutdown(block=True, timeout_ms=15000)
        self._save_settings()
        self.close()
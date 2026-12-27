# -*- coding: utf-8 -*-
"""
histogram.py  —  Collapsible interactive histogram for MaskQ.

Pure Qt / QPainter.  No matplotlib.  No external dependencies.

Public API (used by panel.py only):
    section = HistogramSection(parent)
    section.range_changed  pyqtSignal(float, float)  — emitted on handle drag
    section.set_data(counts, dmin, dmax, n_samples)  — feed bin counts
    section.set_range(lo, hi)                         — sync from spinboxes
    section.set_threshold(op, val)                    — threshold mode
    section.set_range_mode()                          — back to range mode
    section.set_loading()                             — show spinner text
    section.is_expanded() -> bool
"""
import numpy as np

from qgis.PyQt.QtCore    import Qt, pyqtSignal, QRectF, QPointF
from qgis.PyQt.QtGui     import (QPainter, QColor, QPen, QBrush,
                                  QFont, QPainterPath,
                                  QFontMetrics, QCursor, QPalette)
from qgis.PyQt.QtWidgets import (QWidget, QVBoxLayout, QPushButton,
                                  QSizePolicy, QFrame, QLabel)

from .compat import event_xy

# ── colour palette (matches panel.py) ────────────────────────────────────────
_G = '#589632'   # brand green — used for handle and threshold line colours

_COL_BAR      = QColor(100, 150, 200, 160)
_COL_KEEP     = QColor(88,  150,  50,  55)
_COL_KEEP_BDR = QColor(88,  150,  50, 190)
_COL_THR      = QColor(88,  150,  50, 190)
_COL_HANDLE   = QColor(88,  150,  50, 255)
_COL_HANDLE_H = QColor(115, 168,  67, 255)
_COL_GRID     = QColor(200, 210, 200, 110)

_MIN_H     = 110
_HANDLE_HIT = 12


import logging as _logging


def _swallow(where, exc):
    """Log an error that is deliberately not raised (pure-Qt module)."""
    _logging.getLogger('MaskQ').warning(
        'Suppressed error at %s: %s', where, exc)


def _fmt(v):
    """Compact axis tick label."""
    if v == 0:
        return '0'
    if abs(v) >= 1e5 or (abs(v) < 0.001 and v != 0):
        return f'{v:.2e}'
    if abs(v) >= 100:
        return f'{v:.0f}'
    if abs(v) >= 10:
        return f'{v:.1f}'
    return f'{v:.3g}'


# ── drawing canvas ────────────────────────────────────────────────────────────

class _HistCanvas(QWidget):
    """
    Draws the histogram with interactive handles (range mode) or a threshold
    line (threshold mode).  Emits range_changed(lo, hi) while dragging.
    """
    range_changed = pyqtSignal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(_MIN_H)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

        # Histogram data (set via set_data)
        self._counts   = np.array([], dtype=np.float64)
        self._dmin     = 0.0
        self._dmax     = 1.0

        # Range handles
        self._lo       = 0.0
        self._hi       = 1.0
        # Range handle operators — controls solid (inclusive) vs dashed
        # (strict) handle line, mirroring threshold-mode convention.
        self._min_op   = '≥'   # '≥' or '>'  → applies to lo
        self._max_op   = '≤'   # '≤' or '<'  → applies to hi

        # Threshold visualisation
        self._vis_mode = 'range'   # 'range' | 'threshold'
        self._thr_op   = '>'
        self._thr_val  = 0.0

        # Mouse interaction state
        self._dragging = None   # 'lo' | 'hi' | 'thr' | None
        self._hover    = None   # 'lo' | 'hi' | None

        # Plot area margins in pixels (left, right, top, bottom)
        self._ml, self._mr, self._mt, self._mb = 8, 8, 8, 20

    # ── public API ────────────────────────────────────────────────────────────

    def set_data(self, counts, dmin, dmax):
        self._counts = np.asarray(counts, dtype=np.float64)
        self._dmin   = float(dmin)
        self._dmax   = float(dmax)
        # Reset handles to cover the full data range so they are
        # immediately draggable — both handles start at opposite ends.
        self._lo = float(dmin)
        self._hi = float(dmax)
        self.repaint()

    def set_range(self, lo, hi):
        self._lo = max(self._dmin, min(float(lo), self._dmax))
        self._hi = max(self._dmin, min(float(hi), self._dmax))
        self.repaint()

    def set_range_ops(self, min_op, max_op):
        """Set the comparison operators used for the Min/Max handles.

        Controls solid (inclusive: ≥ ≤) vs dashed (strict: > <) handle
        line style, matching threshold-mode's convention.
        """
        self._min_op = min_op
        self._max_op = max_op
        self.repaint()

    def set_range_mode(self):
        self._vis_mode = 'range'
        self.repaint()

    def set_threshold(self, op, val):
        self._vis_mode = 'threshold'
        self._thr_op   = op
        self._thr_val  = float(val)
        self.repaint()

    # ── coordinate helpers ────────────────────────────────────────────────────

    def _plot_rect(self):
        return QRectF(self._ml, self._mt,
                      self.width()  - self._ml - self._mr,
                      self.height() - self._mt - self._mb)

    def _d2x(self, val):
        r    = self._plot_rect()
        span = self._dmax - self._dmin
        if span == 0:
            return r.center().x()
        return r.left() + (val - self._dmin) / span * r.width()

    def _x2d(self, px):
        r    = self._plot_rect()
        span = self._dmax - self._dmin
        if r.width() == 0:
            return self._dmin
        raw = self._dmin + (px - r.left()) / r.width() * span
        return max(self._dmin, min(raw, self._dmax))

    def _handle_x(self, side):
        return self._d2x(self._lo if side == 'lo' else self._hi)

    def _hit_side(self, mx):
        if self._dmax == self._dmin:
            return None      # constant data: handles cannot move
        lx = self._handle_x('lo')
        hx = self._handle_x('hi')
        dl = abs(mx - lx)
        dh = abs(mx - hx)
        if dl <= _HANDLE_HIT and dl <= dh:
            return 'lo'
        if dh <= _HANDLE_HIT:
            return 'hi'
        return None

    # ── painting ──────────────────────────────────────────────────────────────

    def paintEvent(self, event):
        p   = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r   = self._plot_rect()
        pw  = int(r.width())
        ph  = int(r.height())
        ox  = r.left()
        oy  = r.top()
        bot = r.bottom()

        # Resolve palette once per paint — adapts to dark/light theme
        pal = self.palette()
        # Backgrounds
        p.fillRect(self.rect(), pal.color(QPalette.ColorRole.Window))
        p.fillRect(int(ox), int(oy), pw, ph, pal.color(QPalette.ColorRole.Base))

        constant = (self._dmax == self._dmin)
        if len(self._counts) == 0:
            p.setPen(pal.color(QPalette.ColorRole.PlaceholderText))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, 'Loading…')
            p.end()
            return

        max_c = self._counts.max() if self._counts.max() > 0 else 1

        # Horizontal grid lines
        p.setPen(QPen(_COL_GRID, 0.8))
        for frac in (0.25, 0.5, 0.75, 1.0):
            y = bot - frac * ph
            p.drawLine(QPointF(ox, y), QPointF(ox + pw, y))

        # Histogram bars
        nb = len(self._counts)
        bw = pw / nb
        p.setPen(Qt.PenStyle.NoPen)
        for i, cnt in enumerate(self._counts):
            bh = (cnt / max_c) * ph
            p.fillRect(QRectF(ox + i * bw, bot - bh, bw + 0.5, bh), _COL_BAR)

        # ── mode-specific overlay ─────────────────────────────────────────────
        if self._vis_mode == 'range':
            lx = self._d2x(self._lo)
            hx = self._d2x(self._hi)
            if constant:
                # Every pixel holds the same value; shade the whole plot when
                # both inclusive boundaries keep it.
                kept = (self._min_op in ('≥', '>=') and
                        self._max_op in ('≤', '<='))
                if kept:
                    keep_r = QRectF(ox, oy, pw, ph)
                    p.fillRect(keep_r, _COL_KEEP)
                    p.setPen(QPen(_COL_KEEP_BDR, 1.2))
                    p.drawRect(keep_r)
            elif hx > lx:
                keep_r = QRectF(lx, oy, hx - lx, ph)
                p.fillRect(keep_r, _COL_KEEP)
                p.setPen(QPen(_COL_KEEP_BDR, 1.2))
                p.drawRect(keep_r)
        else:
            # Threshold — shade kept half, draw dashed vertical line + label
            tx  = self._d2x(self._thr_val)
            op  = self._thr_op
            shade = None
            if constant:
                v = self._dmin
                passes = {
                    '>':  v > self._thr_val,
                    '≥':  v >= self._thr_val,
                    '>=': v >= self._thr_val,
                    '<':  v < self._thr_val,
                    '≤':  v <= self._thr_val,
                    '<=': v <= self._thr_val,
                    '=':  v == self._thr_val,
                    '≠':  v != self._thr_val,
                    '!=': v != self._thr_val,
                }.get(op, False)
                if passes:
                    shade = QRectF(ox, oy, pw, ph)
            elif op in ('>', '≥'):
                shade = QRectF(tx, oy, ox + pw - tx, ph)
            elif op in ('<', '≤'):
                shade = QRectF(ox, oy, tx - ox, ph)
            elif op == '=':
                shade = QRectF(tx - 2, oy, 4, ph)
            # '≠' shades everything — skip (would be confusing)
            if shade is not None and shade.width() > 0:
                p.fillRect(shade, _COL_KEEP)
            # Solid line for inclusive operators (≥ ≤ =),
            # dashed for strict (> <), to match mathematical convention.
            inclusive = op in ('≥', '>=', '≤', '<=', '=')
            line_style = Qt.PenStyle.SolidLine if inclusive else Qt.PenStyle.DashLine
            p.setPen(QPen(_COL_THR, 1.8, line_style))
            p.drawLine(QPointF(tx, oy), QPointF(tx, bot))
            # Value label just above the line
            font = QFont(); font.setPointSizeF(7.5)
            p.setFont(font)
            p.setPen(QPen(_COL_HANDLE, 1))
            lbl = _fmt(self._thr_val)
            lw  = QFontMetrics(font).horizontalAdvance(lbl)
            p.drawText(QPointF(max(ox + 2, min(tx - lw / 2, ox + pw - lw - 2)),
                               oy + 12), lbl)

        # ── axis tick labels ──────────────────────────────────────────────────
        p.setPen(pal.color(QPalette.ColorRole.Text))
        font = QFont(); font.setPointSizeF(7.5)
        p.setFont(font)
        span = self._dmax - self._dmin
        if constant:
            lbl = _fmt(self._dmin)
            cx  = ox + pw / 2.0
            lw  = QFontMetrics(font).horizontalAdvance(lbl)
            p.drawLine(QPointF(cx, bot), QPointF(cx, bot + 3))
            p.drawText(QPointF(max(ox, min(cx - lw / 2, ox + pw - lw)),
                               bot + 13), lbl)
        else:
            for tick in range(5):
                frac = tick / 4.0
                val  = self._dmin + frac * span
                tx   = ox + frac * pw
                p.drawLine(QPointF(tx, bot), QPointF(tx, bot + 3))
                lbl  = _fmt(val)
                lw   = QFontMetrics(font).horizontalAdvance(lbl)
                p.drawText(QPointF(max(ox, min(tx - lw / 2, ox + pw - lw)),
                                   bot + 13), lbl)

        # ── drag handles (range mode only) ────────────────────────────────────
        if self._vis_mode == 'range' and not constant:
            for side in ('lo', 'hi'):
                hx2 = self._handle_x(side)
                col = (_COL_HANDLE_H
                       if (self._hover == side or self._dragging == side)
                       else _COL_HANDLE)
                # Solid line for inclusive operators (≥ ≤), dashed for
                # strict (> <) — same convention as threshold mode.
                op = self._min_op if side == 'lo' else self._max_op
                inclusive  = op in ('≥', '>=', '≤', '<=')
                line_style = Qt.PenStyle.SolidLine if inclusive else Qt.PenStyle.DashLine
                p.setPen(QPen(col, 2.0, line_style))
                p.drawLine(QPointF(hx2, oy), QPointF(hx2, bot))
                kw   = 7
                path = QPainterPath()
                if side == 'lo':
                    path.moveTo(hx2, oy)
                    path.lineTo(hx2 + kw, oy - kw)
                    path.lineTo(hx2 + kw, oy)
                else:
                    path.moveTo(hx2, oy)
                    path.lineTo(hx2 - kw, oy - kw)
                    path.lineTo(hx2 - kw, oy)
                path.closeSubpath()
                p.fillPath(path, QBrush(col))

        # ── border ────────────────────────────────────────────────────────────
        p.setPen(QPen(pal.color(QPalette.ColorRole.Mid), 1))
        p.drawRect(QRectF(ox, oy, pw, ph))
        p.end()

    # ── mouse interaction ─────────────────────────────────────────────────────

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        x, _y = event_xy(e)   # Qt5: x()/y() — Qt6: position()
        if self._vis_mode == 'range':
            side = self._hit_side(x)
            if side and self._dmax != self._dmin:
                self._dragging = side
                self.setCursor(QCursor(Qt.CursorShape.SizeHorCursor))
        elif self._vis_mode == 'threshold':
            # Click anywhere to move the threshold line
            self._dragging = 'thr'
            self.setCursor(QCursor(Qt.CursorShape.SizeHorCursor))
            self._thr_val = self._x2d(x)
            self.range_changed.emit(self._thr_val, self._thr_val)
            self.repaint()

    def mouseMoveEvent(self, e):
        x, _y = event_xy(e)
        if self._dragging == 'thr':
            # Threshold drag — move the vertical line
            self._thr_val = self._x2d(x)
            self.range_changed.emit(self._thr_val, self._thr_val)
            self.repaint()
        elif self._dragging in ('lo', 'hi'):
            if self._dmax == self._dmin:
                return
            val = self._x2d(x)
            if self._dragging == 'lo':
                self._lo = min(val, self._hi - 1e-12)
            else:
                self._hi = max(val, self._lo + 1e-12)
            self.range_changed.emit(self._lo, self._hi)
            self.repaint()
        elif self._vis_mode == 'range':
            side = self._hit_side(x)
            if side != self._hover:
                self._hover = side
                self.setCursor(QCursor(
                    Qt.CursorShape.SizeHorCursor if side else Qt.CursorShape.ArrowCursor))
                self.repaint()
        elif self._vis_mode == 'threshold':
            # Show resize cursor over the whole canvas in threshold mode
            self.setCursor(QCursor(Qt.CursorShape.SizeHorCursor))

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = None
            self.setCursor(QCursor(
                Qt.CursorShape.SizeHorCursor if self._vis_mode == 'threshold'
                else Qt.CursorShape.ArrowCursor))


# ── collapsible section ───────────────────────────────────────────────────────

class HistogramSection(QWidget):
    """
    Collapsible histogram panel — click ▶ Histogram to expand, ▼ to collapse.
    Toggle style mirrors QGIS "Advanced Parameters" behaviour.

    Signals:
        range_changed(lo, hi)  — emitted when user drags handles
    """
    range_changed = pyqtSignal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._expanded = True   # start expanded — user can collapse if unwanted

        vl = QVBoxLayout(self)
        vl.setContentsMargins(0, 4, 0, 0)
        vl.setSpacing(0)

        # Toggle button — QPushButton with unicode arrow (always visible,
        # unlike QToolButton arrows which go white on some Windows themes)
        self._btn = QPushButton('\u25bc  Histogram')   # ▼ expanded by default
        self._btn.setCheckable(True)
        self._btn.setChecked(True)   # checked = expanded
        self._btn.setFlat(True)
        self._btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.setStyleSheet(
            'QPushButton{border:none;background:transparent;'
            'font-size:8.5pt;color:palette(shadow);padding:2px 0;text-align:left;}'
            'QPushButton:hover{color:palette(windowText);}'
        )
        self._btn.clicked.connect(self._on_toggle)
        vl.addWidget(self._btn)

        # Collapsible body — visible by default
        self._body = QFrame()
        self._body.setFrameShape(QFrame.Shape.NoFrame)
        # body starts visible (histogram auto-expands)
        body_l = QVBoxLayout(self._body)
        body_l.setContentsMargins(0, 4, 0, 4)
        body_l.setSpacing(4)

        self._canvas = _HistCanvas()
        self._canvas.range_changed.connect(self.range_changed)
        body_l.addWidget(self._canvas)

        self._lbl = QLabel('')
        self._lbl.setStyleSheet(
            'font-size:8pt;color:palette(shadow);background:transparent;')
        self._lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body_l.addWidget(self._lbl)

        vl.addWidget(self._body)

    def _on_toggle(self, checked):
        self._expanded = checked
        self._btn.setText(
            '\u25bc  Histogram' if checked else '\u25b6  Histogram')  # ▼ / ▶
        self._body.setVisible(checked)
        if checked:
            self._canvas.repaint()

    # ── public API ────────────────────────────────────────────────────────────

    def set_loading(self):
        self._canvas.set_data(np.array([]), 0.0, 1.0)
        self._lbl.setText('Computing histogram…')

    def set_data(self, counts, dmin, dmax, n_samples):
        self._canvas.set_data(counts, dmin, dmax)
        if float(dmin) == float(dmax):
            v = _fmt(float(dmin))
            if n_samples:
                self._lbl.setText(
                    f'{n_samples:,} pixels  ·  constant value {v}')
            else:
                self._lbl.setText(f'constant value {v}')
        else:
            nb = len(counts)
            self._lbl.setText(
                f'{n_samples:,} pixels sampled  ·  {nb} bin'
                f'{"s" if nb != 1 else ""}')

    def set_range(self, lo, hi):
        """Sync handles from spinboxes — does NOT emit range_changed."""
        try:
            self._canvas.range_changed.disconnect(self.range_changed)
        except TypeError:
            pass
        self._canvas.set_range(lo, hi)
        try:
            self._canvas.range_changed.connect(self.range_changed)
        except Exception as exc:
            _swallow("histogram.py:427", exc)

    def set_range_ops(self, min_op, max_op):
        """Set Min/Max handle operators — controls solid vs dashed line."""
        self._canvas.set_range_ops(min_op, max_op)

    def set_range_mode(self):
        """Switch canvas to range (two handles) mode."""
        self._canvas.set_range_mode()

    def set_threshold(self, op, val):
        """Switch canvas to threshold (vertical line) mode."""
        self._canvas.set_threshold(op, val)

    def is_expanded(self):
        return self._expanded

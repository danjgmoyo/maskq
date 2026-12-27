# -*- coding: utf-8 -*-
"""compat.py — small Qt5/Qt6 and QGIS 3/QGIS 4 compatibility helpers.

All Qt enum usage in MaskQ uses scoped enums (e.g.
``Qt.AlignmentFlag.AlignRight``), which exist in both PyQt 5.15 and PyQt 6.
Two runtime differences remain and are handled here:

* sip — PyQt5 exposes ``PyQt5.sip`` while PyQt6 exposes ``PyQt6.sip``
  (``qgis.PyQt`` re-exports the right one in both environments).
* mouse-event coordinates — Qt6 removed ``QMouseEvent.x()/y()`` (QGIS 4
  crashed the histogram drag with ``AttributeError``) and added
  ``position()``; Qt5 has ``x()/y()/pos()`` but no ``position()``.
"""


def sip_is_deleted(obj):
    """True if the C++ object behind *obj* has already been deleted."""
    if obj is None:
        return True
    try:
        from qgis.PyQt import sip
        return bool(sip.isdeleted(obj))
    except Exception:
        return False


def event_xy(e):
    """(x, y) widget-pixel coordinates of a mouse event, as ints.

    Works on PyQt5 and PyQt6:

    * Qt6: ``e.position()`` → QPointF (``x()``/``y()`` were removed).
    * Qt5: ``e.x()``/``e.y()`` (no ``position()``).
    * Duck-typed test fakes may provide ``position()``, ``x()/y()`` or
      ``pos()`` — any of the three shapes is accepted.
    """
    pos_fn = getattr(e, 'position', None)
    if callable(pos_fn):
        p = e.position()
        return int(p.x()), int(p.y())
    x_fn = getattr(e, 'x', None)
    if callable(x_fn):
        return int(e.x()), int(e.y())
    p = e.pos()
    return int(p.x()), int(p.y())

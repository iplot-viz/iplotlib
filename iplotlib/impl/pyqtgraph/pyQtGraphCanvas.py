# Changelog:
#   Jan 2023:   -Added support for legend position and layout [Alberto Luengo]
import gc
import math
import os
from datetime import datetime
from functools import partial
from typing import Any, Callable, Collection, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd
import pyqtgraph as pg
from PySide6.QtCore import Signal as QtSignal
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontMetricsF, QPixmap, QTransform
from pyqtgraph import PlotItem, AxisItem, PlotDataItem, IsocurveItem, ViewBox, LegendItem, PColorMeshItem
from pyqtgraph.Qt import OpenGLConstants as GLC
from pyqtgraph.Qt import QtCore, QtWidgets
from pyqtgraph.Qt.QtWidgets import QSlider, QHBoxLayout, QVBoxLayout, QLabel, QWidget
from pyqtgraph import TextItem

from iplotLogging import setupLogger
from iplotlib.core.decimation import minmax_decimate
from iplotlib.core.impl_base import PENDING_PLACE_TEXT, PENDING_PROGRESS_TEXT, line_samples
from iplotlib.core import (Axis,
                           RangeAxis,
                           Canvas,
                           BackendParserBase,
                           Plot,
                           PlotXY,
                           PlotContour,
                           PlotXYWithSlider,
                           PlotContourWithSlider,
                           PlotImage,
                           Signal,
                           SignalXY,
                           SignalContour)
from iplotlib.impl.pyqtgraph.pyQtCrosshair import pyQtCrosshair
from iplotlib.impl.pyqtgraph.pyQtRuler import pyQtRuler
from iplotlib.impl.pyqtgraph.dateFormatter import MirroredAxisItem, NanosecondDateFormatter, is_time_label
from iplotlib.qt.utils.icon_loader import svg_icon_image
from iplotlib.qt.utils.palette import theme_colors

logger = setupLogger.get_logger(__name__)

# Maps PyQtGraph line styles to corresponding Qt.PenStyle values
LINESTYLE_MAP = {
    'solid': QtCore.Qt.PenStyle.SolidLine,
    'dashed': QtCore.Qt.PenStyle.DashLine,
    'dashdot': QtCore.Qt.PenStyle.DashDotLine,
    'dotted': QtCore.Qt.PenStyle.DotLine,
}

# Maps PlotDataItem stepMode values
STEP_MAP_PG = {
    'linear': False,
    'post': 'right'
}

IPLOT_PYQTGRAPH_OPENGL = os.environ.get('IPLOT_PYQTGRAPH_OPENGL', "").lower()
use_open_gl = IPLOT_PYQTGRAPH_OPENGL in ("1", "true", "yes") if IPLOT_PYQTGRAPH_OPENGL else False

# OpenGL is turned on only once a graphics card is known to draw it: see opengl_in_use.
pg.setConfigOptions(antialias=True, useOpenGL=False)

# What OpenGL reports when the processor draws it instead of a graphics card, as in remote
# desktops without a GPU driver: there each repaint takes seconds instead of milliseconds.
SOFTWARE_RENDERERS = ('llvmpipe', 'softpipe', 'swrast', 'software', 'gdi generic', 'basic render')
GL_RENDERER = 0x1F01
_opengl_in_use = None


def opengl_renderer() -> str:
    """What draws OpenGL here, e.g. 'llvmpipe (LLVM 20.1.8, 256 bits)'; '' without OpenGL or a QGuiApplication."""
    from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QOpenGLContext
    if QGuiApplication.instance() is None:
        return ''
    try:
        context = QOpenGLContext()
        if not context.create():
            return ''
        surface = QOffscreenSurface()
        surface.setFormat(context.format())
        surface.create()
        try:
            if not context.makeCurrent(surface):
                return ''
            renderer = context.functions().glGetString(GL_RENDERER) or ''
            context.doneCurrent()
            return str(renderer)
        finally:
            surface.destroy()
    except Exception as e:
        logger.debug(f"No OpenGL renderer: {e}")
        return ''


def opengl_in_use() -> bool:
    """Whether pyqtgraph draws with OpenGL: asked for with IPLOT_PYQTGRAPH_OPENGL, and where a graphics card draws it.

    Decided once, before the first plot widget is made.
    """
    global _opengl_in_use
    if _opengl_in_use is None:
        _opengl_in_use = False
        if use_open_gl:
            renderer = opengl_renderer()
            _opengl_in_use = bool(renderer) and not any(name in renderer.lower() for name in SOFTWARE_RENDERERS)
            if _opengl_in_use:
                logger.info(f"pyqtgraph draws with OpenGL on {renderer}")
            else:
                logger.info(f"pyqtgraph draws without OpenGL: here the processor would draw it ({renderer or 'no OpenGL'})")
        pg.setConfigOptions(useOpenGL=_opengl_in_use)
    return _opengl_in_use

# Above this point count, streamed lines are rendered via per-bucket min/max
# decimation so the visible line preserves extremes at viewport resolution.
_STREAM_DECIMATE_THRESHOLD = 4000
_STREAM_DECIMATE_TARGET_PAIRS = 2000


class _AlphaColorMeshItem(PColorMeshItem):
    """PColorMeshItem subclass with OpenGL alpha blending support.

    When OpenGL is active (useOpenGL=True), pyqtgraph's PColorMeshItem
    renders via paintGL() which does NOT enable blending by default —
    semi-transparent colors appear fully opaque.

    This subclass wraps paintGL() to enable GL_BLEND with standard
    alpha compositing (SRC_ALPHA, ONE_MINUS_SRC_ALPHA) before rendering,
    and disables it after to avoid side effects on other items.

    Used by the envelope visualization (create_area_envelope_1D) to
    render the filled min/max area with 30% opacity behind the curves.
    """

    def paintGL(self, widget):
        glf = widget.getFunctions()
        glf.glEnable(GLC.GL_BLEND)
        glf.glBlendFunc(GLC.GL_SRC_ALPHA, GLC.GL_ONE_MINUS_SRC_ALPHA)
        super().paintGL(widget)
        glf.glDisable(GLC.GL_BLEND)


class QtViewBox(pg.ViewBox):
    pressed = QtSignal(object, object)
    released = QtSignal(object, object)
    dragged = QtSignal(object, object)  # For drag events during mouse move with button pressed
    # Drag gesture boundaries. `released` cannot mark the end of a pan: it is
    # also emitted through sigRangeChangedManually on every intermediate move.
    dragStarted = QtSignal(object)
    dragFinished = QtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent=parent, enableMenu=False)
        self.sigRangeChangedManually.connect(self.release_event)
        self._right_click_pan_handled = False

    def mouseDragEvent(self, ev, axis=None):
        if ev.isStart():
            self.dragStarted.emit(self)
        super().mouseDragEvent(ev, axis)
        if ev.isFinish():
            self.dragFinished.emit(self)

    def mousePressEvent(self, ev):
        self._right_click_pan_handled = False
        # Right click PAN has no effect
        if ev.button() == Qt.MouseButton.RightButton and self.getState()['mouseEnabled'] == [True, True]:
            ev.accept()
            self.released.emit(self, ev)
            self._right_click_pan_handled = True
            return
        super().mousePressEvent(ev)
        self.pressed.emit(self, ev)

    def mouseDoubleClickEvent(self, ev):
        # Skip super(): its default re-invokes mousePressEvent, emitting `pressed`
        # twice and duplicating the action. Emit once here.
        self.pressed.emit(self, ev)

    def mouseMoveEvent(self, ev):
        super().mouseMoveEvent(ev)
        # Emit dragged signal when mouse moves (for drag preview)
        self.dragged.emit(self, ev)

    def mouseReleaseEvent(self, ev):
        super().mouseReleaseEvent(ev)
        if not self._right_click_pan_handled:
            self.released.emit(self, ev)

    def release_event(self):
        self.released.emit(self, None)

    def mouseClickEvent(self, ev):
        super().mouseClickEvent(ev)
        if not self._right_click_pan_handled:
            self.released.emit(self, ev)

    def wheelEvent(self, ev, axis=None):
        ev.ignore()


def legend_frame() -> tuple:
    """The fill and the pen of a legend frame: translucent white and black, or in the colours of a dark theme."""
    theme = theme_colors()
    if theme is None:
        return pg.mkBrush(255, 255, 255, 120), pg.mkPen(color='k')
    fill = pg.mkColor(theme['background'])
    fill.setAlpha(120)
    return pg.mkBrush(fill), pg.mkPen(color=theme['text'])


class _LegendEye(QtWidgets.QGraphicsRectItem):
    """The eye button that folds the legend of a plot away and unfolds it. It stays in
    the top right corner of the plot, where an upper right legend begins, whether the
    legend is shown or folded, and the legend keeps clear of it. It is a button for the
    screen: exported images leave it out."""

    PAD = 2  # pixels of frame around the icon
    GAP = 2  # pixels between the button and a legend

    def __init__(self, parent, size: float, on_click: Callable):
        super().__init__(0, 0, size + 2 * self.PAD, size + 2 * self.PAD, parent)
        self._on_click = on_click
        self._exporting = False
        ratio = 2.0  # sharp on high density screens
        self._pixmaps = {}
        for collapsed, name in ((False, 'eye'), (True, 'eye_closed')):
            self._pixmaps[collapsed] = QPixmap.fromImage(svg_icon_image(name, round(size * ratio)))
            self._pixmaps[collapsed].setDevicePixelRatio(ratio)
        self._icon = QtWidgets.QGraphicsPixmapItem(self)
        self._icon.setPos(self.PAD, self.PAD)
        # The look of the legend frame.
        fill, pen = legend_frame()
        self.setPen(pen)
        self.setBrush(fill)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setZValue(1000)  # above the legend and the curves
        self.set_collapsed(False)

    def set_collapsed(self, collapsed: bool):
        self._icon.setPixmap(self._pixmaps[collapsed])
        self.setToolTip('Show the legend' if collapsed else 'Hide the legend')

    def setExportMode(self, export: bool, opts=None):
        if export and self.isVisible():
            self._exporting = True
            self.hide()
        elif not export and self._exporting:
            self._exporting = False
            self.show()

    def paint(self, painter, option, widget=None):
        # The SVG export paints each item it found shown, after setting its export mode.
        if not self._exporting:
            super().paint(painter, option, widget)

    def mouseClickEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            ev.accept()
            self._on_click()

    def mouseDragEvent(self, ev):
        # A button: dragging it neither moves the legend nor the plot.
        ev.accept()


class _Legend(LegendItem):
    """The legend of a plot, worked with the mouse. A drag moves it, or resizes it from
    its left or right side; narrower than its names, it cuts them in the middle. A click
    on a name hides or shows the signal, as a click on its line does. The eye button in
    the top right corner of the plot folds it away, and the legend keeps clear of the
    eye. The plot keeps where the legend was dragged, its width and whether it is folded.
    """

    EDGE = 5  # pixels by the left or the right side where a drag resizes the legend

    def __init__(self, parser: 'PyQtGraphParser', plot: PlotItem, i_plot: Plot, **kwargs):
        super().__init__(**kwargs)
        self._parser, self._plot, self._i_plot = parser, plot, i_plot
        self.full_text = {}  # LabelItem -> its name before a cut to the legend width
        self.eye = None
        self._anchors = None  # (item anchor, parent anchor), as anchor() takes them
        self._shift = (0.0, 0.0)  # off the anchors, to keep clear of the eye
        self._gesture = {}
        plot.getViewBox().sigResized.connect(self._plot_resized)
        self.geometryChanged.connect(self.keep_clear_of_eye)

    def _plot_resized(self, *_):
        # The plot area is laid out after the draw and follows the window: lay the legend
        # out again for the size it ends up with, and put the eye back in its corner.
        if self._plot.legend is self and self.items:
            self._parser._lay_out_legend(self._plot, self._i_plot)
        self._place_eye()

    def add_eye(self, size: float):
        """The eye button that folds the legend away and unfolds it, `size` pixels high."""
        self.eye = _LegendEye(self.parentItem(), size, self.toggle)
        self.eye.set_collapsed(self._parser.legend_collapsed(self._plot))
        self._place_eye()

    def _place_eye(self):
        if self.eye is not None:
            self.eye.setPos(self.parentItem().width() - self.eye.rect().width(), 0)
            self.keep_clear_of_eye()

    def toggle(self):
        """Fold the legend away, or unfold it."""
        collapsed = not self._parser.legend_collapsed(self._plot)
        self._parser.set_legend_collapsed(self._plot, collapsed)
        self.setVisible(not collapsed)
        self.eye.set_collapsed(collapsed)

    def under(self, scene_pos) -> bool:
        """Whether `scene_pos` falls on the shown legend or on its eye button."""
        if self.isVisible() and self.sceneBoundingRect().contains(scene_pos):
            return True
        return self.eye is not None and self.eye.isVisible() and self.eye.sceneBoundingRect().contains(scene_pos)

    def place(self, item_pos, parent_pos):
        """Place the legend as anchor() does, clear of its eye button."""
        self._anchors, self._shift = (item_pos, parent_pos), (0.0, 0.0)
        self.anchor(itemPos=item_pos, parentPos=parent_pos)
        self.keep_clear_of_eye()

    def keep_clear_of_eye(self, *_):
        """Move the legend out of the way of its eye button, leftwards or else downwards."""
        if self.eye is None or self._anchors is None:
            return
        (item_x, item_y), (parent_x, parent_y) = self._anchors
        vb = self.parentItem()
        # Where the anchors alone put the legend.
        shift = self._shift_clear_of_eye(parent_x * vb.width() - item_x * self.width(),
                                         parent_y * vb.height() - item_y * self.height())
        if shift != self._shift:
            self._shift = shift
            self.anchor(itemPos=(item_x, item_y), parentPos=(parent_x, parent_y), offset=shift)

    def _shift_clear_of_eye(self, left: float, top: float):
        """How far to move the legend, with its top-left corner at (`left`, `top`) in the
        plot area, to keep clear of the eye."""
        eye = self.eye.mapRectToItem(self.parentItem(), self.eye.rect())
        return self._parser.legend_shift_clear_of_eye(
            (left, top, left + self.width(), top + self.height()),
            (eye.left(), eye.top(), eye.right(), eye.bottom()), _LegendEye.GAP)

    def corner(self):
        """Top-left corner of the legend as fractions of the plot area."""
        vb = self.parentItem()
        pos = self.mapToItem(vb, QtCore.QPointF(0, 0))
        return pos.x() / vb.width(), pos.y() / vb.height()

    def move_to(self, x: float, y: float):
        """Anchor the top-left corner of the legend at (x, y), see `legend_anchor`, keeping
        the legend inside the plot area and clear of its eye button."""
        vb = self.parentItem()
        x = min(max(x, 0.0), max(0.0, 1 - self.width() / vb.width()))
        y = min(max(y, 0.0), max(0.0, 1 - self.height() / vb.height()))
        if self.eye is not None:
            dx, dy = self._shift_clear_of_eye(x * vb.width(), y * vb.height())
            x, y = x + dx / vb.width(), y + dy / vb.height()
        self._parser.set_legend_anchor(self._plot, x, y)
        self.place((0, 0), (x, y))

    def fit_width(self):
        """Cut in the middle the names that do not fit in the width set for the legend, the
        whole name shown as a tip. The font keeps its size: a smaller one would be hard to
        read."""
        labels = [label for _, label in self.items if label in self.full_text]
        for label in labels:
            if label.text != self.full_text[label]:
                label.setText(self.full_text[label])
                label.resize(label.sizeHint(QtCore.Qt.SizeHint.PreferredSize, None))
            label.setToolTip('')
        self.updateSize()
        fraction = self._parser.legend_width_fraction(self._i_plot)
        if fraction is None or not labels:
            return
        widths = [label.item.boundingRect().width() for label in labels]
        ncol = max(1, self.columnCount)
        target = fraction * self.parentItem().width()
        # What the legend spends on anything but the names: line samples and spacing.
        overhead = self.width() - ncol * max(widths)
        budget = (target - overhead) / ncol
        # The columns are not all as wide as the widest name: measure and cut again.
        for _ in range(3):
            for label, width in zip(labels, widths):
                if width > budget:
                    self._cut(label, width, budget)
            self.updateSize()
            excess = self.width() - target
            if excess <= 0.5:
                break
            budget -= excess / ncol

    def _cut(self, label, width: float, budget: float):
        """Shorten the name of `label`, `width` pixels long uncut, to `budget` pixels,
        replacing its middle with '…'."""
        full = self.full_text[label]
        font = QFont(label.item.font())
        size = str(label.opts.get('size', '')).replace('pt', '')
        if size:
            font.setPointSizeF(float(size))
        # The text item adds its document margins around the text.
        margins = width - QFontMetricsF(font).horizontalAdvance(full)
        label.setText(QFontMetricsF(font).elidedText(full, Qt.TextElideMode.ElideMiddle,
                                                     max(1.0, budget - margins)))
        label.resize(label.sizeHint(QtCore.Qt.SizeHint.PreferredSize, None))
        label.setToolTip(full)

    def rename(self, label, name: str):
        """Give the entry of `label` a new name, cut as the others are."""
        self.full_text[label] = name
        label.setText(name)
        label.resize(label.sizeHint(QtCore.Qt.SizeHint.PreferredSize, None))
        self.fit_width()

    def full_width(self) -> float:
        """Width of the legend with no name cut, in pixels."""
        cut = [(label, label.text) for _, label in self.items if self.full_text.get(label, label.text) != label.text]
        for label, _ in cut:
            label.setText(self.full_text[label])
            label.resize(label.sizeHint(QtCore.Qt.SizeHint.PreferredSize, None))
        self.updateSize()
        width = self.width()
        for label, shown in cut:
            label.setText(shown)
            label.resize(label.sizeHint(QtCore.Qt.SizeHint.PreferredSize, None))
        self.updateSize()
        return width

    def set_width(self, fraction: float):
        """Let the legends of the plot be `fraction` of the plot width wide at most; a
        fraction of 1 or more lifts the limit."""
        width = 0 if fraction >= 1 else max(10, min(99, round(fraction * 100)))
        if width != self._i_plot.legend_width:
            self._i_plot.legend_width = width
            self.fit_width()

    def _edge_at(self, pos) -> Optional[str]:
        """'left' or 'right' when `pos`, in legend coordinates, is on that side, else None."""
        if abs(pos.x()) <= self.EDGE:
            return 'left'
        if abs(pos.x() - self.width()) <= self.EDGE:
            return 'right'
        return None

    def hoverEvent(self, ev):
        super().hoverEvent(ev)
        if not ev.isExit() and self._edge_at(ev.pos()) is not None:
            self.setCursor(QtCore.Qt.CursorShape.SizeHorCursor)
        else:
            self.unsetCursor()

    def mouseClickEvent(self, ev):
        # A name takes the click of its line sample, as its own.
        for sample, label in self.items:
            if label.geometry().contains(ev.pos()):
                sample.mouseClickEvent(ev)
                return

    def mouseDragEvent(self, ev):
        if ev.button() != QtCore.Qt.MouseButton.LeftButton:
            return
        ev.accept()
        vb = self.parentItem()
        if ev.isStart():
            corner = self.corner()
            self._gesture = dict(edge=self._edge_at(ev.buttonDownPos()), corner=corner, width=self.width(),
                                 right=corner[0] * vb.width() + self.width())
            if self._gesture['edge'] is not None:
                self._gesture['full'] = self.full_width()
        g = self._gesture
        if not g:
            return
        # Scene positions: resizing from the left moves the legend under the mouse.
        delta = ev.scenePos() - ev.buttonDownScenePos()
        x, y = g['corner']
        if g['edge'] is None:
            self.move_to(x + delta.x() / vb.width(), y + delta.y() / vb.height())
            return
        width = g['width'] + (delta.x() if g['edge'] == 'right' else -delta.x())
        self.set_width(1.0 if width >= g['full'] else width / vb.width())
        # Resized from the left, the legend keeps its right side where it was.
        if g['edge'] == 'left':
            x = (g['right'] - self.width()) / vb.width()
        self.move_to(x, y)
        if ev.isFinish():
            # The other stacks of the plot take the new width.
            for impl_plot in self._parser._plot_impl_plot_lut.get(id(self._i_plot)) or []:
                if impl_plot is not self._plot:
                    self._parser.rebuild_legend(impl_plot, self._i_plot)


class PyQtGraphParser(BackendParserBase):
    def __init__(self,
                 canvas: Canvas = None,
                 tight_layout: bool = True,
                 focus_plot=None,
                 focus_plot_stack_key=None,
                 impl_flush_method: Callable = None) -> None:
        # Initialize before super().__init__() because it calls clear() via process_ipl_canvas
        self.map_legend_to_ax = {}
        self._legend_signal_lut = {}  # id(ItemSample/LabelItem/curve) -> Signal
        self._on_legend_right_click = None  # callback(Signal) set by Qt canvas
        # Whether legends get the eye button that folds them; an interactive canvas
        # turns it on, an image export draws no buttons.
        self.legend_eyes = False
        self.legend_size = 8
        self._cursors = []
        self._cursor_active = False
        self._rulers = []  # type: List[pyQtRuler]
        self._grid_spacing_labels = {}  # PlotItem -> TextItem
        self._cell_gl = {}
        self._pending_cells = {}  # (column, row) -> the cell that shows that the place waits for its data
        self._layout_stacks = {}
        self._slider_placeholders = {}
        self._impl_plot_ranges_hash = dict()
        self._colorbar_lut = dict()
        self._row_offset = 0

        super().__init__(canvas=canvas, focus_plot=focus_plot, focus_plot_stack_key=focus_plot_stack_key,
                         impl_flush_method=impl_flush_method)

        opengl_in_use()
        self.figure = pg.GraphicsLayoutWidget()
        self.figure.setBackground('w')

        if tight_layout:
            self.enable_tight_layout()
        else:
            self.disable_tight_layout()

    def _ensure_cell_layout(self, row: int, col: int, rowspan: int, colspan: int):
        key = (row, col)
        cell_gl = self._cell_gl.get(key)
        if cell_gl is None:
            cell_gl = pg.GraphicsLayout()
            cell_gl.layout.setSpacing(0)  # Reduce vertical spacing between stacked plots
            cell_gl.layout.setContentsMargins(0, 0, 0, 0)
            self._place_cell(cell_gl, row, col, rowspan, colspan)
        return cell_gl

    def _place_cell(self, cell_gl, row: int, col: int, rowspan: int, colspan: int):
        """Put the layout of the plot whose place starts at (row, col) on its rows and columns of the grid."""
        layout_row = row + self._row_offset
        lay = self.figure.ci.layout
        lay.setRowStretchFactor(layout_row + max(1, rowspan) - 1, 1)
        lay.setColumnStretchFactor(col + max(1, colspan) - 1, 1)
        # The columns share the width by their stretch alone, as those of matplotlib do: otherwise a column with no
        # plot of its own, beside one that spans it, takes more than its share.
        cell_gl.setPreferredWidth(0)
        self.figure.addItem(cell_gl, row=layout_row, col=col, rowspan=rowspan, colspan=colspan)
        self._cell_gl[(row, col)] = cell_gl

    def _size_empty_rows(self):
        """Make each row of the grid that no plot of its own takes, empty or only spanned by plots of more rows, ask for
        the height of the smallest plot drawn, as if it held that plot: Qt gives such a row more than its share, and
        the plots less, where matplotlib gives every row the same share."""
        grid = self.figure.ci
        pending = list(self._pending_cells.values())
        # Those of a single row, the places pending too: a row with one keeps asking for no height of its own.
        cells = [cell for cell in self._cell_gl.values() if len({row for row, _ in grid.items.get(cell, ())}) == 1]
        smallest = min((cell for cell in cells if cell not in pending),
                       key=lambda cell: cell.effectiveSizeHint(Qt.SizeHint.PreferredSize).height(), default=None)
        first, rows = self._row_offset, getattr(self, '_grid_shape', (0, 0))[0]
        for row in range(max(grid.layout.rowCount(), first + rows)):
            empty = smallest is not None and first <= row < first + rows and \
                not any(cell in cells for cell in grid.rows.get(row, {}).values())
            minimum = smallest.effectiveSizeHint(Qt.SizeHint.MinimumSize).height() if empty else 0
            preferred = smallest.effectiveSizeHint(Qt.SizeHint.PreferredSize).height() if empty else 0
            grid.layout.setRowMinimumHeight(row, minimum)
            grid.layout.setRowPreferredHeight(row, preferred)

    def relayout(self) -> bool:
        # The layout of each plot moves whole, with its stacks, axes and legends. A slider is kept by the place of
        # its plot, and the title spans the columns the canvas had: those canvases are drawn again.
        if self._focus_plot is not None or self._slider_placeholders or \
                (self._row_offset and self.canvas.cols != self._grid_shape[1]):
            return False
        places = {}
        for col, column in enumerate(self.canvas.plots):
            for row, plot in enumerate(column):
                if plot is None:
                    continue
                items = self._plot_impl_plot_lut.get(id(plot), [])
                before = next((key for key, stacks in self._layout_stacks.items()
                               if items and items[0] in stacks.values()), None)
                if before not in self._cell_gl:
                    return False
                places[before] = (row, col, plot)
        if set(places) != set(self._cell_gl):
            return False
        cells, stacks = self._cell_gl, self._layout_stacks
        for cell_gl in cells.values():
            self.figure.removeItem(cell_gl)
        self.set_canvas_gridspec(self.canvas.rows, self.canvas.cols)
        self._cell_gl, self._layout_stacks = {}, {}
        for before, (row, col, plot) in places.items():
            self._place_cell(cells[before], row, col, plot.row_span, plot.col_span)
            self._layout_stacks[(row, col)] = stacks[before]
        # The plots of a column share the width of their Y axes.
        for col in range(self.canvas.cols):
            self.align_y_axis(col)
        self._size_empty_rows()
        return True

    def show_pending_place(self, column: int, row: int, row_span: int, col_span: int):
        cell_gl = self._ensure_cell_layout(row, column, row_span, col_span)
        cell_gl.addLabel(PENDING_PLACE_TEXT, row=0, col=0, color='#808080')
        self._pending_cells[(column, row)] = cell_gl
        self._size_empty_rows()

    def show_pending_progress(self, column: int, row: int, done: int, total: int):
        cell_gl = self._pending_cells.get((column, row))
        if cell_gl is not None:
            cell_gl.getItem(0, 0).setText(PENDING_PROGRESS_TEXT.format(done, total), color='#808080')

    def hide_pending_place(self, column: int, row: int):
        cell_gl = self._pending_cells.pop((column, row), None)
        if cell_gl is None:
            return
        # The plot lays out its place anew (see _ensure_cell_layout).
        if self._cell_gl.get((row, column)) is cell_gl:
            del self._cell_gl[(row, column)]
        self.figure.removeItem(cell_gl)
        # The grid drops what it had set for the rows and the columns of an item it removes: an empty place keeps
        # its share, as it does in a canvas drawn whole.
        self.set_canvas_gridspec(*self._grid_shape)
        self._size_empty_rows()

    def export_image(self, filename: str, **kwargs):
        canvas = kwargs.get('canvas')
        if canvas:
            self.process_ipl_canvas(canvas)

        if kwargs.get('autoscale', False):
            # Force an 'Autoscale All' on the exported image only (CLI export option).
            self.autoscale_all_plots()

        ext = os.path.splitext(filename)[1].lower() if '.' in filename else '.png'
        if ext == '.svg':
            from pyqtgraph.exporters import SVGExporter
            exporter = SVGExporter(self.figure.scene())
            exporter.export(filename)
        else:
            from pyqtgraph.exporters import ImageExporter
            exporter = ImageExporter(self.figure.scene())
            width = kwargs.get('width', 1920)
            exporter.parameters()['width'] = width
            exporter.export(filename)

    def legend_downsampled_signal(self, signal, impl_plot: PlotItem, plot_lines: PlotDataItem):
        """
        Add or removes a '*' in the legend label to indicate if the signal is downsampled or not
        """
        legend = impl_plot.legend
        if not legend:
            return

        # Skip if line is not visible (hidden signals are not in legend)
        if not plot_lines.isVisible():
            return

        lines = [lines[0].item.name() for lines in legend.items]
        if plot_lines.name() not in lines:
            return
        pos = lines.index(plot_lines.name())
        legend_label = legend.items[pos][1]
        legend_text = legend.full_text.get(legend_label, legend_label.text)

        if legend_text.endswith('*') and not signal.isDownsampled:
            legend.rename(legend_label, legend_text[:-1])
        elif not legend_text.endswith('*') and signal.isDownsampled:
            legend.rename(legend_label, legend_text + '*')

    def set_signal_visible(self, signal, visible: bool):
        """Set visibility of signal lines."""
        for shape in getattr(signal, 'lines', None) or []:
            # An envelope is drawn as a group of curves.
            for line in shape if isinstance(shape, Collection) else [shape]:
                line.setVisible(visible)

    def remove_signal_lines(self, signal):
        """Remove signal lines from the plot."""
        plot_item = self._signal_impl_plot_lut.get(self.signal_lut_key(signal))
        for line in getattr(signal, 'lines', None) or []:
            # Off the PlotItem too, not only the scene: its data items still count for the autoscale.
            if isinstance(plot_item, PlotItem) and line in plot_item.items:
                plot_item.removeItem(line)
            elif hasattr(line, 'scene') and line.scene():
                line.scene().removeItem(line)

    def remove_signal_from_legend(self, impl_plot: PlotItem, signal):
        """Remove signal from legend."""
        if not impl_plot.legend:
            return
        if hasattr(signal, 'lines') and signal.lines:
            try:
                impl_plot.legend.removeItem(signal.lines[0])
            except Exception:
                pass
        # Also try by name
        label = getattr(signal, 'label', '') or getattr(signal, 'name', '')
        if label:
            try:
                impl_plot.legend.removeItem(label)
            except Exception:
                pass

    def add_signal_to_legend(self, impl_plot: PlotItem, signal):
        """Add signal to legend."""
        if impl_plot.legend and hasattr(signal, 'lines') and signal.lines:
            label = getattr(signal, 'label', '') or getattr(signal, 'name', '')
            impl_plot.legend.addItem(signal.lines[0], label)

    def rebuild_legend(self, impl_plot: PlotItem, plot):
        """
        Rebuild the legend of the given plot after its signals changed (a new label, a new
        signal), the same way the draw builds it.
        """
        legend = impl_plot.legend
        if not legend:
            return
        ci = self._impl_plot_cache_table.get_cache_item(impl_plot)
        signals = [ref() for ref in getattr(ci, 'signals', None) or []]
        signals = [signal for signal in signals if signal is not None]

        legend.clear()
        for signal in signals:
            shapes = self._signal_impl_shape_lut.get(id(signal)) or []
            for ix, line in enumerate(shapes):
                curve = line[0] if isinstance(line, Collection) else line
                if not isinstance(curve, PlotDataItem):
                    continue
                if signal.label:
                    curve.opts['name'] = signal.label if len(shapes) == 1 else f"{signal.label}[{ix}]"
                # The draw lists the named curves in the order they are plotted.
                if curve.name() is not None and curve.scene() is not None:
                    legend.addItem(curve, curve.name())
        self._finish_legend(impl_plot, plot, signals)

    def _finish_legend(self, plot: PlotItem, i_plot: Plot, signals):
        """Map, size and label the legend entries of `signals`, which the curves add to
        the legend as they are plotted."""
        legend = plot.legend
        if not legend or not legend.items:
            return
        fs = self._pm.get_value(i_plot, 'font_size')  # Font size fot legend lines
        legend.full_text.clear()

        shape_of = {}
        for signal in signals:
            # A signal not drawn yet (e.g. an envelope awaiting its first
            # streaming batch) has no shapes and no legend entry.
            for line in self._signal_impl_shape_lut.get(id(signal)) or []:
                curve = line[0] if isinstance(line, Collection) else line
                shape_of[id(curve)] = (line, signal)

        for sample, label_item in legend.items:
            if id(sample.item) not in shape_of:
                continue
            line, signal = shape_of[id(sample.item)]
            self.map_legend_to_ax[sample.item] = line
            self._legend_signal_lut[id(sample)] = signal
            self._legend_signal_lut[id(label_item)] = signal
            self._legend_signal_lut[id(sample.item)] = signal
            # Patch ItemSample to handle right-click for signal preferences
            orig_handler = sample.mouseClickEvent
            def _patched_click(ev, orig=orig_handler, sig=signal, parser=self):
                if ev.button() == QtCore.Qt.MouseButton.RightButton:
                    if parser._on_legend_right_click:
                        parser._on_legend_right_click(sig, ev.screenPos())
                    ev.accept()
                    return
                orig(ev)
            sample.mouseClickEvent = _patched_click
            label_item.setAttr(attr='size', value=f'{fs}pt')
            legend_label = line.name() if not isinstance(line, Collection) else line[0].name()
            if signal.isDownsampled:
                legend_label += '*'
            label_item.setText(legend_label)
            legend.full_text[label_item] = legend_label
            size = label_item.sizeHint(QtCore.Qt.SizeHint.PreferredSize, None)
            label_item.resize(size)
        legend.updateSize()
        self._lay_out_legend(plot, i_plot, signals)

    def _lay_out_legend(self, plot: PlotItem, i_plot: Plot, signals=None):
        """The columns of the legend for what fits in the plot, then its names cut to the
        width set for it."""
        if signals is None:
            ci = self._impl_plot_cache_table.get_cache_item(plot)
            signals = [signal for signal in (ref() for ref in getattr(ci, 'signals', None) or []) if signal is not None]
        self._auto_adjust_legend_layout(plot, i_plot, signals)
        plot.legend.fit_width()

    def _on_legend_sample_clicked(self, item):
        if item in self.map_legend_to_ax:
            self.check_envelope_signal(item)
        signal = self._legend_signal_lut.get(id(item))
        if signal is not None:
            self.set_signal_hidden(signal, not item.isVisible())

    def legend_at(self, plot: PlotItem, scene_pos) -> bool:
        """Whether `scene_pos` falls on the legend of `plot` or on its eye button."""
        return isinstance(plot.legend, _Legend) and plot.legend.under(scene_pos)

    def register_dynamic_signal(self, impl_plot: PlotItem, plot, signal):
        """Register a dynamically added signal and update legend."""
        import weakref
        cache_item = self._impl_plot_cache_table.get_cache_item(impl_plot)
        if cache_item and hasattr(cache_item, 'signals'):
            cache_item.signals.append(weakref.ref(signal))
        self.rebuild_legend(impl_plot, plot)

    @staticmethod
    def _update_marker_by_point_count(marker_line: PlotDataItem, signal_x_data, signal_style: dict):
        if len(signal_x_data) == 1:
            marker_line.setSymbol('x')
            marker_line.setSymbolSize(signal_style.get('symbolSize') or 5)
        else:
            symbol = signal_style.get('symbol')
            marker_line.setSymbol(symbol or None)

    def create_vertical_lines(self, impl_plot: PlotItem, signal, x_data, style: str):
        color = self._pm.get_value(signal, 'color') or signal.original_color
        pen = pg.mkPen(color=color, width=self._pm.get_value(signal, 'line_size') or 1,
                       style=LINESTYLE_MAP.get(style, QtCore.Qt.PenStyle.SolidLine), cosmetic=True)
        lines = []
        for x in x_data:
            line = pg.InfiniteLine(pos=float(x), angle=90, movable=False, pen=pen)
            # They are not data: the autoscale leaves them out, as the rulers.
            impl_plot.getViewBox().addItem(line, ignoreBounds=True)
            lines.append(line)
        return lines

    def move_vertical_lines(self, lines, x_data) -> bool:
        view_box = lines[0].getViewBox() if lines else None
        if view_box is None:
            return False
        # As samples leave the view or come into it: fewer lines, or more like them.
        while len(lines) > len(x_data):
            view_box.removeItem(lines.pop())
        while len(lines) < len(x_data):
            line = pg.InfiniteLine(angle=90, movable=False, pen=lines[0].pen)
            line.setVisible(lines[0].isVisible())
            view_box.addItem(line, ignoreBounds=True)
            lines.append(line)
        for line, x in zip(lines, x_data):
            line.setValue(float(x))
        return True

    def remove_vertical_lines(self, lines):
        for line in lines:
            view_box = line.getViewBox()
            if view_box is not None:
                view_box.removeItem(line)

    def set_vertical_lines_visible(self, lines, visible: bool):
        for line in lines:
            line.setVisible(visible)

    def create_plot_lines_1D(self, draw_fn, x_data, y_data, style):
        # connect='finite' breaks the line at NaN samples (e.g. the archive/live
        # seam while streaming) instead of drawing across them; pyqtgraph's
        # default connects every point and would corrupt the curve.
        line = draw_fn(x=x_data, y=y_data, connect='finite', **style)
        return [line]

    def create_plot_lines_2D(self, draw_fn, signal, x_data, y_data, style):
        plot_lines = []
        for i in range(y_data.shape[1]):
            style_i = dict(**style)
            line_color = PlotXY._color_cycle[i % len(PlotXY._color_cycle)]
            pen = pg.mkPen(style_i['pen'])
            pen.setColor(line_color)
            style_i['pen'] = pen
            style_i['symbolPen'] = line_color
            style_i['symbolBrush'] = line_color

            curve = draw_fn(x=x_data, y=y_data[:, i], **style_i)
            curve.opts["name"] = f"{signal.label}[{i}]"
            self._update_marker_by_point_count(curve, x_data, style)
            plot_lines.append(curve)

        return plot_lines

    def visible_status(self, plot_lines, signal):
        pass

    def do_impl_streaming(self, impl_plot: PlotItem, plot: Plot, cache_item):
        """
        Updates the X and Y view ranges of the ViewBox based on the most recent data received from the Streaming
        """
        vb = impl_plot.getViewBox()
        vb_x_limits = vb.viewRange()[0]
        # View limits are axis coordinates; go through the offset frame so the
        # window width is in nanoseconds whatever the axis unit scale is.
        ax_window = (self.transform_value(impl_plot, 0, vb_x_limits[1])
                     - self.transform_value(impl_plot, 0, vb_x_limits[0]))

        # Time window
        now = int(datetime.now().timestamp() * 1e9)
        min_time = now - int(ax_window)

        y_chunks = []
        for signal_ref in cache_item.signals:
            signal = signal_ref()
            # An envelope awaiting its first streaming batch has no lines yet;
            # there is nothing to scale from until it is drawn.
            if signal is None or not signal.lines:
                continue
            is_envelope = getattr(signal, 'envelope', False)
            # Envelope signal.lines is nested [[curve_min, curve_max, curve_avg, area]].
            first_artist = signal.lines[0][0] if is_envelope else signal.lines[0]
            if not first_artist.isVisible():
                continue
            # Snapshot x/y once: the receiver thread can update them between reads.
            x_data = signal.x_data
            y_lo = signal.y_data
            y_hi = signal.z_data if is_envelope else y_lo
            n = min(len(x_data), len(y_lo), len(y_hi))
            if n == 0:
                continue
            x_data = x_data[:n]
            y_lo = y_lo[:n]
            mask = (x_data >= min_time) & (x_data <= now)
            inside = y_lo[mask]
            if inside.size:
                y_chunks.append(inside)
            if is_envelope:
                inside_hi = y_hi[:n][mask]
                if inside_hi.size:
                    y_chunks.append(inside_hi)
            # Keep the projected constant line on screen when nothing falls inside the window.
            if not mask.any() and getattr(signal, '_streaming_has_live', False):
                y_chunks.append(np.array([y_lo[-1]]))
                if is_envelope:
                    y_chunks.append(np.array([y_hi[-1]]))

        if y_chunks:
            y_concat = np.concatenate(y_chunks)
            y_max = np.nanmax(y_concat).item()
            y_min = np.nanmin(y_concat).item()
            vb.setYRange(y_min, y_max, padding=0.1)

        begin = self.transform_value(impl_plot, 0, min_time, inverse=True)
        end = self.transform_value(impl_plot, 0, now, inverse=True)
        vb.setXRange(begin, end, padding=0)

    def set_line_data(self, line: PlotDataItem, x_data, y_data):
        """
        Set the data for a PlotDataItem based on the attributes of SignalXY.
        """
        if self.canvas.streaming and len(x_data) > _STREAM_DECIMATE_THRESHOLD:
            x_data, y_data = minmax_decimate(
                x_data, y_data, _STREAM_DECIMATE_TARGET_PAIRS)
        # connect='finite' keeps NaN gaps (archive/live seam) as breaks.
        line.setData(x=x_data, y=y_data, connect='finite')

    @staticmethod
    def set_line_style(style: dict, line: PlotDataItem):
        """
        Set the line style for a PlotDataItem based on the attributes of SignalXY.
        """
        line.setPen(style['pen'])
        if 'symbol' in style and style['symbol'] is not None:
            # Set the symbol and size if specified
            line.setSymbol(style['symbol'])
            line.setSymbolSize(style['symbolSize'])
            line.setSymbolBrush(style['symbolBrush'])

    def get_signal_style(self, signal: SignalXY) -> dict:
        """
        Returns a dict of arguments for PlotDataItem based on the attributes of SignalXY
        """
        style = {'name': signal.label}

        signal_color = self._pm.get_value(signal, 'color')
        color = signal_color if signal_color is not None else signal.original_color
        line_size = self._pm.get_value(signal, 'line_size')
        line_style = self._pm.get_value(signal, 'line_style').lower()
        if line_size == 0 or line_style == 'none':
            pen = None
        else:
            pen = pg.mkPen(
                color=color,
                width=line_size,
                style=LINESTYLE_MAP.get(line_style, QtCore.Qt.PenStyle.SolidLine),
                cosmetic=True
            )
        style['pen'] = pen

        marker = self._pm.get_value(signal, 'marker')
        if marker != 'None':
            style['symbol'] = self._pm.get_value(signal, 'marker')
            style['symbolSize'] = self._pm.get_value(signal, 'marker_size')
            marker_color = self._pm.get_value(signal, 'color')
            style['symbolPen'] = marker_color
            style['symbolBrush'] = marker_color

        step = self._pm.get_value(signal, 'step') or 'linear'
        step_mode = STEP_MAP_PG.get(step)
        style['stepMode'] = step_mode
        style['antialias'] = True

        return style

    def get_ysub_data(self, plot: PlotXYWithSlider, y_data):
        return y_data[plot.slider.value()]

    def create_slider_plot_lines_1D(self, draw_fn, x_data, ysub_data, style) -> List[PlotDataItem]:
        return [draw_fn(x_data, ysub_data, **style)]

    def create_slider_plot_lines_2D(self, draw_fn, x_data, ysub_data, style):
        pass

    def slider_visible_status(self, plot_lines, signal):
        pass

    def set_image_limits(self, ax_idx, signal, impl_plot: PlotItem):
        data = np.arange(0, len(signal.x_data) + 1).astype(float)
        # data[0] -= 0.5
        # data[-1] += 0.5

        origin = self._pm.get_value(signal.parent(), 'origin')
        if ax_idx == 1 and origin == 'upper':
            impl_plot.invertY(True)

        return data

    def create_image(self, impl_plot: PlotItem, plot: PlotImage, cache_item, data):
        origin = self._pm.get_value(plot, 'origin')
        data = np.asarray(data, dtype=float)

        img = pg.ImageItem(axisOrder='row-major', border='w', colorMap='viridis')  # type: ImageItem
        impl_plot.addItem(img)

        img.setImage(data)

        vb = impl_plot.getViewBox()
        # vb.setAspectLocked(True)

        # if origin == 'upper':
        #     impl_plot.invertY(True)

        return img

    def do_impl_line_plot_contour(self, signal: SignalContour, plot_item: PlotItem, plot: PlotContour, x_data, y_data,
                                  z_data):
        plot_lines = self._signal_impl_shape_lut.get(id(signal))  # type: List[IsocurveItem]
        contour_filled = self._pm.get_value(plot, 'contour_filled')
        contour_levels = self._pm.get_value(signal, 'contour_levels')
        color_map = self._pm.get_value(signal, 'color_map')
        curves = []

        if plot_lines is not None:
            for curve in plot_lines:
                if isinstance(curve, IsocurveItem):
                    curve.setParentItem(None)
                    plot_item.removeItem(curve)
            plot_lines.clear()

        if contour_filled:
            img = pg.ImageItem(z_data)
        else:
            img = pg.ImageItem()

        if (x_data.ndim == y_data.ndim == z_data.ndim == 2
                and x_data.size and y_data.size and z_data.size):
            x_min, x_max = np.min(x_data).item(), np.max(x_data).item()
            y_min, y_max = np.min(y_data).item(), np.max(y_data).item()
            z_min, z_max = np.min(z_data).item(), np.max(z_data).item()

            # 1. Configure and add the image first, before any children
            # Set rectangle view for the image. Values correspond to: x, y, w, h
            # Transformations needed to convert pixels into real data values
            img.setRect(QtCore.QRectF(x_min, y_min, x_max - x_min, y_max - y_min))

            tr = QTransform()
            tr.translate(x_min, y_min)
            tr.scale((x_max - x_min) / np.shape(z_data)[0], (y_max - y_min) / np.shape(z_data)[1])
            img.setTransform(tr)
            if contour_filled:
                img.setImage(z_data)
            plot_item.addItem(img)

            # 2. Set ColorBarItem
            colormap_obj = pg.colormap.get(color_map)
            img.setColorMap(colormap_obj)

            bar = self._colorbar_lut.get(id(signal))
            bar.setImageItem(img)
            bar.setLevels(low=z_min, high=z_max)

            # 3. Isocurves creation after img is fully set up in the scene
            levels = np.linspace(z_min, z_max, contour_levels)
            lut = None if contour_filled else colormap_obj.getLookupTable(nPts=256, alpha=False)
            z_range = z_max - z_min

            for i, level in enumerate(levels):
                if contour_filled:
                    pen = (i, len(levels) * 1.5)
                else:
                    norm = (level - z_min) / z_range if z_range != 0.0 else 0.0
                    r, g, b = lut[int(norm * 255)]
                    pen = pg.mkPen(color=(int(r), int(g), int(b)), cosmetic=True)

                iso_curve = pg.IsocurveItem(data=z_data, level=level, pen=pen)
                iso_curve.setZValue(10)
                iso_curve.setParentItem(img)
                curves.append(iso_curve)
        return curves

    def do_impl_line_plot_contour_slider(self, signal: SignalContour, plot_item: PlotItem, plot: PlotContourWithSlider,
                                         x_data, y_data, z_data):

        plot_lines = self._signal_impl_shape_lut.get(id(signal))  # type: List[IsocurveItem]

        # Contour parameters
        contour_filled = self._pm.get_value(plot, 'contour_filled')
        contour_levels = self._pm.get_value(signal, 'contour_levels')
        color_map = self._pm.get_value(signal, 'color_map')
        curves = []

        # Slider data
        x_sub_data = x_data[plot.slider.value()]
        y_sub_data = y_data[plot.slider.value()]
        z_sub_data = z_data[plot.slider.value()]

        if plot_lines is not None:
            for curve in plot_lines:
                if isinstance(curve, IsocurveItem):
                    curve.setParentItem(None)
                    plot_item.removeItem(curve)
            plot_lines.clear()

        if contour_filled:
            img = pg.ImageItem(z_data)
        else:
            img = pg.ImageItem()

        if (x_sub_data.ndim == y_sub_data.ndim == z_sub_data.ndim == 2
                and x_sub_data.size and y_sub_data.size and z_sub_data.size):
            x_min, x_max = np.min(x_sub_data).item(), np.max(x_sub_data).item()
            y_min, y_max = np.min(y_sub_data).item(), np.max(y_sub_data).item()
            z_min, z_max = np.min(z_sub_data).item(), np.max(z_sub_data).item()

            # 1. Configure and add the image first, before any children
            # Set rectangle view for the image. Values correspond to: x, y, w, h
            # Transformations needed to convert pixels into real data values
            img.setRect(QtCore.QRectF(x_min, y_min, x_max - x_min, y_max - y_min))

            # scale() - Moves origin from (0,0) to the data minimum
            # translate() - Each pixel in X becomes (x_max - x_min)/ n_cols wide, and each pixel in Y becomes
            # (y_max - y_min) / n_rows tall
            tr = QTransform()
            tr.translate(x_min, y_min)
            tr.scale((x_max - x_min) / np.shape(z_sub_data)[0], (y_max - y_min) / np.shape(z_sub_data)[1])
            img.setTransform(tr)
            if contour_filled:
                img.setImage(z_sub_data)
            plot_item.addItem(img)

            # 2. Set ColorBarItem
            colormap_obj = pg.colormap.get(color_map)
            img.setColorMap(colormap_obj)

            bar = self._colorbar_lut.get(id(signal))
            bar.setImageItem(img)
            bar.setLevels(low=z_min, high=z_max)

            # 3. Isocurves creation after img is fully set up in the scene
            levels = np.linspace(z_min, z_max, contour_levels)
            lut = None if contour_filled else colormap_obj.getLookupTable(nPts=256, alpha=False)
            z_range = z_max - z_min

            for i, level in enumerate(levels):
                if contour_filled:
                    pen = (i, len(levels) * 1.5)
                else:
                    norm = (level - z_min) / z_range if z_range != 0.0 else 0.0
                    r, g, b = lut[int(norm * 255)]
                    pen = pg.mkPen(color=(int(r), int(g), int(b)), cosmetic=True)

                iso_curve = pg.IsocurveItem(data=z_sub_data, level=level, pen=pen)
                iso_curve.setZValue(10)
                iso_curve.setParentItem(img)
                curves.append(iso_curve)
        return curves

    def _mesh_y(self, impl_plot: PlotItem, y_data):
        # PColorMeshItem has no setLogMode: map into log-space view by hand.
        if impl_plot.getAxis('left').logMode:
            return np.log10(y_data)
        return y_data

    def update_area_envelope_1D(self, shapes, impl_plot: PlotItem, x_data, y1_data, y2_data, style):
        area = shapes[0][3]
        # PColorMeshItem requires at least one quad; hide until 2+ samples.
        if len(x_data) < 2:
            if isinstance(area, _AlphaColorMeshItem):
                area.setVisible(False)
            return
        if area is None:
            shapes[0][3] = self._build_envelope_area(impl_plot, shapes[0][0],
                                                    x_data, y1_data, y2_data)
        elif isinstance(area, _AlphaColorMeshItem):
            x_mesh = np.vstack([x_data, x_data])
            y_mesh = np.vstack([self._mesh_y(impl_plot, y2_data), self._mesh_y(impl_plot, y1_data)])
            z_mesh = np.ones((1, len(x_data) - 1))
            area.setData(x_mesh, y_mesh, z_mesh)
            area.setVisible(True)

    def create_area_envelope_1D(self, draw_fn, impl_plot: Any, signal, x_data, y1_data, y2_data, y3_data, style,
                                style2):

        # Create PlotDataItem curves for min, max and average data
        curve_1 = [draw_fn(x=x_data, y=y1_data, **style)]  # type: List[PlotDataItem]
        curve_2 = [draw_fn(x=x_data, y=y2_data, **style2)]  # type: List[PlotDataItem]
        curve_3 = [draw_fn(x=x_data, y=y3_data, **style2)]  # type: List[PlotDataItem]

        # PColorMeshItem requires at least one quad; defer until 2+ samples.
        area = (self._build_envelope_area(impl_plot, curve_1[0], x_data, y1_data, y2_data)
                if len(x_data) >= 2 else None)

        plot_lines = [curve_1 + curve_2 + curve_3 + [area]]

        return plot_lines

    def _build_envelope_area(self, impl_plot: PlotItem, line_min: PlotDataItem,
                             x_data, y1_data, y2_data) -> "_AlphaColorMeshItem":
        # Semi-transparent uniform colormap derived from the min-curve pen.
        pen = line_min.opts['pen']
        qcolor = pen.color()
        rgba = np.array([[qcolor.red(), qcolor.green(), qcolor.blue(), int(0.3 * 255)]])
        cmap = pg.ColorMap([0.0, 1.0], np.vstack([rgba, rgba]))

        # Build mesh grids
        x_mesh = np.vstack([x_data, x_data])
        y_mesh = np.vstack([self._mesh_y(impl_plot, y2_data), self._mesh_y(impl_plot, y1_data)])
        z_mesh = np.ones((1, len(x_data) - 1))

        area = _AlphaColorMeshItem(x_mesh, y_mesh, z_mesh, colorMap=cmap, edgecolors=None)
        area.setZValue(-1)
        impl_plot.addItem(area)
        return area

    def set_suptitle(self, title: str, font_size: int = None, font_color: str = 'black'):
        suptitle = pg.LabelItem(justify='center')
        cols = self._grid_shape[1] if hasattr(self, "_grid_shape") else 1
        self.figure.addItem(suptitle, row=0, col=0, colspan=cols)

        if font_size:
            suptitle.setText(title, size=f'{font_size}pt', color=font_color)
        else:
            suptitle.setText(title, color=font_color)

    def set_impl_plot_limits(self, impl_plot: PlotItem, ax_idx: int, limits: tuple) -> bool:
        if not isinstance(impl_plot, PlotItem):
            return False
        self.set_oaw_axis_limits(impl_plot, ax_idx, limits)
        return True

    def get_canvas_plots(self):
        plots = []
        for stack in self._layout_stacks.values():
            for plot_item in stack.values():
                plots.append(plot_item)
        return plots

    def process_ipl_plot_xy(self):
        pass

    def process_ipl_plot_contour(self):
        pass

    def process_ipl_plot_contour_colorbar(self, i_plot: PlotContour | PlotContourWithSlider, visible_stack_ids,
                                          cell_gl):
        z_data = i_plot.signals[1][0].z_data
        # Cannot derive colorbar levels without data; defer creation until z_data is populated.
        if z_data is None or np.asarray(z_data).size == 0:
            return cell_gl

        color_map = self._pm.get_value(i_plot.signals[1][0], 'color_map')
        colormap_obj = pg.colormap.get(color_map)

        previous_bar = self._colorbar_lut.get(id(i_plot.signals[1][0]))
        if previous_bar is None:
            bar = pg.ColorBarItem(values=(np.min(z_data).item(), np.max(z_data).item()),
                                  colorMap=colormap_obj,
                                  label='Z value',
                                  interactive=False)
            cell_gl.addItem(bar, row=visible_stack_ids[0] + 1, col=1)
            self._colorbar_lut[id(i_plot.signals[1][0])] = bar

        return cell_gl

    def process_ipl_plot_xy_slider(self, i_plot: PlotXYWithSlider | PlotContourWithSlider, row, col,
                                   visible_stack_ids, cell_gl):
        # Maximum index value for the slider based on the y-data length
        if isinstance(i_plot, PlotXYWithSlider):
            val_max = i_plot.signals[1][0].y_data.shape[0] - 1
        else:
            val_max = i_plot.signals[1][0].time.shape[0] - 1

        # Slider creation
        slider = QSlider(QtCore.Qt.Orientation.Horizontal)
        slider.setMinimum(0)
        slider.setMaximum(val_max)
        slider.setTickInterval(1)
        i_plot.slider = slider

        # Annotate labels along the slider axis
        h_layout = QHBoxLayout()

        # Proxy widget
        rc_key = (row, col)
        proxy = QtWidgets.QGraphicsProxyWidget()
        container = QWidget()
        v_layout = QVBoxLayout(container)
        v_layout.setContentsMargins(0, 0, 0, 0)
        v_layout.setSpacing(0)
        v_layout.addWidget(slider)
        v_layout.addLayout(h_layout)
        proxy.setWidget(container)
        last_row_id = max(visible_stack_ids) + 2
        cell_gl.addItem(proxy, row=last_row_id, col=0)
        cell_gl.layout.setRowMinimumHeight(last_row_id, 30)
        self._slider_placeholders[rc_key] = proxy

        # Set colormap in case of PlotContourWithSlider
        if isinstance(i_plot, PlotContourWithSlider):
            cell_gl = self.process_ipl_plot_contour_colorbar(i_plot, visible_stack_ids, cell_gl)

        # Get data for the slider
        slider_values = i_plot.signals[1][0].time
        formatter = NanosecondDateFormatter(orientation='bottom')
        is_date = bool(min(slider_values) > (1 << 53) and max(slider_values) < (1 << 62))

        # Set slider labels
        if is_date:
            min_value = pd.Timestamp(slider_values[0]).value
            max_value = pd.Timestamp(slider_values[-1]).value

            # Format start, current and end timestamps
            # Reduced format for current value and end value
            start_format = formatter.date_fmt(min_value, formatter.YEAR, formatter.NANOSECOND, postfix_end=True)
            current_format = formatter.date_fmt(min_value, formatter.cut_start + 3, formatter.NANOSECOND,
                                                postfix_end=True)
            end_format = formatter.date_fmt(max_value, formatter.cut_start + 3, formatter.NANOSECOND,
                                            postfix_end=True)
            min_label = QLabel(start_format)
            max_label = QLabel(end_format)
            current_label = QLabel(current_format)
        else:
            min_label = QLabel(f"{slider_values[0]}")
            max_label = QLabel(f"{slider_values[-1]}")
            current_label = QLabel(F"{slider_values[0]}")

        # Apply font_size for slider labels
        fs = self._pm.get_value(i_plot, 'font_size')
        if fs:
            qf = QFont()
            qf.setPointSize(int(fs))
            min_label.setFont(qf)
            current_label.setFont(qf)
            max_label.setFont(qf)

        h_layout.addWidget(min_label)
        h_layout.addStretch()
        h_layout.addWidget(current_label)
        h_layout.addStretch()
        h_layout.addWidget(max_label)

        # Check if there was a previous plot_with_slider with a value
        if i_plot.slider_last_val is not None:
            value = i_plot.slider_last_val
            # Update current value label
            if is_date:
                current_value = pd.Timestamp(slider_values[int(value)]).value
                current_label.setText(
                    formatter.date_fmt(current_value, formatter.cut_start + 3, formatter.NANOSECOND,
                                       postfix_end=True))
            else:
                current_value = slider_values[int(value)]
                current_label.setText(str(current_value))
        else:
            value = 0
            i_plot.slider_last_val = value

        slider.setValue(value)

        # Register the callback function to update the plot when the slider value changes
        slider.valueChanged.connect(
            lambda val, i_p=i_plot: self._update_slider(val, i_p, slider_values, current_label, formatter))

        # Check if the PlotXYWithSlider had a previously defined min/max range for the slider
        slider_min = i_plot.slider_last_min
        slider_max = i_plot.slider_last_max

        if slider_min is not None and slider_max is not None:
            # If the minimum and maximum values of a PlotXYWithSlider differ from their original values, it means
            # they were modified due to a zoom action performed on a PlotXY that shares the same shared time.
            # Therefore, when the PlotXYWithSlider is processed again, the red highlighted area should continue
            # to be displayed, provided that the shared time is still active.
            if (slider_min != 0 or slider_max != val_max) and self._pm.get_value(self.canvas, 'shared_x_axis'):
                # Update the slider range based on previous limits
                i_plot.slider.setMinimum(slider_min)
                i_plot.slider.setMaximum(slider_max)

                # Set current value according to slider limits
                val = i_plot.slider.value()
                if val < slider_min:
                    val = slider_min
                elif val > slider_max:
                    val = slider_max
                i_plot.slider.setValue(val)

                # Update min and max label
                if is_date:
                    min_value = pd.Timestamp(slider_values[int(slider_min)]).value
                    min_label.setText(
                        formatter.date_fmt(min_value, formatter.YEAR, formatter.NANOSECOND,
                                           postfix_end=True))
                    max_value = pd.Timestamp(slider_values[int(slider_max)]).value
                    max_label.setText(
                        formatter.date_fmt(max_value, formatter.cut_start + 3, formatter.NANOSECOND,
                                           postfix_end=True))
                else:
                    min_value = slider_values[int(slider_min)]
                    min_label.setText(str(min_value))
                    max_value = slider_values[int(slider_max)]
                    max_label.setText(str(max_value))

                # Update slider limits
                slider.setMinimum(slider_min)
                slider.setMaximum(slider_max)
            else:
                i_plot.slider_last_min = 0
                i_plot.slider_last_max = val_max
        else:
            # Initialize the PlotXYWithSlider range when no previous limits are set
            i_plot.slider_last_min = 0
            i_plot.slider_last_max = val_max

        return cell_gl

    def get_slider_val(self, plot: PlotXYWithSlider):
        return plot.slider.value()

    def process_ipl_plot(self, i_plot: Plot, col: int, row: int):
        if not isinstance(i_plot, Plot):
            return

        cell_gl = self._ensure_cell_layout(row, col, i_plot.row_span, i_plot.col_span)

        visible_stack_ids = []
        axis_items = {}
        plot = None
        l_key = (row, col)
        stack_map = self._layout_stacks.setdefault(l_key, {})

        full_mode_all_stack = self._pm.get_value(self.canvas, "full_mode_all_stack")
        focus_stack_key = self._focus_plot_stack_key

        for stack_id, key in enumerate(i_plot.signals):
            if focus_stack_key is not None and not full_mode_all_stack and key != focus_stack_key:
                continue

            if isinstance(i_plot.axes[0], RangeAxis) and i_plot.axes[0].is_date:
                axis_items["bottom"] = NanosecondDateFormatter(orientation='bottom')
            else:
                axis_items["bottom"] = NanosecondDateFormatter(is_date=False, orientation='bottom')

            axis_items["left"] = NanosecondDateFormatter(is_date=False, orientation='left')
            axis_items["top"] = MirroredAxisItem(axis_items["bottom"], orientation='top')
            axis_items["right"] = MirroredAxisItem(axis_items["left"], orientation='right')

            signals = i_plot.signals.get(key) or list()

            if focus_stack_key is not None and not full_mode_all_stack:
                row_id = 0
            else:
                row_id = stack_id

            visible_stack_ids.append(row_id)

            if row_id not in stack_map:
                pi = pg.PlotItem(viewBox=QtViewBox(), axisItems=axis_items)
                # Compact layout only for non-stacked plots
                if len(i_plot.signals) <= 1:
                    pi.showAxes((True, True, True, True), showValues=(True, False, False, True))
                    pi.layout.setContentsMargins(0, 0, 0, 0)
                else:
                    # PlotItem shows every axis handed to it through axisItems;
                    # stacked plots keep the default left/bottom pair only.
                    pi.hideAxis('top')
                    pi.hideAxis('right')
                # Add space for expo
                if stack_id == 0:
                    cell_gl.addItem(axis_items["left"].common_label, row=0, col=0)

                # Add Plot Item
                cell_gl.addItem(pi, row=row_id + 1, col=0)
                if row_id > 0:
                    pi.getAxis('bottom').setStyle(showValues=False)
                stack_map[row_id] = pi

            # Slider creation only if it doesn't exist
            if isinstance(i_plot, (PlotXYWithSlider, PlotContourWithSlider)):
                cell_gl = self.process_ipl_plot_xy_slider(i_plot, row, col, visible_stack_ids, cell_gl)

            elif isinstance(i_plot, PlotContour):
                cell_gl = self.process_ipl_plot_contour_colorbar(i_plot, visible_stack_ids, cell_gl)

            plot = stack_map[row_id]
            plot.enableAutoRange(x=False, y=False)
            plot.hideButtons()
            self._plot_impl_plot_lut[id(i_plot)].append(plot)

            # Keep references to iplotlib instances for ease of access in callbacks.
            self._impl_plot_cache_table.register(plot, self.canvas, i_plot, key, signals)

            self.set_plot_title(i_plot, plot, stack_id)

            # Set the grid
            grid = self._pm.get_value(i_plot, 'grid')
            self.set_grid(plot, grid)

            # Set the background color
            self.set_background_color(i_plot, plot)

            # Set mouse interaction
            self.set_mouse(plot)

            self.process_legend_plot(plot, i_plot, signals)

            # Update properties of the plot axes
            for ax_idx in range(len(i_plot.axes)):
                if isinstance(i_plot.axes[ax_idx], Collection):
                    y_axis = i_plot.axes[ax_idx][stack_id]
                    self.process_ipl_axis(y_axis, ax_idx, i_plot, plot)
                else:
                    x_axis = i_plot.get_x_axis()
                    self.process_ipl_axis(x_axis, ax_idx, i_plot, plot)

            # Process signal
            for signal in signals:
                self._signal_impl_plot_lut.update({self.signal_lut_key(signal): plot})
                self._process_view_change(self.signal_lut_key(signal), plot, partial(self.process_ipl_signal, signal))

            # Legend processing for downsampled data when drawing
            self._finish_legend(plot, i_plot, signals)

            # Observe the axis limit change events
            vb = plot.getViewBox()
            if not isinstance(i_plot, (PlotContour, PlotContourWithSlider)):
                vb.sigXRangeChanged.connect(self._x_axis_update_callback)
                vb.sigYRangeChanged.connect(self._y_axis_update_callback)

        self.set_bottom_axis_stacked(row, col, visible_stack_ids)
        if isinstance(i_plot.axes[0], RangeAxis):
            cell_gl.addItem(axis_items["bottom"].common_label, row=len(i_plot.signals) + 1, col=0)

        self.align_y_axis(col)
        self._size_empty_rows()

        # Update grid spacing labels after all data and axes are configured
        for plot in stack_map.values():
            self.update_grid_spacing_label(plot)

    def set_bottom_axis_stacked(self, row: int, col: int, visible_stacks: List[int]):
        if not visible_stacks:
            return

        max_stack = max(visible_stacks)
        stack_dict = self._layout_stacks.get((row, col), {})

        for s_id in set(visible_stacks):
            plot_item = stack_dict.get(s_id)
            if plot_item is None:
                continue

            axis = plot_item.getAxis('bottom')
            show = (s_id == max_stack)

            axis.setStyle(showValues=show)
            if axis.label is not None:
                axis.label.setVisible(show)

    def set_plot_title(self, i_plot: Plot, plot: PlotItem, stack_id: int):
        if i_plot.plot_title is None or stack_id != 0:
            return
        fc = self._pm.get_value(i_plot, 'font_color')
        fs = self._pm.get_value(i_plot, 'font_size')
        plot.setTitle(i_plot.plot_title, color=fc, size=f'{fs}pt')

    def set_background_color(self, i_plot: Plot, plot: PlotItem):
        background_color = self._pm.get_value(i_plot, 'background_color')
        plot.getViewBox().setBackgroundColor(background_color)

    def process_legend_plot(self, plot: PlotItem, i_plot: Plot, signals):
        def position_anchors(position: str):
            pos_map = {
                'upper left': ((0, 0), (0, 0)),
                'upper center': ((0.5, 0), (0.5, 0)),
                'upper right': ((1, 0), (1, 0)),
                'center left': ((0, 0.5), (0, 0.5)),
                'center': ((0.5, 0.5), (0.5, 0.5)),
                'center right': ((1, 0.5), (1, 0.5)),
                'lower left': ((0, 1), (0, 1)),
                'lower center': ((0.5, 1), (0.5, 1)),
                'lower right': ((1, 1), (1, 1)),
            }
            return pos_map[position]

        # Show the plot legend if enabled
        show_legend = self._pm.get_value(i_plot, 'legend')
        if not show_legend:
            plot.legend = None
            return

        plot_leg_position = self._pm.get_value(i_plot, 'legend_position')
        canvas_leg_position = self._pm.get_value(self.canvas, 'legend_position')
        plot_leg_layout = self._pm.get_value(i_plot, 'legend_layout')
        canvas_leg_layout = self._pm.get_value(self.canvas, 'legend_layout')

        if plot_leg_position == 'same as canvas':
            plot_leg_position = canvas_leg_position
        if plot_leg_layout == 'same as canvas':
            plot_leg_layout = canvas_leg_layout

        if plot_leg_layout == 'horizontal':
            col_count = len(signals)
        else:
            col_count = 1

        legend = _Legend(self, plot, i_plot, horSpacing=25, colCount=col_count)
        legend.setParentItem(plot.getViewBox())
        plot.legend = legend
        legend.layout.setContentsMargins(3, 0, 0, 0)

        # Set legend event
        legend.sigSampleClicked.connect(self._on_legend_sample_clicked)

        # Set aspect legend
        fill, pen = legend_frame()
        legend.setBrush(fill)
        legend.setPen(pen)
        legend.setVisible(not self.legend_collapsed(plot))
        if self.legend_eyes:
            font = QFont()
            font.setPointSizeF(float(self._pm.get_value(i_plot, 'font_size')))
            legend.add_eye(QFontMetricsF(font).height())
        anchor = self.legend_anchor(plot)
        legend.place(*(((0, 0), anchor) if anchor is not None else position_anchors(plot_leg_position)))

    def check_envelope_signal(self, item: PlotDataItem):
        ax_lines = self.map_legend_to_ax[item]
        if not isinstance(ax_lines, Collection):
            return

        for ax_line in ax_lines[1:]:
            ax_line.setVisible(not ax_line.isVisible())

    def _auto_adjust_legend_layout(self, plot: PlotItem, i_plot: Plot, signals):
        legend = plot.legend
        if legend is None:
            return

        layout = self._pm.get_value(i_plot, 'legend_layout')
        canvas_layout = self._pm.get_value(self.canvas, 'legend_layout')
        if layout == 'same as canvas':
            layout = canvas_layout

        if layout == 'horizontal':
            cols = range(len(signals), 0, -1)
        else:
            max_cols = min(4, len(signals))
            cols = range(1, max_cols + 1)

        vb_rect = plot.getViewBox().sceneBoundingRect()

        for ncol in cols:
            legend.setColumnCount(ncol)
            legend.updateSize()
            leg_rect = legend.sceneBoundingRect()
            if (leg_rect.left() >= vb_rect.left()
                    and leg_rect.right() <= vb_rect.right()
                    and leg_rect.top() >= vb_rect.top()
                    and leg_rect.bottom() <= vb_rect.bottom()):
                break

    def _update_slider(self, val, i_plot: PlotXYWithSlider, slider_values, current_label, formatter):
        for c_row in i_plot.signals.values():
            for c_signal in c_row:
                self.process_ipl_signal(c_signal)

        # Refresh current label value
        is_date = bool(min(slider_values) > (1 << 53) and max(slider_values) < (1 << 62))
        if is_date:
            current_value = pd.Timestamp(slider_values[int(val)]).value
            current_label.setText(formatter.date_fmt(current_value, formatter.cut_start + 3, formatter.NANOSECOND,
                                                     postfix_end=True))
        else:
            current_value = slider_values[int(val)]
            current_label.setText(f"{current_value}")

        i_plot.slider_last_val = val

        if self._pm.get_value(i_plot, 'sync_slider'):
            return

        if self._pm.get_value(self.canvas, 'shared_x_axis'):
            plot_with_slider_shared = self.get_shared_plot_xy_slider(i_plot)
            for plot_with_slider in plot_with_slider_shared:
                if not self.canvas.focus_plot:
                    plot_with_slider.sync_slider = True
                    plot_with_slider.slider.setValue(val)
                    plot_with_slider.sync_slider = False
                else:
                    plot_with_slider.slider_last_val = val

    def _y_axis_update_callback(self, view_box: ViewBox):
        current_plot = view_box.parentItem()  # type: PlotItem
        if not self.canvas.streaming:
            super()._y_axis_update_callback(current_plot)

        for (r, c), stacks in self._layout_stacks.items():
            if current_plot in stacks.values():
                self.align_y_axis(c)
                break
        self.update_grid_spacing_label(current_plot)
        self.refresh_rulers(current_plot)

    def _x_axis_update_callback(self, view_box: ViewBox):
        if self.canvas.streaming:
            return
        current_plot = view_box.parentItem()  # type: PlotItem
        super()._x_axis_update_callback(current_plot)
        self.update_grid_spacing_label(current_plot)
        self.refresh_rulers(current_plot)

    def process_ipl_log_axis(self, axis_item: AxisItem, plot: Plot):
        if axis_item.orientation != 'left':
            return
        log_scale = self._pm.get_value(plot, 'log_scale')
        if log_scale:
            plot_item = axis_item.parentItem()
            plot_item.setLogMode(x=False, y=True)
            # updateLogMode enables auto-range on both axes; X limits were
            # already applied, so freeze X again to keep the requested window.
            plot_item.getViewBox().enableAutoRange(x=False)

    def process_ipl_axis_params(self, fc, fs, tick_number, axis: Axis, axis_item: AxisItem):
        if axis_item.logMode:
            # Draw the minor decade ticks, which is what gives a log axis its
            # spacing, but label only the decades as matplotlib does.
            tick_props = dict(maxTickLevel=2, maxTextLevel=1)
        else:
            tick_props = dict(maxTickLevel=0)
        show_all_ticks = self._pm.get_value(self.canvas, 'ticks_position')

        # Set ticks on the top and right axis
        if show_all_ticks:
            tick_props['tickLength'] = -4
        else:
            tick_props['tickLength'] = 4

        # Configure top and right axes ticks based on ticks_position
        if axis_item.orientation == 'left':
            plot_item = axis_item.parentItem()
            if plot_item:
                if show_all_ticks:
                    # Show ticks on top and right axes
                    plot_item.getAxis('top').setStyle(tickLength=-4, maxTickLevel=0)
                    plot_item.getAxis('right').setStyle(tickLength=-4, maxTickLevel=0)
                else:
                    # Hide ticks on top and right axes
                    plot_item.getAxis('top').setTicks([])
                    plot_item.getAxis('right').setTicks([])

        # Create font and metrics if font size is valid
        if fs and fs > 0:
            tick_font = QFont()
            tick_font.setPointSize(int(fs))
            font_metrics = QFontMetricsF(tick_font)
            tick_props['tickFont'] = tick_font
        else:
            font_metrics = None

        # Reduce vertical space between tick labels and axis edge
        if axis_item.orientation == 'bottom':
            tick_props['tickTextOffset'] = 1
            if font_metrics:
                tick_length = tick_props.get('tickLength', 4)
                h = int(font_metrics.height() + abs(tick_length) + 2)
            else:
                h = 16
            axis_item.setHeight(h)
            axis_item._base_height = h

        # Font size for UTC label
        if isinstance(axis_item, NanosecondDateFormatter):
            axis_item.common_label.setText(axis_item.offset_str, size=f'{fs}pt', color=fc)
            if not font_metrics:
                # Derive it rather than falling back to a literal 14 px, which
                # clipped the label at any scaled or enlarged font size.
                font_metrics = QFontMetricsF(QFont())
            axis_item.common_label.setMaximumHeight(int(font_metrics.height() + 2))

        axis_item.setStyle(**tick_props)

        # Set color to tick values
        axis_item.setTextPen(pg.mkPen(fc))

        # Set number of ticks and labels
        if isinstance(axis_item, NanosecondDateFormatter):
            axis_item.set_ticks_number(tick_number)

    def process_ipl_axis_params_label(self, axis_item: AxisItem, text, fc, fs):
        if text is None:
            return
        label_props = {}
        if fc:
            label_props['color'] = fc
        if fs and fs > 0:
            label_props['font-size'] = f'{int(fs)}pt'
        axis_item.setLabel(text, **label_props)
        if axis_item.orientation == 'bottom' and not axis_item.style.get('showValues', True):
            # The stacks of a plot share the X axis drawn under the bottom one
            # (set_bottom_axis_stacked); setLabel shows the label again each
            # time the signals are reprocessed, e.g. on a zoom or an undo.
            axis_item.label.setVisible(False)

        # Authoritatively flag a relative-time bottom axis at the moment its
        # 'Time' label is applied (here, during signal processing), rather than
        # re-sniffing labelText at tick time, which proved unreliable.
        if getattr(axis_item, 'orientation', None) == 'bottom' \
                and isinstance(axis_item, NanosecondDateFormatter) \
                and not getattr(axis_item, 'is_date', False):
            axis_item._force_is_time = is_time_label(text)

        if axis_item.orientation == 'bottom' and text:
            if fs and fs > 0:
                label_font = QFont()
                label_font.setPointSize(int(fs))
                label_height = QFontMetricsF(label_font).height()
            else:
                label_height = 12

            base_height = getattr(axis_item, '_base_height', None) or axis_item.height() or 16
            axis_item.setHeight(int(base_height + label_height + 2))

    @staticmethod
    def axis_unit_scale(limits) -> int:
        # Qt 6.9.x treats a view matrix whose horizontal scale falls below its
        # 1e-12 fuzzy-null epsilon as degenerate: with raw-nanosecond
        # coordinates that happens once the window spans more than a few days,
        # breaking the zoom rubber band and the applied ranges. Pick the power
        # of ten that keeps the coordinate span near 1e12 — orders of magnitude
        # away from the epsilon — and keep unit 1 (integer nanoseconds) for
        # narrow windows, where sub-ns zoom precision matters.
        span = abs(float(limits[1]) - float(limits[0]))
        if span <= 1e12:
            return 1
        return 10 ** math.ceil(math.log10(span / 1e12))

    def process_ipl_axis_formatter(self, impl_plot: PlotItem, impl_axis: NanosecondDateFormatter, ax_idx: int):
        ci = self._impl_plot_cache_table.get_cache_item(impl_plot)
        impl_axis.set_offset(ci.offsets[ax_idx])
        impl_axis.set_unit_scale(ci.scales[ax_idx])

    def process_ipl_signal_impl_plot(self, signal: Signal):
        plot = self._signal_impl_plot_lut.get(self.signal_lut_key(signal))  # type: PlotItem
        if not isinstance(plot, PlotItem):
            logger.error(f"PlotItem not found for signal {signal}. Unexpected error. signal_id: {id(signal)}")
            return
        return plot

    def clear(self):
        """
        Set the canvas gridspec for the figure.
        """
        super().clear()

        # remove any active multi‑cursors
        for c in self._cursors:
            c.remove()
        self._cursors.clear()

        # remove any active rulers (impl items only — Plot.rulers data is preserved)
        for r in self._rulers:
            r.remove()
        self._rulers.clear()

        self._cell_gl = {}
        self._pending_cells = {}
        self._layout_stacks = {}
        self._slider_placeholders = {}

        # Remove all items from the layout and set the current row and column to 0
        # The clear() method is wrapped from the figure (GraphicsLayoutWidget) internal GraphicsLayout
        self.figure.clear()
        if self.canvas:
            for col in self.canvas.plots:
                for plot in col:
                    if not plot:
                        continue
                    for signal in [elem for sublist in plot.signals.values() for elem in sublist]:
                        signal.lines.clear()
                    if isinstance(plot, PlotXYWithSlider) or isinstance(plot, PlotContourWithSlider):
                        plot.clean_slider()

        self.map_legend_to_ax.clear()
        # Keyed by id(): a later item may reuse the id of a deleted one.
        self._legend_signal_lut.clear()
        self._grid_spacing_labels.clear()
        self._impl_plot_ranges_hash.clear()
        self._slider_placeholders.clear()
        self._colorbar_lut.clear()

        gc.collect()

    @staticmethod
    def set_grid(plot: PlotItem, grid: bool = True):
        """
        Enable or disable the grid for the given plot.
        """
        plot.showGrid(x=grid, y=grid)

    @staticmethod
    def _format_spacing(s, is_date=False):
        """Format tick spacing as a human-readable string (oscilloscope style)."""
        s = abs(s)
        if s == 0:
            return ""
        if is_date:
            # Snap to nearest integer unit if within 20% tolerance
            units = [(86400e9, "D"), (3600e9, "h"), (60e9, "min"), (1e9, "s"), (1e6, "ms"), (1e3, "μs"), (1, "ns")]
            for unit_ns, unit_name in units:
                if s >= unit_ns * 0.8:
                    val = s / unit_ns
                    rounded = round(val)
                    if rounded > 0 and abs(val - rounded) / rounded < 0.2:
                        val = rounded
                    return f"{val:.3g}{unit_name}/div"
            return f"{s:.3g}ns/div"
        else:
            if s >= 1e9:
                return f"{s / 1e9:.3g}G/div"
            elif s >= 1e6:
                return f"{s / 1e6:.3g}M/div"
            elif s >= 1e3:
                return f"{s / 1e3:.3g}k/div"
            elif s >= 1:
                return f"{s:.3g}/div"
            elif s >= 1e-3:
                return f"{s * 1e3:.3g}m/div"
            elif s >= 1e-6:
                return f"{s * 1e6:.3g}μ/div"
            else:
                return f"{s * 1e9:.3g}n/div"

    def update_grid_spacing_label(self, plot: PlotItem):
        """Update or remove the grid spacing label for a plot."""
        ci = self._impl_plot_cache_table.get_cache_item(plot)
        if not ci:
            return
        i_plot = ci.plot()
        show = self._pm.get_value(i_plot, 'grid') and self._pm.get_value(i_plot, 'grid_spacing_label')

        if not show:
            if plot in self._grid_spacing_labels:
                plot.removeItem(self._grid_spacing_labels.pop(plot))
            return

        vb = plot.getViewBox()
        vr = vb.viewRange()
        x_axis = plot.getAxis('bottom')
        y_axis = plot.getAxis('left')
        is_date = getattr(x_axis, 'is_date', False)

        def _get_tick_spacing(axis, vr_min, vr_max):
            """Get the actual tick spacing from an axis."""
            try:
                geom = axis.geometry()
                size = geom.width() if axis.orientation in ('bottom', 'top') else geom.height()
                if size <= 0:
                    size = 800  # fallback for initial draw
                tick_levels = axis.tickValues(vr_min, vr_max, size)
                if tick_levels:
                    spacing, ticks = tick_levels[0]
                    if spacing > 0:
                        return spacing
                    if len(ticks) >= 2:
                        return abs(ticks[1] - ticks[0])
            except Exception:
                pass
            return 0

        x_spacing = _get_tick_spacing(x_axis, vr[0][0], vr[0][1])
        y_spacing = _get_tick_spacing(y_axis, vr[1][0], vr[1][1])

        # Correct for axis offset scaling (datetime axes may use offset == 100_000 as multiplier)
        if is_date:
            offset = getattr(x_axis, 'offset', 0)
            if offset == 100_000:
                x_spacing = x_spacing * offset

        x_label = self._format_spacing(x_spacing, is_date) if x_spacing > 0 else ""
        y_label = self._format_spacing(y_spacing, False) if y_spacing > 0 else ""

        text = f"X: {x_label}  Y: {y_label}" if x_label and y_label else x_label or y_label
        if not text:
            return

        fs = self._pm.get_value(i_plot, 'font_size') or 8

        if plot not in self._grid_spacing_labels:
            label = TextItem(text, color=(0, 0, 0), anchor=(1, 1))
            label.setZValue(100)
            label.setFlag(label.GraphicsItemFlag.ItemIsMovable, True)
            label._user_moved = False
            # Track if user moved it
            orig_release = label.mouseReleaseEvent
            def _on_release(ev, lbl=label, orig=orig_release):
                lbl._user_moved = True
                if orig:
                    orig(ev)
            label.mouseReleaseEvent = _on_release
            plot.addItem(label, ignoreBounds=True)
            self._grid_spacing_labels[plot] = label
        else:
            label = self._grid_spacing_labels[plot]
            label.setText(text)
        font = QFont()
        font.setPointSize(int(fs))
        label.setFont(font)

        # Position at bottom-right of the view (only if user hasn't moved it)
        if not getattr(label, '_user_moved', False):
            label.setPos(vr[0][1], vr[1][0])

    @staticmethod
    def set_mouse(plot: PlotItem):
        vb = plot.vb
        vb.setMouseEnabled(x=False, y=False)

    def _view_box_plots(self, impl_plots: list = None) -> list:
        """These implementation plots, or else every one drawn."""
        if impl_plots is not None:
            return impl_plots
        return [plot for stack in self._layout_stacks.values() for plot in stack.values() if plot]

    def set_view_box(self, impl_plots: list = None):
        if self._cursor_active:
            self.deactivate_cursor()
        for plot in self._view_box_plots(impl_plots):
            vb = plot.vb
            vb.setMouseMode(vb.PanMode)
            self.set_mouse(plot)

    def set_view_box_zoom(self, impl_plots: list = None):
        if self._cursor_active:
            self.deactivate_cursor()
        for plot in self._view_box_plots(impl_plots):
            iplot = self._impl_plot_cache_table.get_cache_item(plot).plot()
            if isinstance(iplot, (PlotContour, PlotContourWithSlider)):
                logger.warning(f"Zoom action is not supported for {type(iplot).__name__}")
                continue
            vb = plot.vb
            vb.setMouseMode(vb.RectMode)
            self.set_mouse(plot)

    def set_view_box_pan(self, impl_plots: list = None):
        if self._cursor_active:
            self.deactivate_cursor()
        for plot in self._view_box_plots(impl_plots):
            iplot = self._impl_plot_cache_table.get_cache_item(plot).plot()
            if isinstance(iplot, (PlotContour, PlotContourWithSlider)):
                logger.warning(f"Pan action is not supported for {type(iplot).__name__}")
                continue
            vb = plot.vb
            vb.setMouseMode(vb.PanMode)
            vb.setMouseEnabled(x=True, y=True)

    def set_view_box_crosshair(self):
        if self._cursor_active:
            return
        for stack in self._layout_stacks.values():
            for plot in stack.values():
                if not plot:
                    continue
                vb = plot.vb
                vb.setMouseMode(vb.PanMode)
                self.set_mouse(plot)
        self.activate_cursor()
        self._cursor_active = True

    def get_impl_data(self, line: PlotDataItem):
        return line.getData()[0], line.getData()[1]

    def get_impl_lines(self, impl_plot: PlotItem):
        lines = impl_plot.listDataItems()
        vb = impl_plot.getViewBox()
        lo, hi = vb.viewRange()[0]
        return lines, lo, hi

    def impl_line_shown(self, line) -> bool:
        return line.isVisible()

    def autoscale_y_axis(self, impl_plot: PlotItem, padding=0.1):
        """
        This function rescales the y-axis based on the data that is visible given the current limits of the viewbox.
        impl_plot -- a PyQtGraph plot item
        padding -- the fraction of the total height of the y-data to pad the upper and lower ylims
        """
        bot, top = super().autoscale_y_axis(impl_plot)
        vb = impl_plot.getViewBox()

        if impl_plot.getAxis('left').logMode:
            # get_impl_data returns display data, already log10-mapped in log
            # mode: bot/top are exponents, and setYRange pads in log space.
            if np.isfinite(bot) and np.isfinite(top):
                vb.setYRange(bot, top, padding=padding)
            else:
                vb.enableAutoRange(axis='y')
            return
        vb.setYRange(bot, top, padding=padding)

    def set_impl_plot_slider_limits(self, plot: PlotXYWithSlider, start, end):
        """
            Apply slider limit changes to a PlotXYWithSlider instance (used in UNDO/REDO operations)
        """
        if plot.slider is None:
            return

        # Update internal and actual slider limits
        plot.slider_last_min = start
        plot.slider_last_max = end
        plot.slider.setMinimum(start)
        plot.slider.setMaximum(end)

        # Adjust the current slider value
        val = plot.slider.value()
        if val < start:
            val = start
        elif val > end:
            val = end

        plot.slider.setValue(val)

        # Update the annotations labels for the slider limits
        row, col = plot.row - 1, plot.col - 1
        annotations = self._slider_placeholders[(row, col)].widget().findChildren(QLabel)
        min_annotation, current_annotation, max_annotation = annotations[:3]

        slider_values = plot.signals[1][0].z_data
        is_date = bool(min(slider_values) > (1 << 53) and max(slider_values) < (1 << 62))
        if is_date:
            formatter = NanosecondDateFormatter(orientation='bottom')
            start_value = slider_values[start]
            current_value = slider_values[val]
            max_value = slider_values[end]

            min_annotation.setText(
                formatter.date_fmt(start_value, formatter.YEAR, formatter.NANOSECOND, postfix_end=True))
            current_annotation.setText(
                formatter.date_fmt(current_value, formatter.cut_start + 3, formatter.NANOSECOND, postfix_end=True))
            max_annotation.setText(
                formatter.date_fmt(max_value, formatter.cut_start + 3, formatter.NANOSECOND, postfix_end=True))
        else:
            min_annotation.setText(f'{slider_values[start]}')
            current_annotation.setText(f'{slider_values[val]}')
            max_annotation.setText(f'{slider_values[end]}')

    def update_slider_limits(self, plot: PlotXYWithSlider, begin, end):
        # Convert time-based 'begin' and 'end' values to corresponding indices in z_data
        new_start = np.searchsorted(plot.signals[1][0].z_data, begin)
        new_end = np.searchsorted(plot.signals[1][0].z_data, end)

        # Ensure indices are within the valid range of the signal's time data
        max_len = len(plot.signals[1][0].z_data) - 1
        new_start = max(0, min(new_start, max_len))
        new_end = max(0, min(new_end, max_len))

        # Adjust current slider value
        if plot.slider.value() < new_start:
            val = new_start
        elif plot.slider.value() > new_end:
            val = new_end
        else:
            val = plot.slider.value()

        # Update slider limits
        plot.slider_last_min = new_start
        plot.slider_last_max = new_end
        plot.slider.setMinimum(new_start)
        plot.slider.setMaximum(new_end)
        plot.slider.setValue(val)

        # Update the annotations labels for the slider limits
        row, col = plot.row - 1, plot.col - 1
        annotations = self._slider_placeholders[(row, col)].widget().findChildren(QLabel)
        min_annotation, current_annotation, max_annotation = annotations[:3]

        slider_values = plot.signals[1][0].z_data
        is_date = bool(min(slider_values) > (1 << 53) and max(slider_values) < (1 << 62))
        if is_date:
            formatter = NanosecondDateFormatter(orientation='bottom')
            start_value = slider_values[new_start]
            current_value = slider_values[val]
            max_value = slider_values[new_end]

            min_annotation.setText(
                formatter.date_fmt(start_value, formatter.YEAR, formatter.NANOSECOND, postfix_end=True))
            current_annotation.setText(
                formatter.date_fmt(current_value, formatter.cut_start + 3, formatter.NANOSECOND, postfix_end=True))
            max_annotation.setText(
                formatter.date_fmt(max_value, formatter.cut_start + 3, formatter.NANOSECOND, postfix_end=True))
        else:
            min_annotation.setText(f'{slider_values[new_start]}')
            current_annotation.setText(f'{slider_values[val]}')
            max_annotation.setText(f'{slider_values[new_end]}')

    def enable_tight_layout(self):
        glw = self.figure
        glw.ci.layout.setContentsMargins(4, 4, 4, 4)
        glw.ci.layout.setSpacing(2)

    def disable_tight_layout(self):
        glw = self.figure
        glw.ci.layout.setContentsMargins(0, 0, 0, 0)
        glw.ci.layout.setSpacing(0)

    def set_canvas_gridspec(self, rows: int, cols: int):
        prev_shape = getattr(self, "_grid_shape", (0, 0))
        prev_offset = getattr(self, "_row_offset", 0)
        prev_rows, prev_cols = prev_shape

        self._grid_shape = (rows, cols)
        lay = self.figure.ci.layout

        has_title = self._pm.get_value(self.canvas, 'title') is not None
        new_offset = 1 if has_title else 0
        self._row_offset = new_offset

        prev_total_rows = prev_rows + prev_offset
        new_total_rows = rows + new_offset

        reset_rows = max(lay.rowCount(), prev_total_rows, new_total_rows)
        reset_cols = max(lay.columnCount(), prev_cols, cols)

        # The heights _size_empty_rows gave too: rowCount() leaves out the empty rows at the end of the grid, so those of
        # a grid of more rows would keep theirs below this one, and the space after each.
        for r in range(reset_rows):
            lay.setRowStretchFactor(r, 0)
            lay.setRowMinimumHeight(r, 0)
            lay.setRowPreferredHeight(r, 0)
            lay.setRowSpacing(r, lay.verticalSpacing() if r < new_total_rows - 1 else 0)
        for c in range(reset_cols):
            lay.setColumnStretchFactor(c, 0)

        if has_title:
            lay.setRowStretchFactor(0, 0)

        for r in range(rows):
            lay.setRowStretchFactor(r + new_offset, 1)
        for c in range(cols):
            lay.setColumnStretchFactor(c, 1)

    def set_focus_plot(self, impl_plot: PlotItem):
        super().set_focus_plot(impl_plot)

        un_focus = self._focus_plot is not None or impl_plot is None
        all_stack = self._pm.get_value(self.canvas, "full_mode_all_stack")
        if un_focus:
            self._focus_plot = None
            self._focus_plot_stack_key = None
            row, col, stack_id = None, None, None
        else:
            ci = self._impl_plot_cache_table.get_cache_item(impl_plot)
            plot = ci.plot()
            self._focus_plot = plot
            self._focus_plot_stack_key = ci.stack_key
            row = plot.row - 1
            col = plot.col - 1
            stack_id = ci.stack_key

        """
        for (r, c), stack_dict in self._layout_stacks.items():
             for s_id, plot_item in stack_dict.items():
                 if un_focus:
                     plot_item.setVisible(True)
                     if isinstance(plot_item.getAxis("bottom"), NanosecondDateFormatter):
                         plot_item.getAxis("bottom").common_label.setVisible(True)
                 else:
                     if all_stack:
                         plot_item.setVisible(r == row and c == col)
                         if isinstance(plot_item.getAxis("bottom"), NanosecondDateFormatter):
                             plot_item.getAxis("bottom").common_label.setVisible(r == row and c == col)
                     else:
                         plot_item.setVisible(r == row and c == col and s_id == stack_id)
                         if isinstance(plot_item.getAxis("bottom"), NanosecondDateFormatter):
                             plot_item.getAxis("bottom").common_label.setVisible(
                                 r == row and c == col and s_id == stack_id)
                         self.set_bottom_axis_stacked(row, col, [stack_id])
    
         for key, value in self._slider_placeholders.items():
             if key == (row, col):
                 continue
             value.setVisible(un_focus)
         """

    @BackendParserBase.run_in_one_thread
    def activate_cursor(self):
        if self._cursor_active:
            return

        plots: List[PlotItem] = []
        for stack in self._layout_stacks.values():
            for plot in stack.values():
                if plot:
                    plots.append(plot)
        if not plots:
            return

        x_label = self._pm.get_value(self.canvas, 'enable_x_label_crosshair')
        y_label = self._pm.get_value(self.canvas, 'enable_y_label_crosshair')
        val_label = self._pm.get_value(self.canvas, 'enable_val_label_crosshair')
        color = self._pm.get_value(self.canvas, 'crosshair_color')
        lw = getattr(self.canvas, 'crosshair_line_width', 1)
        horiz_on = bool(getattr(self.canvas, 'crosshair_horizontal', False))
        vert_on = bool(getattr(self.canvas, 'crosshair_vertical', True))

        font_size = int(self._pm.get_value(self.canvas, 'font_size') or 8)

        if getattr(self.canvas, 'crosshair_per_plot', False):
            for p in plots:
                cursor = pyQtCrosshair(
                    plots=[p],
                    x_label=x_label,
                    y_label=y_label,
                    val_label=val_label,
                    color=color,
                    lw=lw,
                    horiz_on=horiz_on,
                    vert_on=vert_on,
                    val_tolerance=0.05,
                    font_size=font_size,
                    cache_table=self._impl_plot_cache_table,
                )
                self._cursors.append(cursor)
        else:
            cursor = pyQtCrosshair(
                plots=plots,
                x_label=x_label,
                y_label=y_label,
                val_label=val_label,
                color=color,
                lw=lw,
                horiz_on=horiz_on,
                vert_on=vert_on,
                val_tolerance=0.05,
                font_size=font_size,
                cache_table=self._impl_plot_cache_table,
            )
            self._cursors.append(cursor)

        self._cursor_active = True

    @BackendParserBase.run_in_one_thread
    def deactivate_cursor(self):
        if not self._cursor_active:
            return

        for cursor in self._cursors:
            cursor.remove()

        self._cursors.clear()
        self._cursor_active = False

    def _ruler_value_lines(self, impl_plot: PlotItem) -> list:
        """Signal PlotDataItems of *impl_plot*, one per ruler value label
        (mirrors the crosshair's value annotations)."""
        ci = self._impl_plot_cache_table.get_cache_item(impl_plot)
        lines = []
        if ci and hasattr(ci, 'signals') and ci.signals:
            for sig_ref in ci.signals:
                signal = sig_ref()
                if not signal or isinstance(signal, SignalContour):
                    continue
                for line in getattr(signal, 'lines', []):
                    item = line[0] if isinstance(line, list) else line
                    if isinstance(item, PlotDataItem):
                        lines.append(item)
        return lines

    def _ruler_signal_values(self, impl_plot: PlotItem, x: float) -> Dict[str, float]:
        """Value of each signal at the ruler X keyed by its label, matching the
        ruler's green value labels. A signal is omitted when the ruler falls off
        its data, so the table agrees with what the plot shows."""
        ci = self._impl_plot_cache_table.get_cache_item(impl_plot)
        values: Dict[str, float] = {}
        if not ci or not getattr(ci, 'signals', None):
            return values
        for sig_ref in ci.signals:
            signal = sig_ref()
            if not signal or isinstance(signal, SignalContour):
                continue
            for line in getattr(signal, 'lines', []):
                item = line[0] if isinstance(line, list) else line
                if not isinstance(item, PlotDataItem):
                    continue
                x_data, y_data = line_samples(item) or item.getOriginalDataset()
                if x_data is None or len(x_data) == 0:
                    continue
                # Nearest sample (searchsorted+clamp, as the value labels do).
                idx = np.searchsorted(x_data, x, side="left")
                if 0 < idx < len(x_data) and abs(x - x_data[idx - 1]) < abs(x - x_data[idx]):
                    idx -= 1
                idx = min(idx, len(x_data) - 1)
                span = abs(x_data[-1] - x_data[0])
                # Data-span tolerance (view-independent so the cell is stable on
                # zoom); mirrors the 5% used by the value labels.
                if span and abs(x - x_data[idx]) <= span * 0.05:
                    values[signal.label or 'signal'] = float(y_data[idx])
                break
        return values

    @BackendParserBase.run_in_one_thread
    def add_ruler(self, impl_plot: PlotItem, name: str, x: float, y: float,
                  color: str = "#FFFFFF", is_echo: bool = False) -> pyQtRuler:
        font_size = int(self._pm.get_value(self.canvas, 'font_size') or 8)
        ruler = pyQtRuler(plot=impl_plot, name=name, xy=(x, y), color=color, font_size=font_size,
                          value_lines=self._ruler_value_lines(impl_plot), is_echo=is_echo)
        ruler.abs_x = self.transform_value(impl_plot, 0, x)
        ruler.abs_y = self.ruler_y(impl_plot, y)
        self._rulers.append(ruler)
        return ruler

    def create_ruler_echoes(self, origin_impl_plot: PlotItem, name: str,
                            x_abs: float, y_abs: float, color: str):
        """Mirror a ruler onto every plot sharing the time axis. Each echo carries
        the same absolute X/Y and re-projects them to its own plot's offsets."""
        if not self._pm.get_value(self.canvas, 'shared_x_axis'):
            return
        for sibling in self._get_all_shared_axes(origin_impl_plot):
            if sibling is origin_impl_plot:
                continue
            x_view = self.transform_value(sibling, 0, x_abs, inverse=True)
            y_view = self.ruler_view_y(sibling, y_abs)
            self.add_ruler(sibling, name, x_view, y_view, color, is_echo=True)

    @BackendParserBase.run_in_one_thread
    def remove_ruler(self, impl_plot: PlotItem, name: str):
        remaining = []
        for r in self._rulers:
            if r.plot is impl_plot and r.name == name:
                r.remove()
            else:
                remaining.append(r)
        self._rulers = remaining

    @BackendParserBase.run_in_one_thread
    def remove_ruler_by_name(self, name: str):
        """Remove a ruler and its shared-x echoes across every plot (names are
        canvas-global unique)."""
        remaining = []
        for r in self._rulers:
            if r.name == name:
                r.remove()
            else:
                remaining.append(r)
        self._rulers = remaining

    def refresh_rulers(self, impl_plot: PlotItem = None):
        for r in self._rulers:
            if impl_plot is None or r.plot is impl_plot:
                r.xy = (self.transform_value(r.plot, 0, r.abs_x, inverse=True),
                        self.ruler_view_y(r.plot, r.abs_y))
                r.refresh_labels()

    def get_rulers(self, impl_plot: PlotItem = None) -> List[pyQtRuler]:
        if impl_plot is None:
            return list(self._rulers)
        return [r for r in self._rulers if r.plot is impl_plot]

    def get_impl_x_axis(self, plot: PlotItem) -> AxisItem:
        return plot.getAxis('bottom')

    def get_impl_x_axis_limits(self, plot: PlotItem) -> Tuple[float, float]:
        return plot.getViewBox().viewRange()[0]

    def get_impl_y_axis(self, plot: PlotItem) -> AxisItem:
        return plot.getAxis('left')

    def get_impl_y_axis_limits(self, plot: PlotItem) -> Tuple[float, float]:
        lo, hi = plot.getViewBox().viewRange()[1]
        if plot.getAxis('left').logMode:
            # Clamped so float ** cannot raise OverflowError.
            return 10 ** min(lo, 300.0), 10 ** min(hi, 300.0)
        return lo, hi

    def set_impl_x_axis_label_text(self, plot: PlotItem, text: str):
        ci = self._impl_plot_cache_table.get_cache_item(plot)
        i_plot = ci.plot() if ci else None
        # Get the X axis to retrieve its font properties
        x_axis = i_plot.axes[0] if i_plot and len(i_plot.axes) > 0 else None
        fc = self._pm.get_value(x_axis, 'font_color') if x_axis else self._pm.get_value(i_plot,
                                                                                        'font_color') if i_plot else None
        fs = self._pm.get_value(x_axis, 'font_size') if x_axis else self._pm.get_value(i_plot,
                                                                                       'font_size') if i_plot else None
        self.process_ipl_axis_params_label(self.get_impl_x_axis(plot), text, fc, fs)

    def set_impl_x_axis_limits(self, plot: PlotItem, limits: tuple):
        if isinstance(plot, PlotItem):
            vb = plot.getViewBox()
            vb.setXRange(limits[0], limits[1], padding=0)

    def set_impl_y_axis_label_text(self, plot: PlotItem, text: str):
        ci = self._impl_plot_cache_table.get_cache_item(plot)
        i_plot = ci.plot() if ci else None
        # Get the Y axis to retrieve its font properties
        y_axis = None
        if i_plot and len(i_plot.axes) > 1:
            stacked_plots = self._plot_impl_plot_lut.get(id(i_plot), [])
            pos = stacked_plots.index(plot) if plot in stacked_plots else 0
            y_axis = i_plot.axes[1][pos] if isinstance(i_plot.axes[1], Collection) else i_plot.axes[1]
        fc = self._pm.get_value(y_axis, 'font_color') if y_axis else self._pm.get_value(i_plot,
                                                                                        'font_color') if i_plot else None
        fs = self._pm.get_value(y_axis, 'font_size') if y_axis else self._pm.get_value(i_plot,
                                                                                       'font_size') if i_plot else None
        axis_item = self.get_impl_y_axis(plot)
        realign = text is not None and getattr(axis_item, 'labelText', '') != text
        self.process_ipl_axis_params_label(axis_item, text, fc, fs)
        if realign:
            # Stream units arrive after the build-time column alignment, so the
            # axis widths must be recomputed to make room for the new label.
            for (r, c), stacks in self._layout_stacks.items():
                if plot in stacks.values():
                    self.align_y_axis(c)
                    break

    def set_impl_y_axis_limits(self, plot: PlotItem, limits: tuple):
        if not isinstance(plot, PlotItem):
            return
        vb = plot.getViewBox()
        if plot.getAxis('left').logMode:
            lo, hi = limits
            if lo is not None and hi is not None and lo > 0 and hi > 0:
                vb.setYRange(np.log10(lo), np.log10(hi), padding=0)
            else:
                vb.enableAutoRange(axis='y')
            return
        vb.setYRange(limits[0], limits[1], padding=0)

    def align_y_axis(self, col: int) -> None:
        """
        Synchronizes the Y-axis width across all plots in a column.
        """
        # Collect all plots from the specified column
        column_plots = [
            p for (r, c), stack_dict in self._layout_stacks.items()
            if c == col
            for p in stack_dict.values()
            if p
        ]

        if not column_plots:
            return

        # Reset widths to allow PyQtGraph to recalculate
        for p in column_plots:
            p.getAxis('left').setWidth(None)

        # Calculate maximum required width based on current tick labels
        max_w = 0.0
        for p in column_plots:
            ax = p.getAxis('left')
            vb = p.getViewBox()
            y0, y1 = vb.viewRange()[1]

            tv = ax.tickValues(y0, y1, vb.height()) if vb.height() != 0.0 else None
            if not tv:
                max_w = max(max_w, ax.width())
                continue

            spacing, values = tv[0]
            # Measure with the same scale generateDrawSpecs will draw with (tickValues
            # above just refreshed autoSIPrefixScale); a narrower width would make the
            # AxisItem bounding-rect check cull every label.
            labels = ax.tickStrings(values, scale=ax.autoSIPrefixScale * ax.scale, spacing=spacing)

            # Measure tick label text width
            fm = QFontMetricsF(ax.style.get('tickFont') or QtWidgets.QApplication.font())
            text_w = max((fm.horizontalAdvance(str(s)) for s in labels), default=0.0)

            # Add axis label width if visible
            label_w = ax.label.boundingRect().height() if ax.label.isVisible() else 0.0

            # Update maximum (including margin for ticks and padding)
            max_w = max(max_w, text_w + label_w + 15)

        if max_w <= 0:
            return

        # Apply maximum width to all axes in column
        w = int(max_w)
        for p in column_plots:
            p.getAxis('left').setWidth(w)

    def transform_value(self, impl_plot: Any, ax_idx: int, value: Any, inverse=False):
        """Adds or subtracts axis offset from value trying to preserve type of offset (ex: does not convert to
        float when offset is int)"""
        return self._impl_plot_cache_table.transform_value(impl_plot, ax_idx, value, inverse=inverse)

    def ruler_y(self, impl_plot: PlotItem, y_view: float) -> float:
        # A Y axis in log mode shows the log10 of the values. Clamped so float ** cannot raise OverflowError.
        if impl_plot.getAxis('left').logMode:
            y_view = 10.0 ** min(y_view, 300.0)
        return super().ruler_y(impl_plot, y_view)

    def ruler_view_y(self, impl_plot: PlotItem, y: float) -> float:
        y = super().ruler_view_y(impl_plot, y)
        if impl_plot.getAxis('left').logMode:
            # A value the axis cannot show lies below any view: a NaN breaks the auto range of the view box.
            return math.log10(y) if y > 0 else -300.0
        return y

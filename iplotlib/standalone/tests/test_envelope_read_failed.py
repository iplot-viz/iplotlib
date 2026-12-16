"""An envelope whose read failed, as when the data source can't give it for the range asked: its plot is drawn empty
and the other plots as they are, whether the canvas is drawn whole or plot by plot as their data arrive, in both
backends."""

import os
import unittest

import numpy as np
from iplotProcessing.core import BufferObject

from iplotlib.core.canvas import Canvas
from iplotlib.core.plot import PlotXY
from iplotlib.core.signal import SignalXY
from iplotlib.qt.gui.iplotQtCanvasFactory import IplotQtCanvasFactory
from iplotlib.qt.testing import ensure_qapp

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

BACKENDS = ('matplotlib', 'pyqt')


def _signal(label: str, envelope: bool = False, read: bool = True) -> SignalXY:
    """A signal of 50 points, an envelope with its minimum, maximum and average, or either with nothing read."""
    signal = SignalXY(label=label, envelope=envelope)
    signal.data_access_enabled = False
    # The average is only read with the envelope: its slot follows the minimum and the maximum.
    while envelope and len(signal.data_store) < 4:
        signal.data_store.append(BufferObject())
    if read:
        x = np.linspace(0, 10, 50)
        if envelope:
            signal.data_store[3] = BufferObject(np.sin(x))
            signal.set_data([x, np.sin(x) - 1, np.sin(x) + 1])
        else:
            signal.set_data([x, np.sin(x)])
    return signal


def _canvas() -> Canvas:
    """A plot of a signal above a plot of an envelope that read nothing."""
    canvas = Canvas(2, 1)
    for signal in (_signal('signal'), _signal('envelope', envelope=True, read=False)):
        plot = PlotXY()
        plot.add_signal(signal)
        canvas.add_plot(plot, 0)
    return canvas


class EnvelopeReadFailedTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = ensure_qapp()

    def _qt_canvas(self, backend: str, canvas: Canvas, pending: dict = None):
        qt_canvas = IplotQtCanvasFactory.new(backend)
        self.addCleanup(qt_canvas.deleteLater)
        qt_canvas.resize(800, 600)
        if pending is not None:
            qt_canvas.set_pending_places(canvas, pending)
        qt_canvas.set_canvas(canvas)
        self.app.processEvents()
        return qt_canvas

    def _assert_drawn(self, qt_canvas, canvas: Canvas):
        drawn = qt_canvas._parser._plot_impl_plot_lut
        self.assertEqual([id(plot) in drawn for plot in canvas.plots[0]], [True, True])

    def test_a_canvas_with_an_envelope_that_read_nothing_is_drawn(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                canvas = _canvas()
                self._assert_drawn(self._qt_canvas(backend, canvas), canvas)

    def test_a_plot_of_an_envelope_that_read_nothing_is_drawn_when_its_data_arrive(self):
        # As MINT draws each plot once the data of its signals arrive.
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                canvas = _canvas()
                qt_canvas = self._qt_canvas(backend, canvas, pending={(0, 0): (1, 1), (0, 1): (1, 1)})
                for plot in canvas.plots[0]:
                    qt_canvas.draw_plot(plot)
                self.app.processEvents()

                self._assert_drawn(qt_canvas, canvas)


if __name__ == '__main__':
    unittest.main()

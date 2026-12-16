"""Unit tests for SignalXY and SignalContour."""

import unittest
from unittest import mock

import numpy as np
from iplotlib.core.canvas import Canvas
from iplotlib.core.plot import PlotXY
from iplotlib.core.property_manager import PropertyManager
from iplotlib.core.signal import SignalXY, SignalContour


class TestSignalXY(unittest.TestCase):
    def test_set_data_populates_buffers(self):
        s = SignalXY(label="s")
        s.set_data([np.array([0.0, 1.0, 2.0]),
                    np.array([10.0, 11.0, 12.0])])
        self.assertEqual(len(s.data_store[0]), 3)
        self.assertEqual(len(s.data_store[1]), 3)

    def test_label_is_stored(self):
        s = SignalXY(label="my_label")
        self.assertEqual(s.label, "my_label")

    def test_color_is_stored(self):
        s = SignalXY(label="s", color="#ff0000")
        self.assertEqual(s.color, "#ff0000")


class ResetPreferencesTest(unittest.TestCase):
    """Reset hands a signal back the color its plot gave it, not the one of the configuration."""

    @staticmethod
    def _canvas_with_two_signals():
        canvas = Canvas(1, 1)
        plot = PlotXY()
        for label in ('first', 'second'):
            plot.add_signal(SignalXY(label=label))  # the plot gives each its color of the palette
        canvas.add_plot(plot, 0)
        return canvas, plot.signals[1][1]

    def test_reset_gives_back_the_color_of_the_palette(self):
        _, signal = self._canvas_with_two_signals()
        palette = signal.color
        signal.color, signal.new_color = '#00ff00', True  # as chosen in the preferences
        signal.reset_preferences()
        self.assertEqual(signal.color, palette)
        self.assertFalse(signal.new_color)

    def test_reset_color_does_not_depend_on_the_configured_default(self):
        canvas, signal = self._canvas_with_two_signals()
        palette = signal.color
        canvas.reset_preferences()
        with mock.patch.dict(PropertyManager().default, {'color': '#123456'}):
            self.assertEqual(PropertyManager().get_value(signal, 'color'), palette)


class TestSignalContour(unittest.TestCase):
    def test_set_data_populates_buffers(self):
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([0.0, 1.0])
        z = np.outer(y, x)
        s = SignalContour(label="contour")
        s.set_data([x, y, z])
        self.assertEqual(len(s.data_store[0]), 3)
        self.assertEqual(len(s.data_store[1]), 2)


class SetLimitsTest(unittest.TestCase):
    """Custom x_expr with sparse x_data must not collapse the zoom range."""

    @staticmethod
    def _make_signal(x_expr, x_data, data_store_time):
        s = SignalXY(label="s")
        s.data_store[0] = data_store_time
        s.data_store[1] = np.ones_like(data_store_time, dtype=float)
        s.x_data = x_data
        s.x_expr = x_expr
        return s

    def test_passes_ranges_when_x_data_is_sparse_summary(self):
        time = np.linspace(1000, 2000, 100).astype(np.int64)
        s = self._make_signal(
            x_expr="np.array([${self}.time[0],${self}.time[-1]])",
            x_data=np.asarray([time[0], time[-1]], dtype=np.int64),
            data_store_time=time,
        )
        s.set_limits((1200, 1500))
        self.assertEqual(s.ts_start, 1200)
        self.assertEqual(s.ts_end, 1500)

    def test_snaps_when_x_data_matches_data_store_length(self):
        # 1:1 mapping keeps the snap behaviour: result is bounded by the
        # requested window expanded by one sample on each side.
        time = np.linspace(1000, 2000, 101).astype(np.int64)
        s = self._make_signal(
            x_expr="${alias}.time",
            x_data=time.copy(),
            data_store_time=time,
        )
        s.set_limits((1200, 1500))
        self.assertGreaterEqual(s.ts_start, 1180)
        self.assertLessEqual(s.ts_start, 1210)
        self.assertGreaterEqual(s.ts_end, 1490)
        self.assertLessEqual(s.ts_end, 1520)

    def test_passes_ranges_for_default_x_expr(self):
        time = np.linspace(1000, 2000, 100).astype(np.int64)
        s = self._make_signal(
            x_expr="${self}.time",
            x_data=time.copy(),
            data_store_time=time,
        )
        s.set_limits((1234, 1789))
        self.assertEqual(s.ts_start, 1234)
        self.assertEqual(s.ts_end, 1789)

    def test_passes_ranges_when_x_data_is_empty(self):
        time = np.linspace(1000, 2000, 100).astype(np.int64)
        s = self._make_signal(
            x_expr="np.array([])",
            x_data=np.array([], dtype=np.int64),
            data_store_time=time,
        )
        s.set_limits((1111, 1999))
        self.assertEqual(s.ts_start, 1111)
        self.assertEqual(s.ts_end, 1999)

    def test_keeps_the_window_read_when_x_is_no_time(self):
        # A window of sample indexes, or of the data of another signal, is no time to read over.
        time = np.linspace(1000, 2000, 100).astype(np.int64)
        for x_expr, x_data in (('np.arange(np.size(${self}.data)-1)', np.arange(99.0)),
                               ('${A}.data', np.linspace(-1.0, 1.0, 50))):
            with self.subTest(x_expr=x_expr):
                s = self._make_signal(x_expr=x_expr, x_data=x_data, data_store_time=time)
                s.set_xranges((1000, 2000))
                s.set_limits((40, 70))
                self.assertEqual((s.ts_start, s.ts_end), (1000, 2000))


class ContainedViewTest(unittest.TestCase):
    """The samples in memory of a signal that is not decimated serve every view within them, their first and last
    included: the view they were read for, as an undo back to it restores, reads nothing again."""

    @staticmethod
    def _read_signal():
        time = np.arange(1000, 2001, 10, dtype=np.int64)
        s = SignalXY(label="t")
        s.set_data([time, np.ones(time.size)])
        s._needs_refresh()
        return s

    def test_a_view_within_the_samples_reads_nothing(self):
        s = self._read_signal()
        for view in ((1200, 1500), (1000, 1500), (1500, 2000), (1000, 2000)):
            with self.subTest(view=view):
                s.set_xranges(view)
                self.assertFalse(s._needs_refresh())

    def test_a_view_beyond_the_samples_reads_them(self):
        s = self._read_signal()
        for view in ((990, 2000), (1000, 2010), (990, 2010)):
            with self.subTest(view=view):
                s.set_xranges(view)
                self.assertTrue(s._needs_refresh())


class RebasedTimeLimitsTest(unittest.TestCase):
    """X re-bases time ('${self}.time - T0'): its view maps back to a time
    window through the samples in memory, which must not stop a wider view
    (zoom out, undo) from bringing the rest of the data back."""

    START, END, STEP = 1000, 2000, 10

    def _drawn_signal(self):
        """Signal drawn over [START, END], its draw-time snapshot taken."""
        time = np.arange(self.START, self.END + 1, self.STEP, dtype=np.int64)
        s = SignalXY(label="rel", x_expr="${self}.time - 1000")
        s.ts_start, s.ts_end = self.START, self.END
        s.data_store[0] = time
        s.data_store[1] = np.ones(time.size)
        s._finalize_xyz_data([(time - self.START).astype(float), np.ones(time.size), np.zeros(0)])
        return s

    def _load(self, s, begin, end):
        """Replace the buffers with what a zoom over [begin, end] would fetch."""
        time = np.arange(begin, end + 1, self.STEP, dtype=np.int64)
        s.data_store[0] = time
        s.data_store[1] = np.ones(time.size)
        s.x_data = (time - self.START).astype(float)
        s.ts_start, s.ts_end = begin, end

    def test_wider_view_extends_the_window_past_the_loaded_samples(self):
        s = self._drawn_signal()
        self._load(s, 1300, 1500)
        s.set_limits((0, 1000))
        self.assertEqual((s.ts_start, s.ts_end), (self.START, self.END))

    def test_wider_view_reaches_the_window_drawn_from_an_x_a_little_off(self):
        # As an X of timestamps held as floats: the edge segments are a little longer than the time they span, so
        # what they extrapolate falls short of the window drawn.
        s = self._drawn_signal()
        self._load(s, 1300, 1500)
        s.x_data[1] += 0.05
        s.x_data[-2] -= 0.05
        s.set_limits((0, 1000))
        self.assertEqual((s.ts_start, s.ts_end), (self.START, self.END))

    def test_extension_stops_at_the_window_drawn(self):
        s = self._drawn_signal()
        self._load(s, 1300, 1500)
        s.set_limits((-5000, 9000))
        self.assertEqual((s.ts_start, s.ts_end), (self.START, self.END))

    def test_narrower_view_still_snaps_to_the_samples(self):
        s = self._drawn_signal()
        s.set_limits((200, 400))
        self.assertEqual((s.ts_start, s.ts_end), (1190, 1400))

    def test_view_of_the_requested_window_keeps_the_request(self):
        # Re-deriving the same window only changes the data hash (a refetch of
        # the same samples); within a sampling step at each edge it is the same.
        s = self._drawn_signal()
        for view in ((0, 1000), (3, 997)):
            with self.subTest(view=view), mock.patch.object(s, 'set_xranges') as set_xranges:
                s.set_limits(view)
                set_xranges.assert_not_called()

    def test_non_monotonic_x_is_not_extended(self):
        s = self._drawn_signal()
        self._load(s, 1300, 1500)
        s.x_data = s.x_data[::-1].copy()
        s.set_limits((0, 1000))
        self.assertEqual((s.ts_start, s.ts_end), (1300, 1500))

    def test_no_extension_without_a_draw_time_snapshot(self):
        time = np.arange(1300, 1501, self.STEP, dtype=np.int64)
        s = SignalXY(label="rel", x_expr="${self}.time - 1000")
        s.data_store[0] = time
        s.data_store[1] = np.ones(time.size)
        s.x_data = (time - self.START).astype(float)
        s.set_limits((0, 1000))
        self.assertEqual((s.ts_start, s.ts_end), (1300, 1500))

    def test_restore_keeps_an_equivalent_request(self):
        s = self._drawn_signal()
        s.ts_start, s.ts_end = self.START + 3, self.END - 3
        with mock.patch.object(s, 'set_xranges') as set_xranges:
            s.restore_xranges((self.START, self.END))
            set_xranges.assert_not_called()

    def test_restore_applies_a_different_request(self):
        s = self._drawn_signal()
        self._load(s, 1300, 1500)
        s.restore_xranges((self.START, self.END))
        self.assertEqual((s.ts_start, s.ts_end), (self.START, self.END))

    def test_whole_pulse_request_counts_as_what_was_drawn(self):
        # Pulse mode without start/end: the request names no bounds ('', '').
        time = np.arange(0.0, 10.01, 0.01)
        s = SignalXY(label="rel", x_expr="${self}.time - 2", pulse_nb="ITER:TEST/1")
        s.data_store[0] = time
        s.data_store[1] = np.ones(time.size)
        s._finalize_xyz_data([time - 2, np.ones(time.size), np.zeros(0)])
        self.assertEqual((s.ts_start, s.ts_end), ('', ''))
        with mock.patch.object(s, 'set_xranges') as set_xranges:
            s.set_limits((-2.0, 8.0))
            s.restore_xranges(('', ''))
            set_xranges.assert_not_called()
        s.set_limits((1.0, 3.0))
        s.restore_xranges(('', ''))
        self.assertEqual((s.ts_start, s.ts_end), ('', ''))

    def test_restore_of_a_time_signal_applies_the_request(self):
        time = np.arange(self.START, self.END + 1, self.STEP, dtype=np.int64)
        s = SignalXY(label="t")
        s.set_data([time, np.ones(time.size)])
        s.ts_start, s.ts_end = self.START + 3, self.END - 3
        s.restore_xranges((self.START, self.END))
        self.assertEqual((s.ts_start, s.ts_end), (self.START, self.END))


class StatusPointsTest(unittest.TestCase):
    """The status of a signal counts the points of all its lines: those of each column of a Y with one per line."""

    def test_a_signal_counts_the_points_of_all_its_lines(self):
        time = np.arange(0.0, 100.0)
        for lines, y in ((1, np.ones(time.size)), (1, np.ones((time.size, 1))), (3, np.ones((time.size, 3)))):
            with self.subTest(lines=lines, shape=y.shape):
                s = SignalXY(label="s")
                s.set_data([time, y])
                self.assertEqual(str(s.status_info), f"Success|{100 * lines} points")
                s.set_proc_success()
                self.assertEqual(str(s.status_info), f"Success|{100 * lines} points")

    def test_a_waveform_counts_the_samples_of_all_its_times_and_says_both(self):
        # As a slider plots it: a line along X per time, its x the index of the samples of each.
        times, samples = 5, 40
        s = SignalXY(label="waveform", x_expr='np.arange(np.shape(${self}.data)[-1])', z_expr='${self}.time')
        s.set_data([np.arange(times) * 1e9, np.ones((times, samples))])
        s.x_data, s.y_data, s.z_data = np.arange(samples), np.ones((times, samples)), np.arange(times) * 1e9
        s.set_proc_success()
        self.assertEqual(s.status_info.num_points, times * samples)
        self.assertEqual(str(s.status_info), f"Success|{times * samples} points ({times} × {samples})")
        s.set_proc_fail("x failed")
        self.assertNotIn("×", str(s.status_info))

    def test_a_contour_counts_its_points_as_before(self):
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([0.0, 1.0])
        s = SignalContour(label="contour")
        s.set_data([x, y, np.outer(y, x)])
        self.assertEqual(s.status_info.num_points, 3)


if __name__ == '__main__':
    unittest.main()

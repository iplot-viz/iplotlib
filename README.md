# iplotlib

The ITER plotting library: interactive plots for Qt applications, drawn with matplotlib or
pyqtgraph.

`iplotlib` provides:

- `iplotlib.core`: a description of what to draw that does not depend on the graphics
  library: a `Canvas` (a grid of plots), plots (`PlotXY`, `PlotContour`, `PlotImage`,
  `PlotXYWithSlider`, `PlotContourWithSlider`), signals (`SignalXY`, `SignalContour`), axes,
  rulers and an undo/redo history. A canvas can be converted to and from JSON
  (`Canvas.to_json`, `Canvas.from_json`);
- two graphics backends, matplotlib and pyqtgraph (`iplotlib.impl`);
- Qt widgets (PySide6) that draw a canvas with either backend (`iplotlib.qt`);
- signals that read their data through `iplotDataAccess` and evaluate expressions with
  `iplotProcessing` (`iplotlib.interface`).

## Requirements

- Python >= 3.9 (CI runs on Python 3.11, on Linux and Windows)
- `PySide6 >= 6.9.3, < 6.12`, matplotlib, pyqtgraph, pandas, `iplotDataAccess` and
  `iplotProcessing`. The full list, with versions and test dependencies, is in
  [pyproject.toml](pyproject.toml).

## Installation

From PyPI:

```bash
pip install iplotlib
```

From source, with test dependencies:

```bash
git clone https://github.com/iplot-viz/iplotlib.git
cd iplotlib
pip install -e ".[test]"
```

## Documentation

The documentation is written with Sphinx, in [docs/source](docs/source). It is not
published online: read the pages on GitHub or build them.

- [Installation](docs/source/install.rst)
- [Usage](docs/source/usage.rst)
- [Testing](docs/source/testing.rst)
- [How to add a new plot type](docs/source/_plot_type/adding-new-plot-type.rst)
- API reference: generated from the docstrings when the documentation is built
  ([docs/source/api.rst](docs/source/api.rst)).

To build the HTML pages, from the repository root:

```bash
pip install -e .
pip install -r docs/requirements-docs.txt
cd docs
make html        # on Windows: make.bat html
```

The pages are written to `docs/build/html`; open `docs/build/html/index.html`.

## Quick start

```python
import sys

import numpy as np
from PySide6.QtWidgets import QApplication

from iplotlib.core import Canvas, PlotXY, SignalXY
from iplotlib.qt.gui.iplotQtCanvasFactory import IplotQtCanvasFactory

app = QApplication(sys.argv)

x = np.linspace(0, 10, 1000)
signal = SignalXY(label="sin(x)")
signal.set_data([x, np.sin(x)])

plot = PlotXY()
plot.add_signal(signal)

canvas = Canvas(rows=1, cols=1, title="My canvas")
canvas.add_plot(plot)

widget = IplotQtCanvasFactory.new("matplotlib", canvas=canvas)  # "pyqt" for pyqtgraph
widget.show()
sys.exit(app.exec())
```

`IplotQtCanvasFactory.new` returns a `QWidget`, which can be placed in any Qt layout.

### Example application

```bash
iplotlib-qt-canvas               # matplotlib
iplotlib-qt-canvas -impl pyqt    # pyqtgraph
```

It opens a window with the canvases of
[iplotlib/standalone/examples](iplotlib/standalone/examples); the *Canvases* menu switches
between them. The examples that read CODAC data need access to a UDA server.
`iplotlib-qt-canvas --help` lists the other options.

`iplotlib-display-info` prints the screen metrics and the UI scale factor that iplotlib
applies to sizes such as fonts (it can be overridden with `IPLOT_UI_SCALE`).

## Running the tests

```bash
pip install -e ".[test]"
pytest
```

The tests create Qt widgets. Without a display, run `xvfb-run pytest` on Linux, or set
`QT_QPA_PLATFORM=offscreen`, as the CI does. The layout of the suite and the image
baselines are described in [iplotlib/TESTING.md](iplotlib/TESTING.md).

## Contributing

1. Fork the repository.
2. Create your feature branch: `git checkout -b my-new-feature`
3. Commit your changes: `git commit -am 'Add some feature'`
4. Push to the branch: `git push origin my-new-feature`
5. Open a pull request against `develop`.

## License

MIT

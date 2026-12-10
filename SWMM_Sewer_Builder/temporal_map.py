"""Interactive map of saved SWMM reporting steps."""
import datetime
import math
import re
from bisect import bisect_left

from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, QTimer, QVariant, QPointF, QRectF, pyqtSignal
from qgis.PyQt.QtGui import QColor, QPainter, QPen, QPolygonF
from qgis.PyQt.QtWidgets import (
    QComboBox, QDockWidget, QFormLayout, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QSlider, QVBoxLayout, QWidget, QDialog, QDialogButtonBox,
    QFileDialog, QListWidget, QListWidgetItem, QScrollArea,
)
from qgis.core import (
    QgsCategorizedSymbolRenderer, QgsFeature, QgsField, QgsGeometry, QgsLineSymbol, QgsMarkerLineSymbolLayer,
    QgsMarkerSymbol, QgsPointXY, QgsProject, QgsRendererCategory, QgsVectorLayer,
)
from qgis.gui import QgsMapToolIdentify

from .optimizer import InpDocument
from .flow_direction import FLOW_TO_LPS, add_flow_arrow, flow_direction
from .scenarios import saved_archives, read_manifest
from .storage_verification import tabular_volume  # noqa: F401  (kept importable from here)
from pathlib import Path


# Fixed thresholds and units keep the legend comparable between reporting steps.
LINK_METRICS = (
    ("Filling [%]", "FLOW_DEPTH", (50, 80, 100), "%"),
    ("Flow [L/s]", "FLOW_RATE", (10, 50, 100), "L/s"),
    ("Velocity [m/s]", "FLOW_VELOCITY", (0.5, 1, 3), "m/s"),
)
NODE_METRICS = (
    ("Flooding [L/s]", "FLOODING_LOSSES", (0, 10, 50), "L/s"),
    ("Water depth [m]", "INVERT_DEPTH", (0, 0.5, 1), "m"),
    ("Hydraulic head [m]", "HYDRAULIC_HEAD", (10, 25, 50), "m"),
    ("Storage filled [%]", "STORAGE_FILLED", (50, 80, 100), "%"),
)
COLORS = ("#87939d", "#347db0", "#df972d", "#b52742")
STRUCTURE_MARKERS = {"Storage": "square", "Pump": "triangle", "Orifice": "diamond", "Weir": "cross2"}


class SeriesChart(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(250)
        self.series = []
        self.index = 0
        self.comparison = []
        self.overlays = []
        self.elapsed = []
        self.axis_label = ""
        self.active_name = ""
        self.title = ""

    def _curves(self):
        palette = ("#176399", "#ae5411", "#157561", "#77349b", "#a63058", "#5b6500", "#783d36")
        scenarios = [(self.active_name, self.elapsed, (self.series, self.comparison)), *self.overlays]
        curves = []
        for index, (name, elapsed, (primary, secondary)) in enumerate(scenarios):
            color = (QColor(palette[index]) if index < len(palette)
                     else QColor.fromHsv((index * 137) % 360, 185, 140))
            style = Qt.SolidLine if index == 0 else Qt.DashLine
            for series, role, line_style in ((primary, "Inflow" if secondary else "", style),
                                              (secondary, "Outflow", Qt.DashDotLine)):
                if elapsed and any(value is not None for value in series):
                    label = f"{name} · {role}" if role else name
                    curves.append((series, elapsed, color, line_style, label))
        return curves

    @staticmethod
    def _time_text(seconds):
        hours, remainder = divmod(int(seconds), 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    @staticmethod
    def _value_ticks(low, high):
        span = high - low
        if span == 0:
            margin = max(abs(low) * 0.01, 0.01)
            low, high = low - margin, high + margin
        target = (high - low) / 4
        base = 10 ** math.floor(math.log10(target))
        step = next(base * value for value in (1, 2, 2.5, 5, 10) if base * value >= target)
        start, end = math.floor(low / step), math.ceil(high / step)
        return [round(index * step, 13) for index in range(start, end + 1)]

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().base())
        painter.setRenderHint(QPainter.Antialiasing)
        ink = self.palette().text().color()
        painter.setPen(ink)
        curves = self._curves()
        if not curves:
            message = "No samples for this indicator." if self.series else "Pick an element to display its time series."
            painter.drawText(self.rect(), Qt.AlignCenter, message)
            return

        values = [v for series, _, _, _, _ in curves for v in series if v is not None]
        ticks = self._value_ticks(min(values), max(values))
        tick_text = [f"{tick:.6g}" for tick in ticks]
        font = painter.fontMetrics()
        line = font.height() + 3
        label_width = max(font.horizontalAdvance(label) for label in tick_text)
        left = label_width + line + 17
        time_width = font.horizontalAdvance("00:00:00")
        right = time_width / 2 + 7
        top = line + 13 if self.title else 10
        if self.title:
            painter.drawText(QRectF(12, 4, self.width() - 24, line), Qt.AlignCenter, self.title)
        plot = QRectF(left, top, max(1, self.width() - left - right),
                      max(1, self.height() - top - 10 - line * (len(curves) + 2)))
        end = max(1, self.elapsed[-1], *(elapsed[-1] for _, elapsed, _, _, _ in curves))
        low, span = ticks[0], ticks[-1] - ticks[0]
        grid = QColor(ink)
        grid.setAlpha(42)

        def position(time, value):
            return QPointF(plot.left() + time * plot.width() / end,
                           plot.bottom() - (value - low) * plot.height() / span)

        for tick, label in zip(ticks, tick_text):
            y = position(0, tick).y()
            painter.setPen(grid)
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(ink)
            painter.drawText(QRectF(left - label_width - 6, y - line/2, label_width, line),
                             Qt.AlignRight | Qt.AlignVCenter, label)

        divisions = max(1, min(5, int(plot.width() / (time_width + 8))))
        for index in range(divisions + 1):
            seconds = round(index * end / divisions)
            x = position(seconds, low).x()
            painter.setPen(grid)
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.setPen(ink)
            painter.drawText(QRectF(x - time_width / 2 - 3, plot.bottom() + 2, time_width + 6, line),
                             Qt.AlignCenter, self._time_text(seconds))
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        painter.drawLine(plot.bottomLeft(), plot.topLeft())
        painter.drawText(QRectF(plot.left(), plot.bottom() + line + 2, plot.width(), line),
                         Qt.AlignCenter, "Elapsed time [hh:mm:ss]")
        painter.save()
        painter.translate(line / 2, plot.center().y())
        painter.rotate(-90)
        label = font.elidedText(self.axis_label, Qt.ElideRight, int(plot.height()))
        painter.drawText(QRectF(-plot.height() / 2, -line / 2, plot.height(), line), Qt.AlignCenter, label)
        painter.restore()

        painter.save()
        painter.setClipRect(plot.adjusted(-1, -1, 1, 1))
        for series, elapsed, color, style, _ in curves:
            painter.setPen(QPen(color, 2, style))
            points = QPolygonF()
            for time, value in zip(elapsed, series):
                if value is not None:
                    points.append(position(time, value))
                    continue
                self._draw_segment(painter, points)
                points = QPolygonF()
            self._draw_segment(painter, points)
        x = position(self.elapsed[self.index], low).x()
        painter.setPen(QPen(ink, 1, Qt.DotLine))
        painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.restore()

        for index, (_, _, color, style, label) in enumerate(curves):
            y = plot.bottom() + (index + 2.5) * line + 3
            painter.setPen(QPen(color, 2, style))
            painter.drawLine(QPointF(12, y), QPointF(36, y))
            painter.setPen(ink)
            label = font.elidedText(label, Qt.ElideRight, self.width() - 53)
            painter.drawText(QRectF(44, y - line/2, self.width() - 50, line), Qt.AlignVCenter, label)

    @staticmethod
    def _draw_segment(painter, points):
        if len(points) == 1:
            painter.drawPoint(points[0])
        elif len(points) > 1:
            painter.drawPolyline(points)


class ResultPicker(QgsMapToolIdentify):
    def __init__(self, canvas, layers, callback):
        super().__init__(canvas)
        self.layers = layers
        self.callback = callback

    def canvasReleaseEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        hits = self.identify(event.x(), event.y(), self.layers, self.TopDownStopAtFirst)
        if hits:
            self.callback(hits[0].mLayer, hits[0].mFeature["swmm_id"])


class TemporalMapDock(QDockWidget):
    closed = pyqtSignal()

    def __init__(self, iface, inp_path, out_path, crs, reader_only=False):
        super().__init__("SWMM temporal map", iface.mainWindow())
        try:
            from swmm.toolkit import output, shared_enum
        except ImportError as error:
            raise RuntimeError("Install swmm-toolkit in the QGIS Python environment to open the temporal map.") from error

        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.out_path = out_path
        self.comparisons = {}
        self.comparison_errors = []
        self.api = output
        self.enums = shared_enum
        self.handle = output.init()
        self.layers = []
        self.previous_tool = None
        self.picker = None
        self.selected = None
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.destroyed.connect(lambda *_: self._release_results())
        try:
            output.open(self.handle, out_path)
            self.count = output.get_times(self.handle, shared_enum.Time.NUM_PERIODS)
            self.step = output.get_times(self.handle, shared_enum.Time.REPORT_STEP)
            if self.count < 1 or self.step < 1:
                raise ValueError("The SWMM output contains no reporting steps.")
            units = output.get_units(self.handle)
            self.length_factor = 0.3048 if units[0] == 0 else 1.0
            self.flow_factor = FLOW_TO_LPS[units[1]]
            self._load_geometry(inp_path, crs)
            document = InpDocument.read(inp_path)
            options = {t[0].upper(): t[1] for _, t, _ in document.rows("OPTIONS")}
            try:
                start = datetime.datetime.strptime(
                    options["START_DATE"] + " " + options.get("START_TIME", "00:00:00"), "%m/%d/%Y %H:%M:%S")
            except (KeyError, ValueError):
                start = datetime.datetime(1899, 12, 30) + datetime.timedelta(days=output.get_start_date(self.handle))
            first = round((self._date_at(0) - start).total_seconds())
            self.elapsed = [first + self.step * index for index in range(self.count)]
            if not reader_only:
                self._build_panel(self._date_at(self.count - 1))
                self._refresh_metrics()
        except Exception:
            self._cleanup()
            raise

    def _date_at(self, index):
        # SWMM timestamps are stored as days since 1899-12-30.
        days = self.api.get_date_time(self.handle, index)
        return datetime.datetime(1899, 12, 30) + datetime.timedelta(seconds=round(days * 86400))

    def _load_geometry(self, inp_path, crs):
        document = InpDocument.read(inp_path)
        coords = {t[0].casefold(): QgsPointXY(float(t[1]), float(t[2]))
                  for _, t, _ in document.rows("COORDINATES")}
        vertices = {}
        for _, tokens, _ in document.rows("VERTICES"):
            vertices.setdefault(tokens[0].casefold(), []).append(QgsPointXY(float(tokens[1]), float(tokens[2])))
        ends = {t[0].casefold(): (t[1].casefold(), t[2].casefold())
                for section in ("CONDUITS", "PUMPS", "ORIFICES", "WEIRS", "OUTLETS")
                for _, t, _ in document.rows(section)}
        # Geom1 is full depth for the conduit shapes Sewer Builder exports.
        self.depths = {t[0].casefold(): float(t[2]) * self.length_factor
                       for _, t, _ in document.rows("XSECTIONS")
                       if t[1].upper() in ("CIRCULAR", "RECT_CLOSED", "EGG", "ARCH")}
        self.ends = ends
        self.element_types = {(kind, t[0].casefold()): section
                              for kind, sections in (
                                  ("LINK", ("CONDUITS", "PUMPS", "ORIFICES", "WEIRS", "OUTLETS")),
                                  ("NODE", ("JUNCTIONS", "STORAGE", "OUTFALLS", "DIVIDERS")),
                              ) for section in sections for _, t, _ in document.rows(section)}
        self.structures = {}
        node_inverts = {t[0].casefold(): float(t[1])
                        for section in ("JUNCTIONS", "STORAGE", "OUTFALLS", "DIVIDERS")
                        for _, t, _ in document.rows(section)}
        curves = {}
        current_curve = None
        for _, tokens, _ in document.rows("CURVES"):
            if len(tokens) >= 4:
                current_curve = tokens[0].casefold() if tokens[1].upper() == "STORAGE" else None
            if current_curve and tokens[0].casefold() == current_curve:
                curves.setdefault(current_curve, []).append(tuple(map(float, tokens[-2:])))
        for _, t, _ in document.rows("STORAGE"):
            points = curves.get(t[5].casefold(), ()) if t[4].upper() == "TABULAR" else ()
            capacity = tabular_volume(points, float(t[2])) * self.length_factor ** 3 if points else None
            self.structures["NODE", t[0].casefold()] = ("Storage", capacity)
        offsets_elevation = any(t[0].upper() == "LINK_OFFSETS" and t[1].upper() == "ELEVATION"
                                for _, t, _ in document.rows("OPTIONS"))
        for section, label in (("PUMPS", "Pump"), ("ORIFICES", "Orifice"), ("WEIRS", "Weir")):
            for _, t, comment in document.rows(section):
                reference = None
                if label == "Weir":
                    crest = float(t[4])
                    if not offsets_elevation:
                        crest += node_inverts[t[1].casefold()]
                    reference = crest * self.length_factor
                elif label == "Orifice":
                    match = re.search(r"QMAX_LPS=([0-9.]+)", comment)
                    reference = float(match[1]) if match else None
                self.structures["LINK", t[0].casefold()] = (label, reference)
        counts = self.api.get_proj_size(self.handle)
        self.elements = {}
        for kind, geometry_type, title, metric_list in (
            ("LINK", "LineString", "SWMM · Temporal links", LINK_METRICS),
            ("NODE", "Point", "SWMM · Temporal nodes", NODE_METRICS),
        ):
            element_type = getattr(self.enums.ElementType, kind)
            names = {self.api.get_elem_name(self.handle, element_type, i): i
                     for i in range(counts[element_type.value])}
            layer = QgsVectorLayer(geometry_type, title, "memory")
            layer.setCrs(crs)
            provider = layer.dataProvider()
            provider.addAttributes([QgsField("swmm_id", QVariant.String), QgsField("step_value", QVariant.Double),
                                    QgsField("map_class", QVariant.String)])
            if kind == "LINK":
                provider.addAttributes([QgsField("flow_lps", QVariant.Double), QgsField("flow_dir", QVariant.Int)])
            layer.updateFields()
            features = []
            for name in names:
                key = name.casefold()
                if kind == "NODE" and key in coords:
                    geom = QgsGeometry.fromPointXY(coords[key])
                elif kind == "LINK" and key in ends and all(end in coords for end in ends[key]):
                    start, finish = ends[key]
                    geom = QgsGeometry.fromPolylineXY([coords[start], *vertices.get(key, ()), coords[finish]])
                else:
                    continue
                feature = QgsFeature(layer.fields())
                feature.setGeometry(geom)
                feature.setAttributes([name, None, ""] + ([None, None] if kind == "LINK" else []))
                features.append(feature)
            if not features:
                continue
            provider.addFeatures(features)
            layer.updateExtents()
            self.elements[kind] = (layer, names, metric_list, {f["swmm_id"]: f.id() for f in layer.getFeatures()})
            self.layers.append(layer)
        if not self.layers:
            raise ValueError("The INP coordinates do not match the elements in the SWMM output.")

    def _build_panel(self, last_date):
        body = QWidget()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        self.setWidget(scroll)
        layout = QVBoxLayout(body)
        self.time_label = QLabel()
        layout.addWidget(self.time_label)
        step_label = QLabel(f"Reporting step: {self.step} s · {self.count:,} steps\nLast report: {last_date:%Y-%m-%d %H:%M:%S}")
        layout.addWidget(step_label)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, self.count - 1)
        self.slider.valueChanged.connect(self._refresh_frame)
        layout.addWidget(self.slider)
        transport = QHBoxLayout()
        for text, delta in (("Previous", -1), ("Next", 1)):
            button = QPushButton(text)
            button.clicked.connect(lambda _checked, delta=delta: self.slider.setValue(self.slider.value() + delta))
            transport.addWidget(button)
        self.play = QPushButton("Play")
        self.play.clicked.connect(self._toggle_play)
        transport.addWidget(self.play)
        layout.addLayout(transport)
        self.timer.timeout.connect(self._advance)

        form = QFormLayout()
        self.metric_controls = {}
        for kind, (_layer, _names, metrics, _fids) in self.elements.items():
            combo = QComboBox()
            combo.addItems([metric[0] for metric in metrics])
            combo.currentIndexChanged.connect(self._refresh_metrics)
            self.metric_controls[kind] = combo
            form.addRow("Links" if kind == "LINK" else "Nodes", combo)
        layout.addLayout(form)
        layout.addWidget(QLabel("Arrows follow flow at the selected time."))
        active_folder = Path(self.out_path).resolve().parent
        manifest = active_folder / "simulation.json"
        active_record = read_manifest(manifest) if manifest.is_file() else {}
        self.active_name = active_record.get("name", active_folder.name)
        active_label = QLabel(self.active_name)
        active_label.setTextFormat(Qt.PlainText)
        active_label.setWordWrap(True)
        layout.addWidget(QLabel("Active simulation"))
        layout.addWidget(active_label)
        self.archive_root = active_folder.parent.parent if active_folder.parent.name == "Simulations" else None
        self.btn_compare = QPushButton("Compare simulations…")
        self.btn_compare.clicked.connect(self._choose_comparisons)
        layout.addWidget(self.btn_compare)
        self.compare_detail = QLabel()
        self.compare_detail.setTextFormat(Qt.PlainText)
        self.compare_detail.setWordWrap(True)
        layout.addWidget(self.compare_detail)
        self.pick_button = QPushButton("Pick element on map")
        self.pick_button.setCheckable(True)
        self.pick_button.toggled.connect(self._toggle_pick)
        layout.addWidget(self.pick_button)
        self.detail = QLabel("Select a link or node to inspect its time series.")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.detail_metric = QComboBox()
        self.detail_metric.setVisible(False)
        self.detail_metric.currentIndexChanged.connect(self._refresh_special_chart)
        layout.addWidget(self.detail_metric)
        self.chart = SeriesChart()
        self.chart.elapsed = self.elapsed
        self.chart.active_name = self.active_name
        layout.addWidget(self.chart)
        self.peak = QPushButton("Go to peak")
        self.peak.setEnabled(False)
        self.peak.clicked.connect(self._go_to_peak)
        layout.addWidget(self.peak)
        self.btn_export_chart = QPushButton("Export chart as PNG…")
        self.btn_export_chart.setEnabled(False)
        self.btn_export_chart.clicked.connect(self._export_chart)
        layout.addWidget(self.btn_export_chart)
        self._build_verification_panel(layout, active_record)
        layout.addStretch()

    def _build_verification_panel(self, layout, active_record):
        """Max storage vs storm duration, when this run belongs to a storage verification."""
        from qgis.PyQt.QtWidgets import QGroupBox
        from .verification_view import VerificationPanel, load_verification

        self.verification_panel = None
        self.verification = load_verification(active_record.get("verification"))
        if self.verification is None:
            return
        box = QGroupBox("Storage verification · max storage vs storm duration")
        box_layout = QVBoxLayout(box)
        duration = (active_record.get("storm") or {}).get("duration_min")
        self.verification_panel = VerificationPanel(self.verification, current_duration=duration, show_table=False)
        self.verification_panel.storageChanged.connect(self._verification_storage_changed)
        box_layout.addWidget(self.verification_panel)
        self.btn_compare_durations = QPushButton("Overlay all durations in the chart above")
        self.btn_compare_durations.setToolTip(
            "Compare this simulation with every other storm duration of the verification: "
            "pick the storage node to see its stored volume hydrographs.")
        self.btn_compare_durations.clicked.connect(self._compare_all_durations)
        box_layout.addWidget(self.btn_compare_durations)
        layout.addWidget(box)

    def _verification_storage_changed(self, name):
        kind_layer = self.elements.get("NODE")
        if kind_layer is None or self.selected == ("NODE", name):
            return
        if name in kind_layer[3]:
            self._select(kind_layer[0], name)

    def _compare_all_durations(self):
        active = Path(self.out_path).resolve()
        entries = []
        for run in self.verification["runs"]:
            folder = Path(run["folder"])
            manifest = folder / "simulation.json"
            if not manifest.is_file() or (folder / run["out"]).resolve() == active:
                continue
            try:
                entries.append((folder, read_manifest(manifest)))
            except (OSError, ValueError):
                continue
        self._set_comparisons(entries)
        if self.selected is None:
            self._verification_storage_changed(self.verification_panel.cmb_storage.currentText())

    def _metric(self, kind):
        return self.elements[kind][2][self.metric_controls[kind].currentIndex()]

    def _convert(self, name, attribute, raw):
        if not math.isfinite(raw):
            return None
        if attribute == "FLOW_DEPTH":
            depth = self.depths.get(name.casefold())
            return raw * self.length_factor * 100 / depth if depth and depth > 0 else None
        if attribute == "STORAGE_FILLED":
            capacity = self.structures.get(("NODE", name.casefold()), ("", None))[1]
            return raw * self.length_factor ** 3 * 100 / capacity if capacity else None
        if attribute == "PONDED_VOLUME":
            return raw * self.length_factor ** 3
        if attribute in ("FLOW_RATE", "FLOODING_LOSSES", "LATERAL_INFLOW"):
            return raw * self.flow_factor
        return raw * self.length_factor

    def _refresh_metrics(self, *_args):
        for kind, (layer, _names, _metrics, _fids) in self.elements.items():
            categories = []
            types = {self.structures.get((kind, name.casefold()), ("", None))[0]
                     for name in self.elements[kind][3]}
            for structure in sorted(types):
                _label, attribute, bounds, unit = self._map_metric(kind, structure)
                labels = [f"≤ {bounds[0]:g} {unit}",
                          *(f"> {a:g} to {b:g} {unit}" for a, b in zip(bounds, bounds[1:])),
                          f"> {bounds[-1]:g} {unit}", "No data"]
                for index, color in enumerate((*COLORS, "#c3c9ce")):
                    code = index if index < 4 else -1
                    if kind == "LINK":
                        symbol = QgsLineSymbol.createSimple({"line_color": color, "line_width": "0.9" if code == 0 else "1.25",
                                                             "line_style": "dash" if code == -1 else "solid"})
                        if structure:
                            marker_line = QgsMarkerLineSymbolLayer()
                            marker_line.setPlacement(QgsMarkerLineSymbolLayer.CentralPoint)
                            marker_line.setRotateMarker(False)
                            marker_line.setSubSymbol(QgsMarkerSymbol.createSimple({
                                "name": STRUCTURE_MARKERS[structure], "color": color,
                                "outline_color": "#253447", "size": "4.5",
                            }))
                            symbol.appendSymbolLayer(marker_line)
                        add_flow_arrow(symbol, "flow_dir", lateral_offset=2.3 if structure else 0)
                    else:
                        flooded = attribute == "FLOODING_LOSSES" and code > 0
                        symbol = QgsMarkerSymbol.createSimple({
                            "color": color, "outline_color": "#253447" if structure else "#ffffff",
                            "name": STRUCTURE_MARKERS.get(structure, "diamond" if flooded else "circle"),
                            "size": "4.8" if structure or flooded else "2.8",
                        })
                    prefix = f"{structure} discharge" if kind == "LINK" and structure else structure
                    label = f"{prefix} · {labels[index]}" if prefix else labels[index]
                    categories.append(QgsRendererCategory(f"{structure}:{code}", symbol, label))
            layer.setRenderer(QgsCategorizedSymbolRenderer("map_class", categories))
            self.iface.layerTreeView().refreshLayerSymbology(layer.id())
        self._refresh_series()
        self._prepare_comparison_series()
        self._refresh_frame()

    def _map_metric(self, kind, structure):
        if kind == "LINK" and structure:
            return LINK_METRICS[1]
        return self._metric(kind)

    def _api_attribute(self, kind, attribute):
        if attribute == "STORAGE_FILLED":
            attribute = "PONDED_VOLUME"
        enumeration = self.enums.LinkAttribute if kind == "LINK" else self.enums.NodeAttribute
        return getattr(enumeration, attribute)

    def _refresh_frame(self, *_args):
        current = self.slider.value()
        self.time_label.setText(f"{self._date_at(current):%Y-%m-%d %H:%M:%S} · {current + 1:,}/{self.count:,}")
        for kind, (layer, names, _metrics, fids) in self.elements.items():
            getter = self.api.get_link_attribute if kind == "LINK" else self.api.get_node_attribute
            frames = {}
            if kind == "LINK":
                frames["FLOW_RATE"] = getter(self.handle, current, self.enums.LinkAttribute.FLOW_RATE)
            updates = {}
            for name, fid in fids.items():
                structure = self.structures.get((kind, name.casefold()), ("", None))[0]
                _label, attribute, bounds, _unit = self._map_metric(kind, structure)
                if attribute not in frames:
                    frames[attribute] = getter(self.handle, current, self._api_attribute(kind, attribute))
                value = self._convert(name, attribute, frames[attribute][names[name]])
                # Preserve signed flow and velocity in details, color their magnitude.
                code = bisect_left(bounds, abs(value)) if value is not None else -1
                updates[fid] = {1: value, 2: f"{structure}:{code}"}
                if kind == "LINK":
                    flow = self._convert(name, "FLOW_RATE", frames["FLOW_RATE"][names[name]])
                    updates[fid].update({3: flow, 4: flow_direction(flow)})
            layer.dataProvider().changeAttributeValues(updates)
            layer.triggerRepaint()
        self._refresh_detail()

    def _toggle_play(self):
        if self.timer.isActive():
            self.timer.stop()
            self.play.setText("Play")
        else:
            if self.count < 2:
                return
            if self.slider.value() == self.slider.maximum():
                self.slider.setValue(0)
            self.timer.start()
            self.play.setText("Pause")

    def _advance(self):
        self.slider.setValue(self.slider.value() + 1)
        if self.slider.value() == self.slider.maximum():
            self.timer.stop()
            self.play.setText("Play")

    def _toggle_pick(self, enabled):
        if enabled:
            self.previous_tool = self.canvas.mapTool()
            self.picker = ResultPicker(self.canvas, self.layers[::-1], self._select)
            self.picker.deactivated.connect(self._on_picker_deactivated)
            self.canvas.setMapTool(self.picker)
        elif self.picker is not None:
            picker, self.picker = self.picker, None
            if self.canvas.mapTool() is picker:
                if self.previous_tool is not None:
                    self.canvas.setMapTool(self.previous_tool)
                else:
                    self.canvas.unsetMapTool(picker)
            self.previous_tool = None
            picker.deleteLater()

    def _on_picker_deactivated(self):
        self.pick_button.setChecked(False)

    def _select(self, layer, name):
        for kind, (item, _names, _metrics, fids) in self.elements.items():
            if layer is item:
                item.selectByIds([fids[name]])
                self.selected = kind, name
            else:
                item.removeSelection()
        self._refresh_series(reset_metric=True)
        self._prepare_comparison_series()
        self._refresh_detail()
        panel = getattr(self, "verification_panel", None)
        if panel is not None and self.selected and self.selected[0] == "NODE":
            panel.blockSignals(True)
            panel.select_storage(self.selected[1])
            panel.blockSignals(False)

    def _read_series(self, kind, name, attribute):
        names = self.elements[kind][1]
        # The INP identifiers are case-insensitive.
        index = next((i for key, i in names.items() if key.casefold() == name.casefold()), None)
        if index is None:
            return [0.] * self.count
        getter = self.api.get_link_series if kind == "LINK" else self.api.get_node_series
        raw = getter(self.handle, index, self._api_attribute(kind, attribute), 0, self.count - 1)
        return [self._convert(name, attribute, value) for value in raw]

    def _special_series(self, kind, name, structure, reference):
        if structure == "Storage":
            volume = self._read_series(kind, name, "PONDED_VOLUME")
            depth = self._read_series(kind, name, "INVERT_DEPTH")
            flood = self._read_series(kind, name, "FLOODING_LOSSES")
            lateral = self._read_series(kind, name, "LATERAL_INFLOW")
            incoming = [max(0, value or 0) for value in lateral]
            outgoing = [max(0, -(value or 0)) for value in lateral]
            for link, (start, end) in self.ends.items():
                if name.casefold() not in (start, end):
                    continue
                sign = 1 if end == name.casefold() else -1
                for i, value in enumerate(self._read_series("LINK", link, "FLOW_RATE")):
                    flow = sign * (value or 0)
                    incoming[i] += max(0, flow)
                    outgoing[i] += max(0, -flow)
            data = {"Stored volume [m³]": (volume, []), "Water depth [m]": (depth, []),
                    "Inflow / outflow [L/s]": (incoming, outgoing), "Flooding [L/s]": (flood, [])}
            if reference is not None and reference > 0:
                data["Remaining capacity [m³]"] = ([max(0, reference - v) if v is not None else None for v in volume], [])
                data["Storage filled [%]"] = ([100 * v / reference if v is not None else None for v in volume], [])
            return data

        start, end = self.ends[name.casefold()]
        flow = self._read_series(kind, name, "FLOW_RATE")
        upstream = self._read_series("NODE", start, "HYDRAULIC_HEAD")
        downstream = self._read_series("NODE", end, "HYDRAULIC_HEAD")
        # Pump head gain is downstream minus upstream. Regulators use the opposite convention.
        sign = -1 if structure == "Pump" else 1
        head = [sign * (u - d) if u is not None and d is not None else None
                for u, d in zip(upstream, downstream)]
        data = {"Discharge [L/s]": (flow, []),
                ("Head gain [m]" if structure == "Pump" else "Upstream − downstream head [m]"): (head, [])}
        if structure == "Pump":
            data["Pumped volume [m³]"] = (self._cumulative_volume(flow), [])
        if structure == "Weir":
            data["Upstream head above crest [m]"] = ([max(0, h - reference) if h is not None else None for h in upstream], [])
        return data

    def _cumulative_volume(self, flow):
        """Volume [m³] delivered since the start, from a flow series in L/s.

        Each reported flow is taken as constant over the reporting step that
        ends at it, so the last value is the total volume pumped.
        """
        total, volume, previous = 0.0, [], 0
        for elapsed, value in zip(self.elapsed, flow):
            total += abs(value or 0.0) * max(0, elapsed - previous) / 1000.0
            previous = elapsed
            volume.append(total)
        return volume

    def _refresh_series(self, reset_metric=False):
        if self.selected is None:
            return
        kind, name = self.selected
        structure, reference = self.structures.get((kind, name.casefold()), ("", None))
        if structure:
            if reset_metric:
                self.special_data = self._special_series(kind, name, structure, reference)
                self.detail_metric.blockSignals(True)
                self.detail_metric.clear()
                self.detail_metric.addItems(self.special_data)
                self.detail_metric.blockSignals(False)
            self.detail_metric.show()
            self._refresh_special_chart()
        else:
            self.detail_metric.hide()
            _label, attribute, _bounds, _unit = self._metric(kind)
            self.chart.series = self._read_series(kind, name, attribute)
            self.chart.comparison = []
            self.peak.setEnabled(any(value is not None for value in self.chart.series))

    def _refresh_special_chart(self, *_args):
        self.chart.series, self.chart.comparison = self.special_data[self.detail_metric.currentText()]
        if self.chart.comparison:
            self.peak.setText("Go to inflow peak")
        else:
            self.peak.setText("Go to peak")
        self.peak.setEnabled(any(value is not None for value in self.chart.series))
        self._refresh_detail()

    def _choose_comparisons(self):
        if self.archive_root is None:
            QMessageBox.information(self, "Compare simulations", "Open an archived simulation to compare results.")
            return
        active = Path(self.out_path).resolve()
        entries = [(folder, record) for folder, record in saved_archives(
            self.archive_root, "Simulations", "simulation.json")
            if (folder / record["out"]).resolve() != active]
        if not entries:
            QMessageBox.information(self, "Compare simulations", "No other simulations are available in this output folder.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Compare simulations")
        dialog.resize(480, 350)
        layout = QVBoxLayout(dialog)
        choices = QListWidget()
        layout.addWidget(choices)
        for folder, record in entries:
            item = QListWidgetItem(f"{record['name']} · {folder.name[:17]}", choices)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if folder in self.comparisons else Qt.Unchecked)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec_() == QDialog.Accepted:
            self._set_comparisons([entry for i, entry in enumerate(entries)
                                   if choices.item(i).checkState() == Qt.Checked])

    def _set_comparisons(self, entries):
        from qgis.core import QgsCoordinateReferenceSystem

        wanted = {folder for folder, _ in entries}
        for folder in list(self.comparisons):
            if folder not in wanted:
                self.comparisons.pop(folder)["reader"].close()

        self.comparison_errors = []
        for folder, record in entries:
            if folder in self.comparisons:
                continue
            try:
                crs = QgsCoordinateReferenceSystem()
                crs.createFromWkt(record["crs"])
                reader = TemporalMapDock(self.iface, str(folder / record["inp"]),
                                         str(folder / record["out"]), crs, reader_only=True)
                name = record["name"]
                if name == self.active_name or sum(entry["name"] == name for _, entry in entries) > 1:
                    name += f" · {folder.name[:17]} ({folder.name[-8:]})"
                self.comparisons[folder] = {
                    "name": name, "reader": reader, "times": {
                        time: index for index, time in enumerate(reader.elapsed)},
                }
            except Exception as error:
                self.comparison_errors.append(f"{record['name']}: {error}")
        count = len(self.comparisons)
        self.btn_compare.setText(f"Compare simulations… ({count})" if count else "Compare simulations…")
        self._prepare_comparison_series()
        self._refresh_detail()

    def _prepare_comparison_series(self):
        for comparison in self.comparisons.values():
            comparison["data"] = {}
            comparison["peaks"] = {}
            if self.selected is None:
                continue
            kind, name = self.selected
            key = (kind, name.casefold())
            other = comparison["reader"]
            if key not in self.element_types or other.element_types.get(key) != self.element_types[key]:
                continue
            if kind not in other.elements or not any(key[1] == value.casefold() for value in other.elements[kind][1]):
                continue
            structure, reference = other.structures.get(key, ("", None))
            if structure:
                data = other._special_series(kind, name, structure, reference)
            else:
                label, attribute, _, _ = self._metric(kind)
                data = {label: (other._read_series(kind, name, attribute), [])}
            comparison["data"] = data
            for label, series_pair in data.items():
                comparison["peaks"][label] = [
                    max(((abs(v), -i, v) for i, v in enumerate(series) if v is not None), default=None)
                    for series in series_pair
                ]

    def _refresh_comparison_detail(self):
        self.chart.overlays = []
        lines = list(self.comparison_errors)
        if self.selected is None:
            if self.comparisons:
                lines.append("Pick an element to compare.")
            self.compare_detail.setText("\n".join(lines))
            return
        kind, name = self.selected
        label = self.detail_metric.currentText() if self.structures.get((kind, name.casefold())) else self._metric(kind)[0]
        current = self.slider.value()
        for comparison in self.comparisons.values():
            title = comparison["name"]
            pair = comparison["data"].get(label)
            if pair is None:
                lines.append(f"{title}: no comparable data for {name}.")
                continue
            other = comparison["reader"]
            self.chart.overlays.append((title, other.elapsed, pair))
            index = comparison["times"].get(self.elapsed[current])
            if index is None:
                lines.append(f"{title}: no sample at this elapsed time.")
                continue
            readings = []
            for active, series, role, peak in zip(
                (self.chart.series, self.chart.comparison), pair,
                ("Inflow " if self.chart.comparison else "", "Outflow "), comparison["peaks"][label],
            ):
                if active and series and active[current] is not None and series[index] is not None:
                    value = series[index]
                    text = f"{role}{value:.2f} · Δ {active[current] - value:+.2f}"
                    if peak:
                        text += f" · peak {peak[2]:.2f} at {SeriesChart._time_text(other.elapsed[-peak[1]])}"
                    readings.append(text)
            lines.append(f"{title}: " + (" / ".join(readings) if readings else "no data"))
        self.compare_detail.setText("\n".join(lines))

    def _export_chart(self):
        if not self.chart._curves():
            return
        folder = Path(self.out_path).resolve().parent
        filename, _ = QFileDialog.getSaveFileName(self, "Export comparison chart",
                                                   str(folder / "SWMM_comparison.png"), "PNG image (*.png)")
        if not filename:
            return
        if not filename.lower().endswith(".png"):
            filename += ".png"
        diagram = SeriesChart()
        for attribute in ("series", "comparison", "overlays", "elapsed", "index", "axis_label", "active_name"):
            setattr(diagram, attribute, getattr(self.chart, attribute))
        _kind, element = self.selected
        elapsed = SeriesChart._time_text(self.elapsed[self.chart.index])
        diagram.title = f"{element} · {self.chart.axis_label} · {elapsed}"
        diagram.resize(1200, 620 + 20 * len(diagram._curves()))
        if not diagram.grab().save(filename, "PNG"):
            QMessageBox.warning(self, "Export comparison chart", "Could not save the PNG image.")
        diagram.deleteLater()

    def _refresh_detail(self):
        self.chart.index = self.slider.value()
        self._refresh_comparison_detail()
        curves = self.chart._curves()
        self.chart.setMinimumHeight(max(250, 175 + (self.chart.fontMetrics().height() + 3) * len(curves)))
        self.btn_export_chart.setEnabled(bool(curves))
        if self.selected is None:
            self.chart.update()
            return
        kind, name = self.selected
        structure, reference = self.structures.get((kind, name.casefold()), ("", None))
        self.chart.axis_label = self.detail_metric.currentText() if structure else self._metric(kind)[0]
        self.chart.setToolTip("\n".join([self.chart.axis_label] + [curve[-1] for curve in curves]))
        self.chart.update()
        if not structure:
            self.peak.setText("Go to peak")
            label, _attribute, _bounds, unit = self._metric(kind)
            value = self.chart.series[self.chart.index]
            reading = f"{value:.2f} {unit}" if value is not None else "No data"
            self.detail.setText(f"{name} · {label}\nCurrent value: {reading}")
            return
        lines = [f"{name} · {structure}"]
        for label, (series, comparison) in self.special_data.items():
            value = series[self.chart.index]
            reading = f"{value:.2f}" if value is not None else "No data"
            if comparison:
                reading += f" / {comparison[self.chart.index]:.2f}"
            lines.append(f"{label}: {reading}")
        if structure == "Storage" and reference is not None:
            lines.append(f"Capacity at maximum depth [m³]: {reference:.2f}")
        elif structure == "Pump":
            flows = self.special_data["Discharge [L/s]"][0]
            flow = flows[self.chart.index]
            if flow is not None:
                lines.append("Pumping" if abs(flow) > 1e-6 else "No reported flow")
            peak = max((abs(value) for value in flows if value is not None), default=0.0)
            total = self.special_data["Pumped volume [m³]"][0][-1]
            lines.append(f"Peak discharge [L/s]: {peak:.2f} · total pumped volume [m³]: {total:.1f}")
        elif structure == "Orifice" and reference is not None:
            lines.append(f"Configured flow limit [L/s]: {reference:.2f}")
        elif structure == "Weir":
            lines.append(f"Crest elevation [m]: {reference:.2f}")
        self.detail.setText("\n".join(lines))

    def _go_to_peak(self):
        candidates = [(abs(value), -index) for index, value in enumerate(self.chart.series) if value is not None]
        if candidates:
            if self.timer.isActive():
                self._toggle_play()
            self.slider.setValue(-max(candidates)[1])

    def add_layers(self):
        """Load the temporal layers into the layer group named like the simulation."""
        from .result_groups import TEMPORAL_PREFIX, add_result_layer

        project = QgsProject.instance()
        project.aboutToBeCleared.connect(self.close)
        folder = Path(self.out_path).resolve().parent
        name = self.active_name or None
        self.layer_ids = []
        # Each layer goes on top of the previous one: nodes above links, as before.
        for layer in self.layers:
            title = layer.name().rsplit("·", 1)[-1].strip().casefold().replace(" ", "_")
            add_result_layer(folder, layer, TEMPORAL_PREFIX + title, name, project)
            self.layer_ids.append(layer.id())

    def _cleanup(self):
        self.timer.stop()
        self._toggle_pick(False)
        self._release_results()

    def _release_results(self):
        # Qt can destroy the dock directly during shutdown, without a close event.
        comparisons, self.comparisons = self.comparisons, {}
        for comparison in comparisons.values():
            reader = comparison["reader"]
            if not sip.isdeleted(reader):
                reader.close()
        picker, self.picker = self.picker, None
        if picker is not None and not sip.isdeleted(picker):
            picker.deleteLater()
        layer_ids, self.layer_ids = getattr(self, "layer_ids", []), []
        project = QgsProject.instance()
        if layer_ids and project is not None and not sip.isdeleted(project):
            from .result_groups import remove_result_layers
            remove_result_layers(layer_ids, project)
        handle, self.handle = self.handle, None
        if handle is not None:
            self.api.close(handle)

    def closeEvent(self, event):
        self._cleanup()
        super().closeEvent(event)
        self.closed.emit()

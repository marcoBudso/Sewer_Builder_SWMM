"""Charts and panels for the storage verification with several storm durations."""
import math
from pathlib import Path

from qgis.PyQt.QtCore import Qt, QPointF, QRectF, pyqtSignal
from qgis.PyQt.QtGui import QColor, QPainter, QPen, QBrush, QPolygonF
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QComboBox, QFormLayout, QHeaderView, QLabel, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from .scenarios import read_manifest
from .storage_verification import MANIFEST, critical_runs, hours, hours_label, lost_volume, required_volume, stuck_overflow

# (label, key in the run results, capacity key giving the reference line, unit format)
METRICS = (
    ("Max stored volume [m³]", "max_volume_m3", "capacity_m3", "{:.1f}"),
    ("Max water depth [m]", "max_depth_m", "storage_depth_m", "{:.2f}"),
    ("Max storage filled [%]", "filled_pct", None, "{:.1f}"),
    ("Outlet max discharge [L/s]", "outlet_lps", None, "{:.1f}"),
    ("Backflow upstream max [L/s]", "backflow_lps", None, "{:.1f}"),
    ("Spilled upstream past the storage [m³]", "upstream_overflow_m3", None, "{:.1f}"),
    ("Flooding at the storage [m³]", "flooding_m3", None, "{:.1f}"),
)


def load_verification(folder):
    """Read a verification manifest, or None when the folder holds none."""
    if not folder:
        return None
    path = Path(folder) / MANIFEST
    if not path.is_file():
        return None
    try:
        record = read_manifest(path)
    except (OSError, ValueError):
        return None
    return record if record.get("schema") == 1 and record.get("runs") else None


def emptying_cell(values):
    """Emptying time after the rain for a table cell."""
    if "emptied" not in values:
        return ""
    if not values["emptied"]:
        return "> {:.0f}".format(values.get("after_rain_h") or 0.0)
    return "{:.1f}".format(values.get("emptying_h") or 0.0)


def emptying_text(record, storage):
    """Summary line on the emptying time of ``storage`` (HTML)."""
    info = (record.get("emptying") or {}).get(storage)
    limit = record.get("emptying_limit_h") or 0.0
    if not info:
        return ""
    if not info.get("emptied"):
        text = ("<br/>Emptying: <b style='color:#b52742'>not empty {:.0f} h after the end of the rain</b> "
                "(D {})").format(info.get("after_rain_h") or 0.0, hours_label(info["duration_min"]))
    else:
        late = limit and info["emptying_h"] > limit
        value = "{:.1f} h".format(info["emptying_h"])
        text = "<br/>Emptying: <b{}>{}</b> after the end of the rain (slowest after D {})".format(
            " style='color:#b52742'" if late else "", value, hours_label(info["duration_min"]))
    if limit:
        text += ", limit {:g} h.".format(limit)
    else:
        text += "."
    if (info.get("residual_m3") or 0.0) > 0.5:
        text += " {:.1f} m³ stay below the outlets and never drain.".format(info["residual_m3"])
    return text


def storage_ids(record):
    names = []
    for run in record.get("runs", []):
        for name in run.get("storages", {}):
            if name not in names:
                names.append(name)
    return names


class DurationChart(QWidget):
    """Maximum of a storage quantity against the storm duration."""

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(340)
        self.points = []          # [(duration_min, value)]
        self.reference = None     # horizontal line, e.g. storage capacity
        self.reference_label = ""
        self.axis_label = ""
        self.critical = None      # duration of the maximum
        self.current = None       # duration of the simulation open in the map
        self.title = ""
        self.value_format = "{:.1f}"
        # Texts that a report in another language can replace.
        self.x_label = "Storm duration [h]"
        self.curve_label = "Maximum per storm duration"
        self.critical_label = "Critical"

    @staticmethod
    def _ticks(low, high, count=4):
        if high == low:
            margin = max(abs(low) * 0.05, 0.01)
            low, high = low - margin, high + margin
        target = (high - low) / count
        base = 10 ** math.floor(math.log10(target))
        step = next(base * v for v in (1, 2, 2.5, 5, 10) if base * v >= target)
        return [round(i * step, 12) for i in range(math.floor(low / step), math.ceil(high / step) + 1)]

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().base())
        painter.setRenderHint(QPainter.Antialiasing)
        ink = self.palette().text().color()
        painter.setPen(ink)
        points = [(d, v) for d, v in self.points if v is not None and math.isfinite(v)]
        if not points:
            painter.drawText(self.rect(), Qt.AlignCenter, "No results for this storage.")
            return
        values = [v for _, v in points] + ([self.reference] if self.reference else [])
        y_ticks = self._ticks(min(0.0, min(values)), max(values) * 1.05 if max(values) > 0 else 1.0)
        # Durations are stored in minutes and drawn in hours.
        durations = [d / 60.0 for d, _ in points]
        x_ticks = self._ticks(0.0, max(durations), 5)
        font = painter.fontMetrics()
        line = font.height() + 3
        y_text = [f"{t:.6g}" for t in y_ticks]
        label_width = max(font.horizontalAdvance(t) for t in y_text)
        left = label_width + line + 16
        top = line + 12 if self.title else 12
        right = 18
        legend_lines = 1 + (1 if self.reference else 0)
        plot = QRectF(left, top, max(1, self.width() - left - right),
                      max(1, self.height() - top - line * (2 + legend_lines) - 12))
        if self.title:
            painter.drawText(QRectF(8, 4, self.width() - 16, line), Qt.AlignCenter, self.title)
        x_low, x_span = x_ticks[0], x_ticks[-1] - x_ticks[0]
        y_low, y_span = y_ticks[0], y_ticks[-1] - y_ticks[0]

        def position(duration, value):
            return QPointF(plot.left() + (duration / 60.0 - x_low) * plot.width() / x_span,
                           plot.bottom() - (value - y_low) * plot.height() / y_span)

        grid = QColor(ink)
        grid.setAlpha(42)
        for tick, text in zip(y_ticks, y_text):
            y = position(x_low, tick).y()
            painter.setPen(grid)
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(ink)
            painter.drawText(QRectF(left - label_width - 6, y - line / 2, label_width, line),
                             Qt.AlignRight | Qt.AlignVCenter, text)
        for tick in x_ticks:
            x = position(tick * 60.0, y_low).x()
            painter.setPen(grid)
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.setPen(ink)
            painter.drawText(QRectF(x - 30, plot.bottom() + 2, 60, line), Qt.AlignCenter, f"{tick:g}")
        painter.drawLine(plot.bottomLeft(), plot.bottomRight())
        painter.drawLine(plot.bottomLeft(), plot.topLeft())
        painter.drawText(QRectF(plot.left(), plot.bottom() + line + 2, plot.width(), line),
                         Qt.AlignCenter, self.x_label)
        painter.save()
        painter.translate(line / 2, plot.center().y())
        painter.rotate(-90)
        painter.drawText(QRectF(-plot.height() / 2, -line / 2, plot.height(), line), Qt.AlignCenter,
                         font.elidedText(self.axis_label, Qt.ElideRight, int(plot.height())))
        painter.restore()

        curve = QColor("#176399")
        accent = QColor("#b52742")
        reference = QColor("#5b6500")
        painter.save()
        painter.setClipRect(plot.adjusted(-6, -6, 6, 6))
        if self.reference:
            painter.setPen(QPen(reference, 1.6, Qt.DashLine))
            y = position(x_low, self.reference).y()
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        polyline = QPolygonF([position(d, v) for d, v in points])
        painter.setPen(QPen(curve, 2.2))
        painter.drawPolyline(polyline)
        painter.setBrush(QBrush(curve))
        for d, v in points:
            painter.drawEllipse(position(d, v), 3.5, 3.5)
        if self.current is not None:
            for d, v in points:
                if d == self.current:
                    painter.setBrush(Qt.NoBrush)
                    painter.setPen(QPen(ink, 1.4))
                    painter.drawEllipse(position(d, v), 7.5, 7.5)
        painter.restore()
        if self.critical is not None:
            for d, v in points:
                if d != self.critical:
                    continue
                point = position(d, v)
                painter.setPen(QPen(accent, 1.2))
                painter.setBrush(QBrush(accent))
                painter.drawEllipse(point, 5.5, 5.5)
                text = f"{self.critical_label}: {hours_label(d)} · {self.value_format.format(v)}"
                width = font.horizontalAdvance(text) + 8
                x = min(max(point.x() - width / 2, plot.left()), plot.right() - width)
                # Below the point when the curve is near the top or the reference line is just above.
                below = point.y() - plot.top() < line + 12
                if self.reference:
                    ref_y = position(x_low, self.reference).y()
                    below = below or 0 <= point.y() - ref_y < line + 14
                y = point.y() + 10 if below else point.y() - line - 8
                box = QRectF(x, y, width, line)
                painter.fillRect(box, self.palette().base())
                painter.setPen(accent)
                painter.drawText(box, Qt.AlignCenter, text)

        legend_y = plot.bottom() + 2 * line + 8
        entries = [(QPen(curve, 2.2), self.curve_label + (" (ring: run open in the map)" if self.current is not None else ""))]
        if self.reference:
            entries.append((QPen(reference, 1.6, Qt.DashLine), self.reference_label))
        for index, (pen, label) in enumerate(entries):
            y = legend_y + index * line + line / 2
            painter.setPen(pen)
            painter.drawLine(QPointF(12, y), QPointF(36, y))
            painter.setPen(ink)
            painter.drawText(QRectF(44, y - line / 2, self.width() - 50, line), Qt.AlignVCenter,
                             font.elidedText(label, Qt.ElideRight, self.width() - 52))


class VerificationPanel(QWidget):
    """Storage selector, metric selector, duration chart and summary table."""

    storageChanged = pyqtSignal(str)

    def __init__(self, record, current_duration=None, show_table=True):
        super().__init__()
        self.record = record
        self.runs = sorted(record["runs"], key=lambda run: run["duration_min"])
        self.critical = critical_runs(self.runs)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        form = QFormLayout()
        self.cmb_storage = QComboBox()
        self.cmb_storage.addItems(storage_ids(record))
        form.addRow("Storage node", self.cmb_storage)
        self.cmb_metric = QComboBox()
        self.cmb_metric.addItems([metric[0] for metric in METRICS])
        form.addRow("Quantity", self.cmb_metric)
        layout.addLayout(form)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.RichText)
        layout.addWidget(self.summary)
        self.chart = DurationChart()
        self.chart.current = current_duration
        layout.addWidget(self.chart, 3)
        self.table = None
        if show_table:
            self.table = QTableWidget()
            self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
            self.table.verticalHeader().setVisible(False)
            self.table.setMinimumHeight(180)
            layout.addWidget(self.table, 2)
        self.cmb_storage.currentTextChanged.connect(self._storage_changed)
        self.cmb_metric.currentIndexChanged.connect(self.refresh)
        self.refresh()

    def select_storage(self, name):
        index = next((i for i in range(self.cmb_storage.count())
                      if self.cmb_storage.itemText(i).casefold() == str(name).casefold()), -1)
        if index >= 0:
            self.cmb_storage.setCurrentIndex(index)
        return index >= 0

    def _storage_changed(self, name):
        self.refresh()
        self.storageChanged.emit(name)

    def critical_run(self):
        return self.critical.get(self.cmb_storage.currentText())

    def refresh(self, *_args):
        storage = self.cmb_storage.currentText()
        label, key, reference_key, value_format = METRICS[max(0, self.cmb_metric.currentIndex())]
        points = []
        reference = None
        for run in self.runs:
            values = run.get("storages", {}).get(storage)
            if values is None:
                continue
            points.append((run["duration_min"], values.get(key)))
            if reference_key and values.get(reference_key):
                reference = values[reference_key]
        if key == "filled_pct":
            reference = 100.0
        self.chart.points = points
        self.chart.axis_label = label
        self.chart.value_format = value_format
        self.chart.reference = reference
        self.chart.reference_label = {
            "max_volume_m3": "Storage capacity at maximum depth",
            "max_depth_m": "Storage maximum depth",
            "filled_pct": "100 % of capacity",
        }.get(key, "")
        critical = self.critical.get(storage)
        self.chart.critical = critical["duration_min"] if critical else None
        self.chart.title = f"{storage} · {label} vs storm duration"
        self.chart.update()
        self._refresh_summary(storage, critical)
        self._refresh_table(storage)

    def _refresh_summary(self, storage, critical):
        if critical is None:
            self.summary.setText("No results for this storage node.")
            return
        values = critical["storages"][storage]
        text = (f"Critical duration (the storm that fills the storage most) "
                f"<b>{hours_label(critical['duration_min'])}</b> "
                f"(h = {critical['depth_mm']:.1f} mm, i = {critical['intensity_mm_h']:.1f} mm/h): "
                f"max stored volume <b>{values['max_volume_m3']:.1f} m³</b>, "
                f"max depth {values['max_depth_m']:.2f} m.")
        capacity = values.get("capacity_m3")
        count_overflow = self.record.get("count_upstream_overflow", True)
        required, _run = required_volume(self.runs, storage, count_overflow)
        if capacity:
            text += (f"<br/>Storage volume in the model <b>{capacity:.1f} m³</b> · required volume "
                     f"<b>{required:.1f} m³</b> (max stored + flooded"
                     f"{' + spilled upstream' if count_overflow else ''}) · "
                     f"{100.0 * required / capacity:.0f} % used. ")
            if required > capacity * 1.0001 or any(
                    lost_volume(run["storages"].get(storage) or {}, count_overflow) > 0.01 for run in self.runs):
                text += "<b style='color:#b52742'>The storage is insufficient.</b>"
            else:
                text += "The storage is sufficient for every duration tested."
            if not (self.record.get("storage_sizing") or {}).get(storage):
                text += (" The verification does not change the model: tick the automatic sizing "
                         "or use <i>Size storage to required volume</i> to write it.")
        outlet = max(((run["storages"].get(storage) or {}).get("outlet_lps") or 0.0) for run in self.runs)
        backflow = max(((run["storages"].get(storage) or {}).get("backflow_lps") or 0.0) for run in self.runs)
        spilled = max(((run["storages"].get(storage) or {}).get("upstream_overflow_m3") or 0.0) for run in self.runs)
        if any("outlet_lps" in (run["storages"].get(storage) or {}) for run in self.runs):
            text += f"<br/>Outflow: outlets max <b>{outlet:.1f} L/s</b>"
            if backflow > 0.5:
                text += f"; backflow up the inlet sewers max {backflow:.1f} L/s"
            weirs = sorted({w for run in self.runs for w in (run["storages"].get(storage) or {}).get("bypass_weirs") or []})
            if weirs:
                text += "; weirs upstream {} spill up to {:.1f} m³ past the storage{}".format(
                    ", ".join(weirs), spilled, " (counted as volume not held)" if count_overflow else " (not counted)")
            text += "."
        sizing = (self.record.get("storage_sizing") or {}).get(storage)
        max_stored = max(((run["storages"].get(storage) or {}).get("max_volume_m3") or 0.0) for run in self.runs)
        if (sizing and sizing.get("overflow_independent")) or (
                capacity and stuck_overflow(max_stored, capacity, spilled)):
            text += (" <b style='color:#b52742'>The upstream weirs spill while the storage is not full: "
                     "more volume cannot hold that water. Enlarge the sewers into the storage or raise the "
                     "weir crest (or untick the overflow count for a designed overflow).</b>")
        if sizing and not sizing.get("overflow_independent"):
            text += ("<br/><b style='color:#176399'>Storage volume to guarantee: {:.1f} m³</b> "
                     "(automatic sizing in {} verifications, critical duration {}; the storage "
                     "and the orifice are written into the model as a new revision).").format(
                sizing["volume_m3"], len(sizing["rounds"]), hours_label(sizing["critical_duration_min"]))
            if not sizing.get("converged"):
                text += " <b style='color:#b52742'>The sizing did not converge: check the log.</b>"
        for orifice in self.record.get("orifices") or []:
            text += ("<br/>Orifice <b>{}</b> sized with the storage: <b>Ø {:.3f} m</b> "
                     "(same for every duration), max discharge {:.1f} L/s at D {}, Qlim {:g} L/s.").format(
                orifice["link_id"], orifice["diameter_m"], orifice["peak_lps"],
                hours_label(orifice["governing_duration_min"]), orifice["qmax_lps"])
            if not orifice.get("converged", True):
                text += " <b style='color:#b52742'>Sizing did not converge: check the log.</b>"
        text += emptying_text(self.record, storage)
        if critical is self.runs[-1] and len(self.runs) > 1:
            text += (" <br/><i>The maximum is at the longest duration tested: "
                     "add longer durations to confirm the critical one.</i>")
        self.summary.setText(text)

    def _refresh_table(self, storage):
        if self.table is None:
            return
        headers = ["Duration [h]", "h [mm]", "i [mm/h]", "Max volume [m³]", "Max depth [m]",
                   "Filled [%]", "Outlet max [L/s]", "Backflow up [L/s]", "Spilled upstream [m³]",
                   "Flooding [m³]", "Emptying [h]"]
        rows = [run for run in self.runs if storage in run.get("storages", {})]
        self.table.clear()
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setRowCount(len(rows))
        critical = self.critical.get(storage)
        for r, run in enumerate(rows):
            values = run["storages"][storage]
            cells = [hours(run['duration_min']), f"{run['depth_mm']:.1f}", f"{run['intensity_mm_h']:.1f}",
                     f"{values['max_volume_m3']:.1f}", f"{values['max_depth_m']:.2f}",
                     "" if values.get("filled_pct") is None else f"{values['filled_pct']:.1f}",
                     f"{values.get('outlet_lps', values['max_outflow_lps']):.1f}",
                     "" if values.get("backflow_lps") is None else f"{values['backflow_lps']:.1f}",
                     "" if values.get("upstream_overflow_m3") is None else f"{values['upstream_overflow_m3']:.1f}",
                     f"{values['flooding_m3']:.1f}", emptying_cell(values)]
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if run is critical:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                self.table.setItem(r, c, item)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)

"""Summary panel of an overflow weir sizing: design, SWMM rounds, hydrograph."""
import math

from qgis.PyQt.QtCore import Qt, QPointF, QRectF
from qgis.PyQt.QtGui import QColor, QPainter, QPen, QPolygonF
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .weir_sizing import regime_text

SERIES = (
    ("inflow_lps", "Inflow to the node", QColor(120, 120, 120)),
    ("down_lps", "Downstream", QColor(31, 119, 180)),
    ("weir_lps", "Spilled by the weir", QColor(128, 72, 160)),
)


def _nice_step(span, ticks=5):
    raw = max(span, 1e-9) / ticks
    power = 10 ** math.floor(math.log10(raw))
    for factor in (1, 2, 2.5, 5, 10):
        if raw <= factor * power:
            return factor * power
    return 10 * power


class WeirHydrograph(QWidget):
    """Inflow, downstream flow and spilled flow over time, with the Qatt line."""

    def __init__(self, series, q_att, labels=None):
        super().__init__()
        self.setMinimumHeight(320)
        self.series = series or {}
        self.q_att = q_att
        # Optional texts (e.g. another language): series keys, "flow", "time", "no_series".
        self.labels = labels or {}

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(255, 255, 255))
        times = self.series.get("t_h") or []
        if len(times) < 2:
            painter.drawText(self.rect(), Qt.AlignCenter, self.labels.get("no_series", "No simulation series."))
            return
        # Show the part of the event with flow, plus a margin.
        active = [i for i, v in enumerate(self.series.get("inflow_lps", [])) if v > 0.01 * max(
            self.series.get("inflow_lps", [1]) or [1])]
        last = min(len(times) - 1, int((active[-1] if active else len(times) - 1) * 1.15) + 1)
        t_max = times[last]
        y_min = min([0.0] + (self.series.get("down_lps") or [0.0])[:last + 1])
        y_max = max([self.q_att] + [max(self.series.get(key, [0])[:last + 1] or [0]) for key, _l, _c in SERIES])
        step = _nice_step(y_max)
        y_top = step * (int(y_max / step) + 1)
        y_bottom = -step * math.ceil(-y_min / step) if y_min < 0 else 0.0
        left, right, top, bottom = 64, 18, 34, 44
        plot = QRectF(left, top, self.width() - left - right, self.height() - top - bottom)

        def point(t, v):
            return QPointF(plot.left() + plot.width() * t / t_max, plot.bottom() - plot.height() * (v - y_bottom) / (y_top - y_bottom))

        painter.setPen(QPen(QColor(225, 225, 225), 1))
        value = y_bottom
        while value <= y_top + 1e-9:
            y = point(0, value).y()
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor(90, 90, 90))
            painter.drawText(QRectF(0, y - 8, left - 6, 16), Qt.AlignRight | Qt.AlignVCenter, f"{value:g}")
            painter.setPen(QPen(QColor(225, 225, 225), 1))
            value += step
        t_step = _nice_step(t_max, 6)
        t = 0.0
        painter.setPen(QColor(90, 90, 90))
        while t <= t_max + 1e-9:
            x = point(t, 0).x()
            painter.drawText(QRectF(x - 30, plot.bottom() + 4, 60, 16), Qt.AlignCenter, f"{t:g}")
            t += t_step
        painter.drawText(QRectF(plot.left(), self.height() - 20, plot.width(), 18), Qt.AlignCenter, self.labels.get("time", "Time [h]"))
        painter.drawText(QRectF(4, 6, 200, 18), Qt.AlignLeft, self.labels.get("flow", "Flow [L/s]"))
        painter.setPen(QPen(QColor(60, 60, 60), 1))
        painter.drawRect(plot)
        for key, _label, color in SERIES:
            values = self.series.get(key) or []
            polygon = QPolygonF([point(times[i], values[i]) for i in range(min(last + 1, len(values)))])
            painter.setPen(QPen(color, 2))
            painter.drawPolyline(polygon)
        pen = QPen(QColor(200, 40, 60), 1.5, Qt.DashLine)
        painter.setPen(pen)
        y = point(0, self.q_att).y()
        painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        # Legend
        flow_text = self.labels.get("flow", "Flow [L/s]")
        metrics = painter.fontMetrics()
        flow_width = metrics.horizontalAdvance(flow_text) if hasattr(metrics, "horizontalAdvance") else metrics.width(flow_text)
        x = max(plot.left() + 8, 4 + flow_width + 18)
        for label, color, dashed in [(self.labels.get(k, label), color, False) for k, label, color in SERIES] + \
                [(f"Qatt {self.q_att:g} L/s", QColor(200, 40, 60), True)]:
            painter.setPen(QPen(color, 2, Qt.DashLine if dashed else Qt.SolidLine))
            painter.drawLine(QPointF(x, 16), QPointF(x + 20, 16))
            painter.setPen(QColor(40, 40, 40))
            width = painter.fontMetrics().horizontalAdvance(label) if hasattr(
                painter.fontMetrics(), "horizontalAdvance") else painter.fontMetrics().width(label)
            painter.drawText(QPointF(x + 24, 20), label)
            x += 24 + width + 18


def summary_html(record):
    design = record["design"]
    final = record["final"]
    params = record["params"]
    kind = "frontal (transverse)" if design["kind"] == "frontal" else "lateral (side, De Marchi)"
    rows = [
        ("Weir / node", f"{record['weir']} at node {record['node']} → downstream conduit {record['pipe']['id']}"),
        ("Type", f"{kind}, SWMM {final['type']}, Cd {design['cd']:.3f}"),
        ("Activation flow Qatt", f"{params['q_att_lps']:.1f} L/s"),
        ("Design inflow Qp", "{:.1f} L/s{}".format(
            design["q_design_lps"], " (from SWMM)" if params["q_design_lps"] <= 0 else "")),
        ("Design head", "{:.3f} m ({})".format(design["head_m"], design["head_limit"])),
        ("Crest", "{:.3f} m above the invert, elevation {:.2f} m (computed {:.3f} m)".format(
            final["crest_m"], final["crest_elevation"], design["crest_m"])),
        ("Crest length", "{:.2f} m (computed {:.2f} m{})".format(
            final["length_m"], design["length_m"],
            "" if design.get("de_marchi_length_m") is None else ", De Marchi")),
        ("SWMM coefficient Cw", f"{final['coeff']:.3f}"),
    ]
    regime = regime_text(design)
    if regime:
        rows.insert(2, ("Flow regime along the weir", regime))
    result = record.get("result")
    if result:
        activation = result.get("activation_lps")
        rows += [
            ("Simulated activation flow", "never reached" if activation is None else f"{activation:.1f} L/s"),
            ("Max head on the crest", "{:.3f} m".format(result["max_head_m"])),
            ("Max downstream flow", "{:.1f} L/s".format(result["max_down_lps"])),
            ("Max spilled flow", "{:.1f} L/s".format(result["max_weir_lps"])),
            ("Spilled volume", "{:.1f} m³".format(result["spilled_m3"])),
        ]
        if result.get("max_backflow_lps", 0.0) > 1.0:
            rows.append(("Backflow from downstream", "{:.1f} L/s flows back to the node and over the weir".format(
                result["max_backflow_lps"])))
        rows += [
            ("Verification", "converged" if record.get("converged") else "NOT converged"),
        ]
    else:
        rows.append(("Verification", "not run (hydraulic design only)"))
    html = "<table cellspacing='0' cellpadding='3'>" + "".join(
        f"<tr><td><b>{key}</b></td><td>{value}</td></tr>" for key, value in rows) + "</table>"
    return html


class WeirSizingPanel(QWidget):
    def __init__(self, record):
        super().__init__()
        layout = QVBoxLayout(self)
        label = QLabel(summary_html(record))
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(label)
        for text in record["design"].get("warnings") or []:
            warning = QLabel("⚠ " + text)
            warning.setWordWrap(True)
            warning.setStyleSheet("color: #a0522d;")
            layout.addWidget(warning)
        rounds = record.get("rounds") or []
        if rounds:
            headers = ["Round", "Crest [m]", "Length [m]", "Activation [L/s]", "Max head [m]",
                       "Max downstream [L/s]", "Spilled [m³]", "Result"]
            table = QTableWidget(len(rounds), len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
            for row, item in enumerate(rounds):
                activation = item["activation_lps"]
                verdict = "ok" if item["flow_ok"] and item["head_ok"] else ", ".join(
                    text for ok, text in ((item["flow_ok"], "activation"), (item["head_ok"], "head")) if not ok)
                values = [str(item["round"]), f"{item['crest_m']:.3f}", f"{item['length_m']:.2f}",
                          "-" if activation is None else f"{activation:.1f}", f"{item['max_head_m']:.3f}",
                          f"{item['max_down_lps']:.1f}", f"{item['spilled_m3']:.1f}",
                          verdict if verdict == "ok" else "correct " + verdict]
                for col, value in enumerate(values):
                    table.setItem(row, col, QTableWidgetItem(value))
            table.setMinimumHeight(min(40 + 30 * len(rounds), 260))
            table.setMaximumHeight(40 + 30 * len(rounds))
            layout.addWidget(table)
        if record.get("result"):
            layout.addWidget(WeirHydrograph(record["result"].get("series"), record["params"]["q_att_lps"]), 1)

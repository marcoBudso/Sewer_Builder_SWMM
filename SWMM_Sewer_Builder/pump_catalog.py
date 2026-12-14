"""Catalogue of pump curves (head - flow, SWMM PUMP3) read from a CSV file.

The user fills the file with the manufacturers' data (e.g. Xylem / Flygt,
exported from the selection software or copied from the data sheets): one
row per point of a curve,

    costruttore;modello;girante;dn_mandata_mm;prevalenza_m;portata_l_s;potenza_kw;rendimento_pct

Manufacturer + model + impeller identify one curve. The separator may be
";", "," or a tab, the decimal mark a point or a comma; the flow may be
given in m3/h (column ``portata_m3_h``) instead of L/s. English headers are
accepted too (see _COLUMNS). Power and efficiency are optional.

The optimizer (optimizer.py) uses the catalogue to replace a pump curve
scaled by a factor with the smallest real model that delivers the flow the
pump needs at the head it works against.

No QGIS imports: tested with plain Python.
"""

from __future__ import annotations

import csv
import io
import os
from dataclasses import dataclass, field

# Canonical column -> accepted header names (case and spaces ignored).
_COLUMNS = {
    "manufacturer": ("costruttore", "produttore", "marca", "manufacturer", "brand"),
    "model": ("modello", "model", "pompa", "pump"),
    "impeller": ("girante", "impeller", "variante", "variant"),
    "dn_mm": ("dn_mandata_mm", "dn_mm", "dn", "mandata_mm", "discharge_mm", "outlet_mm"),
    "head_m": ("prevalenza_m", "prevalenza", "head_m", "head", "h_m"),
    "flow_lps": ("portata_l_s", "portata_ls", "portata_lps", "portata", "flow_l_s", "flow_lps", "flow", "q_l_s",
                 "q_lps"),
    "flow_m3h": ("portata_m3_h", "portata_m3h", "flow_m3_h", "flow_m3h", "q_m3_h", "q_m3h"),
    "power_kw": ("potenza_kw", "potenza", "power_kw", "power", "p2_kw", "p1_kw"),
    "efficiency_pct": ("rendimento_pct", "rendimento", "efficiency_pct", "efficiency", "eta_pct"),
}

# A model whose flow at the duty head is at least this fraction of the
# required one is accepted (rounding of the data sheets).
FLOW_TOLERANCE = 0.02


@dataclass
class PumpModel:
    manufacturer: str
    model: str
    impeller: str = ""
    dn_mm: float | None = None
    # (head [m], flow [L/s]) with the head increasing: the PUMP3 curve of SWMM.
    points: list = field(default_factory=list)
    # (flow [L/s], power [kW]) and (flow [L/s], efficiency [%]) where given.
    power: list = field(default_factory=list)
    efficiency: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    @property
    def key(self):
        return "|".join((self.manufacturer, self.model, self.impeller))

    @property
    def label(self):
        text = " ".join(p for p in (self.manufacturer, self.model) if p)
        if self.impeller:
            text += " (girante {})".format(self.impeller)
        return text

    @property
    def max_head(self):
        return max(h for h, _q in self.points)

    @property
    def max_flow(self):
        return max(q for _h, q in self.points)

    def flow_at(self, head):
        """Flow [L/s] at ``head`` [m]: linear between the points, 0 above the
        shut-off head, the largest flow of the data below the lowest head
        (no extrapolation beyond the manufacturer's data)."""
        pts = self.points
        if head >= pts[-1][0]:
            return 0.0 if head > pts[-1][0] + 1e-9 else pts[-1][1]
        if head <= pts[0][0]:
            return pts[0][1]
        for (h0, q0), (h1, q1) in zip(pts, pts[1:]):
            if h0 <= head <= h1:
                return q0 + (q1 - q0) * (head - h0) / (h1 - h0) if h1 > h0 else min(q0, q1)
        return 0.0

    def head_at(self, flow):
        """Head [m] at ``flow`` [L/s] (None outside the curve)."""
        pts = sorted(self.points, key=lambda p: p[1])
        if flow < pts[0][1] - 1e-9 or flow > pts[-1][1] + 1e-9:
            return None
        for (h0, q0), (h1, q1) in zip(pts, pts[1:]):
            if q0 <= flow <= q1:
                return h0 + (h1 - h0) * (flow - q0) / (q1 - q0) if q1 > q0 else max(h0, h1)
        return pts[0][0]

    def _interp(self, table, flow):
        if not table:
            return None
        table = sorted(table)
        if flow <= table[0][0]:
            return table[0][1]
        if flow >= table[-1][0]:
            return table[-1][1]
        for (q0, v0), (q1, v1) in zip(table, table[1:]):
            if q0 <= flow <= q1:
                return v0 + (v1 - v0) * (flow - q0) / (q1 - q0) if q1 > q0 else v0
        return None

    def power_at(self, flow):
        return self._interp(self.power, flow)

    def efficiency_at(self, flow):
        return self._interp(self.efficiency, flow)

    def to_dict(self):
        return {"manufacturer": self.manufacturer, "model": self.model, "impeller": self.impeller,
                "dn_mm": self.dn_mm, "points": [list(p) for p in self.points],
                "power": [list(p) for p in self.power], "efficiency": [list(p) for p in self.efficiency]}

    @classmethod
    def from_dict(cls, data):
        return cls(data.get("manufacturer", ""), data.get("model", ""), data.get("impeller", ""),
                   data.get("dn_mm"), [tuple(p) for p in data.get("points") or []],
                   [tuple(p) for p in data.get("power") or []],
                   [tuple(p) for p in data.get("efficiency") or []])


class CatalogError(ValueError):
    pass


def _norm(text):
    return str(text or "").strip().lower().replace(" ", "_").replace("/", "_").replace(".", "").replace("³", "3")


def _number(text):
    value = str(text or "").strip().replace(" ", "")
    if not value:
        return None
    if "," in value and "." in value:
        # 1.234,5 (Italian thousands) or 1,234.5 (English thousands).
        if value.rfind(",") > value.rfind("."):
            value = value.replace(".", "").replace(",", ".")
        else:
            value = value.replace(",", "")
    else:
        value = value.replace(",", ".")
    try:
        return float(value)
    except ValueError:
        return None


def _dialect(text):
    first = next((line for line in text.splitlines() if line.strip()), "")
    counts = {sep: first.count(sep) for sep in (";", "\t", ",")}
    sep = max(counts, key=counts.get)
    if counts[sep] == 0:
        raise CatalogError("The first line of the catalogue has no column separator (; , or tab).")
    return sep


def read_catalog_text(text):
    """(models, warnings) from the text of a catalogue CSV."""
    text = text.lstrip("﻿")
    sep = _dialect(text)
    reader = csv.reader(io.StringIO(text), delimiter=sep)
    header = None
    columns = {}
    for row in reader:
        if row and any(cell.strip() for cell in row):
            header = [_norm(c) for c in row]
            break
    if header is None:
        raise CatalogError("The catalogue is empty.")
    for key, names in _COLUMNS.items():
        for i, name in enumerate(header):
            if name in names:
                columns[key] = i
                break
    missing = [k for k in ("model", "head_m") if k not in columns]
    if "flow_lps" not in columns and "flow_m3h" not in columns:
        missing.append("flow_lps")
    if missing:
        names = {"model": "modello", "head_m": "prevalenza_m", "flow_lps": "portata_l_s (o portata_m3_h)"}
        raise CatalogError("Missing column(s) in the catalogue: {}.".format(", ".join(names[m] for m in missing)))

    def cell(row, key):
        i = columns.get(key)
        return row[i].strip() if i is not None and i < len(row) else ""

    raw = {}
    order = []
    warnings = []
    for line_no, row in enumerate(reader, start=2):
        if not row or not any(c.strip() for c in row):
            continue
        model = cell(row, "model")
        head = _number(cell(row, "head_m"))
        flow = _number(cell(row, "flow_lps"))
        if flow is None and "flow_m3h" in columns:
            m3h = _number(cell(row, "flow_m3h"))
            flow = m3h / 3.6 if m3h is not None else None
        if not model or head is None or flow is None:
            warnings.append("Line {}: skipped (model, head or flow missing or not a number).".format(line_no))
            continue
        if head < 0 or flow < 0:
            warnings.append("Line {}: skipped (negative head or flow).".format(line_no))
            continue
        key = (cell(row, "manufacturer"), model, cell(row, "impeller"))
        if key not in raw:
            raw[key] = {"points": [], "power": [], "efficiency": [], "dn": None}
            order.append(key)
        entry = raw[key]
        entry["points"].append((head, flow))
        dn = _number(cell(row, "dn_mm"))
        if dn:
            entry["dn"] = dn
        power = _number(cell(row, "power_kw"))
        if power is not None and power > 0:
            entry["power"].append((flow, power))
        eff = _number(cell(row, "efficiency_pct"))
        if eff is not None and eff > 0:
            entry["efficiency"].append((flow, eff if eff > 1.0 else eff * 100.0))

    models = []
    for key in order:
        entry = raw[key]
        model = PumpModel(key[0], key[1], key[2], entry["dn"], power=sorted(entry["power"]),
                          efficiency=sorted(entry["efficiency"]))
        points, notes = _pump3_points(entry["points"])
        if points is None:
            warnings.append("{}: {}".format(model.label, notes[0]))
            continue
        model.points = points
        model.notes = notes
        warnings.extend("{}: {}".format(model.label, n) for n in notes)
        models.append(model)
    if not models:
        raise CatalogError("The catalogue has no usable pump curve.")
    return models, warnings


def _pump3_points(points):
    """(head, flow) points of a PUMP3 curve (head strictly increasing, flow
    decreasing) from the points of a data sheet, or (None, [reason])."""
    by_flow = {}
    for head, flow in points:
        by_flow[round(flow, 6)] = head  # repeated flow: the last head given
    ordered = sorted(by_flow.items())
    if len(ordered) < 2:
        return None, ["at least two points of the curve are needed."]
    notes = []
    # A curve rising from shut-off to a hump (stable only right of it): SWMM
    # needs one flow per head, so the points left of the highest head go.
    peak = max(range(len(ordered)), key=lambda i: (ordered[i][1], -i))
    if peak > 0:
        notes.append("{} point(s) left of the highest head (unstable branch) ignored.".format(peak))
        ordered = ordered[peak:]
    kept = [ordered[0]]
    for flow, head in ordered[1:]:
        if head < kept[-1][1] - 1e-9:
            kept.append((flow, head))
        else:
            notes.append("point Q={:g} L/s, H={:g} m ignored (the head must fall as the flow rises).".format(flow, head))
    if len(kept) < 2:
        return None, ["the curve has fewer than two points with falling head."]
    return [(head, flow) for flow, head in sorted(kept, key=lambda p: p[1])], notes


def read_catalog(path):
    """(models, warnings) from a catalogue CSV file."""
    if not path or not os.path.isfile(path):
        raise CatalogError("Pump catalogue not found: {}".format(path))
    with open(path, "rb") as handle:
        data = handle.read()
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    return read_catalog_text(text)


def candidates(models, flow_lps, head_m, tolerance=FLOW_TOLERANCE):
    """Models that deliver at least ``flow_lps`` at ``head_m``, the smallest
    first (flow at the duty head, then power, then shut-off head)."""
    found = []
    for index, model in enumerate(models):
        q = model.flow_at(head_m)
        if q > 0 and q >= flow_lps * (1.0 - tolerance):
            power = model.power_at(q)
            found.append((q, power if power is not None else float("inf"), model.max_head, index))
    found.sort()
    return [index for _q, _p, _h, index in found]


def curve_rows(name, model, flow_factor=1.0):
    """[CURVES] rows of ``model`` as a PUMP3 curve (flows in the INP units:
    ``flow_factor`` = INP units per L/s)."""
    rows = []
    for i, (head, flow) in enumerate(model.points):
        rows.append("{}  {}  {:.4f}  {:.4f}".format(name, "PUMP3" if i == 0 else "     ", head, flow * flow_factor))
    return rows

"""Longitudinal sewer profile drawing in DXF, laid out as a finished sheet.

The drawing is written in **paper millimetres** so that it plots 1:1 on a
sheet: lengths are scaled by the horizontal scale (default 1:1000) and
elevations by the vertical scale (default 1:100) above a reference datum.
It contains, in the Italian style used for sewer design drawings:

* the profile: ground line with hatch ticks, pipe invert and crown,
  manholes, invert drops, node labels and an elevation ruler;
* the data table under the profile ("chitarra"): manhole names, partial and
  progressive distances, ground and invert elevations, invert depth, slope
  and pipe;
* the sheet frame (a standard height with the length rounded to A4 folds,
  with fold marks) and an editable title block ("cartiglio"): a block with
  attributes, so committente, opera, tavola, revisions... can be edited in
  CAD with ATTEDIT / double click.

The file is plain DXF R12 (AC1009): layers, line types and text styles are
declared, every CAD program reads it, and no external library is needed.
This module does not import QGIS, so it can be tested on its own.
"""

from __future__ import annotations

import datetime
import math
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Options
# --------------------------------------------------------------------------

#: Title block fields: (attribute tag, label shown in the settings dialog).
TITLE_FIELDS = (
    ("COMMITTENTE", "Committente"),
    ("OPERA_1", "Opera / progetto (riga 1)"),
    ("OPERA_2", "Opera / progetto (riga 2)"),
    ("LOCALITA", "Comune / località"),
    ("ELABORATO_1", "Titolo elaborato"),
    ("ELABORATO_2", "Sottotitolo elaborato"),
    ("FASE", "Fase progettuale"),
    ("TAVOLA", "Tavola n."),
    ("DATA", "Data"),
    ("PROGETTISTA_1", "Progettista (riga 1)"),
    ("PROGETTISTA_2", "Progettista (riga 2)"),
    ("CODICE", "Codice elaborato"),
    ("REV_N", "Revisione n."),
    ("REV_DESC", "Descrizione revisione"),
    ("REDATTO", "Redatto"),
    ("CONTROLLATO", "Controllato"),
    ("APPROVATO", "Approvato"),
)

HORIZONTAL_SCALES = (200, 500, 1000, 2000, 2500, 5000)
VERTICAL_SCALES = (50, 100, 200, 250, 500)
#: Standard sheet heights in mm (A4 landscape, A3, A2, A1, A0).
SHEET_HEIGHTS = (210, 297, 420, 594, 841)


@dataclass
class ProfileDxfOptions:
    """What the profile sheet shows and how it is scaled."""

    scale_h: float = 1000.0
    scale_v: float = 100.0
    #: Reference datum (m a.s.l.); ``None`` picks a whole metre under the pipe.
    datum: float | None = None
    #: Name of the sewer shown in the profile title, e.g. "Collettore A".
    profile_name: str = ""
    #: Values of the title block attributes, keyed by tag (see TITLE_FIELDS).
    title: dict = field(default_factory=dict)
    title_block: bool = True
    #: Slope unit in the table: "%" or "‰".
    slope_unit: str = "%"
    #: Show the hydraulic level at 80 % of the diameter.
    water_level_80: bool = False
    #: Manhole width in metres (drawn at the horizontal scale, min 2 mm).
    manhole_width_m: float = 1.20
    file_name: str = ""


# --------------------------------------------------------------------------
# Layers, styles, colours
# --------------------------------------------------------------------------

# name: (ACI colour, line type).  Names follow the AutoSEZ convention
# (AS-CARTIGLIO, AS-LEGENDA, AS-QUOTE, AS-PROFILO) with an SB- prefix.
LAYERS = {
    "0": (7, "CONTINUOUS"),
    "SB-PROFILO-TERRENO": (34, "CONTINUOUS"),
    "SB-PROFILO-TERRENO-TRATT": (34, "CONTINUOUS"),
    "SB-PROFILO-SCORRIMENTO": (5, "CONTINUOUS"),
    "SB-PROFILO-GENERATRICE": (5, "CONTINUOUS"),
    "SB-PROFILO-LIVELLO80": (4, "TRATTEGGIO"),
    "SB-POZZETTI": (7, "CONTINUOUS"),
    "SB-SALTI": (1, "CONTINUOUS"),
    "SB-ORDINATE": (8, "TRATTEGGIO"),
    "SB-ASTA-QUOTE": (7, "CONTINUOUS"),
    "SB-PROFILO-TESTI": (7, "CONTINUOUS"),
    "SB-TITOLO": (7, "CONTINUOUS"),
    "SB-FINCATURA": (8, "CONTINUOUS"),
    "SB-LEGENDA": (7, "CONTINUOUS"),
    "SB-QUOTE": (7, "CONTINUOUS"),
    "SB-QUOTE-SALTI": (1, "CONTINUOUS"),
    "SB-SQUADRATURA": (7, "CONTINUOUS"),
    "SB-CARTIGLIO": (7, "CONTINUOUS"),
    "SB-CARTIGLIO-TESTI": (7, "CONTINUOUS"),
}

# name: (font file, width factor)
STYLES = {
    "STANDARD": ("txt", 1.0),
    "SB-QUOTE": ("romans.shx", 0.85),
    "SB-LEGENDA": ("romans.shx", 0.9),
    "SB-TITOLO": ("romand.shx", 0.9),
}

# Text heights (plotted mm), AutoSEZ defaults: quote 1.8, legenda 2.5, titolo 4.0.
H_VALUE = 1.8
H_LABEL = 2.5
H_SMALL = 1.6
H_NODE = 2.2
H_TITLE = 4.0
H_SUBTITLE = 2.5

# Table rows, top to bottom: (key, label lines, height mm).
TABLE_ROWS = (
    ("node", ("POZZETTI",), 12.0),
    ("partial", ("DISTANZE PARZIALI",), 8.0),
    ("progressive", ("DISTANZE PROGRESSIVE",), 12.0),
    ("ground", ("QUOTE TERRENO",), 12.0),
    ("invert", ("QUOTE SCORRIMENTO",), 12.0),
    ("depth", ("PROFONDITÀ", "SCORRIMENTO"), 12.0),
    ("slope", ("PENDENZE",), 8.0),
    ("pipe", ("TUBAZIONI",), 8.0),
)

FRAME_LEFT = 20.0   # binding margin
FRAME_OTHER = 10.0
HEADER_W = 52.0     # width of the table header column
TB_W = 180.0        # title block width


# --------------------------------------------------------------------------
# Profile data
# --------------------------------------------------------------------------

def _f(value, default=None):
    try:
        if value is None or value == "":
            return default
        out = float(str(value).replace(",", "."))
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


@dataclass
class _Node:
    name: str
    pk: float
    ground: float | None
    z_in: float | None = None    # invert of the incoming pipe
    z_out: float | None = None   # invert of the outgoing pipe

    @property
    def z_low(self):
        vals = [v for v in (self.z_in, self.z_out) if v is not None]
        return min(vals) if vals else None

    @property
    def z_high(self):
        vals = [v for v in (self.z_in, self.z_out) if v is not None]
        return max(vals) if vals else None

    @property
    def has_drop(self):
        return (self.z_in is not None and self.z_out is not None
                and abs(self.z_in - self.z_out) >= 0.005)


@dataclass
class _Segment:
    a: int          # upstream node index
    b: int          # downstream node index
    length: float
    z_up: float | None
    z_dn: float | None
    diameter: float | None
    material: str
    slope: float | None


def profile_from_rows(rows):
    """Turn the profile editor rows into nodes and pipe segments.

    Rows are ordered from upstream (pk 0) to downstream.  Row ``i`` holds the
    pipe from row ``i-1``: length, slope, diameter, material and the invert
    drop ``salto_fondo`` at its upstream end, so that pipe runs from
    ``invert[i-1] - salto[i]`` to ``invert[i]``.  An invert drop entered in
    the editor duplicates the manhole at the same chainage: such rows are
    merged into one node with an incoming and an outgoing invert.
    """
    rows = sorted(
        (r for r in rows if _f(r.get("pk")) is not None),
        key=lambda r: _f(r.get("pk")),
    )
    nodes: list[_Node] = []
    row_node: list[int] = []
    for r in rows:
        pk = _f(r.get("pk"))
        name = str(r.get("node_id") if r.get("node_id") is not None else "")
        ground = _f(r.get("ground_elevation"))
        if nodes and abs(pk - nodes[-1].pk) < 1e-6:
            if nodes[-1].ground is None:
                nodes[-1].ground = ground
            if name and name not in nodes[-1].name.split("/"):
                nodes[-1].name = f"{nodes[-1].name}/{name}" if nodes[-1].name else name
        else:
            nodes.append(_Node(name, pk, ground))
        row_node.append(len(nodes) - 1)

    segments: list[_Segment] = []
    for i in range(1, len(rows)):
        r, prev = rows[i], rows[i - 1]
        a, b = row_node[i - 1], row_node[i]
        h_prev = _f(prev.get("invert_elevation"))
        h = _f(r.get("invert_elevation"))
        drop = _f(r.get("salto_fondo"), 0.0) or 0.0
        if a == b:
            # Zero-length row of an invert drop: incoming above, outgoing below.
            if h_prev is not None:
                nodes[a].z_in = h_prev if nodes[a].z_in is None else max(nodes[a].z_in, h_prev)
            if h is not None:
                nodes[a].z_out = h if nodes[a].z_out is None else min(nodes[a].z_out, h)
            continue
        z_up = h_prev - drop if h_prev is not None else None
        z_dn = h
        length = nodes[b].pk - nodes[a].pk
        slope = _f(r.get("pendenza"))
        if z_up is not None and z_dn is not None and length > 0:
            slope = (z_up - z_dn) / length
        segments.append(_Segment(
            a, b, length, z_up, z_dn, _f(r.get("D")),
            str(r.get("materiale") or "").strip(), slope,
        ))
        if z_up is not None:
            if nodes[a].z_out is None:
                nodes[a].z_out = z_up
            if nodes[a].z_in is None and h_prev is not None and drop:
                nodes[a].z_in = h_prev
        if z_dn is not None and nodes[b].z_in is None:
            nodes[b].z_in = z_dn
    return nodes, segments


# --------------------------------------------------------------------------
# Minimal DXF R12 writer
# --------------------------------------------------------------------------

class _Dxf:
    def __init__(self, k=1.0, ox=0.0, oy=0.0, tx=0.0, ty=0.0):
        # Paper mm (x, y) -> drawing units: ((x - ox) * k + tx, (y - oy) * k + ty).
        self.k, self.ox, self.oy, self.tx, self.ty = k, ox, oy, tx, ty
        self.entities: list[str] = []
        self.blocks: list[str] = []
        self.extmin = [0.0, 0.0]
        self.extmax = [0.0, 0.0]

    @staticmethod
    def _txt(value):
        text = str(value).replace("\r", " ").replace("\n", " ")
        return text.encode("cp1252", "replace").decode("cp1252")

    @staticmethod
    def _n(v):
        return f"{v:.4f}".rstrip("0").rstrip(".") if abs(v) < 1e12 else "0"

    def _pt(self, code, x, y, raw=False):
        if not raw:
            x = (x - self.ox) * self.k + self.tx
            y = (y - self.oy) * self.k + self.ty
        return f"{code}\n{self._n(x)}\n{code + 10}\n{self._n(y)}\n{code + 20}\n0\n"

    # entity builders: return the text so blocks can reuse them -----------
    def line(self, x1, y1, x2, y2, layer, target=None):
        s = f"0\nLINE\n8\n{layer}\n" + self._pt(10, x1, y1) + self._pt(11, x2, y2)
        (self.entities if target is None else target).append(s)

    def polyline(self, pts, layer, width=0.0, closed=False, target=None):
        pts = [p for p in pts if p is not None]
        if len(pts) < 2:
            return
        s = [f"0\nPOLYLINE\n8\n{layer}\n66\n1\n" + self._pt(10, 0, 0, raw=True)
             + f"70\n{1 if closed else 0}\n"]
        if width:
            s.append(f"40\n{self._n(width * self.k)}\n41\n{self._n(width * self.k)}\n")
        for x, y in pts:
            s.append(f"0\nVERTEX\n8\n{layer}\n" + self._pt(10, x, y))
        s.append(f"0\nSEQEND\n8\n{layer}\n")
        (self.entities if target is None else target).append("".join(s))

    def rect(self, x1, y1, x2, y2, layer, width=0.0, target=None):
        self.polyline([(x1, y1), (x2, y1), (x2, y2), (x1, y2)], layer,
                      width=width, closed=True, target=target)

    def circle(self, x, y, r, layer, target=None):
        s = f"0\nCIRCLE\n8\n{layer}\n" + self._pt(10, x, y) + f"40\n{self._n(r * self.k)}\n"
        (self.entities if target is None else target).append(s)

    def solid(self, pts, layer, target=None):
        p = list(pts) + [pts[-1]] * (4 - len(pts))
        # DXF SOLID vertex order is 1-2-4-3.
        s = (f"0\nSOLID\n8\n{layer}\n" + self._pt(10, *p[0]) + self._pt(11, *p[1])
             + self._pt(12, *p[3]) + self._pt(13, *p[2]))
        (self.entities if target is None else target).append(s)

    # halign: 0 left, 1 center, 2 right; valign: 0 base, 1 bottom, 2 middle, 3 top
    def text(self, x, y, value, h, layer, halign=0, valign=0, rot=0.0,
             style="SB-QUOTE", target=None):
        value = self._txt(value)
        if not value.strip():
            return
        s = (f"0\nTEXT\n8\n{layer}\n" + self._pt(10, x, y) + f"40\n{self._n(h * self.k)}\n"
             f"1\n{value}\n50\n{self._n(rot)}\n7\n{style}\n")
        if halign or valign:
            s += f"72\n{halign}\n73\n{valign}\n" + self._pt(11, x, y)
        (self.entities if target is None else target).append(s)

    def attdef(self, x, y, tag, prompt, default, h, layer, halign=0, valign=0,
               style="SB-QUOTE", target=None):
        s = (f"0\nATTDEF\n8\n{layer}\n" + self._pt(10, x, y) + f"40\n{self._n(h * self.k)}\n"
             f"1\n{self._txt(default)}\n3\n{self._txt(prompt)}\n2\n{tag}\n70\n0\n7\n{style}\n")
        if halign or valign:
            s += f"72\n{halign}\n74\n{valign}\n" + self._pt(11, x, y)
        target.append(s)

    def insert(self, name, x, y, layer, attribs=()):
        s = [f"0\nINSERT\n8\n{layer}\n" + (("66\n1\n") if attribs else "")
             + f"2\n{name}\n" + self._pt(10, x, y) + "41\n1\n42\n1\n50\n0\n"]
        for ax, ay, tag, value, h, alayer, halign, valign, style in attribs:
            a = (f"0\nATTRIB\n8\n{alayer}\n" + self._pt(10, x + ax, y + ay)
                 + f"40\n{self._n(h * self.k)}\n1\n{self._txt(value)}\n2\n{tag}\n70\n0\n7\n{style}\n")
            if halign or valign:
                a += f"72\n{halign}\n74\n{valign}\n" + self._pt(11, x + ax, y + ay)
            s.append(a)
        if attribs:
            s.append(f"0\nSEQEND\n8\n{layer}\n")
        self.entities.append("".join(s))

    def block(self, name, entities):
        self.blocks.append(
            f"0\nBLOCK\n8\n0\n2\n{name}\n70\n2\n" + self._pt(10, 0, 0, raw=True)
            + f"3\n{name}\n" + "".join(entities) + "0\nENDBLK\n8\n0\n"
        )

    # whole file ------------------------------------------------------------
    def render(self):
        out = ["0\nSECTION\n2\nHEADER\n",
               "9\n$ACADVER\n1\nAC1009\n",
               "9\n$DWGCODEPAGE\n3\nANSI_1252\n",
               "9\n$INSBASE\n" + self._pt(10, 0, 0, raw=True),
               "9\n$EXTMIN\n" + self._pt(10, *self.extmin),
               "9\n$EXTMAX\n" + self._pt(10, *self.extmax),
               "9\n$LIMMIN\n" + self._pt(10, *self.extmin)[:-5],
               "9\n$LIMMAX\n" + self._pt(10, *self.extmax)[:-5],
               f"9\n$LTSCALE\n40\n{self._n(self.k)}\n",
               "9\n$TEXTSTYLE\n7\nSB-QUOTE\n",
               "9\n$CLAYER\n8\n0\n",
               "0\nENDSEC\n"]
        out.append("0\nSECTION\n2\nTABLES\n")
        ltypes = [
            ("CONTINUOUS", "Solid line", []),
            ("TRATTEGGIO", "__ __ __", [3.0, -1.5]),
        ]
        out.append(f"0\nTABLE\n2\nLTYPE\n70\n{len(ltypes)}\n")
        for name, desc, pattern in ltypes:
            out.append(f"0\nLTYPE\n2\n{name}\n70\n0\n3\n{desc}\n72\n65\n"
                       f"73\n{len(pattern)}\n40\n{self._n(sum(abs(p) for p in pattern))}\n")
            for p in pattern:
                out.append(f"49\n{self._n(p)}\n")
        out.append("0\nENDTAB\n")
        out.append(f"0\nTABLE\n2\nLAYER\n70\n{len(LAYERS)}\n")
        for name, (color, ltype) in LAYERS.items():
            out.append(f"0\nLAYER\n2\n{name}\n70\n0\n62\n{color}\n6\n{ltype}\n")
        out.append("0\nENDTAB\n")
        out.append(f"0\nTABLE\n2\nSTYLE\n70\n{len(STYLES)}\n")
        for name, (font, width) in STYLES.items():
            out.append(f"0\nSTYLE\n2\n{name}\n70\n0\n40\n0\n41\n{self._n(width)}\n"
                       f"50\n0\n71\n0\n42\n2.5\n3\n{font}\n4\n\n")
        out.append("0\nENDTAB\n0\nENDSEC\n")
        out.append("0\nSECTION\n2\nBLOCKS\n" + "".join(self.blocks) + "0\nENDSEC\n")
        out.append("0\nSECTION\n2\nENTITIES\n" + "".join(self.entities) + "0\nENDSEC\n")
        out.append("0\nEOF\n")
        return "".join(out)


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

def _fmt(v, nd=2):
    return "" if v is None else f"{v:.{nd}f}"


def _slope_text(slope, unit):
    if slope is None:
        return ""
    if unit == "‰":
        return f"i = {slope * 1000:.2f} ‰"
    return f"i = {slope * 100:.2f} %"


def _pipe_text(seg):
    parts = []
    if seg.diameter:
        parts.append(f"DN {seg.diameter * 1000:.0f}")
    if seg.material:
        parts.append(seg.material.upper())
    return " ".join(parts)


def _text_width(value, h, factor=0.85):
    return len(str(value)) * h * 0.78 * factor


def _auto_datum(nodes, segments):
    lows = [n.z_low for n in nodes if n.z_low is not None]
    lows += [v for s in segments for v in (s.z_up, s.z_dn) if v is not None]
    grounds = [n.ground for n in nodes if n.ground is not None]
    base = min(lows) if lows else (min(grounds) - 3.0 if grounds else 0.0)
    return float(math.floor(base - 1.0))


def _sheet_size(content_w, content_h):
    height = next((h for h in SHEET_HEIGHTS if h >= content_h), None)
    if height is None:
        height = math.ceil(content_h / 10.0) * 10.0
    width = max(420.0, math.ceil(content_w / 210.0) * 210.0)
    return width, float(height)


# --------------------------------------------------------------------------
# Drawing
# --------------------------------------------------------------------------

def _title_block(dxf: _Dxf, opts: ProfileDxfOptions, scale_text):
    """Define the CARTIGLIO block; return (width, height, attribs)."""
    ents: list[str] = []
    # Block geometry is local to the block: scale only, no translation.
    saved = (dxf.ox, dxf.oy, dxf.tx, dxf.ty)
    dxf.ox = dxf.oy = dxf.tx = dxf.ty = 0.0
    L, LT = "SB-CARTIGLIO", "SB-CARTIGLIO-TESTI"
    W = TB_W
    title = {k: str(v) for k, v in (opts.title or {}).items() if v is not None}
    title.setdefault("ELABORATO_1", "PROFILO LONGITUDINALE")
    title.setdefault("DATA", datetime.date.today().strftime("%d/%m/%Y"))
    title.setdefault("REV_N", "0")
    title.setdefault("REV_DESC", "Prima emissione")
    title["SCALA"] = scale_text
    title["FILE"] = opts.file_name
    rows = [  # (key, height)
        ("committente", 20.0), ("opera", 22.0), ("elaborato", 20.0),
        ("info", 12.0), ("progettista", 22.0), ("rev", 24.0), ("code", 8.0),
    ]
    H = sum(h for _k, h in rows)
    attribs = []
    pad = 1.6

    def label(x, y, txt):
        dxf.text(x + pad, y - pad - H_SMALL, txt, H_SMALL, LT, target=ents)

    def attr(x, y, tag, h, halign=0, valign=0, style="SB-QUOTE", prompt=None):
        dxf.attdef(x, y, tag, prompt or tag.replace("_", " ").title(), "", h, LT,
                   halign, valign, style, target=ents)
        attribs.append((x, y, tag, title.get(tag, ""), h, LT, halign, valign, style))

    dxf.rect(0, 0, W, H, L, width=0.5, target=ents)
    y = H
    for key, h in rows:
        y0 = y - h
        dxf.line(0, y0, W, y0, L, target=ents)
        if key == "committente":
            logo_w = 45.0
            dxf.line(logo_w, y0, logo_w, y, L, target=ents)
            dxf.text(logo_w / 2, y0 + h / 2, "LOGO", H_LABEL, LT, 1, 2, target=ents)
            label(logo_w, y, "COMMITTENTE")
            attr(logo_w + pad, y0 + 5.0, "COMMITTENTE", 3.5, style="SB-TITOLO")
        elif key == "opera":
            label(0, y, "OPERA")
            attr(pad, y0 + 11.5, "OPERA_1", 3.0, style="SB-TITOLO")
            attr(pad, y0 + 6.5, "OPERA_2", 3.0, style="SB-TITOLO")
            attr(pad, y0 + 2.0, "LOCALITA", 2.2)
        elif key == "elaborato":
            label(0, y, "ELABORATO")
            attr(W / 2, y0 + 8.5, "ELABORATO_1", 4.5, 1, 0, "SB-TITOLO")
            attr(W / 2, y0 + 3.0, "ELABORATO_2", 2.8, 1, 0)
        elif key == "info":
            cells = (("FASE", "FASE", 55.0), ("SCALA", "SCALA", 55.0),
                     ("DATA", "DATA", 35.0), ("TAVOLA", "TAVOLA", 35.0))
            x = 0.0
            for lab, tag, w in cells:
                if x:
                    dxf.line(x, y0, x, y, L, target=ents)
                label(x, y, lab)
                h_txt = 4.0 if tag == "TAVOLA" else 2.5
                attr(x + w / 2, y0 + 2.2, tag, h_txt, 1, 0,
                     "SB-TITOLO" if tag == "TAVOLA" else "SB-QUOTE")
                x += w
        elif key == "progettista":
            split = 110.0
            dxf.line(split, y0, split, y, L, target=ents)
            label(0, y, "PROGETTISTA")
            attr(pad, y0 + 10.0, "PROGETTISTA_1", 2.8, style="SB-TITOLO")
            attr(pad, y0 + 4.5, "PROGETTISTA_2", 2.2)
            label(split, y, "TIMBRO E FIRMA")
        elif key == "rev":
            cols = (("REV.", 12.0, "REV_N"), ("DATA", 22.0, "REV_DATA"),
                    ("DESCRIZIONE", 71.0, "REV_DESC"), ("REDATTO", 25.0, "REDATTO"),
                    ("CONTROLLATO", 25.0, "CONTROLLATO"), ("APPROVATO", 25.0, "APPROVATO"))
            row_h = h / 4.0
            for k in range(1, 4):
                dxf.line(0, y0 + k * row_h, W, y0 + k * row_h, L, target=ents)
            x = 0.0
            title.setdefault("REV_DATA", title.get("DATA", ""))
            for lab, w, tag in cols:
                if x:
                    dxf.line(x, y0, x, y, L, target=ents)
                dxf.text(x + w / 2, y0 + row_h / 2, lab, H_SMALL, LT, 1, 2, target=ents)
                # Revision 0 sits in the bottom data row, later ones above it.
                attr(x + w / 2, y0 + 1.5 * row_h, tag, 1.8, 1, 2)
                x += w
        elif key == "code":
            split = 90.0
            dxf.line(split, y0, split, y, L, target=ents)
            dxf.text(pad, y0 + h / 2, "CODICE", H_SMALL, LT, 0, 2, target=ents)
            attr(16.0, y0 + h / 2, "CODICE", 2.2, 0, 2)
            dxf.text(split + pad, y0 + h / 2, "FILE", H_SMALL, LT, 0, 2, target=ents)
            attr(split + 10.0, y0 + h / 2, "FILE", 1.6, 0, 2)
        y = y0
    # SCALA / FILE are filled automatically but stay editable attributes.
    dxf.ox, dxf.oy, dxf.tx, dxf.ty = saved
    dxf.block("SB_CARTIGLIO", ents)
    return W, H, attribs


def build_profile_dxf(rows, options: ProfileDxfOptions | None = None):
    """Return the DXF text of the profile sheet for the editor ``rows``."""
    opts = options or ProfileDxfOptions()
    nodes, segments = profile_from_rows(rows)
    if len(nodes) < 2:
        raise ValueError("At least 2 manholes with a chainage are needed for the profile.")
    sh, sv = float(opts.scale_h), float(opts.scale_v)
    datum = opts.datum if opts.datum is not None else _auto_datum(nodes, segments)
    pk0 = nodes[0].pk
    length_mm = (nodes[-1].pk - pk0) * 1000.0 / sh
    table_h = sum(h for _k, _l, h in TABLE_ROWS)

    grounds = [n.ground for n in nodes if n.ground is not None]
    highs = grounds + [n.z_high for n in nodes if n.z_high is not None]
    z_top = max(highs) if highs else datum + 5.0
    prof_h = (z_top - datum) * 1000.0 / sv
    above = 34.0  # node labels + profile title

    tb_h_est = 128.0
    content_w = FRAME_LEFT + 6.0 + HEADER_W + 12.0 + length_mm + 16.0
    if opts.title_block:
        content_w += TB_W + 8.0 + FRAME_OTHER
    else:
        content_w += FRAME_OTHER
    content_h = FRAME_OTHER * 2 + 6.0 + table_h + prof_h + above
    if opts.title_block:
        content_h = max(content_h, tb_h_est + 2 * FRAME_OTHER)
    sheet_w, sheet_h = _sheet_size(content_w, content_h)

    x_head = FRAME_LEFT + 6.0
    x0 = x_head + HEADER_W + 12.0
    y_table_bottom = FRAME_OTHER + 6.0
    y_datum = y_table_bottom + table_h
    # Drawing units are real metres along the profile, as in AutoSEZ: the
    # x coordinate is the chainage, elevations are exaggerated by sh/sv above
    # the datum line (drawn at y = datum), texts and table heights are
    # plotted millimetres times sh/1000.  Plot the sheet at 1:sh.
    dxf = _Dxf(k=sh / 1000.0, ox=x0, oy=y_datum, tx=pk0, ty=datum)
    dxf.extmax = [sheet_w, sheet_h]

    # Frame, fold marks -------------------------------------------------------
    dxf.rect(0, 0, sheet_w, sheet_h, "SB-SQUADRATURA")
    dxf.rect(FRAME_LEFT, FRAME_OTHER, sheet_w - FRAME_OTHER, sheet_h - FRAME_OTHER,
             "SB-SQUADRATURA", width=0.5)
    # Fold marks: A4 width (190 mm of frame) from the title block side.
    x = sheet_w - 210.0
    while x > FRAME_LEFT + 1:
        dxf.line(x, 0, x, 5, "SB-SQUADRATURA")
        dxf.line(x, sheet_h, x, sheet_h - 5, "SB-SQUADRATURA")
        x -= 190.0

    # Geometry helpers -------------------------------------------------------
    x_end = x0 + length_mm + 10.0

    def X(pk):
        return x0 + (pk - pk0) * 1000.0 / sh

    def Y(z):
        return y_datum + (z - datum) * 1000.0 / sv

    # Data table ----------------------------------------------------------------
    dxf.rect(x_head, y_table_bottom, x_end, y_datum, "SB-FINCATURA", width=0.35)
    dxf.line(x_head + HEADER_W, y_table_bottom, x_head + HEADER_W, y_datum, "SB-FINCATURA")
    row_y = {}
    y = y_datum
    for key, labels, h in TABLE_ROWS:
        y0 = y - h
        row_y[key] = (y0, y)
        if y0 > y_table_bottom + 1e-6:
            dxf.line(x_head, y0, x_end, y0, "SB-FINCATURA")
        if len(labels) == 1:
            dxf.text(x_head + 2.0, y0 + h / 2, labels[0], H_LABEL, "SB-LEGENDA", 0, 2,
                     style="SB-LEGENDA")
        else:
            dxf.text(x_head + 2.0, y0 + h / 2 + 1.8, labels[0], H_LABEL, "SB-LEGENDA", 0, 2,
                     style="SB-LEGENDA")
            dxf.text(x_head + 2.0, y0 + h / 2 - 1.8, labels[1], H_LABEL, "SB-LEGENDA", 0, 2,
                     style="SB-LEGENDA")
        y = y0
    unit = "‰" if opts.slope_unit == "‰" else "%"
    # Reference datum marker, AutoSEZ style: value over a small triangle.
    xt = x_head + 22.0
    dxf.polyline([(xt - 1.6, y_datum + 2.8), (xt + 1.6, y_datum + 2.8), (xt, y_datum)],
                 "SB-LEGENDA", closed=True)
    dxf.text(xt, y_datum + 3.6, f"{datum:.2f}", H_LABEL, "SB-LEGENDA", 1, 1, style="SB-LEGENDA")
    dxf.text(x_head + 2.0, y_datum + 1.0, "Q.R. [m s.l.m.]", H_SMALL, "SB-LEGENDA", 0, 1,
             style="SB-LEGENDA")

    def vtext(xn, key, value, layer="SB-QUOTE", right=False):
        # Vertical value written along the node ordinate, AutoSEZ style:
        # left of the line (reads upwards), or right of it for the second
        # value of an invert drop.
        y0, y1 = row_y[key]
        if right:
            dxf.text(xn + 0.5, (y0 + y1) / 2, value, H_VALUE, layer, 1, 3, rot=90.0)
        else:
            dxf.text(xn - 0.5, (y0 + y1) / 2, value, H_VALUE, layer, 1, 1, rot=90.0)

    seg_rows = ("partial", "slope", "pipe")
    for i, n in enumerate(nodes):
        xn = X(n.pk)
        # Node ordinate across the whole table.
        dxf.line(xn, y_table_bottom, xn, y_datum, "SB-FINCATURA")
        vtext(xn, "node", n.name)
        vtext(xn, "progressive", _fmt(n.pk - pk0))
        vtext(xn, "ground", _fmt(n.ground))
        if n.has_drop:
            vtext(xn, "invert", _fmt(n.z_in))
            vtext(xn, "invert", _fmt(n.z_out), "SB-QUOTE-SALTI", right=True)
            if n.ground is not None:
                vtext(xn, "depth", _fmt(n.ground - n.z_in))
                vtext(xn, "depth", _fmt(n.ground - n.z_out), "SB-QUOTE-SALTI", right=True)
        else:
            z = n.z_in if n.z_in is not None else n.z_out
            vtext(xn, "invert", _fmt(z))
            if n.ground is not None and z is not None:
                vtext(xn, "depth", _fmt(n.ground - z))
    # Segment rows: separators at nodes and centred values.
    for s in segments:
        xa, xb = X(nodes[s.a].pk), X(nodes[s.b].pk)
        xm, w = (xa + xb) / 2, xb - xa
        for key, value in (("partial", _fmt(s.length)),
                           ("slope", _slope_text(s.slope, unit)),
                           ("pipe", _pipe_text(s))):
            if not value:
                continue
            y0, y1 = row_y[key]
            h = H_VALUE
            if _text_width(value, h) > w - 1.0:
                h = max(1.2, (w - 1.0) / (len(value) * 0.78 * 0.85))
            dxf.text(xm, (y0 + y1) / 2, value, h, "SB-QUOTE", 1, 2)
        # Slope direction tick in the slope row.
        if s.slope is not None and w > 24.0:
            y0, y1 = row_y["slope"]
            ya, yb = (y1 - 1.5, y0 + 1.5) if s.slope >= 0 else (y0 + 1.5, y1 - 1.5)
            dxf.line(xa + 2.0, ya, xa + 8.0, yb, "SB-QUOTE")
            dxf.line(xb - 8.0, ya, xb - 2.0, yb, "SB-QUOTE")

    # Profile ---------------------------------------------------------------
    gpts = [(X(n.pk), Y(n.ground)) for n in nodes if n.ground is not None]
    dxf.polyline(gpts, "SB-PROFILO-TERRENO", width=0.35)
    # Ground hatch ticks under the ground line.
    for (xa, ya), (xb, yb) in zip(gpts, gpts[1:]):
        seg_len = math.hypot(xb - xa, yb - ya)
        if seg_len <= 0:
            continue
        k = 2.5
        while k < seg_len:
            t = k / seg_len
            px, py = xa + (xb - xa) * t, ya + (yb - ya) * t
            dxf.line(px, py, px - 1.2, py - 1.6, "SB-PROFILO-TERRENO-TRATT")
            k += 3.0

    half_w = max(2.0, opts.manhole_width_m * 1000.0 / sh) / 2.0
    for s in segments:
        if s.z_up is None or s.z_dn is None:
            continue
        xa, xb = X(nodes[s.a].pk) + half_w, X(nodes[s.b].pk) - half_w
        if xb <= xa:
            xa, xb = X(nodes[s.a].pk), X(nodes[s.b].pk)
        za = s.z_up + (s.z_dn - s.z_up) * (xa - X(nodes[s.a].pk)) / max(1e-9, X(nodes[s.b].pk) - X(nodes[s.a].pk))
        zb = s.z_up + (s.z_dn - s.z_up) * (xb - X(nodes[s.a].pk)) / max(1e-9, X(nodes[s.b].pk) - X(nodes[s.a].pk))
        dxf.polyline([(xa, Y(za)), (xb, Y(zb))], "SB-PROFILO-SCORRIMENTO", width=0.5)
        if s.diameter:
            dxf.polyline([(xa, Y(za + s.diameter)), (xb, Y(zb + s.diameter))],
                         "SB-PROFILO-GENERATRICE", width=0.25)
            if opts.water_level_80:
                dxf.line(xa, Y(za + 0.8 * s.diameter), xb, Y(zb + 0.8 * s.diameter),
                         "SB-PROFILO-LIVELLO80")
            # Pipe label along the pipe, above the crown.
            label = _pipe_text(s)
            if label and (xb - xa) > _text_width(label, H_SMALL) + 4:
                ang = math.degrees(math.atan2(Y(zb) - Y(za), xb - xa))
                xm = (xa + xb) / 2
                zm = (za + zb) / 2
                dxf.text(xm, Y(zm) - 1.0, label, H_SMALL, "SB-PROFILO-TESTI", 1, 3, rot=ang)

    for n in nodes:
        xn = X(n.pk)
        z_bot = n.z_low
        if z_bot is not None:
            y_bot = Y(z_bot - 0.20)
            y_top = Y(n.ground) if n.ground is not None else Y(n.z_high) + 5.0
            dxf.rect(xn - half_w, y_bot, xn + half_w, y_top, "SB-POZZETTI", width=0.25)
            dxf.line(xn, y_datum, xn, y_bot, "SB-ORDINATE")
            if n.has_drop:
                dxf.line(xn - half_w, Y(n.z_in), xn + half_w, Y(n.z_in), "SB-SALTI")
                dxf.line(xn - half_w, Y(n.z_out), xn + half_w, Y(n.z_out), "SB-SALTI")
                dxf.text(xn - half_w - 1.0, min(Y(n.z_in), Y(n.z_out)) - 1.0,
                         f"salto {abs(n.z_in - n.z_out):.2f} m", H_SMALL, "SB-SALTI", 2, 3)
        elif n.ground is not None:
            dxf.line(xn, y_datum, xn, Y(n.ground), "SB-ORDINATE")
        # Node label above ground with a short leader.
        yg = Y(n.ground) if n.ground is not None else (Y(n.z_high) if n.z_high is not None else y_datum)
        dxf.line(xn, yg, xn, yg + 6.0, "SB-PROFILO-TESTI")
        dxf.circle(xn, yg + 9.0, 3.0, "SB-PROFILO-TESTI")
        dxf.text(xn, yg + 9.0, n.name, H_NODE if len(n.name) <= 3 else H_SMALL,
                 "SB-PROFILO-TESTI", 1, 2)

    # Elevation ruler -----------------------------------------------------
    xr = x0 - 8.0
    z_r_top = math.ceil(z_top)
    step = 1.0 if (z_r_top - datum) * 1000.0 / sv >= 15 else 0.5
    if (z_r_top - datum) * 1000.0 / sv > 250:
        step = 5.0 if sv >= 200 else 2.0
    dxf.line(xr, Y(datum), xr, Y(z_r_top), "SB-ASTA-QUOTE")
    z = datum
    k = 0
    while z <= z_r_top + 1e-6:
        dxf.line(xr - 1.5, Y(z), xr, Y(z), "SB-ASTA-QUOTE")
        if k:  # the datum value is already written on the datum marker
            dxf.text(xr - 2.5, Y(z), f"{z:.2f}", H_SMALL, "SB-ASTA-QUOTE", 2, 2)
        if k % 2 == 0 and z + step <= z_r_top + 1e-6:
            dxf.solid([(xr, Y(z)), (xr + 1.0, Y(z)), (xr + 1.0, Y(z + step)), (xr, Y(z + step))],
                      "SB-ASTA-QUOTE")
        z += step
        k += 1
    dxf.line(xr + 1.0, Y(datum), xr + 1.0, Y(z_r_top), "SB-ASTA-QUOTE")

    # Profile title -----------------------------------------------------------
    y_title = Y(z_top) + 22.0
    name = (opts.profile_name or "").strip()
    head = "PROFILO LONGITUDINALE" + (f" - {name.upper()}" if name else "")
    scale_text = f"L 1:{sh:.0f} - H 1:{sv:.0f}"
    dxf.text(x0, y_title, head, H_TITLE, "SB-TITOLO", 0, 0, style="SB-TITOLO")
    dxf.text(x0, y_title - 5.0, f"Scala lunghezze 1:{sh:.0f}  -  Scala altezze 1:{sv:.0f}",
             H_SUBTITLE, "SB-TITOLO", 0, 0)
    # Small legend to the right of the title.
    lx = x0 + max(len(head) * H_TITLE * 0.95, 120.0) + 12.0
    legend = (("SB-PROFILO-TERRENO", "Terreno"), ("SB-PROFILO-SCORRIMENTO", "Scorrimento"),
              ("SB-PROFILO-GENERATRICE", "Generatrice superiore"))
    for k, (lay, lab) in enumerate(legend):
        ly = y_title + 3.0 - k * 3.5
        dxf.polyline([(lx, ly), (lx + 10.0, ly)], lay, width=0.35)
        dxf.text(lx + 12.0, ly, lab, H_SMALL, "SB-TITOLO", 0, 2)

    # Title block -------------------------------------------------------------
    if opts.title_block:
        if not opts.title.get("ELABORATO_2") and name:
            opts = ProfileDxfOptions(**{**opts.__dict__, "title": {**opts.title, "ELABORATO_2": name.upper()}})
        w, h, attribs = _title_block(dxf, opts, scale_text)
        dxf.insert("SB_CARTIGLIO", sheet_w - FRAME_OTHER - w, FRAME_OTHER, "SB-CARTIGLIO", attribs)
    return dxf.render()


def write_profile_dxf(path, rows, options: ProfileDxfOptions | None = None):
    """Write the profile sheet to ``path`` (DXF R12, Windows-1252 text)."""
    data = build_profile_dxf(rows, options)
    with open(path, "w", encoding="cp1252", errors="replace", newline="\r\n") as f:
        f.write(data)
    return path

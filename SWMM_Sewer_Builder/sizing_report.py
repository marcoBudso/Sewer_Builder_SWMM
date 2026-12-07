"""PDF reports of the sizings: overflow weir, storage verification, conduit and
pump optimization, coordinated sizing.

Every report is built from the manifest that the sizing archives in its
folder, so it can be exported again at any time. The page is an HTML
QTextDocument printed with QPdfWriter (no extra Python packages); the charts
are the plugin's own chart widgets painted into images. Reports can be written
in English or Italian.
"""
import datetime
import html
import math
import re
from pathlib import Path

from qgis.PyQt.QtCore import QMarginsF, QSizeF, QUrl, Qt, QPointF, QRectF
from qgis.PyQt.QtGui import (
    QColor, QFont, QImage, QPageLayout, QPageSize, QPainter, QPalette, QPdfWriter, QPen, QPolygonF,
    QTextDocument,
)

from .scenarios import read_manifest

LANGUAGES = (("en", "English"), ("it", "Italiano"))

# Manifest of each kind of sizing, in its archive folder.
MANIFESTS = {
    "weir": "weir_sizing.json",
    "storage": "verification.json",
    "optimization": "optimization.json",
    "coordinated": "coordinated_sizing.json",
}

CSS = """
body { font-family: 'DejaVu Sans', Arial, sans-serif; font-size: 9pt; color: #1d2733; }
h1 { font-size: 17pt; color: #0f3d63; margin-bottom: 2px; }
h2 { font-size: 12pt; color: #0f3d63; margin-top: 16px; margin-bottom: 4px; }
h3 { font-size: 10pt; color: #1d2733; margin-top: 10px; margin-bottom: 3px; }
p { margin-top: 3px; margin-bottom: 5px; }
.sub { color: #5b6773; font-size: 8pt; }
.lead { background-color: #eef4f9; }
.warn { color: #9a3412; }
.ok { color: #166534; }
.small { font-size: 7.5pt; color: #5b6773; }
table.grid { border-collapse: collapse; }
table.grid th { background-color: #dfe8f0; font-weight: bold; text-align: left; }
table.grid td.num { text-align: right; }
table.grid tr.hl td { font-weight: bold; background-color: #fbf1d9; }
"""


def plugin_version():
    try:
        text = (Path(__file__).parent / "metadata.txt").read_text(encoding="utf-8")
        match = re.search(r"^version\s*=\s*(\S+)", text, re.M)
        return match.group(1) if match else ""
    except OSError:
        return ""


def detect_kind(folder):
    """Kind of sizing archived in a folder, or None."""
    for kind, name in MANIFESTS.items():
        if (Path(folder) / name).is_file():
            return kind
    return None


def default_file_name(kind, record, lang="en"):
    names = {"weir": ("weir_sizing", "dimensionamento_sfioro"),
             "storage": ("storage_sizing", "dimensionamento_invaso"),
             "optimization": ("conduit_pump_sizing", "dimensionamento_condotte_pompe"),
             "coordinated": ("coordinated_sizing", "dimensionamento_coordinato")}[kind]
    base = names[1 if lang == "it" else 0]
    name = re.sub(r"[^\w\-]+", "_", str(record.get("name") or "")).strip("_")
    return "report_{}{}.pdf".format(base, "_" + name if name else "")


# Warnings written by the sizings (in English) and their Italian text.
WARNINGS_IT = (
    (r"At the design head the downstream conduit runs full \((.+?) m above the invert\): the flow downstream is "
     r"limited by its capacity, (.+?) L/s\.",
     "Con il carico di progetto la condotta di valle va in pressione ({} m dal fondo): la portata verso valle è "
     "limitata dalla sua capacità, {} L/s."),
    (r"The design inflow does not raise the level to the design head: the length is sized on Qp − Qatt\.",
     "La portata di progetto non porta il livello al carico di progetto: la lunghezza è dimensionata su Qp − Qatt."),
    (r"The crest is (.+?) m long: allow a larger head on the crest, or a larger downstream flow, to shorten it\.",
     "La soglia è lunga {} m: per accorciarla ammettere un carico maggiore o una portata a valle maggiore."),
    (r"Crest \+ design head \((.+?) m\) is above the manhole depth \((.+?) m\): the node floods before the weir "
     r"reaches its design flow\.",
     "Soglia + carico di progetto ({} m) supera la profondità del pozzetto ({} m): il nodo esonda prima che lo "
     "sfioro arrivi alla portata di progetto."),
    (r"The crest \((.+?) m\) is below the highest water level of storage (.+?) \((.+?) m\): once the storage level "
     r"reaches the crest the weir spills and the storage cannot fill above (.+?) m \((.+?) m of its (.+?) m depth\)\.",
     "La soglia (quota {} m) è sotto il livello massimo dell'invaso {} ({} m): quando l'invaso raggiunge la soglia "
     "lo sfioro sfiora e l'invaso non si riempie oltre {} m ({} m dei suoi {} m di profondità)."),
    (r"Activation held down by backwater from downstream\.",
     "Attivazione anticipata dal rigurgito da valle."),
    (r"Weir (.+?): activation (.+?) L/s instead of Qatt (.+?) L/s with the Chicago storm\.",
     "Sfioro {}: attivazione a {} L/s invece di Qatt {} L/s con la pioggia Chicago."),
    (r"Orifice (.+?) at storage (.+?): (.+?) L/s above its limit (.+?) L/s\.",
     "Bocca tarata {} dell'invaso {}: {} L/s oltre il limite di {} L/s."),
    (r"Orifice (.+?): (.+?) L/s above its limit (.+?) L/s\.",
     "Bocca tarata {}: {} L/s oltre il limite di {} L/s."),
    (r"Pump station (.+?): (.+?) start-ups per hour \(limit (.+?)\)\.",
     "Sollevamento {}: {} avviamenti orari (limite {})."),
    (r"Chicago storm: flooding (.+?) m³ at (.+?)\.", "Pioggia Chicago: esondazione di {} m³ in {}."),
    (r"Storage (.+?) floods (.+?) m³\.", "L'invaso {} esonda {} m³."),
    (r"Storage (.+?) reaches (.+?) m, above the crest of weir (.+?) \((.+?) m\): the storage pushes water back to "
     r"the weir\.",
     "L'invaso {} arriva a quota {} m, sopra la soglia dello sfioro {} ({} m): l'invaso rigurgita verso lo sfioro."),
    (r"Storage (.+?): volume not converged\.", "Invaso {}: volume non arrivato a convergenza."),
    (r"Storage (.+?): the critical duration is the longest one tested \((.+?)\): add longer durations to be sure "
     r"it is the real maximum\.",
     "Invaso {}: la durata critica è la più lunga provata ({}): aggiungere durate più lunghe per essere certi del "
     "massimo."),
    (r"Storage (.+?): the critical duration is the shortest one tested \((.+?)\): add shorter durations to be sure "
     r"it is the real maximum\.",
     "Invaso {}: la durata critica è la più breve provata ({}): aggiungere durate più brevi per essere certi del "
     "massimo."),
    (r"Conduits above the (.+?) % filling limit with the Chicago storm: (.+?)\.",
     "Condotte oltre il riempimento limite del {} % con la pioggia Chicago: {}."),
    (r"Conduits already at the largest diameter of the catalogue \((.+?) m\): (.+?)\.",
     "Condotte già al diametro più grande del catalogo ({} m): {}."),
    (r"Conduits not sized in the last pass: (.+)", "Condotte non dimensionate nell'ultima passata: {}"),
    (r"Weir (.+?): crest and length not converged\.", "Sfioro {}: soglia e lunghezza non arrivate a convergenza."),
    (r"The sizes still changed in the last pass \((.*?)\): run again or allow more passes\.",
     "Le dimensioni sono cambiate ancora nell'ultima passata ({}): ripetere o ammettere più passate."),
)


# Words of the optimizer's search history (actions and reasons) in Italian.
TRIAL_IT = (
    ("Minimum capacity: ", "Portata minima: "), ("Minimum pump capacity", "Portata minima della pompa"),
    ("Enlarge: ", "Ingrandimento: "), ("Reduce: ", "Riduzione: "),
    ("More pumped flow overloads the network downstream of ", "Più portata sollevata sovraccarica la rete a valle di "),
    ("Improves the best configuration so far", "Migliora la configurazione migliore finora"),
    ("Not better than the best configuration; search continues from it",
     "Non migliore della configurazione migliore; la ricerca prosegue da questa"),
    ("Smaller, result not worse", "Più piccola, risultato non peggiore"),
    ("Reduction would worsen the result", "La riduzione peggiorerebbe il risultato"),
    ("Fewer start-ups per hour", "Meno avviamenti orari"), ("Start-ups not reduced", "Avviamenti non ridotti"),
    ("Would worsen the hydraulic result", "Peggiorerebbe il risultato idraulico"),
    ("Final solution selected", "Soluzione finale scelta"),
    ("Routing continuity error above the limit", "Errore di continuità oltre il limite"),
    ("QMAX_LPS flow limit exceeded", "Limite di portata QMAX_LPS superato"),
    ("Start-ups ", "Avviamenti "), ("station ", "stazione "), ("start/stop", "avvio/arresto"),
    ("wet well", "pozzo"), ("as entered", "come inserita"), ("pump ", "pompa "),
)


def _decimal_comma(text):
    return re.sub(r"(?<=\d)\.(?=\d)", ",", text)


# --------------------------------------------------------------- document --

class Report:
    """HTML report under construction: text, tables and chart images."""

    def __init__(self, lang="en"):
        self.lang = lang if lang in dict(LANGUAGES) else "en"
        self.parts = []
        self.images = []
        self.title = ""

    # text helpers
    def t(self, en, it):
        return it if self.lang == "it" else en

    def n(self, value, decimals=1, unit=""):
        """Number with thousands separators in the report language."""
        if value is None or (isinstance(value, float) and not math.isfinite(value)):
            return "-"
        try:
            text = "{:,.{}f}".format(float(value), decimals)
        except (TypeError, ValueError):
            return html.escape(str(value))
        if self.lang == "it":
            text = text.replace(",", "\0").replace(".", ",").replace("\0", ".")
        return text + (" " + unit if unit else "")

    def date(self, stamp):
        """Date of a 'YYYY-mm-dd_HHMMSS(.ffffff)' manifest stamp."""
        try:
            moment = datetime.datetime.strptime(str(stamp)[:17], "%Y-%m-%d_%H%M%S")
        except (TypeError, ValueError):
            moment = datetime.datetime.now()
        return moment.strftime("%d/%m/%Y %H:%M")

    def warning(self, text):
        """A warning of a sizing in the report language (escaped)."""
        text = str(text)
        if self.lang == "it":
            for pattern, template in WARNINGS_IT:
                match = re.fullmatch(pattern, text.strip())
                if match:
                    text = template.format(*(_decimal_comma(g) for g in match.groups()))
                    break
        return html.escape(text)

    def dur(self, minutes):
        """Storm duration in hours ('0.25' or '0,25')."""
        from .storage_verification import hours
        text = hours(minutes)
        return _decimal_comma(text) if self.lang == "it" else text

    def dur_label(self, minutes):
        return self.dur(minutes) + " h"

    def trial_text(self, text):
        text = str(text or "")
        if self.lang == "it":
            for en, it in TRIAL_IT:
                text = text.replace(en, it)
            text = _decimal_comma(text)
        return html.escape(text)

    @staticmethod
    def esc(text):
        return html.escape(str(text))

    # blocks
    def header(self, title, subtitle):
        self.title = title
        self.parts.append("<h1>{}</h1><p class='sub'>{}</p>".format(self.esc(title), subtitle))

    def h2(self, text):
        self.parts.append("<h2>{}</h2>".format(self.esc(text)))

    def h3(self, text):
        self.parts.append("<h3>{}</h3>".format(self.esc(text)))

    def p(self, text, css=None):
        self.parts.append("<p{}>{}</p>".format(" class='{}'".format(css) if css else "", text))

    def lead(self, text):
        self.parts.append("<table width='100%' cellpadding='7' class='lead'><tr><td>{}</td></tr></table>".format(text))

    def bullets(self, items, css=None):
        if items:
            self.parts.append("<ul{}>{}</ul>".format(
                " class='{}'".format(css) if css else "", "".join("<li>{}</li>".format(i) for i in items)))

    def steps(self, items):
        self.parts.append("<ol>{}</ol>".format("".join("<li>{}</li>".format(i) for i in items)))

    def kv(self, rows):
        """Two-column table: quantity, value."""
        rows = [r for r in rows if r is not None]
        self.parts.append(
            "<table class='grid' border='1' cellspacing='0' cellpadding='4' width='100%'>"
            "<tr><th width='42%'>{}</th><th>{}</th></tr>{}</table>".format(
                self.t("Quantity", "Grandezza"), self.t("Value", "Valore"),
                "".join("<tr><td>{}</td><td>{}</td></tr>".format(k, v) for k, v in rows)))

    def table(self, headers, rows, numeric=(), highlight=(), widths=None):
        """Table with a header row. numeric: indexes of right-aligned columns;
        highlight: indexes of rows in bold."""
        head = "".join("<th{}>{}</th>".format(
            " width='{}'".format(widths[i]) if widths and widths[i] else "", h) for i, h in enumerate(headers))
        body = []
        for r, row in enumerate(rows):
            cells = "".join("<td{}>{}</td>".format(" class='num'" if c in numeric else "", v)
                            for c, v in enumerate(row))
            body.append("<tr{}>{}</tr>".format(" class='hl'" if r in highlight else "", cells))
        self.parts.append("<table class='grid' border='1' cellspacing='0' cellpadding='3' width='100%'>"
                          "<tr>{}</tr>{}</table>".format(head, "".join(body)))

    def image(self, image, caption=None, width_pct=100):
        if image is None or image.isNull():
            return
        self.images.append(image)
        name = "chart{}".format(len(self.images))
        # Width in page pixels, set when the page size is known (see write_pdf).
        self.parts.append("<p align='center'><img src='{}' width='@W{}@'/></p>".format(name, width_pct))
        if caption:
            self.parts.append("<p class='small' align='center'>{}</p>".format(caption))

    def html(self, page_width_px):
        body = "".join(self.parts)
        body = re.sub(r"@W(\d+)@", lambda m: str(int(page_width_px * int(m.group(1)) / 100.0)), body)
        return "<html><head><meta charset='utf-8'><title>{}</title></head><body>{}</body></html>".format(
            self.esc(self.title), body)

    def write_pdf(self, path):
        writer = QPdfWriter(str(path))
        writer.setResolution(150)
        writer.setTitle(self.title)
        writer.setCreator("SWMM Sewer Builder {}".format(plugin_version()))
        writer.setPageLayout(QPageLayout(QPageSize(QPageSize.A4), QPageLayout.Portrait,
                                         QMarginsF(15, 14, 15, 16), QPageLayout.Millimeter))
        document = QTextDocument()
        document.setDefaultStyleSheet(CSS)
        font = QFont("DejaVu Sans")
        font.setPointSizeF(9)
        document.setDefaultFont(font)
        # Lay the page out at 96 px per inch and let print_() scale it to the
        # writer; the page width in those pixels sizes the charts.
        rect = writer.pageLayout().paintRect(QPageLayout.Inch)
        width = rect.width() * 96.0
        for index, image in enumerate(self.images, 1):
            document.addResource(QTextDocument.ImageResource, QUrl("chart{}".format(index)), image)
        document.setHtml(self.html(width - 12))
        document.setPageSize(QSizeF(width, rect.height() * 96.0))
        _print_with_footer(document, writer, self.title)
        return str(path)


def _print_with_footer(document, writer, title):
    """Print the paginated document, one page at a time, with a footer."""
    painter = QPainter(writer)
    page = document.pageSize()
    scale = writer.width() / page.width()
    footer_font = QFont("DejaVu Sans")
    footer_font.setPointSizeF(7)
    count = document.pageCount()
    for number in range(count):
        if number:
            writer.newPage()
        painter.save()
        painter.scale(scale, scale)
        painter.translate(0, -number * page.height())
        clip = QRectF(0, number * page.height(), page.width(), page.height())
        painter.setClipRect(clip)
        document.drawContents(painter, clip)
        painter.restore()
        painter.setFont(footer_font)
        painter.setPen(QColor(110, 120, 130))
        y = writer.height() + int(4 * writer.resolution() / 25.4)
        box = QRectF(0, y, writer.width(), int(6 * writer.resolution() / 25.4))
        painter.drawText(box, Qt.AlignLeft | Qt.AlignVCenter, "SWMM Sewer Builder · " + title)
        painter.drawText(box, Qt.AlignRight | Qt.AlignVCenter, "{} / {}".format(number + 1, count))
    painter.end()


# ------------------------------------------------------------------ charts --

def light_palette(widget):
    palette = QPalette()
    for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
        palette.setColor(group, QPalette.Base, QColor(255, 255, 255))
        palette.setColor(group, QPalette.Window, QColor(255, 255, 255))
        palette.setColor(group, QPalette.Text, QColor(30, 36, 44))
        palette.setColor(group, QPalette.WindowText, QColor(30, 36, 44))
    widget.setPalette(palette)


def render_widget(widget, width=900, height=380, scale=2):
    """Paint a chart widget into a white image (scale x for a sharp PDF)."""
    light_palette(widget)
    font = QFont("DejaVu Sans")
    font.setPixelSize(13)
    widget.setFont(font)
    widget.setAttribute(Qt.WA_DontShowOnScreen, True)
    widget.resize(width, height)
    image = QImage(width * scale, height * scale, QImage.Format_ARGB32)
    image.setDevicePixelRatio(scale)
    image.fill(QColor(255, 255, 255))
    painter = QPainter(image)
    widget.render(painter)
    painter.end()
    return image


def line_chart(series, x_label, y_label, title="", width=760, height=330, scale=2, markers=True,
               x_ticks_labels=None, hlines=()):
    """Simple line chart. series: [(label, QColor, [(x, y)], dashed)];
    hlines: [(label, QColor, y)]."""
    image = QImage(width * scale, height * scale, QImage.Format_ARGB32)
    image.setDevicePixelRatio(scale)
    image.fill(QColor(255, 255, 255))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    font = QFont("DejaVu Sans")
    font.setPixelSize(13)
    painter.setFont(font)
    xs = [x for _l, _c, pts, _d in series for x, _y in pts]
    ys = [y for _l, _c, pts, _d in series for _x, y in pts if y is not None] + [y for _l, _c, y in hlines]
    if not xs or not ys:
        painter.drawText(QRectF(0, 0, width, height), Qt.AlignCenter, "-")
        painter.end()
        return image

    def ticks(low, high, count):
        if high <= low:
            high = low + 1.0
        raw = (high - low) / count
        base = 10 ** math.floor(math.log10(raw))
        step = next(base * f for f in (1, 2, 2.5, 5, 10) if base * f >= raw)
        return [round(i * step, 10) for i in range(math.floor(low / step), math.ceil(high / step) + 1)]

    y_ticks = ticks(min(0.0, min(ys)), max(ys) * 1.05 if max(ys) > 0 else 1.0, 5)
    x_ticks = ticks(min(xs), max(xs), 6) if x_ticks_labels is None else sorted(x_ticks_labels)
    left, right, top = 70, 20, 30 if title else 14
    legend_rows = len(series) + len(hlines)
    bottom = 46 + 16 * ((legend_rows + 1) // 2)
    plot = QRectF(left, top, width - left - right, height - top - bottom)
    x0, x1 = x_ticks[0], x_ticks[-1] if x_ticks[-1] > x_ticks[0] else x_ticks[0] + 1
    y0, y1 = y_ticks[0], y_ticks[-1]

    def pos(x, y):
        return QPointF(plot.left() + (x - x0) / (x1 - x0) * plot.width(),
                       plot.bottom() - (y - y0) / (y1 - y0) * plot.height())

    ink = QColor(40, 46, 54)
    grid = QColor(225, 229, 234)
    if title:
        painter.setPen(ink)
        painter.drawText(QRectF(0, 4, width, 20), Qt.AlignCenter, title)
    for tick in y_ticks:
        y = pos(x0, tick).y()
        painter.setPen(grid)
        painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        painter.setPen(ink)
        painter.drawText(QRectF(0, y - 8, left - 8, 16), Qt.AlignRight | Qt.AlignVCenter, "{:g}".format(tick))
    for tick in x_ticks:
        x = pos(tick, y0).x()
        painter.setPen(grid)
        painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.setPen(ink)
        painter.drawText(QRectF(x - 30, plot.bottom() + 3, 60, 16), Qt.AlignCenter, "{:g}".format(tick))
    painter.setPen(QPen(ink, 1))
    painter.drawRect(plot)
    painter.drawText(QRectF(plot.left(), plot.bottom() + 20, plot.width(), 16), Qt.AlignCenter, x_label)
    painter.save()
    painter.translate(14, plot.center().y())
    painter.rotate(-90)
    painter.drawText(QRectF(-plot.height() / 2, -8, plot.height(), 16), Qt.AlignCenter, y_label)
    painter.restore()
    painter.save()
    painter.setClipRect(plot.adjusted(-5, -5, 5, 5))
    for label, color, y in hlines:
        painter.setPen(QPen(color, 1.6, Qt.DashLine))
        painter.drawLine(pos(x0, y), pos(x1, y))
    for label, color, points, dashed in series:
        points = [(x, y) for x, y in points if y is not None]
        painter.setPen(QPen(color, 2.2, Qt.DashLine if dashed else Qt.SolidLine))
        painter.setBrush(Qt.NoBrush)
        painter.drawPolyline(QPolygonF([pos(x, y) for x, y in points]))
        if markers:
            painter.setBrush(color)
            for x, y in points:
                painter.drawEllipse(pos(x, y), 3.2, 3.2)
    painter.restore()
    entries = [(label, color, dashed) for label, color, _p, dashed in series] + \
        [(label, color, True) for label, color, _y in hlines]
    for index, (label, color, dashed) in enumerate(entries):
        col, row = index % 2, index // 2
        x = plot.left() + col * plot.width() / 2
        y = plot.bottom() + 44 + row * 16
        painter.setPen(QPen(color, 2.2, Qt.DashLine if dashed else Qt.SolidLine))
        painter.drawLine(QPointF(x, y), QPointF(x + 22, y))
        painter.setPen(ink)
        painter.drawText(QRectF(x + 28, y - 8, plot.width() / 2 - 32, 16), Qt.AlignVCenter, label)
    painter.end()
    return image


BLUE, RED, GREEN, GREY, PURPLE = (QColor("#176399"), QColor("#b52742"), QColor("#5b6500"),
                                  QColor("#7a828c"), QColor("#804aa0"))


# ----------------------------------------------------------- model context --

def _rain_name(index):
    return {0: "Rectangular", 1: "Chicago"}.get(index, "-")


def simulation_settings(folder):
    """settings of the simulation.json in a folder, or {}."""
    try:
        return read_manifest(Path(folder) / "simulation.json").get("settings") or {}
    except (OSError, ValueError, TypeError):
        return {}


def inp_overview(inp_path):
    """Counts and totals of a SWMM input file, for the model section."""
    from .optimizer import InpDocument

    if not inp_path or not Path(inp_path).is_file():
        return None
    doc = InpDocument.read(str(inp_path))

    def count(section):
        return sum(1 for _ in doc.rows(section))

    area = imperv = 0.0
    for _i, t, _c in doc.rows("SUBCATCHMENTS"):
        try:
            area += float(t[3])
            imperv += float(t[3]) * float(t[4])
        except (IndexError, ValueError):
            pass
    length = 0.0
    for _i, t, _c in doc.rows("CONDUITS"):
        try:
            length += float(t[3])
        except (IndexError, ValueError):
            pass
    rain = {}
    for _i, t, _c in doc.rows("TIMESERIES"):
        if len(t) >= 3:
            try:
                rain.setdefault(t[0], []).append(float(t[-1]))
            except ValueError:
                pass
    interval = None
    for _i, t, _c in doc.rows("RAINGAGES"):
        if len(t) >= 3:
            try:
                h, m = (t[2].split(":") + ["0"])[:2]
                interval = float(h) * 60 + float(m)
            except ValueError:
                interval = None
            break
    storm = None
    if rain:
        values = next(iter(rain.values()))
        if interval:
            storm = {"peak_mm_h": max(values), "depth_mm": sum(values) * interval / 60.0,
                     "duration_min": sum(1 for v in values if v > 0) * interval, "step_min": interval}
    return {"junctions": count("JUNCTIONS"), "storages": count("STORAGE"), "outfalls": count("OUTFALLS"),
            "conduits": count("CONDUITS"), "weirs": count("WEIRS"), "orifices": count("ORIFICES"),
            "pumps": count("PUMPS"), "subcatchments": count("SUBCATCHMENTS"), "area_ha": area,
            "imperv_pct": imperv / area if area else None, "length_m": length, "storm": storm}


def model_section(report, inp_path, settings, storm_text=None):
    r = report
    overview = inp_overview(inp_path)
    r.h2(r.t("Model and design storm", "Modello e pioggia di progetto"))
    rows = []
    if overview:
        rows += [
            (r.t("Nodes", "Nodi"), r.t("junctions {} · storages {} · outfalls {}", "pozzetti {} · invasi {} · scarichi {}")
             .format(overview["junctions"], overview["storages"], overview["outfalls"])),
            (r.t("Links", "Collegamenti"),
             r.t("conduits {} ({} m) · weirs {} · orifices {} · pumps {}",
                 "condotte {} ({} m) · sfiori {} · bocche tarate {} · pompe {}").format(
                 overview["conduits"], r.n(overview["length_m"], 0), overview["weirs"], overview["orifices"],
                 overview["pumps"])),
            (r.t("Subcatchments", "Sottobacini"),
             r.t("{} · {} · impervious {}", "{} · {} · impermeabili {}").format(
                 overview["subcatchments"], r.n(overview["area_ha"], 2, "ha"), r.n(overview["imperv_pct"], 0, "%"))),
        ]
    if settings:
        rows.append((r.t("IDF curve", "Curva di possibilità pluviometrica"),
                     "h = {}·D<sup>{}</sup> (D {}, h mm)".format(
                         r.n(settings.get("spn_ch_a"), 2), r.n(settings.get("spn_ch_n"), 3),
                         r.t("in hours", "in ore"))))
    if storm_text:
        rows.append((r.t("Storm", "Pioggia"), storm_text))
    elif settings:
        kind = _rain_name(settings.get("cmb_rain_type"))
        text = "{} {} min".format(kind if r.lang == "en" else {"Rectangular": "Rettangolare"}.get(kind, kind),
                                  r.n(settings.get("spn_duration"), 0))
        if kind == "Chicago":
            text += r.t(", peak position r = {}", ", posizione del picco r = {}").format(r.n(settings.get("spn_ch_r"), 2))
        storm = (overview or {}).get("storm")
        if storm:
            text += r.t(" · {} in total, peak {} (step {} min)", " · {} in totale, picco {} (passo {} min)").format(
                r.n(storm["depth_mm"], 1, "mm"), r.n(storm["peak_mm_h"], 1, "mm/h"), r.n(storm["step_min"], 0))
        rows.append((r.t("Storm", "Pioggia"), text))
    if settings:
        rows.append((r.t("Simulation", "Simulazione"),
                     r.t("{} h after the end of the rain; outfall {} {}",
                         "{} h dopo la fine della pioggia; scarico {} {}").format(
                         r.n(settings.get("spn_post_rain_hours"), 1), r.esc(settings.get("outfall") or ""),
                         r.esc(settings.get("stage_mode") or ""))))
    if rows:
        r.kv(rows)
    else:
        r.p(r.t("Model data are not available (simulation files moved or deleted).",
                "Dati del modello non disponibili (file della simulazione spostati o cancellati)."), "small")


def files_section(report, folder, extra=()):
    r = report
    r.h2(r.t("Files", "File"))
    items = ["{}: {}".format(r.t("Sizing folder", "Cartella del dimensionamento"), r.esc(folder))]
    items += ["{}: {}".format(k, r.esc(v)) for k, v in extra if v]
    r.bullets(items)
    r.p(r.t("Report generated by SWMM Sewer Builder {} on {}. The results come from EPA SWMM 5 simulations of "
            "the model described above; the designer remains responsible for checking them.",
            "Report generato da SWMM Sewer Builder {} il {}. I risultati derivano da simulazioni EPA SWMM 5 del "
            "modello descritto sopra; la verifica resta a cura del progettista.").format(
        plugin_version(), datetime.datetime.now().strftime("%d/%m/%Y %H:%M")), "small")


def _subtitle(r, record, what):
    return "SWMM Sewer Builder {} · {} · «{}» · {}".format(
        plugin_version(), what, r.esc(record.get("name", "")), r.date(record.get("completed_at")))


# ------------------------------------------------------------- weir report --

def build_weir(record, folder, lang="en"):
    from .weir_view import WeirHydrograph

    r = Report(lang)
    design, final, params = record["design"], record["final"], record["params"]
    result = record.get("result") or {}
    lateral = design.get("kind") == "lateral"
    r.header(r.t("Overflow weir sizing · {}", "Dimensionamento dello sfioro · {}").format(record["weir"]),
             _subtitle(r, record, r.t("sizing from the activation flow", "dimensionamento dalla portata di attivazione")))
    activation = result.get("activation_lps")
    summary = r.t(
        "<b>In short.</b> The {} weir {} at node {} has its crest <b>{} above the invert</b> (elevation {}) and is "
        "<b>{} long</b>, so that {} go on downstream before it spills.",
        "<b>In sintesi.</b> Lo sfioro {} {} al nodo {} ha la soglia <b>a {} dal fondo</b> (quota {}) ed è "
        "<b>lungo {}</b>, in modo che a valle proseguano {} prima che sfiori.").format(
        r.t("lateral" if lateral else "frontal", "laterale" if lateral else "frontale"), r.esc(record["weir"]),
        r.esc(record["node"]), r.n(final["crest_m"], 3, "m"), r.n(final["crest_elevation"], 2, "m"),
        r.n(final["length_m"], 2, "m"), r.n(params["q_att_lps"], 1, "L/s"))
    if result:
        summary += " " + r.t(
            "The SWMM check gives an activation flow of {} and a maximum head of {}; the verification {}.",
            "La verifica SWMM dà una portata di attivazione di {} e un carico massimo di {}; la verifica {}.").format(
            r.t("never reached", "mai raggiunta") if activation is None else r.n(activation, 1, "L/s"),
            r.n(result.get("max_head_m"), 3, "m"),
            r.t("converged" if record.get("converged") else "did NOT converge",
                "è arrivata a convergenza" if record.get("converged") else "NON è arrivata a convergenza"))
    r.lead(summary)

    r.h2(r.t("Method", "Metodo"))
    r.steps([
        r.t("The crest is set at the uniform-flow depth (Manning) of the downstream conduit {} carrying Qatt: below "
            "that level the whole flow goes on downstream.",
            "La soglia è posta al tirante di moto uniforme (Manning) della condotta di valle {} con Qatt: sotto "
            "quel livello tutta la portata prosegue verso valle.").format(r.esc(record["pipe"]["id"])),
        r.t("Flow to spill Qs = Qp − Qdown, with Qdown the flow of the downstream conduit at the level crest + head.",
            "Portata da sfiorare Qs = Qp − Qvalle, con Qvalle la portata della condotta di valle al livello soglia + carico."),
        r.t("Length: lateral weir with De Marchi's method (constant specific energy along the weir, numerical "
            "integration), SWMM SIDEFLOW with the equivalent coefficient."
            if lateral else
            "Length: frontal weir Qs = Cd·L·√(2g)·h<sup>1.5</sup>, SWMM TRANSVERSE with Cw = Cd·√(2g).",
            "Lunghezza: soglia laterale con il metodo di De Marchi (energia specifica costante lungo la soglia, "
            "integrazione numerica), SWMM SIDEFLOW con il coefficiente equivalente."
            if lateral else
            "Lunghezza: soglia frontale Qs = Cd·L·√(2g)·h<sup>1,5</sup>, SWMM TRANSVERSE con Cw = Cd·√(2g)."),
        r.t("SWMM check with the design storm: activation flow (downstream flow when the level reaches the crest), "
            "maximum head, spilled volume. Crest and length are corrected until both are within 5 %.",
            "Verifica SWMM con la pioggia di progetto: portata di attivazione (portata a valle quando il livello "
            "raggiunge la soglia), carico massimo, volume sfiorato. Soglia e lunghezza vengono corrette finché "
            "entrambi sono entro il 5 %."),
    ])
    simulation = record.get("simulation")
    inp = None
    if simulation:
        manifest = simulation_settings(simulation)
        try:
            inp = Path(simulation) / read_manifest(Path(simulation) / "simulation.json")["inp"]
        except (OSError, ValueError, KeyError, TypeError):
            inp = None
    else:
        manifest = {}
    model_section(r, inp, manifest)

    r.h2(r.t("Input data", "Dati di progetto"))
    pipe = record["pipe"]
    r.kv([
        (r.t("Weir / node", "Sfioro / nodo"), "{} · {} {}".format(r.esc(record["weir"]), r.t("node", "nodo"), r.esc(record["node"]))),
        (r.t("Downstream conduit", "Condotta di valle"), "{} · {} {} · {} {} %".format(
            r.esc(pipe.get("id")), r.esc(pipe.get("shape", "")), r.n(pipe.get("geom1"), 3, "m"),
            r.t("slope", "pendenza"), r.n(100.0 * (pipe.get("slope") or 0.0), 2))),
        (r.t("Weir type", "Tipo di soglia"), r.t("lateral (De Marchi)" if lateral else "frontal (transverse)",
                                                "laterale (De Marchi)" if lateral else "frontale (trasversale)")),
        (r.t("Activation flow Qatt", "Portata di attivazione Qatt"), r.n(params["q_att_lps"], 1, "L/s")),
        (r.t("Design inflow Qp", "Portata di progetto Qp"), r.n(design["q_design_lps"], 1, "L/s") + (
            r.t(" (from SWMM)", " (da SWMM)") if params.get("q_design_lps", 0) <= 0 else "")),
        (r.t("Allowed head on the crest", "Carico ammesso sulla soglia"), r.n(params["max_head_m"], 3, "m")),
        (r.t("Largest downstream flow", "Portata massima a valle"),
         r.n(params["q_down_max_lps"], 1, "L/s") if params.get("q_down_max_lps") else r.t("no limit", "nessun limite")),
        (r.t("Discharge coefficient Cd", "Coefficiente di efflusso Cd"), r.n(design["cd"], 3)),
        (r.t("Channel width (lateral)", "Larghezza del canale (laterale)"), r.n(design.get("channel_width_m"), 3, "m"))
        if lateral else None,
    ])

    r.h2(r.t("Result", "Risultato"))
    rows = [
        (r.t("Crest computed (uniform flow at Qatt)", "Soglia calcolata (moto uniforme con Qatt)"),
         r.n(design["crest_m"], 3, "m") + r.t(" above the invert", " dal fondo")),
        (r.t("Crest after the SWMM check", "Soglia dopo la verifica SWMM"),
         "<b>{}</b>{} · {} {}".format(r.n(final["crest_m"], 3, "m"), r.t(" above the invert", " dal fondo"),
                                      r.t("elevation", "quota"), r.n(final["crest_elevation"], 2, "m"))),
        (r.t("Design head", "Carico di progetto"), r.n(design["head_m"], 3, "m")),
        (r.t("Flow to spill Qs", "Portata da sfiorare Qs"), r.n(design.get("spill_lps"), 1, "L/s")),
        (r.t("Crest length", "Lunghezza della soglia"), "<b>{}</b> ({} {})".format(
            r.n(final["length_m"], 2, "m"), r.t("computed", "calcolata"), r.n(design["length_m"], 2, "m"))),
        (r.t("SWMM weir", "Sfioro SWMM"), "{} · Cw {}".format(r.esc(final["type"]), r.n(final["coeff"], 3))),
    ]
    if result:
        q_att = params["q_att_lps"]
        rows += [
            (r.t("Simulated activation flow", "Attivazione simulata"),
             r.t("never reached", "mai raggiunta") if activation is None else "{} ({} {} %)".format(
                 r.n(activation, 1, "L/s"), r.t("deviation", "scarto"), r.n(100.0 * (activation - q_att) / q_att, 1))),
            (r.t("Max head on the crest", "Carico massimo sulla soglia"), r.n(result.get("max_head_m"), 3, "m")),
            (r.t("Max inflow to the node", "Portata massima in arrivo"), r.n(result.get("max_inflow_lps"), 1, "L/s")),
            (r.t("Max downstream flow", "Portata massima verso valle"), r.n(result.get("max_down_lps"), 1, "L/s")),
            (r.t("Max spilled flow · spilled volume", "Portata massima sfiorata · volume sfiorato"),
             "{} · {}".format(r.n(result.get("max_weir_lps"), 1, "L/s"), r.n(result.get("spilled_m3"), 1, "m³"))),
        ]
        if (result.get("max_backflow_lps") or 0.0) > 1.0:
            rows.append((r.t("Backflow from downstream", "Riflusso da valle"),
                         "<span class='warn'>{}</span>".format(r.n(result["max_backflow_lps"], 1, "L/s"))))
        rows.append((r.t("Iterations", "Iterazioni"), "{} ({})".format(
            len(record.get("rounds") or []),
            r.t("converged" if record.get("converged") else "NOT converged",
                "convergenza raggiunta" if record.get("converged") else "convergenza NON raggiunta"))))
    else:
        rows.append((r.t("SWMM check", "Verifica SWMM"), r.t("not run (hydraulic design only)",
                                                             "non eseguita (solo progetto idraulico)")))
    r.kv(rows)
    warnings = list(design.get("warnings") or [])
    if warnings:
        r.h3(r.t("Warnings", "Avvisi"))
        r.bullets([r.warning(w) for w in warnings], "warn")

    rounds = record.get("rounds") or []
    if rounds:
        r.h2(r.t("SWMM iterations", "Iterazioni SWMM"))
        rows = []
        for item in rounds:
            ok = item.get("flow_ok") and item.get("head_ok")
            rows.append([str(item["round"]), r.n(item["crest_m"], 3), r.n(item["length_m"], 2),
                         r.n(item.get("activation_lps"), 1), r.n(item["max_head_m"], 3), r.n(item["max_down_lps"], 1),
                         r.n(item["spilled_m3"], 1), r.t("ok", "ok") if ok else r.t("corrected", "corretta")])
        r.table([r.t("Round", "Iter."), r.t("Crest [m]", "Soglia [m]"), r.t("Length [m]", "Lungh. [m]"),
                 r.t("Activation [L/s]", "Attivazione [L/s]"), r.t("Max head [m]", "Carico max [m]"),
                 r.t("Max downstream [L/s]", "Max a valle [L/s]"), r.t("Spilled [m³]", "Sfiorato [m³]"),
                 r.t("Result", "Esito")], rows, numeric=range(7), highlight=[len(rows) - 1])
    if result and result.get("series"):
        r.h2(r.t("Hydrograph at the weir", "Idrogramma allo sfioro"))
        chart = WeirHydrograph(result["series"], params["q_att_lps"], {
            "inflow_lps": r.t("Inflow to the node", "Portata in arrivo al nodo"),
            "down_lps": r.t("Downstream", "Verso valle"), "weir_lps": r.t("Spilled by the weir", "Sfiorata"),
            "flow": r.t("Flow [L/s]", "Portata [L/s]"), "time": r.t("Time [h]", "Tempo [h]")})
        r.image(render_widget(chart, 760, 360), r.t(
            "Inflow to node {}, flow downstream and flow spilled by the weir with the final crest and length; "
            "dashed: Qatt.",
            "Portata in arrivo al nodo {}, portata verso valle e portata sfiorata con soglia e lunghezza finali; "
            "tratteggio: Qatt.").format(r.esc(record["node"])))
    files_section(r, folder, [(r.t("Final simulation", "Simulazione finale"), simulation)])
    return r


# ---------------------------------------------------------- storage report --

def _storage_chart(points, axis, reference, reference_label, critical, title, report=None):
    from .verification_view import DurationChart

    chart = DurationChart()
    if report is not None:
        chart.x_label = report.t("Storm duration [h]", "Durata della pioggia [h]")
        chart.curve_label = report.t("Maximum per storm duration", "Massimo per durata della pioggia")
        chart.critical_label = report.t("Critical", "Critica")
    chart.points = points
    chart.axis_label = axis
    chart.reference = reference
    chart.reference_label = reference_label
    chart.critical = critical
    chart.title = title
    return render_widget(chart, 740, 360)


def build_storage(record, folder, lang="en"):
    from .storage_verification import critical_runs, required_volume

    r = Report(lang)
    runs = sorted(record["runs"], key=lambda run: run["duration_min"])
    critical = critical_runs(runs)
    storages = []
    for run in runs:
        for name in run.get("storages", {}):
            if name not in storages:
                storages.append(name)
    sizing = record.get("storage_sizing") or {}
    orifices = record.get("orifices") or []
    count_overflow = record.get("count_upstream_overflow", True)
    r.header(r.t("Storage sizing · {}", "Dimensionamento dell'invaso · {}").format(", ".join(storages)),
             _subtitle(r, record, r.t("verification with rectangular storms of several durations",
                                      "verifica con piogge rettangolari di più durate")))
    lead = []
    for name in storages:
        crit = critical.get(name)
        values = (crit or {}).get("storages", {}).get(name) or {}
        required, _run = required_volume(runs, name, count_overflow)
        capacity = values.get("capacity_m3")
        done = sizing.get(name)
        if done and not done.get("overflow_independent"):
            text = r.t("storage <b>{}</b>: volume to guarantee <b>{}</b> (automatic sizing in {} verifications)",
                       "invaso <b>{}</b>: volume da garantire <b>{}</b> (dimensionamento automatico in {} verifiche)"
                       ).format(r.esc(name), r.n(done["volume_m3"], 1, "m³"), len(done.get("rounds") or []))
        else:
            text = r.t("storage <b>{}</b>: required volume <b>{}</b>, volume in the model {}",
                       "invaso <b>{}</b>: volume richiesto <b>{}</b>, volume nel modello {}").format(
                r.esc(name), r.n(required, 1, "m³"), r.n(capacity, 1, "m³"))
        if crit:
            text += r.t(", critical duration {}", ", durata critica {}").format(r.dur_label(crit["duration_min"]))
        lead.append(text)
    for o in orifices:
        lead.append(r.t("orifice <b>{}</b>: <b>Ø {}</b>, max discharge {} (Qlim {})",
                        "bocca tarata <b>{}</b>: <b>Ø {}</b>, portata massima {} (Qlim {})").format(
            r.esc(o["link_id"]), r.n(o["diameter_m"], 3, "m"), r.n(o["peak_lps"], 1, "L/s"), r.n(o["qmax_lps"], 0, "L/s")))
    r.lead("<b>{}</b> ".format(r.t("In short.", "In sintesi.")) + "; ".join(lead) + ".")

    r.h2(r.t("Method", "Metodo"))
    r.steps([
        r.t("Rectangular storms of constant intensity i = h/D from the IDF curve h = {}·D<sup>{}</sup>, one SWMM "
            "simulation per duration ({} h).",
            "Piogge rettangolari a intensità costante i = h/D dalla LSPP h = {}·D<sup>{}</sup>, una simulazione "
            "SWMM per durata ({} h).").format(r.n(record["a"], 2), r.n(record["n"], 3),
                                              r.t(", ", "; ").join(r.dur(d) for d in record.get("durations") or [])),
        r.t("From every run: maximum stored volume and level, outflow, flooding and volume spilled upstream.",
            "Da ogni simulazione: volume e livello massimi invasati, portata uscente, esondazione e volume sfiorato a monte."),
        r.t("Flow-limited orifices at the outlet get one diameter for every duration, iterated until the largest "
            "discharge equals Qlim.",
            "Le bocche tarate a portata limitata hanno un solo diametro per tutte le durate, iterato finché la "
            "portata massima è pari a Qlim."),
        r.t("Required volume = maximum over the durations of (stored + flooded{}). With the automatic sizing the "
            "depth–area curve is scaled (same depth) and the whole check is repeated until the storage is full "
            "without flooding at the critical duration.",
            "Volume richiesto = massimo sulle durate di (invasato + esondato{}). Con il dimensionamento automatico "
            "la curva profondità–area viene scalata (stessa profondità) e la verifica si ripete finché l'invaso è "
            "pieno senza esondare alla durata critica.").format(
            r.t(" + spilled upstream", " + sfiorato a monte") if count_overflow else ""),
    ])
    first = runs[0] if runs else {}
    run_folder = first.get("folder")
    model_section(r, Path(run_folder) / first["inp"] if run_folder and first.get("inp") else None,
                  simulation_settings(run_folder) if run_folder else {},
                  r.t("rectangular, {} durations from {} to {}", "rettangolari, {} durate da {} a {}").format(
                      len(runs), r.dur_label(runs[0]["duration_min"]), r.dur_label(runs[-1]["duration_min"]))
                  if runs else None)

    for name in storages:
        r.h2(r.t("Storage {}", "Invaso {}").format(name))
        crit = critical.get(name)
        values = (crit or {}).get("storages", {}).get(name) or {}
        required, _run = required_volume(runs, name, count_overflow)
        rows = [
            (r.t("Critical duration", "Durata critica"), "{} (h = {}, i = {})".format(
                r.dur_label(crit["duration_min"]), r.n(crit.get("depth_mm"), 1, "mm"),
                r.n(crit.get("intensity_mm_h"), 1, "mm/h")) if crit else "-"),
            (r.t("Max stored volume · max depth", "Volume massimo invasato · tirante massimo"),
             "{} · {}".format(r.n(values.get("max_volume_m3"), 1, "m³"), r.n(values.get("max_depth_m"), 2, "m"))),
            (r.t("Storage volume in the model", "Volume dell'invaso nel modello"), r.n(values.get("capacity_m3"), 1, "m³")),
            (r.t("Required volume", "Volume richiesto"), "<b>{}</b>".format(r.n(required, 1, "m³"))),
        ]
        done = sizing.get(name)
        if done:
            if done.get("overflow_independent"):
                rows.append((r.t("Automatic sizing", "Dimensionamento automatico"), "<span class='warn'>{}</span>".format(r.t(
                    "stopped: the weirs upstream spill while the storage is not full",
                    "interrotto: gli sfiori a monte sfiorano con l'invaso non pieno"))))
            else:
                curve = done.get("curve") or []
                depth = max((p[0] for p in curve), default=None)
                rows.append((r.t("Volume to guarantee", "Volume da garantire"), "<b>{}</b>{}{}".format(
                    r.n(done["volume_m3"], 1, "m³"),
                    r.t(" (depth {})", " (profondità {})").format(r.n(depth, 2, "m")) if depth else "",
                    "" if done.get("converged") else " · <span class='warn'>{}</span>".format(
                        r.t("NOT converged", "convergenza NON raggiunta")))))
        outlet = max(((run["storages"].get(name) or {}).get("outlet_lps") or 0.0) for run in runs)
        flooding = max(((run["storages"].get(name) or {}).get("flooding_m3") or 0.0) for run in runs)
        rows.append((r.t("Max outflow · max flooding", "Portata uscente massima · esondazione massima"),
                     "{} · {}".format(r.n(outlet, 1, "L/s"), r.n(flooding, 1, "m³"))))
        r.kv(rows)
        if done and done.get("rounds"):
            r.h3(r.t("Iterations of the automatic sizing", "Iterazioni del dimensionamento automatico"))
            rows = []
            for i, item in enumerate(done["rounds"], 1):
                missing = item["required_m3"] - item["volume_m3"]
                if missing > 0.03 * item["volume_m3"]:
                    verdict = r.t("insufficient", "insufficiente")
                elif missing < -0.03 * item["volume_m3"]:
                    verdict = r.t("larger than needed", "più grande del necessario")
                else:
                    verdict = r.t("just sufficient", "appena sufficiente")
                rows.append([str(i), r.n(item["volume_m3"], 1), r.n(item["required_m3"], 1), r.n(missing, 1), verdict])
            r.table([r.t("Iteration", "Iterazione"), r.t("Storage volume [m³]", "Volume invaso [m³]"),
                     r.t("Required [m³]", "Richiesto [m³]"), r.t("Difference [m³]", "Differenza [m³]"),
                     r.t("Result", "Esito")], rows, numeric=(0, 1, 2, 3), highlight=[len(rows) - 1])
        r.h3(r.t("Results per storm duration", "Risultati per durata della pioggia"))
        rows, hl = [], []
        for run in runs:
            v = run["storages"].get(name)
            if not v:
                continue
            if run is crit:
                hl.append(len(rows))
            rows.append([r.dur(run["duration_min"]), r.n(run.get("depth_mm"), 1), r.n(run.get("intensity_mm_h"), 1),
                         r.n(v.get("max_volume_m3"), 1), r.n(v.get("max_depth_m"), 2), r.n(v.get("filled_pct"), 0),
                         r.n(v.get("outlet_lps", v.get("max_outflow_lps")), 1), r.n(v.get("upstream_overflow_m3"), 1),
                         r.n(v.get("flooding_m3"), 1)])
        r.table([r.t("D [h]", "D [h]"), "h [mm]", "i [mm/h]", r.t("Max volume [m³]", "Volume max [m³]"),
                 r.t("Max depth [m]", "Tirante max [m]"), r.t("Filled [%]", "Riemp. [%]"),
                 r.t("Outflow [L/s]", "Uscente [L/s]"), r.t("Spilled up. [m³]", "Sfiorato monte [m³]"),
                 r.t("Flooding [m³]", "Esond. [m³]")], rows, numeric=range(9), highlight=hl)
        pts = lambda key: [(run["duration_min"], (run["storages"].get(name) or {}).get(key))
                           for run in runs if name in run["storages"]]
        crit_d = crit["duration_min"] if crit else None
        r.image(_storage_chart(pts("max_volume_m3"), r.t("Max stored volume [m³]", "Volume massimo invasato [m³]"),
                               values.get("capacity_m3"), r.t("Storage capacity at maximum depth",
                                                              "Capacità dell'invaso alla profondità massima"),
                               crit_d, r.t("{} · max stored volume vs storm duration",
                                           "{} · volume massimo invasato per durata").format(name), r), width_pct=92)
        if any(p[1] for p in pts("outlet_lps")):
            limit = next((o["qmax_lps"] for o in orifices), None)
            r.image(_storage_chart(pts("outlet_lps"), r.t("Outlet max discharge [L/s]", "Portata uscente massima [L/s]"),
                                   limit, "Qlim" if limit else "", None,
                                   r.t("{} · outflow vs storm duration", "{} · portata uscente per durata").format(name), r),
                    width_pct=92)
    if orifices:
        r.h2(r.t("Flow-limited orifices", "Bocche tarate"))
        rows = [[r.esc(o["link_id"]), r.n(o["qmax_lps"], 1), r.n(o["diameter_m"], 3), r.n(o["peak_lps"], 1),
                 r.dur_label(o["governing_duration_min"]),
                 r.t("yes", "sì") if o.get("converged", True) else r.t("no", "no")] for o in orifices]
        r.table([r.t("Orifice", "Bocca"), "Qlim [L/s]", "Ø [m]", r.t("Max discharge [L/s]", "Portata max [L/s]"),
                 r.t("Governing duration", "Durata che la governa"), r.t("Converged", "Convergenza")],
                rows, numeric=(1, 2, 3))
        rounds = record.get("sizing_rounds") or []
        if len(rounds) > 1:
            rows = [[str(item["round"])] + ["Ø {} · {}".format(r.n(v["diameter_m"], 4), r.n(v["peak_lps"], 1, "L/s"))
                                            for v in item["orifices"].values()] for item in rounds]
            names = list(rounds[0]["orifices"])
            r.table([r.t("Round", "Iter.")] + [r.esc(n) for n in names], rows)
    files_section(r, folder)
    return r


# ----------------------------------------------------- optimization report --

def build_optimization(record, folder, lang="en"):
    r = Report(lang)
    pumps_only = record.get("mode") == "pumps"
    settings = record.get("settings") or {}
    initial, final = record.get("initial") or {}, record.get("final") or {}
    r.header(r.t("Pump station sizing" if pumps_only else "Conduit and pump sizing",
                 "Dimensionamento dei sollevamenti" if pumps_only else "Dimensionamento di condotte e pompe"),
             _subtitle(r, record, r.t("optimization from the SWMM results", "ottimizzazione dai risultati SWMM")))
    conduits = [c for c in record.get("conduits") or [] if c.get("changed")]
    pumps = record.get("pumps") or {}
    changed_pumps = [p for p, info in pumps.items() if info.get("changed")]
    text = "<b>{}</b> ".format(r.t("In short.", "In sintesi."))
    text += r.t("All thresholds are met" if record.get("feasible") else "Best solution found; some thresholds are still exceeded",
                "Tutti i limiti sono rispettati" if record.get("feasible") else
                "Migliore soluzione trovata; alcuni limiti sono ancora superati")
    text += r.t(" after {} simulations: flooding from {} to {}, summed excess filling from {} to {} %.",
                " dopo {} simulazioni: esondazione da {} a {}, riempimento eccedente sommato da {} a {} %.").format(
        record.get("simulations"), r.n(initial.get("flood_m3"), 1, "m³"), r.n(final.get("flood_m3"), 1, "m³"),
        r.n(initial.get("overload_pct"), 1), r.n(final.get("overload_pct"), 1))
    if not pumps_only:
        text += " " + r.t("{} conduits changed.", "{} condotte modificate.").format(len(conduits))
    if pumps:
        text += " " + r.t("{} pump station(s) strengthened.", "{} sollevamento/i potenziato/i.").format(len(changed_pumps))
    r.lead(text)

    r.h2(r.t("Method", "Metodo"))
    steps = []
    if not pumps_only:
        steps.append(r.t("Critical conduits (flooded nodes upstream, filling above the limit) are enlarged together "
                         "one catalogue size at a time until the thresholds are met.",
                         "Le condotte critiche (nodi esondati a monte, riempimento oltre il limite) vengono "
                         "ingrandite insieme di un diametro del catalogo alla volta finché i limiti sono rispettati."))
        steps.append(r.t("Each enlarged conduit is then reduced again while the network still meets the thresholds "
                         "(largest saving first).",
                         "Ogni condotta ingrandita viene poi ridotta di nuovo finché la rete rispetta ancora i limiti "
                         "(prima quelle con il risparmio maggiore)."))
    if settings.get("optimize_pumps", True):
        steps.append(r.t("Pumps: the flows of the curve are multiplied by growing factors; a stronger pump that "
                         "overloads the network downstream is held back.",
                         "Pompe: le portate della curva vengono moltiplicate per fattori crescenti; una pompa più "
                         "potente che sovraccarica la rete di valle viene limitata."))
        steps.append(r.t("Start-ups per hour: start/stop differential, then more duty pumps in cascade, then a larger "
                         "wet well, keeping only changes that do not worsen the hydraulics.",
                         "Avviamenti orari: differenziale di avvio/arresto, poi più pompe in cascata, poi un pozzo "
                         "più grande, tenendo solo le modifiche che non peggiorano l'idraulica."))
    steps.append(r.t("Every alternative is a full SWMM simulation of the network with the storm of the starting run; "
                     "the original model is not changed.",
                     "Ogni alternativa è una simulazione SWMM completa della rete con la pioggia della simulazione "
                     "di partenza; il modello originale non viene modificato."))
    r.steps(steps)
    source = record.get("source_inp")
    model_section(r, record.get("best_inp") or source,
                  simulation_settings(Path(source).parent) if source else {})

    r.h2(r.t("Thresholds and options", "Limiti e opzioni"))
    rows = [
        (r.t("Maximum conduit filling", "Riempimento massimo delle condotte"), r.n(settings.get("max_fill_pct"), 0, "%")),
        (r.t("Flooding allowed per node", "Esondazione ammessa per nodo"), r.n(settings.get("max_flood_m3"), 1, "m³")),
        (r.t("Simulations allowed", "Simulazioni ammesse"), str(settings.get("max_simulations", "-"))),
    ]
    if not pumps_only:
        rows.append((r.t("Diameter catalogue", "Catalogo dei diametri"),
                     ", ".join(r.n(d, 3) for d in settings.get("diameters_m") or []) + " m"))
    if settings.get("optimize_pumps", True):
        rows += [
            (r.t("Pump capacity factors", "Fattori di potenziamento delle pompe"),
             ", ".join(r.n(f, 2) for f in settings.get("pump_factors") or [])),
            (r.t("Start-ups per hour (limit)", "Avviamenti orari (limite)"), r.n(settings.get("max_starts_per_hour"), 0)),
            (r.t("Duty pumps (max) · standby", "Pompe in servizio (max) · riserva"), "{} · {}".format(
                settings.get("max_duty_pumps"), r.t("yes", "sì") if settings.get("standby_pump") else r.t("no", "no"))),
        ]
    r.kv(rows)

    r.h2(r.t("Network before and after", "Rete prima e dopo"))
    r.table([r.t("Quantity", "Grandezza"), r.t("Starting model", "Modello di partenza"),
             r.t("Sized model", "Modello dimensionato")], [
        [r.t("Flooding above the allowed [m³]", "Esondazione oltre l'ammessa [m³]"),
         r.n(initial.get("flood_m3"), 1), r.n(final.get("flood_m3"), 1)],
        [r.t("Flooded nodes", "Nodi esondati"), r.esc(", ".join(initial.get("flooded_nodes") or []) or "-"),
         r.esc(", ".join(final.get("flooded_nodes") or []) or "-")],
        [r.t("Conduits above the filling limit", "Condotte oltre il riempimento"),
         r.esc(", ".join(initial.get("critical_links") or []) or "-"),
         r.esc(", ".join(final.get("critical_links") or []) or "-")],
        [r.t("Summed excess filling [%]", "Riempimento eccedente sommato [%]"),
         r.n(initial.get("overload_pct"), 1), r.n(final.get("overload_pct"), 1)],
        [r.t("Routing continuity error [%]", "Errore di continuità [%]"),
         r.n(initial.get("continuity_error_pct"), 2), r.n(final.get("continuity_error_pct"), 2)],
    ])
    if not pumps_only:
        r.h2(r.t("Conduits", "Condotte"))
        if conduits:
            rows = [[r.esc(c["id"]), r.n(c.get("length_m"), 1), r.n(c["old_m"], 3), r.n(c["new_m"], 3),
                     r.t("enlarged", "ingrandita") if c["new_m"] > c["old_m"] else r.t("reduced", "ridotta")]
                    for c in conduits]
            r.table([r.t("Conduit", "Condotta"), r.t("Length [m]", "Lunghezza [m]"), r.t("Ø before [m]", "Ø prima [m]"),
                     r.t("Ø after [m]", "Ø dopo [m]"), r.t("Change", "Modifica")], rows, numeric=(1, 2, 3))
        else:
            r.p(r.t("No conduit diameter changed.", "Nessun diametro modificato."))
    if pumps:
        r.h2(r.t("Pump stations", "Sollevamenti"))
        rows = []
        for pump, info in sorted(pumps.items()):
            if not info.get("changed"):
                rows.append([r.esc(pump), r.n(info.get("max_flow"), 1), "-", "-", "-", "-",
                             r.t("unchanged", "invariato")])
                continue
            starts = info.get("starts_per_hour")
            rows.append([
                r.esc(pump), r.n(info.get("max_flow"), 1), r.n(info.get("new_max_flow"), 1),
                "{} × {}{}".format(info.get("duty_pumps"), r.n(info.get("flow_per_pump"), 1),
                                   r.t(" + standby", " + riserva") if info.get("standby_pumps") else ""),
                r.n(info.get("wet_well_area_m2"), 1), r.n(info.get("useful_volume_m3"), 1),
                "-" if starts is None else "{} / {}{}".format(starts, r.n(info.get("starts_limit"), 0),
                                                             "" if info.get("starts_ok") in (None, True) else " ⚠")])
        r.table([r.t("Pump", "Pompa"), r.t("Q before [L/s]", "Q prima [L/s]"), r.t("Q after [L/s]", "Q dopo [L/s]"),
                 r.t("Duty pumps", "Pompe in servizio"), r.t("Wet well [m²]", "Pozzo [m²]"),
                 r.t("Useful vol./pump [m³]", "Vol. utile/pompa [m³]"), r.t("Start-ups/h", "Avviam./h")],
                rows, numeric=(1, 2, 4, 5))
        levels = []
        for pump, info in sorted(pumps.items()):
            if info.get("changed"):
                parts = ["{} {} / {}".format(r.esc(p), r.n(lv[0], 2), r.n(lv[1], 2))
                         for p, lv in zip(info.get("pump_ids") or [], info.get("levels") or []) if lv and lv[0] is not None]
                if parts:
                    levels.append(r.t("{}: start / stop above the wet-well invert [m]: ",
                                      "{}: avvio / arresto sul fondo del pozzo [m]: ").format(r.esc(pump)) + "; ".join(parts))
        r.bullets(levels)
        if record.get("skipped_pumps"):
            r.p(r.t("Not optimized (ideal pump or unreadable curve): {}.",
                    "Non ottimizzate (pompa ideale o curva non leggibile): {}.").format(
                r.esc(", ".join(record["skipped_pumps"]))), "small")
    trials = record.get("trials") or []
    if trials:
        r.h2(r.t("Search history", "Storia della ricerca"))
        accepted = [t for t in trials if t.get("accepted")]
        image = line_chart(
            [(r.t("Flooding [m³]", "Esondazione [m³]"), RED, [(t["run"], t["flood_m3"]) for t in trials], False),
             (r.t("Summed excess filling [%]", "Riempimento eccedente [%]"), BLUE,
              [(t["run"], t["overload_pct"]) for t in trials], False),
             (r.t("Accepted changes (excess filling)", "Modifiche accettate (riempimento eccedente)"), GREEN,
              [(t["run"], t["overload_pct"]) for t in accepted], True)],
            r.t("Simulation", "Simulazione"), r.t("Flooding [m³] · excess filling [%]", "Esondazione [m³] · riempimento [%]"))
        r.image(image, r.t("Every simulation of the search; the accepted changes are the path to the selected model.",
                           "Ogni simulazione della ricerca; le modifiche accettate sono il percorso verso il modello scelto."),
                width_pct=92)
        rows = [[str(t["run"]), r.trial_text(t["action"]), r.n(t["flood_m3"], 1), r.n(t["overload_pct"], 1),
                 r.trial_text(t.get("reason"))] for t in accepted]
        if rows:
            r.h3(r.t("Accepted changes ({} of {} simulations)", "Modifiche accettate ({} su {} simulazioni)").format(
                len(accepted), len(trials)))
            r.table([r.t("Run", "Sim."), r.t("Change", "Modifica"), r.t("Flooding [m³]", "Esond. [m³]"),
                     r.t("Excess [%]", "Eccedenza [%]"), r.t("Note", "Nota")], rows, numeric=(0, 2, 3),
                    widths=[None, "42%", None, None, "26%"])
    files_section(r, folder, [(r.t("Sized model", "Modello dimensionato"), record.get("best_inp")),
                              (r.t("Starting model", "Modello di partenza"), source)])
    return r


# ------------------------------------------------------ coordinated report --

def _size_text(r, kind, v, detail=None, area=True):
    """Size of a structure in the report language."""
    if not v:
        return "-"
    if kind == "conduits":
        return r.t("{} of {} enlarged, largest Ø {}", "{} di {} ingrandite, Ø massimo {}").format(
            v.get("enlarged", 0), v.get("count", 0), r.n(v.get("max_diameter_m"), 2, "m"))
    if kind == "weir":
        return r.t("crest {} (el. {}), length {}", "soglia {} (quota {}), lunghezza {}").format(
            r.n(v.get("crest_m"), 3, "m"), r.n(v.get("crest_elevation"), 2, "m"), r.n(v.get("length_m"), 2, "m"))
    if kind == "orifice":
        return "Ø {}".format(r.n(v.get("diameter_m"), 3, "m"))
    if kind == "storage":
        if v.get("useful_volume_m3") is not None:
            size = r.t("{} useful up to {} (whole depth {})", "{} utili fino a {} (profondità intera {})").format(
                r.n(v["useful_volume_m3"], 0, "m³"), r.n(v.get("useful_depth_m"), 2, "m"), r.n(v.get("volume_m3"), 0, "m³"))
        else:
            size = r.n(v.get("volume_m3"), 0, "m³")
        curve = (detail or {}).get("curve") or []
        if area and curve:
            size += ", area {}".format(r.n(max(a for _d, a in curve), 0, "m²"))
        for o, d in (v.get("orifices") or {}).items():
            size += ", {} Ø {}".format(r.esc(o), r.n(d, 3, "m"))
        return size
    size = "{} × {}{}".format(v.get("duty_pumps", 1), r.n(v.get("flow_per_pump"), 1, "L/s"),
                              r.t(" + standby", " + riserva") if (detail or {}).get("standby_pumps") else "")
    if v.get("starts_per_hour") is not None:
        size += r.t(", {} start-ups/h", ", {} avviamenti/h").format(v["starts_per_hour"])
    return size


def build_coordinated(record, folder, lang="en"):
    from .coordinated import CHICAGO

    r = Report(lang)
    structures = record.get("structures") or []
    passes = record.get("passes") or []
    final_values = (passes[-1].get("values") if passes else {}) or {}
    checks = record.get("checks") or {}
    details = record.get("details") or {}
    params = record.get("params") or {}
    with_conduits = any(item["kind"] == "conduits" for item in structures)
    r.header(r.t("Coordinated sizing of the structures", "Dimensionamento coordinato delle opere"),
             _subtitle(r, record, r.t("conduits, weirs, orifices, storages and pump stations sized together"
                                      if with_conduits else "weirs, orifices, storages and pump stations sized together",
                                      "condotte, sfiori, bocche tarate, invasi e sollevamenti dimensionati insieme"
                                      if with_conduits else
                                      "sfiori, bocche tarate, invasi e sollevamenti dimensionati insieme")))
    r.lead("<b>{}</b> {}".format(r.t("In short.", "In sintesi."), r.t(
        "{} structures{} sized together in {} pass(es) and {} SWMM simulations: {}. {}",
        "{} opere{} dimensionate insieme in {} passata/e e {} simulazioni SWMM: {}. {}").format(
        len(structures) - int(with_conduits),
        r.t(" and the conduits of the network", " e le condotte della rete") if with_conduits else "",
        len(passes), record.get("simulations"),
        r.t("the sizes are consistent with each other" if record.get("converged") else "the sizes were still changing",
            "le dimensioni sono coerenti tra loro" if record.get("converged") else "le dimensioni cambiavano ancora"),
        r.t("Every structure meets its target." if not record.get("warnings") else
            "{} check(s) need attention (see the final checks).",
            "Ogni opera rispetta il suo obiettivo." if not record.get("warnings") else
            "{} verifica/he da guardare (vedi le verifiche finali).").format(len(record.get("warnings") or [])))))

    r.h2(r.t("Method", "Metodo"))
    r.steps([
        r.t("The structures are ordered from upstream to downstream; each one is sized on a SWMM simulation of the "
            "whole network with its own family of storms: weirs, isolated orifices and pump stations with the "
            "Chicago storm ({} min), storages (with their outlet orifice) with rectangular storms of {} h.",
            "Le opere sono ordinate da monte a valle; ognuna è dimensionata su una simulazione SWMM dell'intera rete "
            "con la propria famiglia di piogge: sfiori, bocche tarate isolate e sollevamenti con la pioggia Chicago "
            "({} min), invasi (con la bocca tarata di uscita) con piogge rettangolari di {} h.").format(
            (record.get("chicago") or {}).get("duration_min"),
            r.t(", ", "; ").join(r.dur(d) for d in record.get("durations") or [])),
        r.t("Weirs: crest from the activation flow Qatt and length from the allowed head, corrected with SWMM. "
            "Storages: volume from the critical duration, outlet orifice to its Qlim. Pumps: capacity, duty pumps "
            "and start-ups per hour.",
            "Sfiori: soglia dalla portata di attivazione Qatt e lunghezza dal carico ammesso, corrette con SWMM. "
            "Invasi: volume dalla durata critica, bocca tarata di uscita al suo Qlim. Pompe: portata, pompe in "
            "servizio e avviamenti orari."),
    ] + ([
        r.t("At the end of every pass the circular conduits of the whole network are sized with the Chicago storm, "
            "with every structure at its current size: the critical conduits (filling above {}, flooded node "
            "upstream) are enlarged together along the catalogue, then each one is reduced again while the "
            "network still meets the limits. The diameters entered are the smallest allowed; the pipe that "
            "carries Qatt on from a weir is first made able to carry it within the filling limit.",
            "Alla fine di ogni passata le condotte circolari di tutta la rete sono dimensionate con la pioggia "
            "Chicago, con ogni opera alla sua dimensione corrente: le condotte critiche (riempimento oltre {}, "
            "nodo esondato a monte) sono ingrandite insieme lungo il catalogo, poi ognuna viene ridotta di nuovo "
            "finché la rete rispetta ancora i limiti. I diametri inseriti sono i minimi ammessi; la condotta che "
            "porta a valle Qatt di uno sfioro viene prima resa capace di portarla entro il riempimento limite.").format(
            r.n(params.get("max_fill_pct", 80.0), 0, "%"))] if with_conduits else []) + [
        r.t("The pass is repeated starting from the sizes found until no structure changes any more (at most {} passes).",
            "La passata si ripete partendo dalle dimensioni trovate finché nessuna opera cambia più (al massimo {} "
            "passate).").format(params.get("max_passes", "-")),
        r.t("Consistency rules: {}; {}.", "Regole di coerenza: {}; {}.").format(
            r.t("a storage stays below the crest of the weirs upstream" if params.get("limit_storage_to_crest", True)
                else "storage level not limited by the weirs upstream",
                "l'invaso resta sotto la soglia degli sfiori a monte" if params.get("limit_storage_to_crest", True)
                else "livello dell'invaso non limitato dagli sfiori a monte"),
            r.t("a pump station below a weir pumps at least the flow that the weir passes on",
                "un sollevamento a valle di uno sfioro solleva almeno la portata che lo sfioro lascia passare")),
    ])
    archived = record.get("simulations_archived") or []
    first = archived[0] if archived else None
    model_section(r, Path(first["folder"]) / first["inp"] if first else None,
                  simulation_settings(first["folder"]) if first else {},
                  r.t("Chicago {} min; rectangular {} h", "Chicago {} min; rettangolari {} h").format(
                      (record.get("chicago") or {}).get("duration_min"),
                      r.t(", ", "; ").join(r.dur(d) for d in record.get("durations") or [])))

    r.h2(r.t("Design data of the structures", "Dati di progetto delle opere"))
    rows = []
    kinds = {"weir": r.t("Overflow weir", "Sfioro"), "orifice": r.t("Orifice", "Bocca tarata"),
             "storage": r.t("Storage", "Invaso"), "pump": r.t("Pump station", "Sollevamento"),
             "conduits": r.t("Conduits", "Condotte")}

    def name(item):
        if item["kind"] == "conduits":
            return r.t("Conduits of the network", "Condotte della rete")
        return kinds[item["kind"]] + " " + r.esc(item["id"])

    for item in structures:
        sid = item["id"]
        if item["kind"] == "conduits":
            catalogue = params.get("diameters_m") or []
            rows.append([name(item), r.t("{} circular conduits", "{} condotte circolari").format(item.get("count", "-")),
                         "Chicago", r.t("filling ≤ {}, flooding ≤ {} per node, catalogue Ø {} m",
                                        "riempimento ≤ {}, esondazione ≤ {} per nodo, catalogo Ø {} m").format(
                             r.n(params.get("max_fill_pct", 80.0), 0, "%"), r.n(params.get("max_flood_m3", 0.0), 1, "m³"),
                             r.esc(" · ".join(r.n(d, 2) for d in catalogue)) if catalogue else "-")])
            continue
        if item["kind"] == "weir":
            w = (params.get("weirs") or {}).get(sid) or {}
            data = r.t("{}, Qatt {}, head {}{}", "{}, Qatt {}, carico {}{}").format(
                r.t("lateral" if w.get("kind") == "lateral" else "frontal",
                    "laterale" if w.get("kind") == "lateral" else "frontale"),
                r.n(w.get("q_att_lps"), 1, "L/s"), r.n(w.get("max_head_m"), 2, "m"),
                r.t(", max downstream {}", ", max a valle {}").format(r.n(w["q_down_max_lps"], 1, "L/s"))
                if w.get("q_down_max_lps") else "")
        elif item["kind"] == "orifice":
            data = "Qlim {}".format(r.n(item.get("qmax_lps"), 1, "L/s"))
        elif item["kind"] == "storage":
            data = ", ".join("{} Qlim {}".format(r.esc(o), r.n(q, 1, "L/s")) for o, q in (item.get("limits") or {}).items()) \
                or r.t("no flow-limited outlet", "nessuna bocca tarata")
        else:
            data = r.t("start-ups ≤ {}/h, up to {} duty pumps", "avviamenti ≤ {}/h, fino a {} pompe in servizio").format(
                r.n(params.get("max_starts_per_hour"), 0), params.get("max_duty_pumps", "-"))
        rows.append([name(item), r.t("node", "nodo") + " " + r.esc(item["node"]),
                     "Chicago" if item["rain"] == CHICAGO else r.t("rectangular", "rettangolari"), data])
    r.table([r.t("Structure", "Opera"), r.t("Position", "Posizione"), r.t("Storms", "Piogge"),
             r.t("Design data", "Dati")], rows)

    r.h2(r.t("Final sizes", "Dimensioni finali"))
    rows = []
    for item in structures:
        key, sid, v = item["key"], item["id"], final_values.get(item["key"]) or {}
        check = checks.get(key) or {}
        size = _size_text(r, item["kind"], v, details.get(key))
        if item["kind"] == "pump":
            size = size.split(",")[0]
        if item["kind"] == "weir":
            act = check.get("activation_lps")
            result = r.t("activation {} (Qatt {}), head {}, spilled {}",
                         "attivazione {} (Qatt {}), carico {}, sfiorato {}").format(
                r.t("never", "mai") if act is None else r.n(act, 1, "L/s"), r.n(check.get("q_att_lps"), 1, "L/s"),
                r.n(check.get("max_head_m"), 3, "m"), r.n(check.get("spilled_m3"), 0, "m³")) if check else "-"
        elif item["kind"] == "orifice":
            result = r.t("peak {} (Qlim {})", "picco {} (Qlim {})").format(
                r.n(check.get("peak_lps"), 1, "L/s"), r.n(check.get("qmax_lps"), 1)) if check else "-"
        elif item["kind"] == "conduits":
            result = r.t("max filling {} (limit {}), {} above the limit, flooding {}",
                         "riempimento max {} (limite {}), {} oltre il limite, esondazione {}").format(
                r.n(check.get("max_fill_pct"), 0, "%"), r.n(check.get("fill_limit_pct"), 0, "%"),
                len(check.get("critical_links") or []), r.n(check.get("flood_m3"), 1, "m³")) if check else "-"
        elif item["kind"] == "storage":
            result = r.t("max {} at D {}, level {}", "max {} a D {}, quota {}").format(
                r.n(check.get("max_volume_m3"), 0, "m³"),
                r.dur_label(check["critical_duration_min"]) if check.get("critical_duration_min") else "-",
                r.n(check.get("max_level"), 2, "m")) if check else "-"
            for o, peak in (check.get("orifices") or {}).items():
                result += ", {} {}".format(r.esc(o), r.n(peak, 1, "L/s"))
        else:
            result = r.t("{} start-ups/h", "{} avviamenti/h").format(check.get("starts_per_hour", "-"))
        rows.append([name(item), size, result])
    r.table([r.t("Structure", "Opera"), r.t("Size", "Dimensione"), r.t("Check with the final sizes", "Verifica finale")], rows)

    if passes:
        r.h2(r.t("Sizes per pass", "Dimensioni per passata"))
        rows = []
        for item in structures:
            row = [name(item)]
            for p in passes:
                text = _size_text(r, item["kind"], (p.get("values") or {}).get(item["key"]), area=False)
                row.append(text + (" <b>*</b>" if item["key"] in (p.get("changed") or []) else ""))
            rows.append(row)
        r.table([r.t("Structure", "Opera")] + [r.t("Pass {} ({} sim.)", "Passata {} ({} sim.)").format(
            p["pass"], p.get("simulations", "-")) for p in passes], rows)
        r.p(r.t("* = changed in that pass.", "* = cambiata in quella passata."), "small")

    conduits = record.get("conduits") or []
    if with_conduits:
        changed = [c for c in conduits if c.get("changed")]
        r.h2(r.t("Conduit diameters", "Diametri delle condotte"))
        if changed:
            rows = [[r.esc(c["id"]), r.n(c.get("length_m"), 1), r.n(c["input_m"], 3), r.n(c["final_m"], 3)]
                    for c in changed]
            r.table([r.t("Conduit", "Condotta"), r.t("Length [m]", "Lunghezza [m]"),
                     r.t("Ø entered [m]", "Ø inserito [m]"), r.t("Ø sized [m]", "Ø dimensionato [m]")],
                    rows, numeric=(1, 2, 3))
            r.p(r.t("{} of {} conduits changed; the others keep the diameter entered.",
                    "{} di {} condotte modificate; le altre mantengono il diametro inserito.").format(
                len(changed), len(conduits)), "small")
        else:
            r.p(r.t("Every conduit keeps the diameter entered.", "Ogni condotta mantiene il diametro inserito."))
        layer = record.get("conduit_layer") or {}
        if layer.get("written"):
            r.p(r.t("The sized diameters were written into the conduit layer {} (fields {}); the diameters "
                    "entered are kept in coordinated_diameters.csv.",
                    "I diametri dimensionati sono stati scritti nel layer delle condotte {} (campi {}); i diametri "
                    "inseriti restano in coordinated_diameters.csv.").format(
                r.esc(layer.get("layer", "")), r.esc(", ".join(layer.get("fields") or []))), "small")
        elif changed:
            r.p(r.t("The sized diameters were not written into the conduit layer: they are in "
                    "coordinated_diameters.csv and in the archived models.",
                    "I diametri dimensionati non sono stati scritti nel layer delle condotte: sono in "
                    "coordinated_diameters.csv e nei modelli archiviati."), "small")

    for item in structures:
        if item["kind"] != "storage":
            continue
        check = checks.get(item["key"]) or {}
        series = check.get("durations") or []
        if len(series) < 2:
            continue
        v = final_values.get(item["key"]) or {}
        r.h3(r.t("Storage {}: verification with the final sizes", "Invaso {}: verifica con le dimensioni finali").format(item["id"]))
        rows = [[r.dur(s["duration_min"]), r.n(s.get("max_volume_m3"), 1), r.n(s.get("max_depth_m"), 2),
                 r.n(s.get("outlet_lps"), 1), r.n(s.get("flooding_m3"), 1)] for s in series]
        hl = [i for i, s in enumerate(series) if s["duration_min"] == check.get("critical_duration_min")]
        r.table([r.t("D [h]", "D [h]"), r.t("Max volume [m³]", "Volume max [m³]"), r.t("Max depth [m]", "Tirante max [m]"),
                 r.t("Outflow [L/s]", "Uscente [L/s]"), r.t("Flooding [m³]", "Esond. [m³]")], rows,
                numeric=range(5), highlight=hl)
        r.image(_storage_chart([(s["duration_min"], s.get("max_volume_m3")) for s in series],
                               r.t("Max stored volume [m³]", "Volume massimo invasato [m³]"),
                               v.get("useful_volume_m3") or v.get("volume_m3"),
                               r.t("Storage volume", "Volume dell'invaso"), check.get("critical_duration_min"),
                               r.t("{} · max stored volume vs storm duration",
                                   "{} · volume massimo invasato per durata").format(item["id"]), r), width_pct=92)

    r.h2(r.t("Final checks", "Verifiche finali"))
    warnings = record.get("warnings") or []
    if warnings:
        r.bullets([r.warning(w) for w in warnings], "warn")
    else:
        r.p(r.t("Every structure meets its target with the final sizes.",
                "Ogni opera rispetta il suo obiettivo con le dimensioni finali."), "ok")
    metrics = record.get("metrics") or {}
    if metrics:
        r.p(r.t("Network with the Chicago storm: flooding {}{}, conduits above the filling limit: {}.",
                "Rete con la pioggia Chicago: esondazione {}{}, condotte oltre il riempimento: {}.").format(
            r.n(metrics.get("flood_m3"), 1, "m³"),
            " ({})".format(r.esc(", ".join(metrics.get("flooded_nodes") or []))) if metrics.get("flooded_nodes") else "",
            r.esc(", ".join(metrics.get("critical_links") or []) or r.t("none", "nessuna"))))
    if record.get("changed"):
        r.p(r.t("The final sizes were written into the model as a new revision (Manual SWMM additions).",
                "Le dimensioni finali sono state scritte nel modello come nuova revisione (Manual SWMM additions)."),
            "small")
    files_section(r, folder, [(item["label"], item["folder"]) for item in archived])
    return r


BUILDERS = {"weir": build_weir, "storage": build_storage, "optimization": build_optimization,
            "coordinated": build_coordinated}


def load_record(folder, kind=None):
    kind = kind or detect_kind(folder)
    if kind is None:
        raise ValueError("No sizing results in {}.".format(folder))
    record = read_manifest(Path(folder) / MANIFESTS[kind])
    if not record:
        raise ValueError("No sizing results in {}.".format(folder))
    return kind, record


def export_report(folder, path, lang="en", kind=None):
    """Write the PDF report of the sizing archived in folder; return its path."""
    kind, record = load_record(folder, kind)
    report = BUILDERS[kind](record, str(Path(folder).resolve()), lang)
    return report.write_pdf(path)

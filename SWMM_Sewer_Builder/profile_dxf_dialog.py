"""Settings dialog of the DXF profile sheet (scales, datum, title block).

The values are remembered in QSettings, so the plain "Save profile" button
writes the DXF with the last settings and the title block stays filled in
from one profile to the next.
"""

from qgis.PyQt.QtCore import QSettings
from qgis.PyQt.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QGroupBox, QHBoxLayout, QLineEdit, QScrollArea, QVBoxLayout, QWidget,
)

from .profile_dxf import (
    HORIZONTAL_SCALES, TITLE_FIELDS, VERTICAL_SCALES, ProfileDxfOptions,
)

_PREFIX = "SWMMSewerBuilder/profile_dxf/"


def load_profile_dxf_options(profile_name=""):
    """Options of the last export (defaults on first use)."""
    store = QSettings()

    def num(key, default):
        try:
            return float(store.value(_PREFIX + key, default))
        except (TypeError, ValueError):
            return default

    def flag(key, default):
        value = store.value(_PREFIX + key, default)
        if isinstance(value, str):
            return value.lower() in ("1", "true", "yes")
        return bool(value)

    auto_datum = flag("auto_datum", True)
    title = {}
    for tag, _label in TITLE_FIELDS:
        value = store.value(_PREFIX + "title/" + tag, "")
        if value not in (None, ""):
            title[tag] = str(value)
    return ProfileDxfOptions(
        scale_h=num("scale_h", 1000.0),
        scale_v=num("scale_v", 100.0),
        datum=None if auto_datum else num("datum", 0.0),
        profile_name=profile_name,
        title=title,
        title_block=flag("title_block", True),
        slope_unit=str(store.value(_PREFIX + "slope_unit", "%") or "%"),
        water_level_80=flag("water_level_80", False),
    )


def save_profile_dxf_options(opts):
    store = QSettings()
    store.setValue(_PREFIX + "scale_h", float(opts.scale_h))
    store.setValue(_PREFIX + "scale_v", float(opts.scale_v))
    store.setValue(_PREFIX + "auto_datum", opts.datum is None)
    if opts.datum is not None:
        store.setValue(_PREFIX + "datum", float(opts.datum))
    store.setValue(_PREFIX + "title_block", bool(opts.title_block))
    store.setValue(_PREFIX + "slope_unit", opts.slope_unit)
    store.setValue(_PREFIX + "water_level_80", bool(opts.water_level_80))
    for tag, _label in TITLE_FIELDS:
        store.setValue(_PREFIX + "title/" + tag, str(opts.title.get(tag, "") or ""))


class ProfileDxfDialog(QDialog):
    """Edit scales, datum and title block of the DXF profile sheet."""

    def __init__(self, options, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Profilo DXF - impaginazione e cartiglio")
        self.resize(560, 720)
        lay = QVBoxLayout(self)

        box = QGroupBox("Profilo")
        form = QFormLayout(box)
        self.txt_name = QLineEdit(options.profile_name)
        form.addRow("Nome collettore / tratto", self.txt_name)
        self.cmb_h = QComboBox()
        self.cmb_v = QComboBox()
        for cmb, values, current in ((self.cmb_h, HORIZONTAL_SCALES, options.scale_h),
                                     (self.cmb_v, VERTICAL_SCALES, options.scale_v)):
            cmb.setEditable(True)
            for v in values:
                cmb.addItem(f"{v}")
            cmb.setCurrentText(f"{current:g}")
        scales = QWidget()
        sl = QHBoxLayout(scales)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.addWidget(self.cmb_h)
        sl.addWidget(self.cmb_v)
        form.addRow("Scala 1: lunghezze / altezze", scales)
        self.chk_auto_datum = QCheckBox("automatica (metro intero sotto lo scorrimento)")
        self.chk_auto_datum.setChecked(options.datum is None)
        self.spn_datum = QDoubleSpinBox()
        self.spn_datum.setRange(-1000.0, 10000.0)
        self.spn_datum.setDecimals(2)
        self.spn_datum.setValue(options.datum or 0.0)
        self.spn_datum.setEnabled(options.datum is not None)
        self.chk_auto_datum.toggled.connect(lambda on: self.spn_datum.setEnabled(not on))
        form.addRow("Quota di riferimento", self.chk_auto_datum)
        form.addRow("", self.spn_datum)
        self.cmb_slope = QComboBox()
        self.cmb_slope.addItems(["%", "‰"])
        self.cmb_slope.setCurrentText(options.slope_unit)
        form.addRow("Pendenze in", self.cmb_slope)
        self.chk_80 = QCheckBox("Disegna il livello all'80 % del diametro")
        self.chk_80.setChecked(options.water_level_80)
        form.addRow("", self.chk_80)
        lay.addWidget(box)

        self.box_tb = QGroupBox("Cartiglio (modificabile anche in CAD con ATTEDIT)")
        self.box_tb.setCheckable(True)
        self.box_tb.setChecked(options.title_block)
        inner = QWidget()
        tform = QFormLayout(inner)
        self.title_edits = {}
        for tag, label in TITLE_FIELDS:
            edit = QLineEdit(str(options.title.get(tag, "") or ""))
            if tag == "ELABORATO_1":
                edit.setPlaceholderText("PROFILO LONGITUDINALE")
            elif tag == "ELABORATO_2":
                edit.setPlaceholderText("vuoto = nome del collettore")
            elif tag == "DATA":
                edit.setPlaceholderText("vuoto = data di oggi")
            self.title_edits[tag] = edit
            tform.addRow(label, edit)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        bl = QVBoxLayout(self.box_tb)
        bl.addWidget(scroll)
        lay.addWidget(self.box_tb, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    @staticmethod
    def _scale(cmb, default):
        try:
            value = float(cmb.currentText().replace(",", ".").split(":")[-1])
            return value if value > 0 else default
        except ValueError:
            return default

    def options(self):
        title = {tag: edit.text().strip() for tag, edit in self.title_edits.items()
                 if edit.text().strip()}
        return ProfileDxfOptions(
            scale_h=self._scale(self.cmb_h, 1000.0),
            scale_v=self._scale(self.cmb_v, 100.0),
            datum=None if self.chk_auto_datum.isChecked() else self.spn_datum.value(),
            profile_name=self.txt_name.text().strip(),
            title=title,
            title_block=self.box_tb.isChecked(),
            slope_unit=self.cmb_slope.currentText(),
            water_level_80=self.chk_80.isChecked(),
        )

"""Weir table crash and profile-editor / exported-conduit consistency."""

import os

from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtWidgets import QTableWidget

from SWMM_Sewer_Builder import plugin


def test_weir_without_qmax_does_not_crash(fake):
    """Bug 6: any weir raised "could not convert string to float: ''"."""
    dlg = fake()
    dlg.tbl_weirs = QTableWidget(0, 9)
    weir = {"link_id": "WEIR_1", "from_node": "7", "to_node": "OUT_1", "type": "TRANSVERSE",
            "shape": "RECT_OPEN", "offset": 0.0, "height": 1.7, "width": 1.0, "coeff": 1.84,
            "endcon": 0.0, "source": "drawn"}
    dlg._add_weir_definition(weir)
    assert dlg.tbl_weirs.rowCount() == 1
    assert dlg.tbl_weirs.columnCount() == 9
    assert [dlg.tbl_weirs.item(0, c).text() for c in range(9)] == [
        "WEIR_1", "7", "OUT_1", "TRANSVERSE", "RECT_OPEN", "0.000", "1.700", "1.000", "drawn"]


class _ProfileRows:
    """Just enough of ProfileEditorDialog to run _recalculate()."""

    def __init__(self, rows):
        self.rows = rows
        self.spn_pendenza = type("S", (), {"value": lambda s: 0.005})()


_ProfileRows._recalculate = plugin.ProfileEditorDialog.__dict__["_recalculate"]


def test_profile_slope_follows_fixed_invert():
    """Bug 8b: after fixing an invert the rows kept showing the old slope."""
    rows = []
    for i in range(5):
        rows.append({"node_id": str(i + 1), "pk": 50.0 * i, "ground_elevation": 110.0 - 0.5 * i,
                     "pendenza": 0.005, "D": 0.25, "K": 80.0, "Q": 0.02, "materiale": "PVC",
                     "tipo_scavo": "A", "larghezza_scavo": 1.0, "salto_fondo": 0.0})
    rows[-1]["invert_elevation"] = 100.0
    rows[2]["invert_elevation"] = 100.6   # fixed at node 3
    rows[2]["quota_fissa"] = True
    editor = _ProfileRows(rows)
    editor._recalculate()
    for i in range(1, 5):
        real = (rows[i - 1]["invert_elevation"] - rows[i]["invert_elevation"]) / 50.0
        assert abs(rows[i]["pendenza"] - real) < 1e-9, (i, rows[i]["pendenza"], real)
    # Upstream of the fixed node the reference slope still applies...
    assert abs(rows[1]["pendenza"] - 0.005) < 1e-9
    # ...and below node 4 (100.25). Segment 3 -> 4, stored on row 4, really
    # falls (100.6 - 100.25) / 50 m = 0.007, not the typed 0.005.
    assert abs(rows[4]["pendenza"] - 0.005) < 1e-9
    assert abs(rows[3]["pendenza"] - 0.007) < 1e-9


class _SegmentBuilder:
    """Just enough of the main dialog to run create_segments_from_profile_nodes()."""

    def __init__(self, trace, nodes, outdir):
        self.trace, self.nodes, self.outdir = trace, nodes, outdir
        self.cmb_tracciato, self.cmb_nodi = "trace", "nodes"
        self.cmb_condotte = type("C", (), {"findData": lambda s, x: -1})()
        self.messages = []

    def get_layer(self, combo):
        return self.trace if combo == "trace" else self.nodes

    def auto_output_path(self, name):
        return os.path.join(self.outdir, name)

    def log_msg(self, msg):
        self.messages.append(msg)

    def refresh_layers(self):
        pass

    def set_collector_workflow_locked(self, locked):
        pass


for _name in ("create_segments_from_profile_nodes", "first_selected_or_single_line",
              "_branch_prefix_from_trace", "extract_subline", "attr", "attr_float"):
    setattr(_SegmentBuilder, _name, plugin.SewerSWMMBuilderDialog.__dict__[_name])


def test_exported_conduit_uses_the_diameter_verified_in_the_profile(tmp_path, monkeypatch):
    """Bug 8a: segment 7 -> 8 verified as DN250 was exported as DN160.

    The profile editor stores the DN of segment (i-1) -> i on row i, so
    "DN250 from node 8" covers 7 -> 8 and every segment after it.
    """
    monkeypatch.setattr(plugin.QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(plugin.QMessageBox, "critical", lambda *a, **k: (_ for _ in ()).throw(AssertionError(a)))
    trace = QgsVectorLayer("LineString?crs=EPSG:32633", "trace", "memory")
    f = QgsFeature(trace.fields())
    f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(0, 0), QgsPointXY(450, 0)]))
    trace.dataProvider().addFeature(f)
    nodes = QgsVectorLayer("Point?crs=EPSG:32633", "nodes", "memory")
    nodes.dataProvider().addAttributes([QgsField("node_id", QVariant.String), QgsField("pk", QVariant.Double),
                                        QgsField("q_scorr", QVariant.Double), QgsField("diam_m", QVariant.Double),
                                        QgsField("materiale", QVariant.String)])
    nodes.updateFields()
    for i in range(10):
        n = QgsFeature(nodes.fields())
        n.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(50.0 * i, 0)))
        n["node_id"], n["pk"], n["q_scorr"] = str(i + 1), 50.0 * i, 105.0 - 0.4 * i
        n["diam_m"] = 0.25 if i + 1 >= 8 else 0.16
        n["materiale"] = "PVC"
        nodes.dataProvider().addFeature(n)
    builder = _SegmentBuilder(trace, nodes, str(tmp_path))
    builder.create_segments_from_profile_nodes()
    out = QgsVectorLayer(os.path.join(str(tmp_path), "pipe_calculated.gpkg"), "out", "ogr")
    assert out.isValid()
    dn = {(c["id_monte"], c["id_valle"]): round(c["diam_m"], 3) for c in out.getFeatures()}
    assert dn[("6", "7")] == 0.16
    assert dn[("7", "8")] == 0.25
    assert dn[("8", "9")] == 0.25
    assert dn[("9", "10")] == 0.25
    for lyr in list(QgsProject.instance().mapLayers().values()):
        QgsProject.instance().removeMapLayer(lyr.id())

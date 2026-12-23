"""Preliminary network check before the SWMM runs."""

from SWMM_Sewer_Builder import network_checks as nc


def _node(x, ground, invert, **flags):
    return dict(x=float(x), y=0.0, quota_terr=ground, quota_fondo=invert, **flags)


def _conduit(cid, a, b, length=50.0, **extra):
    c = dict(cond_id=cid, from_node=a, to_node=b, length=length, in_offset=0.0, out_offset=0.0,
             diam_m=0.4, vertices=[])
    c.update(extra)
    return c


def _line():
    nodes = {
        "N1": _node(0, 102.0, 100.0),
        "N2": _node(50, 101.8, 99.8),
        "N3": _node(100, 101.6, 99.6),
        "OUT": _node(150, 101.4, 99.4),
    }
    conduits = [_conduit("C1", "N1", "N2"), _conduit("C2", "N2", "N3"), _conduit("C3", "N3", "OUT")]
    return nodes, conduits


def kinds(issues):
    return sorted((i["kind"], i["id"]) for i in issues)


def test_clean_network_has_no_issue():
    nodes, conduits = _line()
    assert nc.network_issues(nodes, conduits, {"OUT"}) == []
    assert nc.issue_summary([]) == "no problems"


def test_outfall_at_elevation_zero_is_an_error():
    nodes, conduits = _line()
    nodes["OUT"]["quota_fondo"] = 0.0
    nodes["OUT"]["quota_terr"] = 0.0
    issues = nc.network_issues(nodes, conduits, {"OUT"})
    assert ("invert_zero", "OUT") in kinds(issues)
    first = issues[0]
    assert first["severity"] == nc.ERROR and first["id"] == "OUT"
    assert first["x"] == 150.0


def test_zero_elevations_are_fine_for_a_network_near_sea_level():
    nodes = {"N1": _node(0, 0.8, 0.0), "OUT": _node(50, 0.5, -0.3)}
    issues = nc.network_issues(nodes, [_conduit("C1", "N1", "OUT")], {"OUT"})
    assert issues == []


def test_missing_ground_and_invert_from_the_layer():
    nodes, conduits = _line()
    nodes["N2"].update(quota_terr=0.0, quota_fondo=-2.0, ground_missing=True, invert_missing=True)
    nodes["N3"]["invert_missing"] = True
    found = kinds(nc.network_issues(nodes, conduits, {"OUT"}))
    assert ("ground_missing", "N2") in found
    assert ("invert_missing", "N3") in found
    # N2 is also an adverse slope from N1 (100.0 -> -2.0 is not adverse) but
    # N2 -> N3 rises from -2.0 to 99.6.
    assert ("adverse_slope", "C2") in found


def test_invert_above_ground():
    nodes, conduits = _line()
    nodes["N1"]["quota_fondo"] = 102.5
    assert ("invert_above_ground", "N1") in kinds(nc.network_issues(nodes, conduits, {"OUT"}))


def test_adverse_slope_uses_the_offsets():
    nodes, conduits = _line()
    conduits[1]["out_offset"] = 0.5  # N2 99.8 -> N3 99.6 + 0.5 = 100.1
    issues = [i for i in nc.network_issues(nodes, conduits, {"OUT"}) if i["kind"] == "adverse_slope"]
    assert [i["id"] for i in issues] == ["C2"]
    assert "-0.60 %" in issues[0]["message"]
    # Within 1 cm is not flagged.
    conduits[1]["out_offset"] = 0.205
    assert not [i for i in nc.network_issues(nodes, conduits, {"OUT"}) if i["kind"] == "adverse_slope"]


def test_conduit_data_flags():
    nodes, conduits = _line()
    conduits[0].update(diam_missing=True, diam_m=0.3)
    conduits[1].update(length=2.0)
    conduits[2].update(in_offset_clipped=-0.15)
    found = kinds(nc.network_issues(nodes, conduits, {"OUT"}))
    assert ("diameter_missing", "C1") in found
    assert ("short_conduit", "C2") in found
    assert ("offset_below_node", "C3") in found


def test_isolated_node_dead_end_and_part_without_outfall():
    nodes, conduits = _line()
    nodes["LONE"] = _node(500, 102.0, 100.0)
    # A branch drawn the wrong way: N4 -> N5 -> N2 reversed as N2 <- N5 is fine,
    # but here C5 points into N5 and nothing leaves it.
    nodes["N4"] = _node(0, 103.0, 101.0)
    nodes["N5"] = _node(20, 102.0, 100.5)
    conduits.append(_conduit("C4", "N4", "N5"))
    # Separate network with no outfall.
    nodes["A1"] = _node(900, 105.0, 103.0)
    nodes["A2"] = _node(950, 104.0, 102.5)
    conduits.append(_conduit("CA", "A1", "A2"))
    found = kinds(nc.network_issues(nodes, conduits, {"OUT"}))
    assert ("isolated_node", "LONE") in found
    assert ("dead_end", "N5") in found
    assert ("dead_end", "A2") in found
    assert ("no_outfall_reached", "A1") in found
    assert ("no_outfall_reached", "N4") in found
    assert ("dead_end", "OUT") not in found


def test_regulators_and_replaced_conduits_count_as_links():
    nodes, conduits = _line()
    nodes["S"] = _node(200, 101.0, 97.0)
    nodes["OUT2"] = _node(250, 100.0, 96.0)
    conduits.append(_conduit("CS", "OUT", "S"))
    # Conduit CS is replaced by a pump OUT -> S; S leaves through an orifice.
    issues = nc.network_issues(
        nodes, conduits, {"OUT2"},
        regulator_links=[("P1", "Pump", "OUT", "S"), ("OR1", "Orifice", "S", "OUT2")],
        replaced_links={"CS"}, storage_ids={"S"})
    assert kinds(issues) == []


def test_no_outfall_at_all():
    nodes, conduits = _line()
    issues = nc.network_issues(nodes, conduits, set())
    assert issues[0]["kind"] == "no_outfall" and issues[0]["severity"] == nc.ERROR
    assert nc.issue_summary(issues).startswith("1 error")


def test_read_nodes_and_conduits_flag_missing_values():
    """Missing ground/invert/diameter in the layers are flagged for the check."""
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsPointXY, QgsVectorLayer
    from qgis.PyQt.QtCore import QVariant
    from conftest import D, FakeDialog

    nodes = QgsVectorLayer("Point?crs=EPSG:32633", "nodes", "memory")
    nodes.dataProvider().addAttributes([QgsField("node_id", QVariant.String), QgsField("elevaz", QVariant.Double),
                                        QgsField("q_scorr", QVariant.Double)])
    nodes.updateFields()
    for node_id, x, ground, invert in (("A", 0, 102.0, 100.0), ("B", 50, None, None), ("C", 100, 101.0, None)):
        f = QgsFeature(nodes.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, 0)))
        f["node_id"], f["elevaz"], f["q_scorr"] = node_id, ground, invert
        nodes.dataProvider().addFeature(f)
    pipes = QgsVectorLayer("LineString?crs=EPSG:32633", "pipes", "memory")
    pipes.dataProvider().addAttributes([QgsField("cond_id", QVariant.String), QgsField("id_monte", QVariant.String),
                                        QgsField("id_valle", QVariant.String), QgsField("diam_mm", QVariant.Double)])
    pipes.updateFields()
    for cid, a, b, xa, xb, dn in (("C1", "A", "B", 0, 50, 400.0), ("C2", "B", "C", 50, 100, None)):
        f = QgsFeature(pipes.fields())
        f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(xa, 0), QgsPointXY(xb, 0)]))
        f["cond_id"], f["id_monte"], f["id_valle"], f["diam_mm"] = cid, a, b, dn
        pipes.dataProvider().addFeature(f)
    dialog = FakeDialog()
    basin = QgsGeometry.fromRect(nodes.extent().buffered(50))
    nodi, _feats = D.read_nodes(dialog, nodes, basin)
    assert not nodi["A"]["ground_missing"] and not nodi["A"]["invert_missing"]
    assert nodi["B"]["ground_missing"] and nodi["B"]["invert_missing"]
    assert nodi["B"]["quota_terr"] == 0.0 and nodi["B"]["quota_fondo"] == -2.0
    assert nodi["C"]["invert_missing"] and nodi["C"]["quota_fondo"] == 99.0
    conduits = dialog.read_conduits(pipes, nodes, nodi)
    by_id = {c["cond_id"]: c for c in conduits}
    assert not by_id["C1"]["diam_missing"] and by_id["C2"]["diam_missing"]
    found = kinds(nc.network_issues(nodi, conduits, {"C"}))
    assert ("ground_missing", "B") in found
    assert ("invert_missing", "C") not in found  # an outfall's own invert is listed only when 0
    assert ("diameter_missing", "C2") in found

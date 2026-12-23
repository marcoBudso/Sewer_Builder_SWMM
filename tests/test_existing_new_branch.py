"""New branches drawn on an imported existing network (section D of tab 2)."""

import os

from qgis.core import (QgsFeature, QgsField, QgsGeometry, QgsPointXY, QgsProject,
                       QgsVectorFileWriter, QgsVectorLayer)
from qgis.PyQt.QtCore import QVariant

from conftest import D, Value

NODE_FIELDS = [
    ("node_id", QVariant.String), ("elevaz", QVariant.Double), ("ground_elevation", QVariant.Double),
    ("q_scorr", QVariant.Double), ("invert_elevation", QVariant.Double), ("prof_scav", QVariant.Double),
    ("invert_top", QVariant.Double), ("invert_bottom", QVariant.Double), ("has_drop", QVariant.Int),
    ("pk", QVariant.Double), ("Distance", QVariant.Double), ("pendenza", QVariant.Double),
    ("diam_m", QVariant.Double), ("materiale", QVariant.String), ("estradosso", QVariant.Double),
    ("source_ground", QVariant.String), ("source_invert", QVariant.String), ("qa_status", QVariant.String),
    ("original_fid", QVariant.Int),
]
CONDUIT_FIELDS = [
    ("cond_id", QVariant.String), ("id_monte", QVariant.String), ("id_valle", QVariant.String),
    ("from_node", QVariant.String), ("to_node", QVariant.String), ("z_monte", QVariant.Double),
    ("z_valle", QVariant.Double), ("length", QVariant.Double), ("Lenght", QVariant.Double),
    ("pendenza", QVariant.Double), ("Slope", QVariant.Double), ("diam_m", QVariant.Double),
    ("roughness", QVariant.Double), ("materiale", QVariant.String), ("topology_src", QVariant.String),
    ("diameter_src", QVariant.String), ("edit_source", QVariant.String), ("manual_fields", QVariant.String),
    ("qa_status", QVariant.String), ("original_fid", QVariant.Int),
]


class Fake:
    def __init__(self):
        self.spn_roughness = Value(0.013)
        self.messages = []

    def log_msg(self, msg):
        self.messages.append(str(msg))


for _name in ["attr", "attr_float", "_ensure_layer_fields", "_set_if_field", "_clear_provider_primary_key_attrs",
              "_add_verified_branch_nodes", "_merge_branch_into_verified_network", "_build_existing_network_branches",
              "_unique_field_value"]:
    setattr(Fake, _name, D.__dict__[_name])


def _gpkg_layer(tmp_path, name, geom, fields, rows):
    mem = QgsVectorLayer(f"{geom}?crs=EPSG:3003", name, "memory")
    mem.dataProvider().addAttributes([QgsField(n, t) for n, t in fields])
    mem.updateFields()
    for geometry, values in rows:
        f = QgsFeature(mem.fields())
        f.setGeometry(geometry)
        for k, v in values.items():
            f[k] = v
        mem.dataProvider().addFeature(f)
    path = os.path.join(str(tmp_path), name + ".gpkg")
    QgsVectorFileWriter.writeAsVectorFormat(mem, path, "UTF-8", mem.crs(), "GPKG")
    layer = QgsVectorLayer(path, name, "ogr")
    assert layer.isValid()
    return layer


def _network(tmp_path):
    """Existing E1 -> E2 -> E3 (80 m each); a branch splits E1-E2 at node A3."""
    nodes = []
    for nid, x, z in (("E1", 0, 99.0), ("E2", 80, 98.6), ("E3", 160, 98.2)):
        nodes.append((QgsGeometry.fromPointXY(QgsPointXY(x, 0)), dict(
            node_id=nid, elevaz=101.0, ground_elevation=101.0, q_scorr=z, invert_elevation=z,
            invert_top=z, invert_bottom=z, has_drop=0, diam_m=0.5)))
    # A3 was added when the trace split E1-E2 at x=40 (invert 98.8)
    nodes.append((QgsGeometry.fromPointXY(QgsPointXY(40, 0)), dict(
        node_id="A3", q_scorr=98.8, invert_elevation=98.8, invert_top=98.8, invert_bottom=98.8)))
    conduits = []
    for cid, a, b, xa, xb, za, zb in (("C1_1", "E1", "A3", 0, 40, 99.0, 98.8), ("C1_2", "A3", "E2", 40, 80, 98.8, 98.6),
                                      ("C2", "E2", "E3", 80, 160, 98.6, 98.2)):
        conduits.append((QgsGeometry.fromPolylineXY([QgsPointXY(xa, 0), QgsPointXY(xb, 0)]), dict(
            cond_id=cid, id_monte=a, id_valle=b, from_node=a, to_node=b, z_monte=za, z_valle=zb,
            length=float(xb - xa), Lenght=float(xb - xa), diam_m=0.5, edit_source="automatic")))
    node_layer = _gpkg_layer(tmp_path, "existing_nodes_verified", "Point", NODE_FIELDS, nodes)
    conduit_layer = _gpkg_layer(tmp_path, "existing_conduits_verified", "LineString", CONDUIT_FIELDS, conduits)
    fake = Fake()
    # mark A3 as owned by branch A, as _on_existing_branch_trace_finished does
    fake._ensure_layer_fields(node_layer, [("branch", QVariant.String)])
    node_layer.startEditing()
    for f in node_layer.getFeatures():
        if f["node_id"] == "A3":
            node_layer.changeAttributeValue(f.id(), node_layer.fields().indexFromName("branch"), "A")
    assert node_layer.commitChanges()
    return fake, node_layer, conduit_layer


def _branch(drop=0.0):
    """Branch A1 -> A2 -> A3 coming from the north, 30 m stretches."""
    profile = QgsVectorLayer("Point?crs=EPSG:3003", "manhole_calculated_A", "memory")
    profile.dataProvider().addAttributes([QgsField(n, t) for n, t in (
        ("node_id", QVariant.String), ("elevaz", QVariant.Double), ("q_scorr", QVariant.Double),
        ("pk", QVariant.Double), ("diam_m", QVariant.Double), ("materiale", QVariant.String))])
    profile.updateFields()
    rows = [("A1", 40, 60, 102.0, 99.6 + drop, 0.0), ("A2", 40, 30, 101.5, 99.3 + drop, 30.0),
            ("A3", 40, 0, 101.0, 98.8, 60.0)]
    if drop:
        rows.append(("A3", 40, 0, 101.0, 98.8 + drop, 60.0))
    for nid, x, y, g, z, pk in rows:
        f = QgsFeature(profile.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
        f.setAttributes([nid, g, z, pk, 0.3, "PVC"])
        profile.dataProvider().addFeature(f)
    pipes = QgsVectorLayer("LineString?crs=EPSG:3003", "pipe_calculated_A", "memory")
    pipes.dataProvider().addAttributes([QgsField(n, t) for n, t in (
        ("cond_id", QVariant.String), ("id_monte", QVariant.String), ("id_valle", QVariant.String),
        ("z_monte", QVariant.Double), ("z_valle", QVariant.Double), ("length", QVariant.Double),
        ("pendenza", QVariant.Double), ("diam_m", QVariant.Double), ("materiale", QVariant.String))])
    pipes.updateFields()
    for a, b, ya, yb, za, zb in (("A1", "A2", 60, 30, 99.6 + drop, 99.3 + drop), ("A2", "A3", 30, 0, 99.3 + drop, 98.8 + drop)):
        f = QgsFeature(pipes.fields())
        f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(40, ya), QgsPointXY(40, yb)]))
        f.setAttributes([f"COND_{a}_{b}", a, b, za, zb, 30.0, (za - zb) / 30.0, 0.3, "PVC"])
        pipes.dataProvider().addFeature(f)
    return profile, pipes


def _by_id(layer, field):
    return {str(f[field]): f for f in layer.getFeatures()}


def test_branch_is_added_to_the_verified_network(tmp_path):
    fake, nodes, conduits = _network(tmp_path)
    profile, pipes = _branch()
    added_nodes, added_conduits, connected = fake._merge_branch_into_verified_network("A", profile, pipes, nodes, conduits)
    assert (added_nodes, added_conduits, connected) == (3, 2, [])
    n = _by_id(nodes, "node_id")
    assert sorted(n) == ["A1", "A2", "A3", "E1", "E2", "E3"]
    assert n["A1"]["elevaz"] == 102.0 and n["A1"]["q_scorr"] == 99.6
    assert abs(n["A1"]["prof_scav"] - 2.4) < 1e-9
    assert n["A3"]["q_scorr"] == 98.8 and n["A3"]["branch"] == "A"
    c = _by_id(conduits, "cond_id")
    assert sorted(c) == ["C1_1", "C1_2", "C2", "COND_A1_A2", "COND_A2_A3"]
    assert c["COND_A2_A3"]["edit_source"] == "new_branch"
    assert c["COND_A2_A3"]["z_valle"] == 98.8 and c["COND_A2_A3"]["diam_m"] == 0.3
    assert c["COND_A2_A3"]["roughness"] == 0.013


def test_regenerating_a_branch_replaces_it(tmp_path):
    fake, nodes, conduits = _network(tmp_path)
    profile, pipes = _branch()
    fake._merge_branch_into_verified_network("A", profile, pipes, nodes, conduits)
    profile, pipes = _branch(drop=0.5)
    fake._merge_branch_into_verified_network("A", profile, pipes, nodes, conduits)
    assert nodes.featureCount() == 6 and conduits.featureCount() == 5
    n = _by_id(nodes, "node_id")
    # The connection node keeps the existing invert, without a drop: the drop
    # belongs to the new conduit, which enters 0.5 m above the bottom.
    assert n["A3"]["invert_top"] == 98.8 and n["A3"]["has_drop"] == 0
    assert _by_id(conduits, "cond_id")["COND_A2_A3"]["z_valle"] == 99.3


def test_branch_connected_to_existing_node_does_not_duplicate_it(tmp_path):
    fake, nodes, conduits = _network(tmp_path)
    profile = QgsVectorLayer("Point?crs=EPSG:3003", "manhole_calculated_B", "memory")
    profile.dataProvider().addAttributes([QgsField("node_id", QVariant.String), QgsField("q_scorr", QVariant.Double),
                                          QgsField("elevaz", QVariant.Double), QgsField("pk", QVariant.Double)])
    profile.updateFields()
    for nid, y, z, pk in (("B1", 50, 99.5, 0.0), ("E2", 0, 98.6, 50.0)):
        f = QgsFeature(profile.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(80, y)))
        f.setAttributes([nid, z, 101.0, pk])
        profile.dataProvider().addFeature(f)
    pipes = QgsVectorLayer("LineString?crs=EPSG:3003", "pipe_calculated_B", "memory")
    pipes.dataProvider().addAttributes([QgsField("cond_id", QVariant.String), QgsField("id_monte", QVariant.String),
                                        QgsField("id_valle", QVariant.String), QgsField("z_monte", QVariant.Double),
                                        QgsField("z_valle", QVariant.Double), QgsField("diam_m", QVariant.Double)])
    pipes.updateFields()
    f = QgsFeature(pipes.fields())
    f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(80, 50), QgsPointXY(80, 0)]))
    f.setAttributes(["C2", "B1", "E2", 99.5, 98.6, 0.25])  # id collides with an existing conduit
    pipes.dataProvider().addFeature(f)
    added_nodes, added_conduits, connected = fake._merge_branch_into_verified_network("B", profile, pipes, nodes, conduits)
    assert (added_nodes, added_conduits, connected) == (1, 1, ["E2"])
    assert [f["node_id"] for f in nodes.getFeatures()].count("E2") == 1
    assert "C2_2" in _by_id(conduits, "cond_id")


def test_branches_rebuilt_from_layers_include_the_new_branch(tmp_path):
    fake, nodes, conduits = _network(tmp_path)
    profile, pipes = _branch()
    fake._merge_branch_into_verified_network("A", profile, pipes, nodes, conduits)
    fake.cmb_existing_branch = None
    del fake.cmb_existing_branch
    branches = D._reload_existing_branches_from_layers(fake, nodes, conduits)
    paths = sorted(tuple(b["node_ids"]) for b in branches)
    assert paths == [("A1", "A2", "A3"), ("A3", "E2", "E3"), ("E1", "A3")]
    assert fake.imported_existing_is_branched


def test_drawn_manual_node_takes_ground_level_from_dtm(tmp_path):
    import numpy as np
    from osgeo import gdal, osr
    path = os.path.join(str(tmp_path), "dtm.tif")
    ds = gdal.GetDriverByName("GTiff").Create(path, 10, 10, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((0, 10, 0, 100, 0, -10))
    srs = osr.SpatialReference(); srs.ImportFromEPSG(3003)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).WriteArray(np.full((10, 10), 57.25, dtype="float32"))
    ds = None
    from qgis.core import QgsRasterLayer, QgsCoordinateReferenceSystem
    dtm = QgsRasterLayer(path, "dtm")
    QgsProject.instance().addMapLayer(dtm)

    class Table:
        def __init__(self):
            self.rows = []

    class F(Fake):
        MANUAL_NODE_DEFAULT_DEPTH_M = 2.0

        def __init__(self):
            super().__init__()
            self.cmb_dtm = type("C", (), {"currentData": lambda s: dtm.id()})()
            self.tbl_extra_nodes = Table()
            self.tbl_extra_outfalls = Table()

        def _node_input_crs(self):
            return QgsCoordinateReferenceSystem("EPSG:3003")

        def _next_id_from_table(self, table, prefix):
            return f"{prefix}{len(table.rows) + 1}"

        def _set_table_row_values(self, table, values):
            table.rows.append(values)
            return len(table.rows) - 1

        def _lock_outfall_source(self, row):
            pass

        def _refresh_additional_previews(self):
            pass

    for name in ("_manual_additions_dtm", "add_extra_node_row", "sample_dtm_value"):
        setattr(F, name, D.__dict__[name])
    f = F()
    f.add_extra_node_row("node", QgsPointXY(45, 55))
    f.add_extra_node_row("outfall", QgsPointXY(45, 55))
    assert f.tbl_extra_nodes.rows[0][:4] == ["J_1", "57.250", "55.250", "2.000"]
    assert f.tbl_extra_outfalls.rows[0][1] == "55.250"
    f.add_extra_node_row("node", QgsPointXY(500, 500))  # outside the DTM
    assert f.tbl_extra_nodes.rows[1][1] == "0.000"
    QgsProject.instance().removeMapLayer(dtm.id())

"""INP export: rain gage interval, IDs, conduit end snapping."""

import copy
import re

import pytest
from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsPointXY, QgsVectorLayer
from qgis.PyQt.QtCore import QVariant

from conftest import branch_network, run_swmm
from SWMM_Sewer_Builder.inp_checks import invalid_swmm_id


def _total_precipitation_mm(rpt):
    with open(rpt) as handle:
        text = handle.read()
    match = re.search(r"Total Precipitation \.+\s+[\d.]+\s+([\d.]+)", text)
    assert match, text[:2000]
    return float(match.group(1))


@pytest.mark.parametrize("rain_type", ["Chicago", "Rectangular"])
@pytest.mark.parametrize("duration,step", [(60, 5), (62, 5), (90, 20), (45, 60), (61, 7)])
def test_any_duration_and_step_run_and_keep_idf_depth(fake, tmp_path, rain_type, duration, step):
    """Bug 3: ERROR 159 when the duration is not a multiple of the step."""
    dlg = fake(rain_type=rain_type, duration=duration, step=step)
    nodes, conduits, subs, basin = branch_network(0.8)
    text = dlg.build_inp(nodes, conduits, subs, basin, "N5")
    _inp, rpt, _out, error = run_swmm(text, tmp_path, "storm")
    assert error is None, error
    expected = 45.0 * (duration / 60.0) ** 0.35  # IDF h = a t^n
    assert abs(_total_precipitation_mm(rpt) - expected) < 0.01


def test_whole_steps_keep_the_original_series(fake):
    """With a whole number of steps the hyetograph is unchanged from v1.0.4."""
    for rain_type in ("Chicago", "Rectangular"):
        series = fake(rain_type=rain_type, duration=60, step=5)._rain_timeseries()
        assert [t for t, _v in series] == list(range(0, 70, 5))
        assert series[0][1] == 0.0 and series[-1][1] == 0.0
    rect = fake(rain_type="Rectangular", duration=60, step=5)._rain_timeseries()
    assert len({round(v, 9) for _t, v in rect[1:-1]}) == 1
    assert fake(duration=60, step=5)._rain_gage_interval_min() == 5
    assert fake(duration=62, step=5)._rain_gage_interval_min() == 1
    assert fake(duration=90, step=20)._rain_gage_interval_min() == 10


@pytest.mark.parametrize("bad", ["MH 1", "MH\t1", "MH;1", "", "  "])
def test_invalid_ids_are_detected(bad):
    assert invalid_swmm_id(bad)


@pytest.mark.parametrize("good", ["MH1", "COND_B1_B2", "N-1.5", "Pozzetto_à"])
def test_valid_ids_are_accepted(good):
    assert invalid_swmm_id(good) is None


def test_id_with_space_is_refused_with_a_clear_message(fake):
    """Bug 4: node "MH 1" produced ERROR 200 / ERROR 209 in SWMM."""
    nodes, conduits, subs, basin = branch_network()
    nodes = copy.deepcopy(nodes)
    nodes["MH 1"] = nodes.pop("N1")
    nodes["MH 1"]["node_id"] = "MH 1"
    conduits[0]["from_node"] = "MH 1"
    subs[0]["outlet"] = "MH 1"
    with pytest.raises(ValueError) as info:
        fake().build_inp(nodes, conduits, subs, basin, "N5")
    assert "'MH 1'" in str(info.value)


def test_ids_differing_only_by_case_are_refused(fake):
    nodes, conduits, subs, basin = branch_network()
    nodes["n2"] = dict(nodes["N2"], node_id="n2", x=81.0)
    with pytest.raises(ValueError) as info:
        fake().build_inp(nodes, conduits, subs, basin, "N5")
    assert "upper/lower case" in str(info.value)


def _layers(points, lines):
    node_layer = QgsVectorLayer("Point?crs=EPSG:32633", "nodes", "memory")
    node_layer.dataProvider().addAttributes([QgsField("node_id", QVariant.String)])
    node_layer.updateFields()
    for nid, (x, y) in points.items():
        f = QgsFeature(node_layer.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
        f["node_id"] = nid
        node_layer.dataProvider().addFeature(f)
    cond_layer = QgsVectorLayer("LineString?crs=EPSG:32633", "conduits", "memory")
    cond_layer.dataProvider().addAttributes([QgsField(n, QVariant.String) for n in ("cond_id", "id_monte", "id_valle")]
                                            + [QgsField("diam_m", QVariant.Double)])
    cond_layer.updateFields()
    for cid, up, down, coords in lines:
        f = QgsFeature(cond_layer.fields())
        f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(*c) for c in coords]))
        f["cond_id"], f["id_monte"], f["id_valle"], f["diam_m"] = cid, up, down, 0.25
        cond_layer.dataProvider().addFeature(f)
    nodes = {}
    for f in node_layer.getFeatures():
        p = f.geometry().asPoint()
        nodes[f["node_id"]] = {"node_id": f["node_id"], "x": p.x(), "y": p.y(),
                               "quota_fondo": 100.0, "feature": f}
    return node_layer, cond_layer, nodes


def test_conduit_from_manhole_outside_catchment_is_not_snapped(fake):
    """Bug 9: B1 outside the catchment produced conduit COND_B1_B2 B2 -> B2."""
    # B1 is outside the catchment, so it is not among the catchment nodes.
    node_layer, cond_layer, nodes = _layers(
        {"B2": (50.0, 0.0), "B3": (100.0, 0.0)},
        [("COND_B1_B2", "B1", "B2", [(0.0, 0.0), (50.0, 0.0)]),
         ("COND_B2_B3", "B2", "B3", [(50.0, 0.0), (100.0, 0.0)])])
    dlg = fake()
    conduits = dlg.read_conduits(cond_layer, node_layer, nodes)
    assert [(c["cond_id"], c["from_node"], c["to_node"]) for c in conduits] == [("COND_B2_B3", "B2", "B3")]
    assert any("COND_B1_B2 skipped" in m for m in dlg.messages)


def test_conduit_without_ids_snaps_within_tolerance_only(fake):
    node_layer, cond_layer, nodes = _layers(
        {"A": (0.0, 0.0), "B": (50.0, 0.0), "C": (100.0, 0.0)},
        [("NEAR", None, None, [(0.4, 0.3), (49.8, 0.0)]),      # ends 0.5 m and 0.2 m from A, B
         ("FAR", None, None, [(50.0, 0.0), (95.0, 0.0)]),      # ends 5 m short of C
         ("LOOP", None, None, [(100.0, 0.0), (100.5, 0.2)])])  # both ends at C
    dlg = fake()
    conduits = dlg.read_conduits(cond_layer, node_layer, nodes)
    assert [(c["cond_id"], c["from_node"], c["to_node"]) for c in conduits] == [("NEAR", "A", "B")]
    assert any("FAR skipped" in m for m in dlg.messages)
    assert any("LOOP skipped" in m and "both ends" in m for m in dlg.messages)

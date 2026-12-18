"""Surface ponding above manholes (ALLOW_PONDING + junction Aponded)."""

import types

import pytest

from conftest import FakeDialog, Value, branch_network, run_swmm
from SWMM_Sewer_Builder import optimizer, plugin, ponding

D = plugin.SewerSWMMBuilderDialog


class PondingDialog(FakeDialog):
    def __init__(self, enabled=True, depth=0.20, fraction=10.0, minimum=10.0, **kwargs):
        super().__init__(**kwargs)
        self.chk_ponding = Value(enabled)
        self.spn_pond_depth = Value(depth)
        self.spn_pond_fraction = Value(fraction)
        self.spn_pond_min_area = Value(minimum)


PondingDialog._sample_ponding_dtm = D.__dict__["_sample_ponding_dtm"]


def _junctions(text):
    return ponding.junction_ponding_from_inp(text)


def test_area_priority_manual_dtm_roads_fraction_minimum():
    settings = ponding.PondingSettings(enabled=True, fraction_pct=10.0, min_area_m2=10.0)
    nodes = {n: dict(quota_fondo=100.0, max_depth=2.0) for n in ("A", "B", "C", "D", "E", "F", "O")}
    nodes["A"]["ponded_manual"] = 55.0
    subs = [
        dict(outlet="A", area_ha=1.0, pond_dtm_m2=300.0),
        dict(outlet="B", area_ha=1.0, pond_dtm_m2=120.0, area_strade=900.0),
        dict(outlet="B", area_ha=0.5, pond_dtm_m2=30.0),  # second part of B: summed
        dict(outlet="C", area_ha=1.0, area_strade=800.0),
        dict(outlet="D", area_ha=0.5),
        dict(outlet="E", area_ha=0.5, pond_dtm_m2=2.0),
    ]
    areas = ponding.node_ponded_areas(nodes, subs, settings, excluded={"O"})
    assert areas["A"] == (55.0, "manual")
    assert areas["B"] == (150.0, "dtm")
    assert areas["C"] == (800.0, "roads")
    assert areas["D"] == (pytest.approx(500.0), "fraction")
    assert areas["E"] == (10.0, "minimum")
    assert areas["F"] == (10.0, "minimum")  # no subcatchment
    assert "O" not in areas


def test_dtm_fraction_ignores_nodata():
    assert ponding.dtm_fraction([1.0, 2.0, None, float("nan"), 3.0, 4.0], 2.0) == 0.5
    assert ponding.dtm_fraction([None], 2.0) is None


def test_default_off_keeps_the_old_inp():
    nodes, conduits, subs, basin = branch_network(0.4)
    old = FakeDialog().build_inp(nodes, conduits, subs, basin, "N5")
    off = PondingDialog(enabled=False).build_inp(nodes, conduits, subs, basin, "N5")
    assert old == off
    assert "ALLOW_PONDING          NO" in off
    assert all(area == 0.0 for area, _src in _junctions(off).values())


def test_inp_has_ponding_and_areas_but_not_on_outfall():
    nodes, conduits, subs, basin = branch_network(0.4)
    nodes["N2"]["ponded_manual"] = 40.0
    text = PondingDialog().build_inp(nodes, conduits, subs, basin, "N5")
    assert "ALLOW_PONDING          YES" in text
    junctions = _junctions(text)
    assert set(junctions) == {"N1", "N2", "N3", "N4"}
    assert junctions["N2"] == (40.0, "manual")
    assert junctions["N1"] == (pytest.approx(800.0), "fraction")  # 10 % of 0.8 ha


def test_ponded_water_flows_back_instead_of_being_lost(tmp_path):
    nodes, conduits, subs, basin = branch_network(0.4)
    lost = PondingDialog(enabled=False).build_inp(nodes, conduits, subs, basin, "N5")
    kept = PondingDialog(enabled=True, fraction=2.0).build_inp(nodes, conduits, subs, basin, "N5")
    *_x, rpt_lost, _o, error = run_swmm(lost, tmp_path, "lost")
    assert error is None, error
    _i, rpt_kept, _o2, error = run_swmm(kept, tmp_path, "kept")
    assert error is None, error

    def routing(rpt, label):
        for line in open(rpt):
            if line.strip().startswith(label):
                return float(line.split()[-1])
        raise AssertionError(label)

    # Without ponding the flooded water is lost; with it, it comes back.
    assert routing(rpt_lost, "Flooding Loss") > 0.05  # 10^6 L
    assert routing(rpt_kept, "Flooding Loss") < 0.01 * routing(rpt_lost, "Flooding Loss")
    assert routing(rpt_kept, "External Outflow") > routing(rpt_lost, "External Outflow")

    dialog = PondingDialog()
    _links, results = dialog.parse_swmm_rpt_results(rpt_kept)
    flooded = [n for n, r in results.items() if (r.get("flood_m3") or 0) > 0]
    assert flooded
    assert all(results[n]["pond_h_m"] > 0 for n in flooded)
    # Sizing still sees the overflow as flooding.
    _l, nodes_report = optimizer.parse_report(rpt_kept)
    assert sum(r["flood_m3"] for r in nodes_report.values()) > 0


def test_dtm_area_below_rim_plus_depth(tmp_path):
    from osgeo import gdal, osr
    from qgis.core import QgsCoordinateReferenceSystem, QgsGeometry, QgsProject, QgsRasterLayer

    # 100 x 100 m DEM, 1 m cells: ground 102.0 on the left half, 103.0 on the right.
    path = str(tmp_path / "dem.tif")
    ds = gdal.GetDriverByName("GTiff").Create(path, 100, 100, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((0, 1, 0, 100, 0, -1))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32632)
    ds.SetProjection(srs.ExportToWkt())
    import numpy as np
    data = np.full((100, 100), 103.0, dtype=np.float32)
    data[:, :50] = 102.0
    ds.GetRasterBand(1).WriteArray(data)
    ds = None
    layer = QgsRasterLayer(path, "dem")
    assert layer.isValid()
    QgsProject.instance().addMapLayer(layer)
    try:
        dialog = PondingDialog(depth=0.2)
        dialog.cmb_dtm = types.SimpleNamespace(currentData=lambda: layer.id())
        nodes = {"N1": dict(quota_fondo=100.0, max_depth=2.0)}  # rim 102.0
        geom = QgsGeometry.fromWkt("POLYGON((0 0, 100 0, 100 100, 0 100, 0 0))")
        subs = [dict(outlet="N1", area_ha=1.0, geometry=geom)]
        dialog._sample_ponding_dtm(subs, nodes, QgsCoordinateReferenceSystem("EPSG:32632"))
        assert subs[0]["pond_dtm_m2"] == pytest.approx(5000.0, rel=0.03)
        assert ponding.node_ponded_areas(nodes, subs, dialog._ponding_settings())["N1"][1] == "dtm"
    finally:
        QgsProject.instance().removeMapLayer(layer.id())

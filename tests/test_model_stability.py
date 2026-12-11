"""Sizes that make a model slosh (sewers turned into storage upstream of a
pump station or a storage) and the checks against them."""
import pytest
from swmm.toolkit import solver

from conftest import FakeDialog, branch_network, run_swmm
from SWMM_Sewer_Builder import coordinated as co
from SWMM_Sewer_Builder import optimizer
from SWMM_Sewer_Builder import pump_station as stations

from test_coordinated import network, storms
from test_optimizer import pump_model


def _run(inp, rpt, out):
    solver.swmm_run(inp, rpt, out)


INP = """[OPTIONS]
FLOW_UNITS LPS
LINK_OFFSETS DEPTH

[JUNCTIONS]
A  10.0  1.80  0  0  0
B   9.8  3.00  0  0  0
D   9.5  2.00  0  0  0

[OUTFALLS]
O   9.0  FREE  NO

[STORAGE]
W   8.0  3.43  0  TABULAR  WW  0  0

[CONDUITS]
C1  A  B  50  0.013  0.0  0.5  0  0
C2  B  W  50  0.013  0.0  0.5  0  0
C3  D  O  50  0.013  0.0  0.0  0  0

[PUMPS]
P1  W  D  PC1  ON  0.5  0.2
P2  W  D  PC2  ON  1.0  0.2

[XSECTIONS]
C1  CIRCULAR  0.5  0  0  0  1
C2  CIRCULAR  0.5  0  0  0  1
C3  CIRCULAR  0.5  0  0  0  1

[CURVES]
WW   STORAGE  0.0  100
WW            3.4  100
PC1  PUMP2    0.0  0.0
PC1           0.9  0.0
PC1           1.0  20.0
PC1           2.0  20.0
PC2  PUMP4    0.0  0.0
PC2           0.8  20.0
"""


def test_conduit_fits_in_the_manholes_at_its_ends():
    limits = optimizer.conduit_depth_limits(optimizer.InpDocument(INP))
    # C1: manhole A 1.80 m, B 3.00 m less the 0.5 m outlet offset.
    assert limits["C1"] == pytest.approx(1.80)
    # C2: B 3.00 m, wet well 3.43 m less 0.5 m.
    assert limits["C2"] == pytest.approx(2.93)
    # C3 ends in an outfall: only manhole D counts.
    assert limits["C3"] == pytest.approx(2.00)


def test_optimizer_never_grows_a_pipe_above_the_ground(tmp_path):
    """Shallow manholes (0.9 m): DN200 pipes that would need more are kept
    within the manhole depth, even if the limits are not met."""
    nodes, conduits, subs, basin = branch_network(0.2)
    for node in nodes.values():
        node["quota_terr"] = node["quota_fondo"] + 0.9
        node["max_depth"] = 0.9
    text = FakeDialog().build_inp(nodes, conduits, subs, basin, "N5")
    inp, rpt, _out, error = run_swmm(text, tmp_path, "shallow")
    assert error is None, error
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), optimizer.OptimizerSettings(), _run)
    limits = optimizer.conduit_depth_limits(optimizer.InpDocument.read(inp))
    assert result.design
    for link, diameter in result.design.items():
        if link in limits:
            assert diameter <= limits[link] + 1e-9, (link, diameter, limits[link])


def test_pipes_below_a_pump_do_not_hold_it_back_in_the_coordinated_sizing():
    """A pipe below the pump above its filling limit caps the pump in the
    plain optimizer, but not when the conduits are sized after the pumps."""
    doc = optimizer.InpDocument(INP)
    metrics = {"flooded_nodes": ["D"], "critical_links": ["C1", "C3"]}
    plain = optimizer._Network(doc, settings=optimizer.OptimizerSettings(optimize_conduits=False))
    assert not plain.downstream_ok(metrics, "P1")
    sized = optimizer._Network(doc, settings=optimizer.OptimizerSettings(
        optimize_conduits=False, downstream_conduits_sized=True))
    assert sized.downstream_ok(metrics, "P1")
    # Flooding below the pump at a node that drains into a sized pipe does
    # not hold it back either; a pipe that is not circular still does.
    assert sized.downstream_ok({"flooded_nodes": ["D"], "critical_links": []}, "P1")
    shaped = optimizer.InpDocument(INP.replace("C3  CIRCULAR  0.5", "C3  RECT_CLOSED  0.5  0.5"))
    boxed = optimizer._Network(shaped, settings=optimizer.OptimizerSettings(
        optimize_conduits=False, downstream_conduits_sized=True))
    assert not boxed.downstream_ok(metrics, "P1")


def test_pump_curve_with_no_flow_above_the_start_level_is_reported():
    warnings = stations.dead_band_warnings(optimizer.InpDocument(INP))
    # PUMP2 (stepwise): 20 L/s only above 0.9 m, start level 0.5 m.
    assert len(warnings) == 1 and warnings[0].startswith("Pump P1: its curve PC1 delivers no flow up to 0.90 m")
    # PUMP4 starting from zero at the invert and a start level above the dead band: fine.
    fine = INP.replace("P1  W  D  PC1  ON  0.5  0.2", "P1  W  O  PC1  ON  1.0  0.2")
    assert stations.dead_band_warnings(optimizer.InpDocument(fine)) == []


def test_storage_is_kept_below_the_filling_limit_of_its_incoming_sewer(tmp_path):
    """Storage N4 fed by DN600 conduit C3 (no offset): its useful depth is
    0.8 x 0.6 m, so the sewer is not backed up above its filling limit and
    the volume is held by the storage, not by the pipes upstream of it."""
    doc, chicago, rect = storms(network(), durations=(60, 240))
    params = {"max_passes": 3}
    result = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run,
                            include={"storage:N4"}).run()
    detail = result["details"]["storage:N4"]
    assert detail["limited_by_inlet"] == "C3" and detail["limited_by_weir"] is None
    assert detail["useful_depth_m"] == pytest.approx(0.48, abs=1e-6)
    assert detail["converged"]
    # The stored volume in time of every duration, for the report chart.
    volumes = result["checks"]["storage:N4"]["volume_series"]
    assert [v["duration_min"] for v in volumes] == [60, 240]
    assert all(max(v["volume_m3"]) > 0 for v in volumes)
    free = co.Coordinator(doc, str(tmp_path / "free"), chicago, rect, dict(params, limit_storage_to_inlet=False),
                          _run, include={"storage:N4"}).run()
    assert free["details"]["storage:N4"]["limited_by_inlet"] is None
    # Holding the same storms at a lower level takes more volume.
    assert detail["full_volume_m3"] > free["details"]["storage:N4"]["full_volume_m3"]


def test_station_at_its_largest_flow_gets_a_larger_wet_well(tmp_path):
    """40 L/s pump, 12 m² wet well: at x10 the wet well still backs up the
    sewer C2 (offset 2.0 m, DN600): the wet well grows before C2 does."""
    inp, rpt = pump_model(tmp_path, "grow", 40.0, 1.0)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), optimizer.OptimizerSettings(), _run)
    assert result.feasible
    grown = [t for t in result.trials if t.action.startswith("Enlarge: wet well N3")]
    enlarged_c2 = [t.run for t in result.trials if t.action.startswith("Enlarge") and "C2 " in t.action]
    assert grown and (not enlarged_c2 or grown[0].run < enlarged_c2[0])
    assert result.design["P1#a"] > 1.0
    doc = optimizer.InpDocument.read(result.best_inp)
    areas = [float(t[-1]) for _i, t, _c in doc.rows("CURVES") if t[0] == "WW"]
    assert areas == pytest.approx([12.0 * result.design["P1#a"]] * 2)


def test_pumps_sharing_a_wet_well_scale_it_once():
    """Two pumps of one wet well with area factors 4 and 2: the well is 4x, and
    a storage size written by the coordinated sizing does not undo it."""
    doc = optimizer.InpDocument(INP)
    state = co.initial_state(doc)
    state["pumps"] = {"P1": {"P1": 1.0, "P1#a": 4.0}, "P2": {"P2": 1.0, "P2#a": 2.0}}
    composed = co.compose(doc, state, None, optimizer.OptimizerSettings())
    areas = [float(t[-1]) for _i, t, _c in composed.rows("CURVES") if t[0] == "WW"]
    assert areas == pytest.approx([400.0, 400.0])

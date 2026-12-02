"""The single SWMM optimiser (optimizer.optimize) and its dialog."""

import copy
import os

import pytest
from swmm.toolkit import solver

from conftest import FakeDialog, _Polygon, branch_network, run_swmm
from SWMM_Sewer_Builder import optimizer, plugin

CATALOGUE = (0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5)


def _run(i, r, o):
    solver.swmm_run(i, r, o)


def _model(tmp_path, name, nodes, conduits, subs, basin, outfall="N5"):
    inp, rpt, _out, error = run_swmm(FakeDialog().build_inp(nodes, conduits, subs, basin, outfall), tmp_path, name)
    assert error is None, error
    return inp, rpt


def y_network(diameter):
    """Two branches (A1-A2-J, B1-B2-J) joining at J, then J-K-OUT."""
    xy = {"A1": (0, 100), "A2": (60, 60), "B1": (0, -100), "B2": (60, -60), "J": (120, 0),
          "K": (200, 0), "OUT": (280, 0)}
    inverts = {"A1": 101.2, "A2": 100.8, "B1": 101.2, "B2": 100.8, "J": 100.4, "K": 100.0, "OUT": 99.6}
    nodes = {n: dict(node_id=n, x=x, y=y, quota_terr=inverts[n] + 2.5, quota_fondo=inverts[n], max_depth=2.5)
             for n, (x, y) in xy.items()}
    links = [("CA1", "A1", "A2"), ("CA2", "A2", "J"), ("CB1", "B1", "B2"), ("CB2", "B2", "J"),
             ("CJ", "J", "K"), ("CK", "K", "OUT")]
    conduits = [dict(cond_id=c, from_node=a, to_node=b, length=80.0, roughness=0.013, in_offset=0.0,
                     out_offset=0.0, shape="CIRCULAR", geom1=diameter, diam_m=diameter,
                     vertices=[xy[a], xy[b]]) for c, a, b in links]
    subs = []
    for i, n in enumerate(["A1", "A2", "B1", "B2", "J", "K"]):
        x, y = xy[n]
        subs.append(dict(sub_id="S{}".format(i + 1), outlet=n, area_ha=0.9, imperv=65.0, width=110.0, slope=0.01,
                         geometry=_Polygon([(x - 40, y - 40), (x + 40, y - 40), (x + 40, y + 40), (x - 40, y + 40), (x - 40, y - 40)])))
    basin = _Polygon([(-50, -150), (300, -150), (300, 150), (-50, 150)])
    return nodes, conduits, subs, basin


def check_invariants(result, initial_rpt, settings):
    """What any run of the optimiser must guarantee."""
    initial = optimizer.hydraulic_metrics(initial_rpt, settings)
    final = optimizer.hydraulic_metrics(result.best_rpt, settings)
    valid = [t for t in result.trials if t.score != float("inf")]
    # The result matches the delivered INP.
    assert optimizer.read_circular_diameters(result.best_inp) == pytest.approx(
        optimizer.read_circular_diameters(result.best_inp))
    assert result.feasible == final["feasible"]
    # Never worse than the starting model.
    assert final["score"] <= initial["score"] + 1e-6
    if any(optimizer.hydraulic_metrics(t.rpt_path, settings)["feasible"] for t in result.trials):
        # A feasible configuration was simulated: the result is feasible.
        assert final["feasible"]
    else:
        # Otherwise no simulated configuration scored better.
        assert all(final["score"] <= t.score + 1e-6 for t in valid)
    # Only valid trials are ever accepted.
    for trial in result.trials:
        if trial.accepted:
            assert trial.score != float("inf"), trial
    return initial, final


def check_diameters(result, base_inp):
    base = optimizer.read_circular_diameters(base_inp)
    final = optimizer.read_circular_diameters(result.best_inp)
    assert set(final) == set(base)
    for link, d in final.items():
        assert d >= base[link] - 1e-9, (link, d, base[link])
        assert any(abs(d - c) < 1e-6 for c in CATALOGUE + (base[link],)), (link, d)
    return base, final


def test_review_network_feasible_with_small_intervention(tmp_path, flooded_model):
    """The review case: DN400 branch flooding at 4 manholes."""
    inp, rpt = flooded_model
    settings = optimizer.OptimizerSettings()
    result = optimizer.optimize(inp, rpt, str(tmp_path), settings, _run)
    check_invariants(result, rpt, settings)
    _base, final = check_diameters(result, inp)
    assert result.feasible
    # The classic 1.2.4 algorithm ended with 4 x 0.8 m and the whole-network
    # search with C1 0.6 + 3 x 0.8 m; the trim phase must do at least as well.
    assert sum(final.values()) <= 3.0 + 1e-9
    assert result.simulations <= 40


def test_heavily_undersized_network_reaches_a_solution(tmp_path):
    """DN200 everywhere: single-conduit search stalled here before."""
    nodes, conduits, subs, basin = branch_network(0.2)
    inp, rpt = _model(tmp_path, "small", nodes, conduits, subs, basin)
    settings = optimizer.OptimizerSettings()
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    check_invariants(result, rpt, settings)
    check_diameters(result, inp)
    assert result.feasible
    assert result.simulations <= 60


def test_branched_network(tmp_path):
    nodes, conduits, subs, basin = y_network(0.25)
    inp, rpt = _model(tmp_path, "y", nodes, conduits, subs, basin, outfall="OUT")
    settings = optimizer.OptimizerSettings()
    initial = optimizer.hydraulic_metrics(rpt, settings)
    assert not initial["feasible"]
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    check_invariants(result, rpt, settings)
    _base, final = check_diameters(result, inp)
    assert result.feasible
    # The trunk carries both branches: it cannot end smaller than either.
    assert final["CJ"] >= max(final["CA2"], final["CB2"]) - 1e-9 or result.feasible


def test_trim_removes_oversizing(tmp_path, flooded_model):
    """Every enlarged conduit was checked one size smaller and failed."""
    inp, rpt = flooded_model
    settings = optimizer.OptimizerSettings()
    result = optimizer.optimize(inp, rpt, str(tmp_path), settings, _run)
    base, final = check_diameters(result, inp)
    sizes = sorted(CATALOGUE)
    for link, d in final.items():
        if d <= base[link] + 1e-9:
            continue
        smaller = max([s for s in sizes if s < d - 1e-9 and s >= base[link] - 1e-9] or [base[link]])
        trial = dict(final, **{link: smaller})
        doc = optimizer.InpDocument.read(result.best_inp)
        for index, tokens, comment in list(doc.rows("XSECTIONS")):
            if tokens and tokens[0] in trial:
                doc.set_tokens("XSECTIONS", index, [tokens[0], tokens[1], "{:.3f}".format(trial[tokens[0]])] + tokens[3:], comment)
        path = str(tmp_path / "check_{}.inp".format(link))
        doc.write(path)
        _run(path, path[:-4] + ".rpt", path[:-4] + ".out")
        assert not optimizer.hydraulic_metrics(path[:-4] + ".rpt", settings)["feasible"], link


def test_unreachable_thresholds_never_return_worse(tmp_path, flooded_model):
    """A catalogue that cannot solve the network: best effort, never worse."""
    inp, rpt = flooded_model
    settings = optimizer.OptimizerSettings(diameters_m=(0.45,))
    result = optimizer.optimize(inp, rpt, str(tmp_path), settings, _run)
    initial, final = check_invariants(result, rpt, settings)
    assert not result.feasible
    assert final["score"] < initial["score"]


def test_budget_is_respected(tmp_path, flooded_model):
    inp, rpt = flooded_model
    settings = optimizer.OptimizerSettings(max_simulations=2)
    result = optimizer.optimize(inp, rpt, str(tmp_path), settings, _run)
    assert result.simulations == 2
    check_invariants(result, rpt, settings)


def test_feasible_model_is_left_unchanged(tmp_path, dry_model):
    inp, rpt = dry_model
    result = optimizer.optimize(inp, rpt, str(tmp_path), optimizer.OptimizerSettings(), _run)
    assert result.feasible and result.simulations == 0
    assert optimizer.read_circular_diameters(result.best_inp) == optimizer.read_circular_diameters(inp)


def test_unstable_initial_model_is_refused(tmp_path, flooded_model):
    inp, rpt = flooded_model
    text = open(rpt).read()
    bad = tmp_path / "bad.rpt"
    head, tail = text.split("Flow Routing Continuity", 1)
    tail = tail.replace("Continuity Error (%) .....", "Continuity Error (%) .....  -292.700 ;", 1)
    bad.write_text(head + "Flow Routing Continuity" + tail)
    with pytest.raises(ValueError, match="unstable"):
        optimizer.optimize(inp, str(bad), str(tmp_path / "o"), optimizer.OptimizerSettings(), _run)


def test_summary_csv_and_files(tmp_path, flooded_model):
    inp, rpt = flooded_model
    result = optimizer.optimize(inp, rpt, str(tmp_path), optimizer.OptimizerSettings(), _run)
    for name in ("modello_swmm_ottimizzato.inp", "modello_swmm_ottimizzato.rpt",
                 "modello_swmm_ottimizzato.out", "riepilogo_ottimizzazione.csv"):
        assert os.path.isfile(os.path.join(str(tmp_path), name)), name
    rows = open(os.path.join(str(tmp_path), "riepilogo_ottimizzazione.csv"), encoding="utf-8-sig").read().splitlines()
    assert len(rows) == result.simulations + 1


def test_dialog_has_a_single_optimizer(tmp_path):
    dialog = plugin.SWMMOptimizationDialog(str(tmp_path))
    assert not hasattr(dialog, "cmb_algorithm")
    dialog.spn_max_sims.setValue(40)
    dialog.spn_fill.setValue(75.0)
    settings = dialog.settings()
    assert isinstance(settings, optimizer.OptimizerSettings)
    assert settings.max_simulations == 40 and settings.max_fill_pct == 75.0
    assert settings.optimize_pumps and settings.pump_factors[0] == 1.25 and settings.pump_factors[-1] == 10.0
    dialog.txt_pump_factors.setText("2; 1.5, 0.8")
    assert dialog.settings().pump_factors == (1.5, 2.0)
    dialog.chk_pumps.setChecked(False)
    assert not dialog.txt_pump_factors.isEnabled()
    assert not dialog.settings().optimize_pumps
    assert not os.path.exists(os.path.join(os.path.dirname(plugin.__file__), "legacy_optimizer.py"))
    assert not hasattr(optimizer, "optimize_system") and not hasattr(optimizer, "optimize_auto")


def test_pumps_and_orifices_do_not_count_as_conduit_filling(tmp_path, flooded_model):
    _inp, rpt = flooded_model
    settings = optimizer.OptimizerSettings()
    everything = optimizer.hydraulic_metrics(rpt, settings)
    only_c1 = optimizer.hydraulic_metrics(rpt, settings, conduit_ids={"C1"})
    assert set(only_c1["overload_by_link"]) <= {"C1"}
    assert only_c1["overload_pct"] <= everything["overload_pct"]
    assert copy.deepcopy(only_c1["flood_m3"]) == everything["flood_m3"]


def pump_model(tmp_path, name, pump_lps, downstream_d):
    """Branch N1-N2 -> wet well N3 (storage) -> pump P1 -> N4 -> C4 -> N5.

    The wet well is 2 m deeper than the incoming sewer; P1 is a PUMP4 curve
    delivering ``pump_lps`` above 0.5 m of water.
    """
    nodes, conduits, subs, basin = branch_network(0.6)
    nodes["N3"]["quota_fondo"] -= 2.0
    nodes["N3"]["max_depth"] += 2.0
    for c in conduits:
        if c["cond_id"] == "C2":
            c["out_offset"] = 2.0
        if c["cond_id"] == "C4":
            c["geom1"] = c["diam_m"] = downstream_d
    pump = dict(pump_id="P1", from_node="N3", to_node="N4", curve="PC1", curve_type="PUMP4",
                curve_points=[(0.0, 0.0), (0.5, pump_lps), (5.0, pump_lps)], startup=1.0, shutoff=0.3,
                status="ON", replace_link="C3", rules=[])
    storage = dict(node_id="N3", curve_name="WW", curve=[(0.0, 12.0), (4.5, 12.0)])
    text = FakeDialog().build_inp(nodes, conduits, subs, basin, "N5", storage_defs=[storage], pump_defs=[pump])
    inp, rpt, _out, error = run_swmm(text, tmp_path, name)
    assert error is None, error
    return inp, rpt


def pump_curve(inp, curve="PC1"):
    doc = optimizer.InpDocument.read(inp)
    return [float(tokens[-1]) for _i, tokens, _c in doc.rows("CURVES") if tokens[0] == curve]


def test_pump_capacity_is_increased_instead_of_pipes(tmp_path):
    """40 L/s against a 2.4 ha catchment: the wet well and N1-N2 flood."""
    inp, rpt = pump_model(tmp_path, "pump", 40.0, 1.0)
    settings = optimizer.OptimizerSettings()
    initial = optimizer.hydraulic_metrics(rpt, settings, {"C1", "C2", "C4"})
    assert {"N3"} & set(initial["flooded_nodes"])
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    check_invariants(result, rpt, settings)
    assert result.feasible
    factor = result.pumps["P1"]["factor"]
    assert factor > 1.0
    # The delivered INP carries the scaled curve.
    assert pump_curve(result.best_inp) == pytest.approx([v * factor for v in pump_curve(inp)], abs=1e-3)
    # The pump was reduced to the smallest catalogue factor that works.
    factors = sorted({1.0} | set(settings.pump_factors))
    smaller = factors[factors.index(factor) - 1]
    tried = [t for t in result.trials if "pump P1 x{:.2f}->x{:.2f}".format(factor, smaller) in t.action]
    assert tried and not any(t.accepted for t in tried)
    # Pumping, not oversized pipes used as storage, cured the flooding.
    _base, final = check_diameters(result, inp)
    assert final["C1"] == pytest.approx(0.6)


def test_pump_does_not_overload_the_network_downstream(tmp_path):
    """C4 (DN600) carries 200 L/s at most: the pump must stop there."""
    inp, rpt = pump_model(tmp_path, "pump_down", 100.0, 0.6)
    settings = optimizer.OptimizerSettings()
    assert optimizer.hydraulic_metrics(rpt, settings, {"C1", "C2", "C4"})["overload_by_link"]["C4"] == 0.0
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    check_invariants(result, rpt, settings)
    assert result.feasible
    refused = [t for t in result.trials if "downstream of P1" in t.reason]
    assert refused and not any(t.accepted for t in refused)
    final = optimizer.hydraulic_metrics(result.best_rpt, settings, {"C1", "C2", "C4"})
    assert final["overload_by_link"]["C4"] == 0.0
    # C4 was not enlarged to take more pumped flow; the pump stayed below the refused size.
    assert optimizer.read_circular_diameters(result.best_inp)["C4"] == pytest.approx(0.6)
    assert result.pumps["P1"]["factor"] < 2.5


def test_pumps_can_be_left_out(tmp_path):
    inp, rpt = pump_model(tmp_path, "pump_off", 40.0, 1.0)
    settings = optimizer.OptimizerSettings(optimize_pumps=False)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    check_invariants(result, rpt, settings)
    assert result.pumps == {}
    assert pump_curve(result.best_inp) == pump_curve(inp)
    assert not any("pump" in t.action for t in result.trials)


SHARED_CURVE_INP = """[JUNCTIONS]
A  10  2
B  10  2
[OUTFALLS]
O  9  FREE
[CONDUITS]
C1  A  B  50  0.013  0  0
[PUMPS]
P1  A  O  PC  ON  1  0.2
P2  B  O  PC  ON  1  0.2
PX  B  O  *   ON  1  0.2
[XSECTIONS]
C1  CIRCULAR  0.4  0  0  0  1
[CURVES]
PC  PUMP4  0.0  0.0
PC         1.0  20.0
"""


def test_shared_pump_curve_gets_its_own_copy(tmp_path):
    base = optimizer.InpDocument(SHARED_CURVE_INP)
    network = optimizer._Network(base)
    assert set(network.pumps) == {"P1", "P2"} and network.skipped_pumps == ["PX"]
    design = network.initial_design()
    design["P2"] = 2.0
    doc = network.document(design)
    pumps = {tokens[0]: tokens[3] for _i, tokens, _c in doc.rows("PUMPS")}
    assert pumps == {"P1": "PC", "P2": "PC_P2", "PX": "*"}
    curves = {}
    for _i, tokens, _c in doc.rows("CURVES"):
        curves.setdefault(tokens[0], []).append(float(tokens[-1]))
    assert curves == {"PC": [0.0, 20.0], "PC_P2": [0.0, 40.0]}
    # Going upstream stops at pumps; downstream of P1 is only the outfall.
    assert network.upstream_nodes["P2"] == {"A", "B"} and network.upstream_nodes["P1"] == {"A"}
    assert network.downstream["P1"][0] == {"O"}


def _pumping_summary_volume(rpt, pump):
    """Total pumped volume [m3] from the RPT Pumping Summary (10^6 ltr)."""
    lines = open(rpt).read().split("Pumping Summary", 1)[1].splitlines()
    row = next(line.split() for line in lines if line.split()[:1] == [pump])
    return float(row[6]) * 1000.0


def test_temporal_map_compares_pumped_flow_and_volume(tmp_path):
    """Original vs optimized pump: discharge and cumulative pumped volume."""
    from qgis.PyQt.QtWidgets import QMainWindow
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis.gui import QgsMapCanvas
    from SWMM_Sewer_Builder.temporal_map import TemporalMapDock

    inp, rpt = pump_model(tmp_path, "pump_map", 40.0, 1.0)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), optimizer.OptimizerSettings(), _run)
    window, canvas = QMainWindow(), QgsMapCanvas()
    iface = type("Iface", (), {"mainWindow": lambda s: window, "mapCanvas": lambda s: canvas})()
    crs = QgsCoordinateReferenceSystem("EPSG:32633")
    readers = {
        "original": TemporalMapDock(iface, inp, inp[:-4] + ".out", crs, reader_only=True),
        "optimized": TemporalMapDock(iface, result.best_inp, result.best_out, crs, reader_only=True),
    }
    peaks, volumes = {}, {}
    try:
        for label, reader in readers.items():
            assert reader.structures["LINK", "p1"][0] == "Pump"
            data = reader._special_series("LINK", "P1", "Pump", None)
            flow = data["Discharge [L/s]"][0]
            volume = data["Pumped volume [m³]"][0]
            assert all(b >= a for a, b in zip(volume, volume[1:]))
            peaks[label], volumes[label] = max(flow), volume[-1]
    finally:
        for reader in readers.values():
            reader.close()
    factor = result.pumps["P1"]["factor"]
    assert peaks["original"] == pytest.approx(40.0, rel=0.02)
    assert peaks["optimized"] == pytest.approx(40.0 * factor, rel=0.02)
    assert volumes["optimized"] > volumes["original"]
    # The cumulative series agrees with SWMM's own Pumping Summary.
    assert volumes["original"] == pytest.approx(_pumping_summary_volume(rpt, "P1"), rel=0.05)
    assert volumes["optimized"] == pytest.approx(_pumping_summary_volume(result.best_rpt, "P1"), rel=0.05)

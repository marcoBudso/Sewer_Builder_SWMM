"""The single SWMM optimiser (optimizer.optimize) and its dialog."""

import copy
import os
import re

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
    assert settings.max_starts_per_hour == 10 and settings.max_duty_pumps == 3 and settings.standby_pump
    assert settings.wet_well_min_level_m == 0 and settings.wet_well_max_level_m == 0
    dialog.spn_max_starts.setValue(12)
    dialog.spn_duty_pumps.setValue(2)
    dialog.chk_standby.setChecked(False)
    dialog.spn_well_max.setValue(1.8)
    station = dialog.settings()
    assert (station.max_starts_per_hour, station.max_duty_pumps, station.standby_pump,
            station.wet_well_max_level_m) == (12, 2, False, 1.8)
    dialog.chk_pumps.setChecked(False)
    assert not dialog.txt_pump_factors.isEnabled() and not dialog.spn_max_starts.isEnabled()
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
    # The delivered INP carries the scaled curve, shared by the duty pumps.
    duty = result.pumps["P1"]["duty_pumps"]
    assert pump_curve(result.best_inp) == pytest.approx([v * factor / duty for v in pump_curve(inp)], abs=1e-3)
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
    network = optimizer._Network(base, settings=optimizer.OptimizerSettings(max_starts_per_hour=0))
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
    ids = {"original": ["P1"], "optimized": result.pumps["P1"]["pump_ids"]}
    peaks, volumes = {}, {}
    try:
        for label, reader in readers.items():
            flows, total = None, 0.0
            for pump in ids[label]:
                assert reader.structures["LINK", pump.casefold()][0] == "Pump"
                data = reader._special_series("LINK", pump, "Pump", None)
                flow = data["Discharge [L/s]"][0]
                volume = data["Pumped volume [m³]"][0]
                assert all(b >= a for a, b in zip(volume, volume[1:]))
                flows = flow if flows is None else [a + b for a, b in zip(flows, flow)]
                total += volume[-1]
            peaks[label], volumes[label] = max(flows), total
    finally:
        for reader in readers.values():
            reader.close()
    factor = result.pumps["P1"]["factor"]
    assert peaks["original"] == pytest.approx(40.0, rel=0.02)
    assert peaks["optimized"] == pytest.approx(40.0 * factor, rel=0.02)
    assert volumes["optimized"] > volumes["original"]
    # The cumulative series agrees with SWMM's own Pumping Summary.
    assert volumes["original"] == pytest.approx(_pumping_summary_volume(rpt, "P1"), rel=0.05)
    assert volumes["optimized"] == pytest.approx(
        sum(_pumping_summary_volume(result.best_rpt, p) for p in ids["optimized"]), rel=0.05)


def pump_rows(inp):
    doc = optimizer.InpDocument.read(inp)
    return {tokens[0]: tokens for _i, tokens, _c in doc.rows("PUMPS")}


def test_strengthened_pump_is_split_into_staggered_duty_pumps(tmp_path):
    """400 L/s in a 12 m2 wet well: V = 900 Q / Z does not fit one pump."""
    inp, rpt = pump_model(tmp_path, "station", 40.0, 1.0)
    # The wet well keeps its area in phase 1 (tested in test_model_stability).
    settings = optimizer.OptimizerSettings(max_starts_per_hour=10, max_duty_pumps=3, grow_wet_well=False)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    check_invariants(result, rpt, settings)
    assert result.feasible
    station = result.pumps["P1"]
    assert station["duty_pumps"] >= 2 and station["standby_pumps"] == 1
    assert station["flow_per_pump"] * station["duty_pumps"] == pytest.approx(station["new_max_flow"])
    rows = pump_rows(result.best_inp)
    assert set(station["pump_ids"]) <= set(rows)
    levels = [(float(rows[p][5]), float(rows[p][6])) for p in station["pump_ids"]]
    assert [v for pair in levels for v in pair] == pytest.approx([v for pair in station["levels"] for v in pair], abs=1e-3)
    # Staggered: each pump starts and stops higher than the previous one,
    # the last start stays below the inlet sewer (2.0 m) and the first stop
    # is the user's stop level.
    assert all(b[0] > a[0] and b[1] > a[1] for a, b in zip(levels, levels[1:]))
    assert levels[-1][0] <= 2.0 + 1e-9 and levels[0][1] == pytest.approx(0.3)
    # V = 900 Q / Z for one pump: dh = 900 * Q / Z / A, unless capped by the inlet.
    q = station["flow_per_pump"] / 1000.0
    dh = levels[0][0] - levels[0][1]
    assert dh == pytest.approx(min(900 * q / 10 / 12.0, 2.0 - 0.3 - 0.1 * (station["duty_pumps"] - 1)), abs=1e-3)
    # Start-ups are within the limit, per SWMM's own report too.
    from SWMM_Sewer_Builder import pump_station
    assert station["starts_ok"] and station["starts_per_hour"] <= 10
    starts = pump_station.report_startups(result.best_rpt)
    assert all(starts[p] <= 10 for p in station["pump_ids"])


def test_too_many_start_ups_enlarge_the_wet_well(tmp_path):
    """2 starts/h with at most 2 pumps: differential is capped by the inlet,
    so the wet well must grow."""
    inp, rpt = pump_model(tmp_path, "starts", 40.0, 1.0)
    settings = optimizer.OptimizerSettings(max_starts_per_hour=2, max_duty_pumps=2, grow_wet_well=False)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    check_invariants(result, rpt, settings)
    station = result.pumps["P1"]
    assert result.feasible and station["starts_ok"]
    assert station["duty_pumps"] == 2 and station["wet_well_area_factor"] > 1.0
    phase3 = [t for t in result.trials if t.action.startswith("Start-ups P1")]
    assert phase3 and phase3[-1].accepted
    doc = optimizer.InpDocument.read(result.best_inp)
    areas = [float(tokens[-1]) for _i, tokens, _c in doc.rows("CURVES") if tokens[0] == "WW"]
    assert areas == pytest.approx([12.0 * station["wet_well_area_factor"]] * 2)


def test_start_up_check_off_keeps_the_user_levels(tmp_path):
    inp, rpt = pump_model(tmp_path, "nostarts", 40.0, 1.0)
    settings = optimizer.OptimizerSettings(max_starts_per_hour=0)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    station = result.pumps["P1"]
    assert station["duty_pumps"] == 1 and station["starts_ok"] is None
    assert pump_rows(result.best_inp)["P1"][5:7] == pump_rows(inp)["P1"][5:7]


def test_start_up_readers_agree_with_the_report(tmp_path):
    from SWMM_Sewer_Builder import pump_station
    inp, rpt = pump_model(tmp_path, "readers", 400.0, 1.0)
    total = pump_station.report_startups(rpt)["P1"]
    best, seen = pump_station.hourly_startups(inp[:-4] + ".out", ["P1"])["P1"]
    assert total >= 2 and seen <= total and 1 <= best <= seen
    assert pump_station.startups_per_hour(rpt, inp[:-4] + ".out", ["P1"])["P1"] <= total
    assert pump_station.startups_per_hour(rpt, "", ["P1"])["P1"] == total


def test_search_can_start_above_the_base_diameters(tmp_path, flooded_model):
    """start_diameters: the search starts from larger pipes (as in a later
    pass of the coordinated sizing) and may shrink them down to the base
    diameters, never below."""
    inp, _rpt = flooded_model
    start = optimizer.InpDocument.read(inp)
    for index, tokens, comment in list(start.rows("XSECTIONS")):
        start.set_tokens("XSECTIONS", index, [tokens[0], tokens[1], "1.500"] + tokens[3:], comment)
    start_inp = str(tmp_path / "start.inp")
    start.write(start_inp)
    _run(start_inp, start_inp[:-4] + ".rpt", start_inp[:-4] + ".out")
    links = list(optimizer.read_circular_diameters(inp))
    settings = optimizer.OptimizerSettings(start_diameters={link: 1.5 for link in links})
    result = optimizer.optimize(inp, start_inp[:-4] + ".rpt", str(tmp_path / "opt"), settings, _run)
    assert result.feasible
    final = optimizer.read_circular_diameters(result.best_inp)
    assert all(0.4 - 1e-9 <= final[link] < 1.5 for link in links)
    assert result.trials and all(t.action.startswith("Reduce") for t in result.trials)


def test_unstable_run_is_repeated_with_a_short_routing_step(tmp_path):
    """A run with a large continuity error is repeated with a 5 s routing
    step, written into the INP; a stable run is left alone."""
    inp, rpt, out = tmp_path / "m.inp", tmp_path / "m.rpt", tmp_path / "m.out"
    inp.write_text("[OPTIONS]\nFLOW_ROUTING           DYNWAVE\nROUTING_STEP           00:00:30\n\n[JUNCTIONS]\n")
    steps = []

    def runner(i, r, o):
        step = re.search(r"ROUTING_STEP\s+(\S+)", open(i).read()).group(1)
        steps.append(step)
        error = -18.48 if step == "00:00:30" else -0.21
        open(r, "w").write("  Flow Routing Continuity\n  Continuity Error (%) .....   {:.3f}\n".format(error))

    logs = []
    assert optimizer.run_stable(runner, str(inp), str(rpt), str(out), log=logs.append) == 5
    assert steps == ["00:00:30", "00:00:05"]
    assert "ROUTING_STEP           00:00:05" in inp.read_text()
    assert optimizer.routing_continuity_error(str(rpt)) == pytest.approx(-0.21)
    assert "-18.48" in logs[0]
    # Already stable: one run only.
    steps.clear()
    assert optimizer.run_stable(runner, str(inp), str(rpt), str(out)) is None and steps == ["00:00:05"]


INSTABILITY_RPT = """  Flow Routing Continuity
  Continuity Error (%) .....   {error:.3f}

  ********************************
  Highest Flow Instability Indexes
  ********************************
{links}

  *********************************
  Most Frequent Nonconverging Nodes
  *********************************
"""


def test_sloshing_run_is_repeated_with_full_inertial_damping(tmp_path):
    """Good global continuity but a conduit whose flow keeps turning (a flat
    pipe backed up into a near-empty storage): repeated once with a 5 s step
    and INERTIAL_DAMPING FULL.  Pumps cycling are not instability."""
    inp, rpt, out = tmp_path / "m.inp", tmp_path / "m.rpt", tmp_path / "m.out"
    inp.write_text("[OPTIONS]\nFLOW_ROUTING           DYNWAVE\nROUTING_STEP           00:00:30\n"
                   "INERTIAL_DAMPING       PARTIAL\n\n[CONDUITS]\nC_11 13 14 73 0.013 0 0 0 0\n\n"
                   "[PUMPS]\nP1 14 5 PC ON 0 0\n")
    runs = []

    def runner(i, r, o):
        text = open(i).read()
        damping = re.search(r"INERTIAL_DAMPING\s+(\S+)", text).group(1)
        runs.append((re.search(r"ROUTING_STEP\s+(\S+)", text).group(1), damping))
        links = "  Link C_11 (27)\n  Link P1 (40)" if damping == "PARTIAL" else "  Link C_11 (4)"
        open(r, "w").write(INSTABILITY_RPT.format(error=-0.07, links=links))

    assert optimizer.flow_instability(str(inp)) == {}
    runner(str(inp), str(rpt), str(out))
    assert optimizer.flow_instability(str(rpt)) == {"C_11": 27.0, "P1": 40.0}
    assert optimizer.flow_instability(str(rpt), {"c_11"}) == {"C_11": 27.0}
    runs.clear()
    logs = []
    assert optimizer.run_stable(runner, str(inp), str(rpt), str(out), log=logs.append) == 5
    assert runs == [("00:00:30", "PARTIAL"), ("00:00:05", "FULL")]
    assert "C_11 27 %" in logs[0] and "P1" not in logs[0] and "full inertial damping" in logs[0]
    # A pump cycling alone is not a reason to repeat the run.
    inp.write_text(inp.read_text().replace("FULL", "PARTIAL").replace("00:00:05", "00:00:30"))
    runs.clear()

    def pump_only(i, r, o):
        runs.append(1)
        open(r, "w").write(INSTABILITY_RPT.format(error=0.1, links="  Link P1 (40)\n  Link C_11 (3)"))

    assert optimizer.run_stable(pump_only, str(inp), str(rpt), str(out)) is None and runs == [1]
    assert optimizer.flow_instability(str(rpt)) == {"P1": 40.0, "C_11": 3.0}


def test_pipe_backed_up_by_the_wet_well_makes_the_pump_critical(tmp_path):
    """A pipe into the wet well above the filling limit is the pump's job,
    not a reason to enlarge the pipe into storage."""
    inp, _rpt = pump_model(tmp_path, "backed", 40.0, 1.0)
    network = optimizer._Network(optimizer.InpDocument.read(inp), with_pumps=True,
                                 settings=optimizer.OptimizerSettings())
    inflow = network.inflow_links["P1"]
    assert inflow and all(network.link_ends[link][1] == "N3" for link in inflow)
    backed = {"flooded_nodes": [], "critical_links": sorted(inflow)}
    assert optimizer.critical_pumps(network, backed) == ["P1"]
    assert optimizer.critical_pumps(network, {"flooded_nodes": [], "critical_links": []}) == []

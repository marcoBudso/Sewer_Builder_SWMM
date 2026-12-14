"""Coordinated sizing of weirs, storages, orifices and pumps (coordinated.py)."""
import pytest
from swmm.toolkit import solver

from SWMM_Sewer_Builder import coordinated as co
from SWMM_Sewer_Builder import optimizer
from SWMM_Sewer_Builder import storage_verification as sv
from SWMM_Sewer_Builder import weir_sizing as ws

from conftest import FakeDialog, branch_network

DURATIONS = (15, 30, 60, 120, 240, 360, 720, 1440)


def _run(inp, rpt, out):
    solver.swmm_run(inp, rpt, out)


def network(pump=False, pump_lps=15.0, emptying_pumps=None):
    """N1-N2 (weir W1 to outfall OW) - N3 - N4 storage, orifice OR1 (Qlim 30 L/s) - N5.

    With ``pump`` the conduit N3-N4 is a pump station: wet well N3 (6 m²)
    and pump P1 delivering ``pump_lps``.
    """
    nodes, conduits, subs, basin = branch_network(0.6)
    for sub in subs:
        sub["area_ha"] = 1.5
    nodes["OW"] = dict(node_id="OW", x=80, y=40, quota_terr=101.0, quota_fondo=98.9, max_depth=2.1)
    weir = dict(link_id="W1", from_node="N2", to_node="OW", type="TRANSVERSE", offset=0.3, coeff=1.8,
                endcon=0, shape="RECT_OPEN", height=1.5, width=1.0, vertices=[(80, 0), (80, 40)])
    storages = [{"node_id": "N4", "curve_name": "CV_N4", "curve": [(0.0, 150.0), (2.7, 150.0)]}]
    orifices = [{"link_id": "OR1", "from_node": "N4", "to_node": "N5", "type": "SIDE", "offset": 0.0,
                 "coeff": 0.65, "shape": "CIRCULAR", "height": 0.15, "width": 0.0, "replace_link": "C4",
                 "qmax_lps": 30.0}]
    pumps = []
    if pump:
        nodes["N3"]["quota_fondo"] -= 2.0
        nodes["N3"]["max_depth"] += 2.0
        for c in conduits:
            if c["cond_id"] == "C2":
                c["out_offset"] = 2.0
        storages.append(dict(node_id="N3", curve_name="WW", curve=[(0.0, 6.0), (4.5, 6.0)]))
        pumps = [dict(pump_id="P1", from_node="N3", to_node="N4", curve="PC1", curve_type="PUMP4",
                      curve_points=[(0.0, 0.0), (0.5, pump_lps), (5.0, pump_lps)], startup=1.0, shutoff=0.3,
                      status="ON", replace_link="C3", rules=[])]
    if emptying_pumps:
        # Storage N4 emptied by two pumps in cascade instead of the orifice
        # (the second one to its own outfall OP: an outfall takes one inlet).
        orifices = []
        nodes["OP"] = dict(nodes["N5"], node_id="OP", x=nodes["N5"]["x"] + 20)
        pumps = [dict(pump_id=pid, from_node="N4", to_node=to, curve="PC_" + pid, curve_type="PUMP4",
                      curve_points=[(0.0, 0.0), (0.3, q), (5.0, q)], startup=start, shutoff=stop, status="ON",
                      replace_link="C4" if i == 0 else "", rules=[])
                 for i, (pid, to, q, start, stop) in enumerate(zip(("PS1", "PS2"), ("N5", "OP"), emptying_pumps,
                                                                  (0.4, 0.8), (0.15, 0.4)))]
    outfalls = [{"node_id": "OW", "stage": None, "gated": "NO"}]
    if emptying_pumps:
        outfalls.append({"node_id": "OP", "stage": None, "gated": "NO"})
    return nodes, conduits, subs, basin, "N5", storages, orifices, pumps, [weir], outfalls


def storms(model, durations=DURATIONS, chicago_min=60):
    dialog = FakeDialog()
    dialog.spn_post_rain_hours.v = 4.0
    dialog._storm_override = ("Chicago", chicago_min)
    text = dialog.build_inp(*model)
    chicago = co.Storm.from_inp(text, co.CHICAGO, chicago_min)
    rectangular = []
    for duration in durations:
        dialog._storm_override = ("Rectangular", duration)
        rectangular.append(co.Storm.from_inp(dialog.build_inp(*model), co.RECTANGULAR, duration,
                                             sv.rectangular_storm(45.0, 0.35, duration)[0]))
    return optimizer.InpDocument(text), chicago, rectangular


def test_structures_are_ordered_upstream_first_with_their_storms():
    doc, _chicago, _rect = storms(network(pump=True), durations=(60,))
    structures = co.find_structures(doc)
    assert [s["key"] for s in structures] == ["weir:W1", "pump:P1", "storage:N4"]
    rain = {s["key"]: s["rain"] for s in structures}
    assert rain == {"weir:W1": co.CHICAGO, "pump:P1": co.CHICAGO, "storage:N4": co.RECTANGULAR}
    # The storage keeps its flow-limited orifice; the wet well is sized with the pump.
    assert structures[2]["outlets"] == ["OR1"] and structures[2]["limits"] == {"OR1": 30.0}
    # A wet well used as detention storage makes its pump a fixed outlet.
    as_storage = co.find_structures(doc, {"N3": "storage"})
    assert "pump:P1" not in [s["key"] for s in as_storage]
    assert [s["key"] for s in as_storage if s["kind"] == "storage"] == ["storage:N3", "storage:N4"]
    only = co.find_structures(doc, include={"storage:N4"})
    assert [s["key"] for s in only] == ["storage:N4"]


def test_compose_swaps_storm_and_sizes():
    doc, chicago, rect = storms(network(), durations=(240,))
    state = co.initial_state(doc)
    assert state["weirs"]["W1"]["offset"] == pytest.approx(0.3)
    assert state["orifices"] == {"OR1": pytest.approx(0.15)}
    state["weirs"]["W1"].update(offset=0.21, width=2.5)
    state["orifices"]["OR1"] = 0.1
    state["storages"]["N4"] = [(0.0, 300.0), (2.7, 300.0)]
    composed = co.compose(doc, state, rect[0])
    weir = next(t for _i, t, _c in composed.rows("WEIRS") if t[0] == "W1")
    xs = {t[0]: t for _i, t, _c in composed.rows("XSECTIONS")}
    assert float(weir[4]) == pytest.approx(0.21) and float(xs["W1"][3]) == pytest.approx(2.5)
    assert float(xs["OR1"][2]) == pytest.approx(0.1)
    # The QMAX tag stays on the orifice.
    assert any("QMAX_LPS" in c for _i, t, c in composed.rows("ORIFICES"))
    assert co.storage_curves(composed)["N4"][1] == [(0.0, 300.0), (2.7, 300.0)]
    # Rectangular storm of 4 h: constant intensity, longer simulation.
    values = [float(t[-1]) for _i, t, _c in composed.rows("TIMESERIES")]
    intensity = sv.rectangular_storm(45.0, 0.35, 240)[1]
    assert max(values) == pytest.approx(intensity, abs=1e-3)
    assert sum(1 for v in values if abs(v - intensity) < 1e-3) >= 240 // 5 - 1
    options = {t[0]: t[1] for _i, t, _c in composed.rows("OPTIONS")}
    assert options["END_TIME"] == rect[0].end_time != chicago.end_time
    # The base document is left as it was.
    assert co.initial_state(doc)["orifices"]["OR1"] == pytest.approx(0.15)


def test_next_volume_brackets_the_fixed_point():
    # Required grows faster than the storage: grow by at least half.
    assert co.next_volume([(100.0, 130.0), (200.0, 240.0)]) == pytest.approx(300.0)
    # One too small, one too large: regula falsi between them.
    target = co.next_volume([(100.0, 200.0), (400.0, 300.0)])
    assert 200.0 < target < 300.0
    # A single point: the required volume (+1 %).
    assert co.next_volume([(100.0, 150.0)]) == pytest.approx(151.5)


def test_minimum_pump_flow_is_respected(tmp_path):
    from test_optimizer import pump_model

    inp, rpt = pump_model(tmp_path, "minimum", 40.0, 1.0)
    settings = optimizer.OptimizerSettings(optimize_conduits=False, pump_ids=("P1",),
                                           pump_min_flow={"P1": 130.0})
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    assert result.trials[0].action.startswith("Minimum capacity")
    assert result.pumps["P1"]["new_max_flow"] >= 130.0 - 1e-6
    assert result.design["P1"] >= 130.0 / 40.0 - 1e-6
    # Conduits are not touched when they are not optimised.
    assert optimizer.read_circular_diameters(result.best_inp) == optimizer.read_circular_diameters(inp)


def test_weir_and_storage_are_sized_consistently(tmp_path):
    """The storage would fill above the weir crest upstream: it is sized
    below the crest, and the weir is corrected for the new storage."""
    doc, chicago, rect = storms(network())
    # Only the crest rule here (the inlet rule is tested below).
    params = {"weirs": {"W1": {"q_att_lps": 60.0, "max_head_m": 0.3}}, "max_passes": 5,
              "limit_storage_to_inlet": False}
    result = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run).run()
    assert result["converged"], result["warnings"]
    assert len(result["passes"]) >= 2
    weir, storage = result["checks"]["weir:W1"], result["checks"]["storage:N4"]
    assert weir["activation_lps"] == pytest.approx(60.0, rel=ws.FLOW_TOLERANCE)
    assert weir["max_head_m"] == pytest.approx(0.3, rel=ws.HEAD_TOLERANCE)
    crest = storage["weirs_upstream"]["W1"]
    assert storage["max_level"] <= crest + 0.02
    assert storage["orifices"]["OR1"] <= 30.0 * (1 + sv.ORIFICE_TOLERANCE)
    assert storage["flooding_m3"] < 0.01
    # The final runs go on 60 h after the rain to check the emptying (48 h limit by default).  This
    # storage is wide and shallow (below the weir crest) with a small orifice: it is still not empty.
    emptying = storage["emptying"]
    assert emptying["limit_h"] == 48.0 and emptying["after_rain_h"] == pytest.approx(60.0, abs=0.05)
    assert all("emptied" in d for d in storage["durations"])
    assert not emptying["emptied"]
    assert "Storage N4: not empty 60.0 h after the end of the rain (D {}), emptying limit 48 h.".format(
        sv.hours_label(emptying["duration_min"])) in result["warnings"]
    detail = result["details"]["storage:N4"]
    assert detail["limited_by_weir"] == "W1" and detail["converged"]
    # The useful volume below the crest holds the critical storm.
    assert storage["max_volume_m3"] == pytest.approx(detail["volume_m3"], rel=0.05)
    assert not [w for w in result["warnings"] if "pushes water back" in w]
    # Without the limit the storage fills above the crest.
    free = co.Coordinator(doc, str(tmp_path / "free"), chicago, rect,
                          dict(params, limit_storage_to_crest=False), _run).run()
    assert any("pushes water back" in w for w in free["warnings"])


def test_pump_station_takes_the_flow_passed_on_by_the_weir(tmp_path):
    doc, chicago, rect = storms(network(pump=True), durations=(60, 240, 720, 1440))
    params = {"weirs": {"W1": {"q_att_lps": 120.0, "max_head_m": 0.3, "q_down_max_lps": 250.0}},
              "max_passes": 5}
    settings = optimizer.OptimizerSettings(max_starts_per_hour=10)
    coordinator = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run, settings=settings)
    result = coordinator.run()
    assert result["converged"], result["warnings"]
    station = result["pump_stations"]["P1"]
    assert station["changed"]
    assert station["total_flow"] >= result["details"]["weir:W1"]["design"]["q_down_design_lps"] - 1e-6
    assert result["checks"]["pump:P1"]["starts_per_hour"] <= 10
    # With the pumps sized the weir starts to spill at Qatt, not before.
    assert result["checks"]["weir:W1"]["activation_lps"] == pytest.approx(120.0, rel=ws.FLOW_TOLERANCE)
    headers, rows = co.summary_rows(result)
    assert headers[:3] == ["Structure", "Storms", "Final check"] and headers[-1].startswith("Pass") and len(rows) == 3
    path = co.write_csv(tmp_path / "summary.csv", result)
    assert "pump P1" in path.read_text()
    # The final runs are kept as series for the report charts.
    pump = result["checks"]["pump:P1"]
    assert pump["wet_well"] == "N3" and len(pump["series"]["nodes"]["N3"]["depth_m"]) == len(pump["series"]["t_h"])
    assert set(pump["pump_ids"]) <= set(pump["series"]["links"])
    assert result["checks"]["weir:W1"]["series"]["weir_lps"]
    storage = result["checks"]["storage:N4"]["series"]
    assert storage["duration_min"] == result["checks"]["storage:N4"]["critical_duration_min"]
    assert "OR1" in storage["links"]
    assert result["details"]["pump:P1"]["history"]
    from SWMM_Sewer_Builder import sizing_report as sr

    record = co._jsonable(dict({k: v for k, v in result.items() if k != "files"}, name="test", params=params))
    for lang in ("en", "it"):
        report = sr.build_coordinated(record, str(tmp_path), lang)
        # Weir hydrograph, pump level and flow, storage: volume and outflow per
        # duration, level and flows in time.
        assert len(report.images) >= 7
    assert "livello nel pozzo N3" in report.html(700) and "Le opere una per una" in report.html(700)


def test_conduits_are_sized_in_the_same_loop(tmp_path):
    """DN250 pipes cannot carry the storm nor Qatt on from the weir: the
    coordinated sizing enlarges them along the catalogue in the same passes
    that size the weir and the storage, and every check holds at the end."""
    nodes, conduits, *rest = network()
    for c in conduits:
        c["geom1"] = c["diam_m"] = 0.25
    doc, chicago, rect = storms((nodes, conduits, *rest), durations=(30, 60, 120, 240, 720, 1440))
    params = {"weirs": {"W1": {"q_att_lps": 60.0, "max_head_m": 0.3}}, "max_passes": 5, "size_conduits": True}
    logs = []
    coordinator = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run, log=logs.append)
    assert [s["key"] for s in coordinator.structures][-1] == co.CONDUITS_KEY
    result = coordinator.run()
    assert result["converged"], result["warnings"]
    check = result["checks"][co.CONDUITS_KEY]
    assert check["feasible"] and not check["critical_links"] and check["max_fill_pct"] <= 80.0 + 1e-6
    table = {row["id"]: row for row in result["conduits"]}
    assert all(row["input_m"] == pytest.approx(0.25) and row["final_m"] >= 0.25 for row in table.values())
    assert any(row["changed"] for row in table.values())
    # The pipe downstream of the weir was first made able to carry Qatt.
    assert any("to carry Qatt" in line for line in logs)
    # The weir is sized on the final pipe and still starts at Qatt.
    weir = result["checks"]["weir:W1"]
    assert weir["activation_lps"] == pytest.approx(60.0, rel=ws.FLOW_TOLERANCE)
    assert result["checks"]["storage:N4"]["flooding_m3"] < 0.01
    # The final diameters are in the composed model.
    final = co.circular_conduits(co.compose(doc, coordinator.state))
    assert final == {k: pytest.approx(row["final_m"]) for k, row in table.items()}
    headers, rows = co.summary_rows(result)
    assert rows[-1][0] == "conduits (network)" and "enlarged" in rows[-1][-1]
    path = co.write_conduits_csv(tmp_path / "conduits.csv", result)
    assert "C1;80.00;0.250" in path.read_text()


def test_conduits_alone_and_left_out(tmp_path):
    doc, chicago, rect = storms(network(), durations=(60,))
    # Not asked: the structures only, diameters untouched.
    plain = co.Coordinator(doc, str(tmp_path / "a"), chicago, rect, {}, _run)
    assert co.CONDUITS_KEY not in [s["key"] for s in plain.structures]
    # Only the conduits ticked: one item, as with include from the plugin.
    only = co.Coordinator(doc, str(tmp_path / "b"), chicago, rect, {}, _run, include={co.CONDUITS_KEY})
    assert [s["key"] for s in only.structures] == [co.CONDUITS_KEY]


def test_storage_emptied_by_pumps_roles():
    doc, _chicago, _rect = storms(network(emptying_pumps=(10.0, 10.0)), durations=(60,))
    # By default a storage with pumps leaving it is a pump wet well.
    assert [s["key"] for s in co.find_structures(doc)] == ["weir:W1", "pump:PS1", "pump:PS2"]
    item = next(s for s in co.find_structures(doc, {"N4": "pumped_storage"}) if s["kind"] == "storage")
    assert item["pumps"] == ["PS1", "PS2"] and item["outlets"] == []
    keys = [s["key"] for s in co.find_structures(doc, {"N4": "pumped_storage"})]
    assert keys == ["weir:W1", "storage:N4"]
    # As a plain detention storage the pumps are a fixed outlet, not listed.
    assert next(s for s in co.find_structures(doc, {"N4": "storage"}) if s["kind"] == "storage")["pumps"] == []


def test_storage_emptied_by_pumps_is_sized_with_pumps_to_qlim(tmp_path):
    """Two pumps of 10 L/s in cascade empty storage N4; Qlim 40 L/s: the
    curves are scaled together so that both running deliver 40 L/s, the
    second pump and the start/stop levels stay as entered, and the volume is
    sized with the rectangular storms on those pumps."""
    doc, chicago, rect = storms(network(emptying_pumps=(10.0, 10.0)), durations=(60, 240, 720))
    params = {"storage_roles": {"N4": "pumped_storage"}, "pump_qlim": {"N4": 40.0}, "max_passes": 4}
    settings = optimizer.OptimizerSettings(max_starts_per_hour=10)
    coordinator = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run, settings=settings,
                                 include={"storage:N4"})
    result = coordinator.run()
    assert result["converged"], result["warnings"]
    check = result["checks"]["storage:N4"]
    pumps = check["pumps"]
    assert pumps["factor"] == pytest.approx(2.0)
    assert sum(pumps["flow_lps"].values()) == pytest.approx(40.0)
    # Both pumps run with the critical storm: the pumped flow reaches Qlim.
    assert pumps["peak_lps"] == pytest.approx(40.0, rel=0.03)
    assert pumps["starts_per_hour"] >= 1 and len(pumps["durations"]) == 3
    assert check["flooding_m3"] < 0.01
    detail = result["details"]["storage:N4"]
    assert detail["converged"] and detail["pumps"]["qlim_lps"] == 40.0
    # Only the curves change: both pumps, same levels, written back plainly.
    for pid, (start, stop) in (("PS1", (0.4, 0.15)), ("PS2", (0.8, 0.4))):
        station = result["pump_stations"][pid]
        assert station["plain"] and station["ids"] == [pid]
        assert station["levels"][0] == [pytest.approx(start), pytest.approx(stop)]
        assert station["flow_per_pump"] == pytest.approx(10.0 * pumps["factor"], rel=1e-3)
    final = co.compose(doc, coordinator.state, rect[0], settings)
    assert {t[0] for _i, t, _c in final.rows("PUMPS")} == {"PS1", "PS2"}
    headers, rows = co.summary_rows(result)
    assert "pumped" in rows[0][2] and "pumps" in rows[0][3]
    from SWMM_Sewer_Builder import sizing_report as sr

    record = co._jsonable(dict({k: v for k, v in result.items() if k != "files"}, name="test", params=params))
    html = sr.build_coordinated(record, str(tmp_path), "it").html(700)
    assert "Pompe di svuotamento" in html and "Portata sollevata massima" in html
    assert not [w for w in result["warnings"] if "never start" in w]
    # A second pump that starts above the highest level reached is reported.
    model = network(emptying_pumps=(10.0, 10.0))
    model[7][1].update(startup=1.6, shutoff=1.0)
    doc, chicago, rect = storms(model, durations=(60, 240, 720))
    late = co.Coordinator(doc, str(tmp_path / "late"), chicago, rect, params, _run, settings=settings,
                          include={"storage:N4"}).run()
    assert late["checks"]["storage:N4"]["pumps"]["idle"] == ["PS2"]
    assert any("PS2 never start" in w for w in late["warnings"])


def test_pumps_qlim_below_the_weir_flow_is_reported(tmp_path):
    doc, chicago, rect = storms(network(emptying_pumps=(10.0, 10.0)), durations=(60,))
    params = {"storage_roles": {"N4": "pumped_storage"}, "pump_qlim": {"N4": 40.0}}
    lines = []
    coordinator = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run, log=lines.append)
    item = next(s for s in coordinator.structures if s["kind"] == "storage")
    assert item["pump_qlim_lps"] == 40.0 and coordinator.state["plain_pumps"] == ["PS1", "PS2"]
    coordinator.details["weir:W1"] = {"design": {"q_down_design_lps": 75.0}}
    assert coordinator.pump_limit_check(item, 1) == 75.0
    assert "below the 75.0 L/s passed on by weir(s) W1" in lines[-1]
    from SWMM_Sewer_Builder import sizing_report as sr

    text = ("Storage N4: the pumps' Qlim 40 L/s is below the 75.0 L/s passed on by weir(s) W1: "
            "the storage backs water up to the weir.")
    assert any(__import__("re").fullmatch(p, text) for p, _t in sr.WARNINGS_IT)


def test_storage_that_needs_no_volume_becomes_a_manhole(tmp_path):
    """Qlim above what reaches storage N4: no volume is needed.  The storage
    is not shrunk to a near-zero area (SWMM then oscillates) but kept as a
    manhole of 1 m², with a warning, translated in the Italian report."""
    model = network()
    model[6][0]["qmax_lps"] = 400.0
    doc, chicago, rect = storms(model, durations=(60, 240))
    # The storage may fill up to its top (below the filling limit of its
    # DN600 inlet the bottom orifice cannot pass 400 L/s).
    params = {"max_passes": 3, "limit_storage_to_inlet": False}
    result = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run,
                            include={"storage:N4"}).run()
    detail = result["details"]["storage:N4"]
    assert detail["converged"] and detail["not_needed"]
    assert detail["curve"] == [[0.0, sv.MIN_STORAGE_AREA_M2], [2.7, sv.MIN_STORAGE_AREA_M2]]
    assert any("no storage volume is needed" in w for w in result["warnings"])
    assert not any("not converged" in w for w in result["warnings"])
    from SWMM_Sewer_Builder import sizing_report as sr

    record = co._jsonable(dict({k: v for k, v in result.items() if k != "files"}, name="test", params=params))
    html = sr.build_coordinated(record, str(tmp_path), "it").html(700)
    assert "non serve volume di invaso" in html


def test_pump_station_from_the_catalogue(tmp_path):
    """A PUMP3 station sized in the loop ends as a real catalogue model."""
    from test_pump_catalog import catalogue

    model = list(network(pump=True))
    pump = model[7][0]
    pump.update(curve_type="PUMP3", curve_points=[(0.0, 15.0), (3.0, 12.0), (6.0, 0.0)])
    doc, chicago, rect = storms(tuple(model), durations=(60, 240, 720))
    params = {"weirs": {"W1": {"q_att_lps": 120.0, "max_head_m": 0.3, "q_down_max_lps": 250.0}},
              "max_passes": 5}
    models = catalogue()
    settings = optimizer.OptimizerSettings(max_starts_per_hour=10, pump_catalog=tuple(models))
    coordinator = co.Coordinator(doc, str(tmp_path / "work"), chicago, rect, params, _run, settings=settings)
    result = coordinator.run()
    assert result["converged"], result["warnings"]
    station = result["pump_stations"]["P1"]
    detail = result["details"]["pump:P1"]
    assert station["catalog_model"] == detail["catalog_model"] and station["catalog_model"]
    chosen = next(m for m in models if m.label == station["catalog_model"])
    assert station["catalog_points"] == [list(p) for p in chosen.points]
    assert station["total_flow"] >= result["details"]["weir:W1"]["design"]["q_down_design_lps"] - 1e-6
    final = co.compose(doc, coordinator.state, None, settings)
    curves = {t[0]: t for _i, t, _c in final.rows("CURVES") if len(t) == 4}
    assert all(t[3] == "CAT_P1" for _i, t, _c in final.rows("PUMPS") if t[0].startswith("P1"))
    assert curves["CAT_P1"][1] == "PUMP3"
    headers, rows = co.summary_rows(result)
    assert any(chosen.label in " ".join(map(str, row)) for row in rows)
    from SWMM_Sewer_Builder import sizing_report as sr

    record = co._jsonable(dict({k: v for k, v in result.items() if k != "files"}, name="test", params=params))
    report = sr.build_coordinated(record, str(tmp_path), "it")
    assert "Pompa da catalogo" in report.html(700) and chosen.label in report.html(700)

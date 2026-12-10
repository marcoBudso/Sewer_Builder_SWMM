"""Storage verification: rectangular storms of several durations."""

import re

import pytest

from SWMM_Sewer_Builder import storage_verification as sv

from conftest import branch_network, run_swmm


def test_parse_durations_reads_hours():
    assert sv.parse_durations("1, 0.25 0.5  0.25 2") == [15, 30, 60, 120]
    assert sv.parse_durations("0,5; 1; 1,5; 24") == [30, 60, 90, 1440]
    assert sv.parse_durations(sv.DEFAULT_DURATIONS) == [30, 60, 120, 180, 360, 720, 1440]
    assert sv.parse_durations("0.33") == [20]       # rounded to whole minutes
    assert sv.parse_durations("48") == [2880]
    for bad in ("", "abc", "0.05", "49", "-1", "nan"):
        with pytest.raises(ValueError):
            sv.parse_durations(bad)


def test_hours_labels():
    assert [sv.hours(m) for m in (15, 20, 60, 90, 1440)] == ["0.25", "0.33", "1", "1.5", "24"]
    assert sv.hours_label(120) == "2 h"


def test_rectangular_storm_follows_idf():
    depth, intensity = sv.rectangular_storm(45.0, 0.35, 120)
    assert depth == pytest.approx(45.0 * 2 ** 0.35)
    assert intensity == pytest.approx(depth / 2)


def _storm_depth_mm(inp_text):
    """Total depth of TS_PIOGGIA, using the rain gage interval."""
    interval = re.search(r"RG1\s+INTENSITY\s+(\d+):(\d+)", inp_text)
    step_h = (int(interval[1]) * 60 + int(interval[2])) / 60.0
    values = [float(line.split()[-1]) for line in inp_text.splitlines() if line.startswith("TS_PIOGGIA")]
    return sum(values) * step_h


def test_override_writes_rectangular_storm_of_each_duration(fake):
    """The verification overrides the editor storm (here Chicago 60 min)."""
    dialog = fake(rain_type="Chicago", duration=60, step=5)
    nodes, conduits, subs, basin = branch_network(0.6)
    for duration in (15, 45, 62, 240):
        dialog._storm_override = ("Rectangular", duration)
        text = dialog.build_inp(nodes, conduits, subs, basin, "N5")
        intensities = {float(line.split()[-1]) for line in text.splitlines() if line.startswith("TS_PIOGGIA")}
        depth, intensity = sv.rectangular_storm(45.0, 0.35, duration)
        assert [round(v, 3) for v in intensities - {0.0}] == [round(intensity, 3)]
        assert _storm_depth_mm(text) == pytest.approx(depth, rel=1e-3)
    dialog._storm_override = None
    assert dialog._storm_type() == "Chicago" and dialog._storm_duration_min() == 60


def _storage_model(dialog):
    nodes, conduits, subs, basin = branch_network(0.6)
    storage = [{"node_id": "N4", "curve_name": "CV_N4", "curve": [(0.0, 150.0), (2.7, 150.0)]}]
    orifice = [{"link_id": "OR1", "from_node": "N4", "to_node": "N5", "type": "SIDE", "offset": 0.0,
                "coeff": 0.65, "shape": "CIRCULAR", "height": 0.12, "width": 0.0, "replace_link": "C4"}]
    return nodes, conduits, subs, basin, "N5", storage, orifice, [], [], []


def _rpt_storage_max_volume(rpt):
    """Maximum Volume [1000 m3] from the Storage Volume Summary."""
    with open(rpt) as handle:
        section = handle.read().split("Storage Volume Summary", 1)[1].split("Outfall Loading", 1)[0]
    for line in section.splitlines():
        parts = line.split()
        if parts and parts[0] == "N4":
            return float(parts[5]) * 1000.0
    raise AssertionError("N4 missing from the Storage Volume Summary")


def test_storage_maxima_and_critical_duration(fake, tmp_path):
    dialog = fake(rain_type="Chicago", duration=60, step=5)
    model = _storage_model(dialog)
    runs = []
    for duration in (15, 30, 60, 120, 240, 480):
        dialog._storm_override = ("Rectangular", duration)
        text = dialog.build_inp(*model)
        inp, rpt, out, error = run_swmm(text, tmp_path, f"D{duration}")
        assert error is None, error
        maxima = sv.storage_maxima(inp, out)
        assert set(maxima) == {"N4"}
        values = maxima["N4"]
        # Same peak as SWMM's own summary (rounded there to 1 m³).
        assert values["max_volume_m3"] == pytest.approx(_rpt_storage_max_volume(rpt), abs=1.0)
        assert values["capacity_m3"] == pytest.approx(150.0 * 2.7)
        assert values["filled_pct"] == pytest.approx(100 * values["max_volume_m3"] / values["capacity_m3"])
        assert 0 < values["max_outflow_lps"] < 200
        depth, intensity = sv.rectangular_storm(45.0, 0.35, duration)
        runs.append({"duration_min": duration, "depth_mm": depth, "intensity_mm_h": intensity,
                     "storages": maxima})
    volumes = [run["storages"]["N4"]["max_volume_m3"] for run in runs]
    critical = sv.critical_runs(runs)["N4"]
    assert critical["storages"]["N4"]["max_volume_m3"] == max(volumes)
    # With a throttled outlet the curve rises then falls: the maximum is inside the range.
    assert runs[0] is not critical and runs[-1] is not critical, volumes

    csv_path = sv.write_csv(tmp_path / "verification.csv", runs)
    lines = csv_path.read_text().splitlines()
    assert len(lines) == 1 + len(runs)
    assert sum(line.endswith(";yes") for line in lines) == 1
    orifice = {"link_id": "OR1", "diameter_m": 0.0953, "qmax_lps": 30.0, "peak_lps": 30.09,
               "governing_duration_min": 180, "converged": True}
    text = sv.write_csv(tmp_path / "with_orifice.csv", runs, [orifice]).read_text()
    assert "OR1;0.0953;30.000;30.090;3;yes" in text
    assert lines[0].split(";")[1] == "Duration [h]" and lines[1].split(";")[1] == "0.25"


def test_limited_orifices_and_governing_run():
    orifices = [{"link_id": "OR1", "qmax_lps": 30.0, "shape": "CIRCULAR"},
                {"link_id": "OR2", "qmax_lps": 0.0, "shape": "CIRCULAR"},
                {"link_id": "OR3", "qmax_lps": 10.0, "shape": "RECT_CLOSED"}]
    limits = sv.limited_orifices(orifices)
    assert limits == {"OR1": 30.0}
    runs = [{"duration_min": d, "peaks": {"or1": q}} for d, q in ((30, 25.0), (120, 33.0), (360, 29.0))]
    run, peak = sv.governing_runs(runs, limits)["OR1"]
    assert run["duration_min"] == 120 and peak == 33.0


def test_required_volume_counts_flooding_and_resizes_the_curve():
    runs = [{"duration_min": 60, "storages": {"S1": {"max_volume_m3": 300.0, "flooding_m3": 0.0}}},
            {"duration_min": 120, "storages": {"S1": {"max_volume_m3": 280.0, "flooding_m3": 50.0}}}]
    volume, run = sv.required_volume(runs, "S1")
    assert volume == pytest.approx(330.0) and run["duration_min"] == 120
    assert sv.required_volume(runs, "missing") == (None, None)
    curve = [(0.0, 100.0), (2.0, 200.0)]
    capacity = sv.tabular_volume(curve, 2.0)
    new_curve, factor = sv.resized_curve(curve, capacity, 330.0)
    assert [d for d, _a in new_curve] == [0.0, 2.0]
    assert sv.tabular_volume(new_curve, 2.0) == pytest.approx(330.0 * 1.1, rel=1e-4)
    assert factor == pytest.approx(363.0 / capacity)
    with pytest.raises(ValueError):
        sv.resized_curve(curve, None, 330.0)


def test_storage_not_needed_becomes_a_manhole():
    """A storage that needs no volume is never shrunk to a near-zero area
    (SWMM oscillates): it is kept as a manhole of MIN_STORAGE_AREA_M2."""
    curve = [(0.0, 2000.0), (2.36, 2000.0)]
    capacity = sv.tabular_volume(curve, 2.36)
    shrunk, _factor = sv.resized_curve(curve, capacity, 0.002, margin=0.0)
    assert shrunk == [(0.0, sv.MIN_STORAGE_AREA_M2), (2.36, sv.MIN_STORAGE_AREA_M2)]
    assert sv.is_manhole(shrunk) and not sv.is_manhole(curve)
    assert sv.manhole_curve(curve) == shrunk
    assert sv.storage_not_needed(curve, 2.36, 0.0, 0.0)
    assert sv.storage_not_needed(curve, 2.36, 2.3, 0.0)          # fits in a 1 m² x 2.36 m manhole
    assert not sv.storage_not_needed(curve, 2.36, 30.0, 0.0)
    assert not sv.storage_not_needed(curve, 2.36, 0.0, 5.0)      # floods: volume is missing
    assert not sv.storage_not_needed(curve, 2.36, None, 0.0)
    assert "manhole of 1 m²" in sv.not_needed_warning("14", 0.0)


def test_storage_sizing_reaches_the_fixed_point():
    # Required volume grows with the storage: required(V) = 200 + 0.6·V -> V* = 500.
    def required(volume):
        return 200.0 + 0.6 * volume
    history = [(210.0, required(210.0))]
    for _ in range(8):
        volume = sv.next_storage_volume(history)
        history.append((volume, required(volume)))
        if sv.storage_converged(volume, required(volume), 0.0 if required(volume) <= volume else 1.0):
            break
    assert len(history) <= 4
    assert history[-1][0] == pytest.approx(505.0, rel=0.01)   # 1 % above V*
    assert sv.storage_converged(505.0, required(505.0), 0.0)
    assert not sv.storage_converged(505.0, 400.0, 0.0)         # oversized: shrink
    assert not sv.storage_converged(505.0, 505.0, 3.0)         # flooding


def test_orifice_sizing_ignores_backflow(tmp_path):
    from SWMM_Sewer_Builder.optimizer import InpDocument, apply_orifice_flow_limits

    text = ("[ORIFICES]\nOR1  9  10  SIDE  0  0.65  NO  0  ; QMAX_LPS=100.000\n\n"
            "[XSECTIONS]\nOR1  CIRCULAR  0.200000  0  0  0\n")
    rpt = tmp_path / "empty.rpt"
    rpt.write_text("no link table\n")
    # The report |Qmax| would be the backflow; the forward peak drives the sizing.
    assert apply_orifice_flow_limits(InpDocument(text), str(rpt), 0.01) == []
    changes = apply_orifice_flow_limits(InpDocument(text), str(rpt), 0.01, peaks={"or1": 81.0})
    assert len(changes) == 1 and changes[0]["simulated_lps"] == 81.0
    assert changes[0]["new_diameter_m"] == pytest.approx(0.2 * (100 / 81) ** 0.5)


def test_lost_volume_counts_upstream_spill():
    values = {"max_volume_m3": 100.0, "flooding_m3": 5.0, "upstream_overflow_m3": 40.0}
    assert sv.lost_volume(values) == 45.0
    assert sv.lost_volume(values, count_overflow=False) == 5.0
    runs = [{"duration_min": 60, "storages": {"S": values}}]
    assert sv.required_volume(runs, "S")[0] == 145.0
    assert sv.required_volume(runs, "S", count_overflow=False)[0] == 105.0
    assert sv.lost_volume({"max_volume_m3": 1.0, "flooding_m3": 0.0}) == 0.0   # old records


def test_bypass_weirs_are_upstream_spills_past_the_storage():
    ends = {"c1": ("a", "b"), "c2": ("b", "s"), "or": ("s", "d"), "c3": ("d", "out"),
            "w1": ("b", "cso"), "w2": ("d", "cso2"), "w3": ("s", "out"), "w4": ("a", "b")}
    weirs = {"w1", "w2", "w3", "w4"}
    assert sv.upstream_nodes(ends, "s") == {"a", "b"}
    # w1 spills from upstream to an outfall; w2 is downstream; w3 is the storage's own
    # outlet; w4 stays inside the upstream network.
    assert sv.bypass_weirs(ends, weirs, "s") == ["w1"]


def test_stuck_overflow_stops_the_sizing():
    assert sv.stuck_overflow(635.0, 1677.0, 1064.0)       # room left, weir spills anyway
    assert not sv.stuck_overflow(560.0, 560.0, 1100.0)    # storage full: more volume helps
    assert not sv.stuck_overflow(300.0, 560.0, 0.0)       # no spill


def test_automatic_outfall_with_drawn_outfalls():
    from SWMM_Sewer_Builder.plugin import automatic_outfall_node
    conduits = [{"from_node": "1", "to_node": "2"}, {"from_node": "2", "to_node": "3"}]
    weir = [{"from_node": "2", "to_node": "OUT_1"}]
    drawn = [{"node_id": "OUT_1"}]
    assert automatic_outfall_node(conduits, [], []) == "3"
    # A drawn outfall for a weir no longer hides the network end.
    assert automatic_outfall_node(conduits, weir, drawn) == "3"
    # Network ending in a drawn outfall through a weir: no automatic outfall needed.
    assert automatic_outfall_node(conduits, [{"from_node": "3", "to_node": "OUT_1"}], drawn) is None
    with pytest.raises(ValueError):
        automatic_outfall_node(conduits + [{"from_node": "2", "to_node": "4"}], [], [])

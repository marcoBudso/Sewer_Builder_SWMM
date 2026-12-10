"""Two-segment IDF curve (LSPP) and emptying time of the storages."""

import pytest

from SWMM_Sewer_Builder import storage_verification as sv
from SWMM_Sewer_Builder.idf import Idf

from conftest import Value, branch_network, run_swmm


def _depth(blocks):
    return sum(i * (t1 - t0) / 60.0 for t0, t1, i in blocks)


def test_one_segment_curve_is_the_classic_formula():
    curve = Idf(45.0, 0.35)
    assert curve.depth(2.0) == pytest.approx(45.0 * 2 ** 0.35)
    assert curve.rectangular(120) == sv.rectangular_storm(45.0, 0.35, 120)
    assert sv.rectangular_storm(curve, 120) == sv.rectangular_storm(45.0, 0.35, 120)
    # Keifer-Chu: the depth that falls in the storm is h(D), the peak block
    # follows i = n·a·θ^(n-1) integrated over the block.
    blocks = curve.chicago_blocks(60, 5, 0.4)
    assert _depth(blocks) == pytest.approx(45.0)
    a, n, r = 45.0, 0.35, 0.4
    peak = 24.0  # minutes
    expected = a * r ** (1 - n) * ((peak - 20) / 60.0) ** n / (5 / 60.0) + \
        a * (1 - r) ** (1 - n) * ((25 - peak) / 60.0) ** n / (5 / 60.0)
    assert blocks[4][2] == pytest.approx(expected)
    assert curve.formula() == "h = 45·D^0.35"


def test_two_segment_curve_uses_the_short_fit_below_one_hour():
    curve = Idf(45.0, 0.35, 45.0, 0.60, two_segment=True)
    assert curve.params(0.5) == (45.0, 0.60) and curve.params(1.0) == (45.0, 0.35)
    assert curve.depth(0.5) == pytest.approx(45.0 * 0.5 ** 0.60)
    assert curve.depth(3.0) == pytest.approx(45.0 * 3 ** 0.35)
    assert curve.jump_pct() == pytest.approx(0.0)
    assert Idf(45.0, 0.35, 40.0, 0.6, True).jump_pct() == pytest.approx(100 * 5 / 45)
    # Rectangular storms: lower depth for short storms than the long fit gives.
    assert curve.rectangular(30)[0] < Idf(45.0, 0.35).rectangular(30)[0]
    assert curve.rectangular(120) == Idf(45.0, 0.35).rectangular(120)
    # Chicago of 2 h: total depth from the long fit, the blocks near the
    # peak (windows shorter than 1 h) from the short fit.
    blocks = curve.chicago_blocks(120, 5, 0.4)
    assert _depth(blocks) == pytest.approx(curve.depth(2.0))
    single = Idf(45.0, 0.35).chicago_blocks(120, 5, 0.4)
    assert max(b[2] for b in blocks) < max(b[2] for b in single)
    assert "D < 1 h" in curve.formula() and "D ≥ 1 h" in curve.formula()
    record = {"idf": curve.as_dict()}
    assert Idf.from_record(record).as_dict() == curve.as_dict()
    assert Idf.from_record({"a": 40.0, "n": 0.4}).formula() == "h = 40·D^0.4"
    settings = {"spn_ch_a": 45.0, "spn_ch_n": 0.35, "spn_ch_a_short": 45.0, "spn_ch_n_short": 0.6,
                "lspp_two_segment": True}
    assert Idf.from_settings(settings).as_dict() == curve.as_dict()
    assert not Idf.from_settings({"spn_ch_a": 45.0, "spn_ch_n": 0.35}).two_segment


def test_dialog_storms_follow_the_two_segment_curve(fake):
    dialog = fake(rain_type="Rectangular", duration=30, step=5)
    dialog.chk_lspp_two_segment = Value(True)
    dialog.spn_ch_a_short = Value(45.0)
    dialog.spn_ch_n_short = Value(0.6)
    series = dialog._rain_timeseries()
    assert {round(v, 3) for _t, v in series} - {0.0} == {round(45.0 * 0.5 ** 0.6 / 0.5, 3)}
    dialog.cmb_rain_type = Value("Chicago")
    dialog.spn_duration = Value(120)
    series = dialog._rain_timeseries()
    assert sum(v for _t, v in series) * 5 / 60.0 == pytest.approx(45.0 * 2 ** 0.35, rel=1e-6)
    dialog.chk_lspp_two_segment = Value(False)
    assert dialog._idf().two_segment is False


def test_emptying_time_from_a_volume_series():
    step = 60
    # Rain ends at 11 min; the storage fills to 100 m³ then drains 5 m³/min.
    volumes = [10.0 * i for i in range(0, 11)] + [max(0.0, 100.0 - 5.0 * i) for i in range(1, 60)]
    result = sv.emptying_time(volumes, step, rain_end_s=660, outflow=[1.0] * len(volumes))
    assert result["emptied"] and result["residual_m3"] == 0.0
    # Within 5 % of 100 m³ (≤ 5 m³) 19 min after the rain end.
    assert result["emptying_h"] == pytest.approx(19 / 60.0)
    # Still draining at the end of the run: not empty.
    short = sv.emptying_time(volumes[:20], step, rain_end_s=660, outflow=[1.0] * 20)
    assert not short["emptied"] and short["emptying_h"] is None
    assert short["after_rain_h"] == pytest.approx(9 / 60.0)
    # A volume that no outlet drains: emptied down to it, reported as residual.
    stuck = [min(10.0 * i, 100.0) for i in range(0, 11)] + [max(30.0, 100.0 - 5.0 * i) for i in range(1, 120)]
    flows = [1.0] * 30 + [0.0] * (len(stuck) - 30)
    result = sv.emptying_time(stuck, step, rain_end_s=660, outflow=flows)
    assert result["emptied"] and result["residual_m3"] == pytest.approx(30.0)
    assert result["emptying_h"] == pytest.approx(14 / 60.0)
    runs = [{"duration_min": 30, "storages": {"S": {"emptied": True, "emptying_h": 5.0}}},
            {"duration_min": 60, "storages": {"S": {"emptied": True, "emptying_h": 7.0}}},
            {"duration_min": 120, "storages": {"S": {"emptied": True, "emptying_h": 6.0}}}]
    values, duration = sv.slowest_emptying(runs, "S")
    assert duration == 60 and values["emptying_h"] == 7.0
    runs[2]["storages"]["S"] = {"emptied": False, "emptying_h": None, "after_rain_h": 50.0}
    assert sv.slowest_emptying(runs, "S")[1] == 120
    assert sv.slowest_emptying(runs, "missing") == (None, None)
    assert sv.emptying_warnings("S", runs[1]["storages"]["S"], 60, 48.0) == []
    assert sv.emptying_warnings("S", runs[1]["storages"]["S"], 60, 6.0) == [
        "Storage S: emptying time 7.0 h after the end of the rain (D 1 h), above the limit of 6 h."]
    assert sv.emptying_warnings("S", runs[2]["storages"]["S"], 120, 48.0) == [
        "Storage S: not empty 50.0 h after the end of the rain (D 2 h), emptying limit 48 h."]
    assert sv.emptying_window_hours(48) == 60.0 and sv.emptying_window_hours(4) == 6.0
    assert sv.emptying_window_hours(0) == 0.0


def _storage_model(orifice_height=0.12, offset=0.0):
    nodes, conduits, subs, basin = branch_network(0.6)
    storage = [{"node_id": "N4", "curve_name": "CV_N4", "curve": [(0.0, 150.0), (2.7, 150.0)]}]
    orifice = [{"link_id": "OR1", "from_node": "N4", "to_node": "N5", "type": "SIDE", "offset": offset,
                "coeff": 0.65, "shape": "CIRCULAR", "height": orifice_height, "width": 0.0, "replace_link": "C4"}]
    return nodes, conduits, subs, basin, "N5", storage, orifice, [], [], []


def test_storage_runs_last_long_enough_to_see_the_emptying(fake, tmp_path):
    dialog = fake(rain_type="Chicago", duration=60, step=5)
    dialog._storm_override = ("Rectangular", 120)
    dialog._post_rain_min_hours = sv.emptying_window_hours(48.0)
    text = dialog.build_inp(*_storage_model())
    assert "END_DATE               01/03/2026" in text and "END_TIME               14:05:00" in text
    inp, _rpt, out, error = run_swmm(text, tmp_path, "long")
    assert error is None, error
    values = sv.storage_maxima(inp, out)["N4"]
    assert values["emptied"] and 0.0 < values["emptying_h"] < 48.0
    assert values["after_rain_h"] == pytest.approx(60.0, abs=0.05)
    assert values["residual_m3"] < 0.5
    # Outlet raised 0.5 m above the bottom: 75 m³ never drain.
    text = dialog.build_inp(*_storage_model(offset=0.5))
    inp, _rpt, out, error = run_swmm(text, tmp_path, "raised")
    assert error is None, error
    values = sv.storage_maxima(inp, out)["N4"]
    assert values["emptied"] and values["residual_m3"] == pytest.approx(75.0, rel=0.05)
    # Short run, small orifice: still full at the end.
    dialog._post_rain_min_hours = None
    text = dialog.build_inp(*_storage_model(orifice_height=0.03))
    inp, _rpt, out, error = run_swmm(text, tmp_path, "short")
    assert error is None, error
    values = sv.storage_maxima(inp, out)["N4"]
    assert not values["emptied"] and values["after_rain_h"] == pytest.approx(2.0, abs=0.05)
    # Extending an existing INP after the rain.
    from SWMM_Sewer_Builder.optimizer import InpDocument

    doc = InpDocument(text)
    assert sv.rain_end_seconds(doc) == pytest.approx((120 + 5) * 60)
    assert sv.extend_after_rain(doc, 10.0)
    assert sv.extend_after_rain(doc, 5.0) is False
    options = {t[0]: t[1] for _i, t, _c in doc.rows("OPTIONS")}
    assert (options["END_DATE"], options["END_TIME"]) == ("01/01/2026", "12:05:00")

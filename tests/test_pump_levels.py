"""Start/stop levels of pump stations: smallest differential, curve dead
band and the level search with SWMM (optimizer phase 4)."""
import pytest
from swmm.toolkit import solver

from SWMM_Sewer_Builder import optimizer
from SWMM_Sewer_Builder import pump_station as stations

from test_model_stability import INP
from test_optimizer import pump_model


def _run(inp, rpt, out):
    solver.swmm_run(inp, rpt, out)


def test_differential_is_never_a_few_centimetres():
    # 80 L/s, 10 starts/h, 600 m2: V = 900 Q / Z is 7.2 m3, 1.2 cm.
    levels, fits, dh = stations.plan_levels(0.08, 1, 10, 600.0, 0.2, 2.0)
    assert dh == pytest.approx(0.012)
    levels, fits, dh = stations.plan_levels(0.08, 1, 10, 600.0, 0.2, 2.0, min_differential=0.3)
    assert fits and dh == pytest.approx(0.3) and levels == [pytest.approx((0.5, 0.2))]


def test_stop_level_not_below_the_dead_band_of_the_curve():
    doc = optimizer.InpDocument(INP)
    assert stations.pump_dead_band(doc, "P1") == pytest.approx(0.9)   # PUMP2: 0 L/s up to 0.9 m
    assert stations.pump_dead_band(doc, "P2") == pytest.approx(0.0)   # PUMP4 ramp from 0
    network = optimizer._Network(doc, settings=optimizer.OptimizerSettings(optimize_conduits=False))
    assert network.level_range("P1")[0] == pytest.approx(0.9)
    assert network.level_range("P2")[0] == pytest.approx(0.2)
    # The user's own differential (start 1.0 - stop 0.2) is kept as the smallest.
    assert network.differential_floor("P2") == pytest.approx(0.8)
    assert network.differential_floor("P1") == pytest.approx(0.3)


def test_level_search_takes_the_fewest_start_ups_within_the_limits(tmp_path):
    inp, rpt = pump_model(tmp_path, "levels", 40.0, 1.0)
    settings = optimizer.OptimizerSettings(max_starts_per_hour=10, max_duty_pumps=3)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    station = result.pumps["P1"]
    rows = station["level_search"]
    assert len(rows) >= 2
    chosen = [row for row in rows if row.get("chosen")]
    assert len(chosen) == 1 and chosen[0]["ok"]
    assert chosen[0]["starts_per_hour"] == min(row["starts_per_hour"] for row in rows if row["ok"])
    assert all(b[0] - b[1] >= 0.3 - 1e-6 for b in station["levels"])
    # The levels written are the chosen ones.
    doc = optimizer.InpDocument.read(result.best_inp)
    row = {t[0]: t for _i, t, _c in doc.rows("PUMPS")}["P1"]
    assert (float(row[5]), float(row[6])) == pytest.approx(tuple(chosen[0]["levels"][0]), abs=1e-3)
    # Without the search the differential stays the smallest that works.
    plain = optimizer.optimize(inp, rpt, str(tmp_path / "plain"), optimizer.OptimizerSettings(
        max_starts_per_hour=10, max_duty_pumps=3, optimize_levels=False), _run)
    assert plain.pumps["P1"]["level_search"] == []


def test_warning_when_the_wet_well_has_no_room_for_the_levels():
    # Stop at 0.9 m (curve dead band), sewers entering at 0.5 m: no room.
    text = stations.level_band_warning("C_15", "17", 0.9, 0.5, 0.3)
    assert "not optimized" in text and "0.00 m" in text
    assert stations.level_band_warning("C_15", "17", 0.2, 1.5, 0.3) is None
    assert stations.level_band_warning("C_15", "17", 0.2, None, 0.3) is None

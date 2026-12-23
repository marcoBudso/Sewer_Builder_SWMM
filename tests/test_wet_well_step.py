"""Routing step shortened for small pump wet wells (pump_station.wet_well_routing_step)."""

import re

from swmm.toolkit import solver

from SWMM_Sewer_Builder import optimizer, pump_station
from test_optimizer import pump_model


def _total_inflow(rpt, node):
    text = open(rpt, encoding="utf-8", errors="ignore").read()
    block = text[text.index("Node Inflow Summary"):]
    for line in block.splitlines():
        parts = line.split()
        if parts and parts[0] == node:
            return float(parts[-2])
    raise AssertionError(node)


def _small_well(tmp_path):
    """The pump model with a 1.5 m² wet well and a 120 L/s pump."""
    inp, _rpt = pump_model(tmp_path, "well", 120.0, 1.0)
    doc = optimizer.InpDocument.read(inp)
    for index, tokens, comment in list(doc.rows("CURVES")):
        if tokens[0] == "WW":
            doc.set_tokens("CURVES", index, tokens[:-1] + ["1.5"], comment)
    return doc


def test_step_follows_area_gap_and_flow(tmp_path):
    doc = _small_well(tmp_path)
    step, details = pump_station.wet_well_routing_step(doc)
    # 1.5 m² x 0.70 m (start 1.0 - stop 0.3) / 0.12 m³/s = 8.75 s -> 5 s.
    assert step == 5
    assert details["N3"]["gap_m"] == 0.7 and details["N3"]["pumps"] == ["P1"]
    # The 12 m² well of the original model needs no short step.
    inp, _rpt = pump_model(tmp_path, "big", 40.0, 1.0)
    assert pump_station.wet_well_routing_step(optimizer.InpDocument.read(inp))[0] >= 30


def test_staggered_duty_pumps_use_the_level_gap(tmp_path):
    doc = _small_well(tmp_path)
    pump = next(t for _i, t, _c in doc.rows("PUMPS") if t[0] == "P1")
    doc.body("PUMPS").append("  ".join(["P1_2"] + pump[1:5] + ["1.10", "0.40"]))
    step, details = pump_station.wet_well_routing_step(doc)
    # Gap 0.10 m between the start levels, 240 L/s: 1.5 x 0.1 / 0.24 = 0.6 s -> 1 s.
    assert abs(details["N3"]["gap_m"] - 0.1) < 1e-6 and step == pump_station.MIN_ROUTING_STEP_S


def test_run_stable_shortens_the_step_and_keeps_the_volumes(tmp_path):
    doc = _small_well(tmp_path)
    coarse = str(tmp_path / "coarse.inp")
    doc.write(coarse)
    solver.swmm_run(coarse, coarse[:-4] + ".rpt", coarse[:-4] + ".out")
    fine = str(tmp_path / "fine.inp")
    doc.write(fine)
    logs = []
    optimizer.run_stable(solver.swmm_run, fine, fine[:-4] + ".rpt", fine[:-4] + ".out", log=logs.append)
    text = open(fine, encoding="utf-8").read()
    assert re.search(r"^ROUTING_STEP\s+00:00:05", text, re.M)
    assert any("Routing step" in line and "N3" in line for line in logs)
    # Same water through the wet well and to the outfall: only the pump
    # switching is resolved better.
    for node in ("N3", "N4", "N5"):
        a, b = _total_inflow(coarse[:-4] + ".rpt", node), _total_inflow(fine[:-4] + ".rpt", node)
        assert abs(a - b) <= 0.02 * max(a, b), (node, a, b)
    # A step already short enough is left alone.
    assert optimizer.fit_wet_well_step(fine) is None

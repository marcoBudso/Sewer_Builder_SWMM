"""Overflow weir sizing from the activation flow (weir_sizing.py)."""
import math

import pytest
from swmm.toolkit import solver

from SWMM_Sewer_Builder import weir_sizing as ws

PIPE = {"shape": "CIRCULAR", "geom1": 0.4, "geom2": 0.0, "slope": 0.005, "n": 0.013}


def test_normal_depth_inverts_manning():
    for q in (0.01, 0.05, 0.1, 0.15):
        y = ws.normal_depth(PIPE, q)
        assert ws.manning_flow(PIPE, y) == pytest.approx(q, rel=1e-6)
    # Full-pipe flow of a circle: Q = (1/n)·A·R^(2/3)·√S with R = D/4.
    full = math.pi * 0.04 * (0.1 ** (2 / 3)) * math.sqrt(0.005) / 0.013
    assert ws.manning_flow(PIPE, 0.4) == pytest.approx(full, rel=1e-6)
    assert ws.capacity(PIPE) == pytest.approx(1.076 * full, rel=0.01)
    with pytest.raises(ValueError):
        ws.normal_depth(PIPE, 1.0)


def test_frontal_length_formula():
    length = ws.frontal_length(0.5, 0.25, 0.41)
    assert 0.41 * length * math.sqrt(2 * 9.81) * 0.25 ** 1.5 == pytest.approx(0.5)


def test_de_marchi_matches_closed_form():
    """Numeric integration against De Marchi's analytical solution."""
    b, p, cd, q_in, q_out, y2 = 1.2, 0.30, 0.40, 0.60, 0.12, 0.55
    numeric = ws.de_marchi_length(q_in, q_out, p, y2, b, cd)
    energy = y2 + q_out ** 2 / (2 * 9.81 * b * b * y2 * y2)

    def depth(q):
        low, high = 2 * energy / 3, energy
        for _ in range(80):
            mid = (low + high) / 2
            if b * mid * math.sqrt(2 * 9.81 * (energy - mid)) > q:
                low = mid
            else:
                high = mid
        return (low + high) / 2

    def phi(y):
        return ((2 * energy - 3 * p) / (energy - p)) * math.sqrt((energy - y) / (y - p)) \
            - 3 * math.asin(math.sqrt((energy - y) / (energy - p)))

    # De Marchi: x = 3B/(2·Cm)·φ(y) with q = (2/3)·Cm·√(2g)·(y − p)^1.5, so Cm = 1.5·Cd.
    analytical = 3 * b / (2 * 1.5 * cd) * (phi(depth(q_out)) - phi(depth(q_in)))
    assert numeric == pytest.approx(analytical, rel=0.01)


def test_design_crest_and_head_limits():
    target = ws.design(PIPE, 60.0, 600.0, 0.30, "frontal", node_depth=2.5)
    assert target["crest_m"] == pytest.approx(ws.normal_depth(PIPE, 0.06))
    assert target["swmm_type"] == "TRANSVERSE"
    assert target["coeff"] == pytest.approx(0.41 * math.sqrt(2 * 9.81))
    spill = (600.0 - target["q_down_design_lps"]) / 1000.0
    assert target["length_m"] == pytest.approx(ws.frontal_length(spill, 0.30, 0.41))
    # A downstream limit stricter than the allowed head lowers the design head.
    limited = ws.design(PIPE, 60.0, 600.0, 0.30, "frontal", q_down_max_lps=90.0)
    assert limited["head_limit"] == "largest downstream flow"
    assert ws.manning_flow(PIPE, limited["crest_m"] + limited["head_m"]) == pytest.approx(0.09, rel=1e-4)
    assert limited["length_m"] > target["length_m"]
    lateral = ws.design(PIPE, 60.0, 600.0, 0.30, "lateral", width=1.5)
    assert lateral["swmm_type"] == "SIDEFLOW" and lateral["de_marchi_length_m"] > 0
    with pytest.raises(ValueError, match="at least"):
        ws.design(PIPE, 60.0, 3000.0, 0.30, "lateral", width=0.4)
    with pytest.raises(ValueError):
        ws.design(PIPE, 60.0, 50.0, 0.30)


def test_storage_warning():
    assert ws.storage_warning(100.5, {"node_id": "9", "invert": 99.0, "max_depth": 1.4}) is None
    text = ws.storage_warning(100.0, {"node_id": "9", "invert": 99.0, "max_depth": 1.4})
    assert "storage 9" in text and "1.00 m" in text


INP = """[OPTIONS]
FLOW_UNITS LPS
FLOW_ROUTING DYNWAVE
LINK_OFFSETS DEPTH
START_DATE 01/01/2026
START_TIME 00:00:00
REPORT_START_DATE 01/01/2026
REPORT_START_TIME 00:00:00
END_DATE 01/01/2026
END_TIME 03:00:00
REPORT_STEP 00:01:00
ROUTING_STEP 0:00:02
[JUNCTIONS]
J1 100.0 3.0 0 0 0
[OUTFALLS]
O1 99.0 FREE NO
O2 98.0 FREE NO
[CONDUITS]
C1 J1 O1 200 0.013 0 0 0 0
[WEIRS]
W1 J1 O2 TRANSVERSE {crest:.4f} {coeff:.4f} NO 0 0 NO
[XSECTIONS]
C1 CIRCULAR 0.4 0 0 0 1
W1 RECT_OPEN 2.0 {length:.4f} 0 0
[INFLOWS]
J1 FLOW HYD FLOW 1.0 1.0
[TIMESERIES]
HYD 0:00 0
HYD 1:00 600
HYD 2:00 0
[REPORT]
NODES ALL
LINKS ALL
"""


def test_swmm_verification_converges(tmp_path):
    """Design, simulate and correct a frontal weir until SWMM agrees."""
    q_att = 60.0
    target = ws.design(PIPE, q_att, 600.0, 0.30, "frontal", node_depth=3.0)
    crest, length = target["crest_m"], target["length_m"]
    history = []
    for round_no in range(1, ws.MAX_ROUNDS + 1):
        inp = tmp_path / f"r{round_no}.inp"
        inp.write_text(INP.format(crest=crest, coeff=target["coeff"], length=length))
        out = str(inp)[:-4] + ".out"
        solver.swmm_run(str(inp), str(inp)[:-4] + ".rpt", out)
        result = ws.simulated(out, "J1", "W1", "C1", crest)
        history.append((crest, result["activation_lps"]))
        flow_ok, head_ok = ws.check(result, target, q_att)
        if flow_ok and head_ok:
            break
        crest, length = ws.corrected(PIPE, {"crest_m": crest, "length_m": length}, result, target, history)
    assert flow_ok and head_ok, (round_no, result["activation_lps"], result["max_head_m"])
    assert round_no <= 5
    assert result["activation_lps"] == pytest.approx(q_att, rel=ws.FLOW_TOLERANCE)
    assert result["max_head_m"] == pytest.approx(0.30, rel=ws.HEAD_TOLERANCE)
    assert result["max_inflow_lps"] == pytest.approx(600.0, rel=0.02)
    assert result["spilled_m3"] > 0


def test_head_below_the_design_head_is_accepted_at_the_shortest_length():
    from SWMM_Sewer_Builder import weir_sizing as ws_mod
    target = {"head_m": 0.30}
    result = {"activation_lps": 59.5, "max_head_m": 0.25, "max_down_lps": 300.0}
    assert ws_mod.check(result, target, 60.0) == (True, False)
    assert ws_mod.check(result, target, 60.0, 1.0) == (True, False)
    assert ws_mod.check(result, target, 60.0, ws_mod.MIN_LENGTH) == (True, True)
    # Above the design head it is never accepted.
    assert ws_mod.check(dict(result, max_head_m=0.4), target, 60.0, ws_mod.MIN_LENGTH) == (True, False)

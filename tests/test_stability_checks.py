"""Sloshing flows above a bottleneck: detection, automatic repetition, warnings.

The network of ``data/bottleneck_sloshing.inp`` is a plain sewer network (no
storage, pump or orifice): 2.0 m sewers from two branches meet in node 17 and
drain through a 0.5 m pipe (C_15), a third 2.0 m branch drains through
another 0.5 m pipe (C_12). With SWMM's default partial inertial damping the
flow in C_3 swings between about +1000 and -500 L/s while the continuity
error stays at -0.04 % and the largest flow instability index is 12 %.
"""

import os
import shutil

import pytest
from swmm.toolkit import solver

from SWMM_Sewer_Builder import optimizer, stability_checks as sc

DATA = os.path.join(os.path.dirname(__file__), "data", "bottleneck_sloshing.inp")


def _run(i, r, o):
    solver.swmm_run(i, r, o)


def _copy(tmp_path, text=None):
    inp = str(tmp_path / "model.inp")
    if text is None:
        shutil.copy(DATA, inp)
    else:
        with open(inp, "w", encoding="utf-8") as handle:
            handle.write(text)
    return inp, str(tmp_path / "model.rpt"), str(tmp_path / "model.out")


def _with_diameters(diameters):
    document = optimizer.InpDocument.read(DATA)
    for index, tokens, comment in document.rows("XSECTIONS"):
        if tokens[0] in diameters:
            tokens[2] = "{:.3f}".format(diameters[tokens[0]])
            document.set_tokens("XSECTIONS", index, tokens, comment)
    return document.to_text()


def test_swing_ratio():
    assert sc.swing_ratio([0, 2, 4, 5, 4.8, 3, 1, 0]) == pytest.approx(0.04)
    # +10 / -10 zigzag: every turn counts 20 against a peak of 10.
    assert sc.swing_ratio([10, -10, 10, -10, 10]) == pytest.approx(6.0)
    assert sc.swing_ratio([]) == 0.0


def test_diameter_reductions_find_the_bottlenecks():
    found = {item["link"]: item for item in sc.diameter_reductions(DATA)}
    # C_6 (1.0 -> 0.8 m on a steeper slope) is a normal step, not a bottleneck.
    assert set(found) == {"C_12", "C_15"}
    assert [link for link, _d in found["C_15"]["upstream"]] == ["C_3", "C_14"]
    assert found["C_15"]["capacity_ratio"] < 0.05
    warning = sc.reduction_warning(DATA)
    assert "C_15 (D 0.50 m) receives C_3 (D 2.00 m), C_14 (D 2.00 m)" in warning
    # Still a bottleneck at 1.0 m (a quarter of the capacity of 2.0 m); at
    # 2.0 m the bottleneck moves down to conduit 5 (0.8 m).
    assert "C_15 (D 1.00 m)" in sc.reduction_warning(_with_diameters({"C_15": 1.0}))
    moved = sc.diameter_reductions(_with_diameters({"C_15": 2.0, "C_12": 2.0}))
    assert [item["link"] for item in moved] == ["5"]


def test_conduits_below_a_pump_are_not_judged():
    text = _with_diameters({}).replace(
        "[XSECTIONS]",
        "[PUMPS]\nP1               9               10              *                ON       0        0\n\n[XSECTIONS]")
    judged = sc.judged_conduits(text)
    assert "C_8" in judged  # 9 -> 10, parallel to the pump, not below it
    text = text.replace("P1               9               10 ", "P1               17              5  ")
    judged = sc.judged_conduits(text)
    assert not {"5", "6", "C_6", "C_7", "C_8"} & judged
    assert {"C_3", "C_15"} <= judged


def test_sloshing_is_detected_and_damped(tmp_path):
    inp, rpt, out = _copy(tmp_path)
    _run(inp, rpt, out)
    swings = sc.flow_oscillations(out, sc.judged_conduits(inp))
    # Large swings with a low SWMM instability index and a good continuity.
    assert swings["C_3"] > optimizer.STABLE_OSCILLATION_RATIO
    assert max(optimizer.flow_instability(rpt).values()) < optimizer.STABLE_INSTABILITY_INDEX
    assert abs(optimizer.routing_continuity_error(rpt)) < 1.0

    lines = []
    assert optimizer.run_stable(_run, inp, rpt, out, log=lines.append) == optimizer.STABLE_ROUTING_STEP_S
    assert "oscillating flows C_3" in lines[0]
    with open(inp, encoding="utf-8") as handle:
        text = handle.read()
    assert "INERTIAL_DAMPING       FULL" in text
    after = sc.flow_oscillations(out, sc.judged_conduits(inp))
    assert max(after.values()) < optimizer.STABLE_OSCILLATION_RATIO
    assert max(after.values()) < swings["C_3"] / 5.0


def test_warnings_name_the_oscillating_conduits_and_the_cause(tmp_path):
    inp, rpt, out = _copy(tmp_path)
    _run(inp, rpt, out)
    warnings = sc.stability_warnings(inp, rpt, out)
    assert any(w.startswith("Oscillating flows") and "C_3" in w for w in warnings)
    cause = next(w for w in warnings if "Likely cause" in w)
    assert "C_15 (D 0.50 m)" in cause
    assert "INERTIAL_DAMPING FULL" in cause


def test_enlarged_bottlenecks_give_smooth_flows(tmp_path):
    inp, rpt, out = _copy(tmp_path, _with_diameters({"C_15": 1.0, "C_12": 1.0}))
    assert optimizer.run_stable(_run, inp, rpt, out) is None
    swings = sc.flow_oscillations(out, sc.judged_conduits(inp))
    assert swings["C_3"] < 1.0 and swings["C_14"] < 1.0
    assert not any("C_3" in w or "C_14" in w for w in sc.stability_warnings(inp, rpt, out))


def test_smooth_network_is_not_repeated(tmp_path):
    # Every sewer at 0.6-1.2 m, no bottleneck: no oscillation, no repetition.
    sizes = {"1": 0.4, "2": 0.6, "3": 0.6, "C_3": 0.8, "5": 1.2, "6": 1.2, "C_6": 1.2, "C_7": 1.2, "C_8": 1.2,
             "C_9": 0.5, "C_10": 0.6, "C_11": 0.8, "C_12": 1.0, "C_13": 0.5, "C_14": 0.6, "C_15": 1.0}
    inp, rpt, out = _copy(tmp_path, _with_diameters(sizes))
    assert optimizer.run_stable(_run, inp, rpt, out) is None
    assert sc.stability_warnings(inp, rpt, out) == []
    assert sc.reduction_warning(inp) is None


def test_coordinated_oscillation_warning_has_italian_text():
    import re

    from SWMM_Sewer_Builder import sizing_report

    texts = ["Chicago storm: oscillating flows in C_14, C_3 (sum of the flow swings / peak flow 4.1, 3.1); "
             "conduits much smaller than the ones flowing into them: C_15: check the hydrographs before using "
             "the results.",
             "Chicago storm: oscillating flows in C_3 (sum of the flow swings / peak flow 3.1): check the "
             "hydrographs before using the results."]
    for text in texts:
        assert any(re.fullmatch(pattern, text) for pattern, _it in sizing_report.WARNINGS_IT), text

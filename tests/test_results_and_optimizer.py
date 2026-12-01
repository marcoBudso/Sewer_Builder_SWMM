"""Wrong results: flooding, outfall volumes, continuity, optimizer trials."""

import os

from SWMM_Sewer_Builder import legacy_optimizer, optimizer, rpt_checks


def _flooding_table(rpt):
    """Node -> Total Flood Volume [10^6 ltr], read straight from the RPT."""
    with open(rpt) as handle:
        lines = handle.read().split("Node Flooding Summary", 1)[1].split("Outfall Loading", 1)[0].splitlines()
    table = {}
    for line in lines:
        parts = line.split()
        if len(parts) == 7 and parts[0].startswith("N"):
            table[parts[0]] = float(parts[5])
    return table


def test_plugin_reads_flood_volume_not_ponded_depth(fake, flooded_model):
    """Bug 5: flooding was read from the Ponded Depth column (always 0)."""
    _inp, rpt = flooded_model
    expected = _flooding_table(rpt)
    assert expected and all(v > 0 for v in expected.values())
    _links, nodes = fake().parse_swmm_rpt_results(rpt)
    for node_id, volume in expected.items():
        assert nodes[node_id]["flood_10e6l"] == volume
        assert abs(nodes[node_id]["flood_m3"] - volume * 1000.0) < 1e-9
    flooded = [n for n, r in nodes.items() if (r.get("flood_m3") or 0) > 0]
    assert sorted(flooded) == sorted(expected)


def test_no_flooding_section_does_not_read_outfalls(dry_model):
    """Bug 1: "No nodes were flooded" made the parser read Outfall Loading."""
    _inp, rpt = dry_model
    for module in (legacy_optimizer, optimizer):
        _links, nodes = module.parse_report(rpt)
        assert nodes == {}, module.__name__
        metrics = module.hydraulic_metrics(rpt, module.OptimizerSettings(max_fill_pct=80.0))
        assert metrics["flood_m3"] == 0.0


def test_optimizers_read_flood_volume(flooded_model):
    _inp, rpt = flooded_model
    expected = _flooding_table(rpt)
    for module in (legacy_optimizer, optimizer):
        _links, nodes = module.parse_report(rpt)
        assert set(nodes) == set(expected)
        for node_id, volume in expected.items():
            assert abs(nodes[node_id]["flood_m3"] - volume * 1000.0) < 1e-6


def test_legacy_optimizer_converges_and_never_returns_worse(tmp_path, flooded_model):
    """Bugs 1 and 2: the UI optimizer ended "infeasible" with fake flooding and
    accepted a trial whose score went from 7,800 to 1.7e9."""
    from swmm.toolkit import solver
    inp, rpt = flooded_model
    settings = legacy_optimizer.OptimizerSettings(max_fill_pct=80.0)
    initial = legacy_optimizer.hydraulic_metrics(rpt, settings)
    result = legacy_optimizer.optimize(
        inp, rpt, str(tmp_path), settings, lambda i, r, o: solver.swmm_run(i, r, o))
    assert result.feasible
    final = legacy_optimizer.hydraulic_metrics(result.best_rpt, settings)
    assert final["flood_m3"] == 0.0
    assert final["score"] <= initial["score"]
    # Every accepted trial is an improvement on (or equal to) the previous one.
    previous = initial["score"]
    for trial in result.trials:
        if trial.accepted:
            assert trial.score <= previous + 1e-9, trial
            previous = trial.score
    # No trial ever scored better than the returned configuration.
    assert final["score"] <= min(t.score for t in result.trials) + 1e-9


def _write_rpt(path, runoff, routing):
    path.write_text(
        "  **************************\n  Runoff Quantity Continuity     hectare-m            mm\n"
        "  **************************     ---------       -------\n"
        "  Total Precipitation ......         0.144        45.000\n"
        "  Continuity Error (%) .....        {:.3f}\n\n"
        "  **************************\n  Flow Routing Continuity        hectare-m      10^6 ltr\n"
        "  **************************     ---------     ---------\n"
        "  Wet Weather Inflow .......         0.086         0.863\n"
        "  Continuity Error (%) .....        {:.3f}\n".format(runoff, routing))
    return str(path)


def test_unstable_model_is_flagged(tmp_path):
    """Bug 10: a -292.7 % routing continuity error was reported as completed."""
    rpt = _write_rpt(tmp_path / "bad.rpt", -1.05, -292.7)
    assert rpt_checks.continuity_errors(rpt) == {"runoff": -1.05, "routing": -292.7}
    message = rpt_checks.continuity_warning(rpt)
    assert message and "-292.70 %" in message and "NOT reliable" in message


def test_stable_model_is_not_flagged(flooded_model, tmp_path):
    _inp, rpt = flooded_model
    errors = rpt_checks.continuity_errors(rpt)
    assert errors["runoff"] is not None and errors["routing"] is not None
    assert rpt_checks.continuity_warning(rpt) is None
    assert rpt_checks.continuity_warning(_write_rpt(tmp_path / "ok.rpt", -4.9, 4.9)) is None


def test_legacy_optimizer_rejects_unstable_runs(tmp_path):
    rpt = _write_rpt(tmp_path / "bad.rpt", -1.0, -292.7)
    metrics = legacy_optimizer.hydraulic_metrics(rpt, legacy_optimizer.OptimizerSettings())
    assert not metrics["reliable"] and not metrics["feasible"]
    assert metrics["score"] == float("inf")
    assert os.path.exists(rpt)

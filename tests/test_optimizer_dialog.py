"""The optimization dialog: whole-network search with the classic fallback."""

from swmm.toolkit import solver

from conftest import FakeDialog, branch_network, run_swmm

from SWMM_Sewer_Builder import legacy_optimizer, optimizer, plugin


def test_dialog_defaults_to_automatic(tmp_path):
    dialog = plugin.SWMMOptimizationDialog(str(tmp_path))
    assert dialog.algorithm() == dialog.ALGORITHM_AUTO
    assert dialog.optimizer_module() is optimizer
    dialog.cmb_algorithm.setCurrentIndex(dialog.cmb_algorithm.findData(dialog.ALGORITHM_SYSTEM))
    assert dialog.optimizer_module() is optimizer and dialog.spn_max_sims.isEnabled()
    dialog.cmb_algorithm.setCurrentIndex(dialog.cmb_algorithm.findData(dialog.ALGORITHM_AUTO))
    settings = dialog.settings()
    assert isinstance(settings, optimizer.OptimizerSettings)
    assert settings.max_simulations == 120
    dialog.spn_max_sims.setValue(40)
    dialog.spn_fill.setValue(75.0)
    settings = dialog.settings()
    assert settings.max_simulations == 40 and settings.max_fill_pct == 75.0


def test_dialog_keeps_the_classic_algorithm_as_fallback(tmp_path):
    dialog = plugin.SWMMOptimizationDialog(str(tmp_path))
    dialog.cmb_algorithm.setCurrentIndex(dialog.cmb_algorithm.findData(dialog.ALGORITHM_CLASSIC))
    assert dialog.optimizer_module() is legacy_optimizer
    assert isinstance(dialog.settings(), legacy_optimizer.OptimizerSettings)
    assert not dialog.spn_max_sims.isEnabled()


def test_whole_network_search_finds_a_feasible_smaller_solution(tmp_path, flooded_model):
    """The review case: the classic algorithm upsized every pipe to 0.8 m,
    the whole-network search keeps C1 at 0.6 m."""
    inp, rpt = flooded_model
    settings = optimizer.OptimizerSettings(max_fill_pct=80.0)
    result = optimizer.optimize_system(
        inp, rpt, str(tmp_path / "system"), settings, lambda i, r, o: solver.swmm_run(i, r, o))
    assert result.feasible
    final = optimizer.hydraulic_metrics(result.best_rpt, settings)
    assert final["feasible"] and final["flood_m3"] == 0.0 and final["reliable"]
    diameters = optimizer.read_circular_diameters(result.best_inp)
    classic = legacy_optimizer.optimize(
        inp, rpt, str(tmp_path / "classic"), legacy_optimizer.OptimizerSettings(max_fill_pct=80.0),
        lambda i, r, o: solver.swmm_run(i, r, o))
    classic_d = legacy_optimizer.read_circular_diameters(classic.best_inp)
    assert all(diameters[k] <= classic_d[k] + 1e-9 for k in diameters)
    assert sum(diameters.values()) < sum(classic_d.values())


def test_auto_keeps_the_whole_network_plan_when_it_is_feasible(tmp_path, flooded_model):
    inp, rpt = flooded_model
    result = optimizer.optimize_auto(inp, rpt, str(tmp_path), optimizer.OptimizerSettings(),
                                     lambda i, r, o: solver.swmm_run(i, r, o))
    assert result.feasible and result.algorithm == "whole-network search"
    assert not (tmp_path / "classic_1_2_4").exists()
    assert optimizer.read_circular_diameters(result.best_inp)["C1"] == 0.6


def test_auto_falls_back_to_classic_when_the_search_runs_out(tmp_path):
    """Many far-too-small pipes: single-conduit steps cannot finish within the
    simulation budget, the classic stretch-by-stretch upsizing can."""
    nodes, conduits, subs, basin = branch_network(0.2)
    inp, rpt, _out, error = run_swmm(FakeDialog().build_inp(nodes, conduits, subs, basin, "N5"),
                                     tmp_path, "small")
    assert error is None
    settings = optimizer.OptimizerSettings(max_simulations=6)
    run = lambda i, r, o: solver.swmm_run(i, r, o)
    system = optimizer.optimize_system(inp, rpt, str(tmp_path / "s"), settings, run)
    assert not system.feasible
    auto = optimizer.optimize_auto(inp, rpt, str(tmp_path / "auto"), settings, run)
    assert auto.algorithm == "classic 1.2.4 algorithm"
    final = optimizer.hydraulic_metrics(auto.best_rpt, settings)
    assert final["score"] < optimizer.hydraulic_metrics(system.best_rpt, settings)["score"]
    assert auto.simulations > system.simulations
    assert (tmp_path / "auto" / "modello_swmm_ottimizzato.inp").is_file()

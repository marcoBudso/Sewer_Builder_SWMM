"""Tab 4: the sizing report of the simulation selected in Results."""

from conftest import plugin

D = plugin.SewerSWMMBuilderDialog


def test_sizing_link_finds_the_sizing_that_produced_a_run(tmp_path):
    sizing = tmp_path / "CoordinatedSizings" / "run"
    sizing.mkdir(parents=True)
    selected = (tmp_path / "Simulations" / "x", {"name": "x", "coordinated": str(sizing)})
    assert D._sizing_link(selected) == (sizing, "show_coordinated_sizing")
    weir = tmp_path / "WeirSizings" / "w"
    weir.mkdir(parents=True)
    assert D._sizing_link((None, {"weir_sizing": str(weir)}))[1] == "show_weir_sizing"
    assert D._sizing_link((None, {"verification": str(weir)}))[1] == "show_storage_verification"


def test_plain_runs_and_deleted_sizings_have_no_report(tmp_path):
    assert D._sizing_link(None) is None
    assert D._sizing_link((tmp_path, {"name": "Run SWMM"})) is None
    assert D._sizing_link((tmp_path, {"coordinated": str(tmp_path / "missing")})) is None


def test_pump_mode_keeps_conduit_diameters(tmp_path):
    dialog = plugin.SWMMOptimizationDialog(str(tmp_path), None, "pumps")
    settings = dialog.settings()
    assert settings.optimize_pumps and not settings.optimize_conduits
    assert plugin.SWMMOptimizationDialog(str(tmp_path), None).settings().optimize_conduits

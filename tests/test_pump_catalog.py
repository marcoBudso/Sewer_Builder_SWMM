"""Pump catalogue (pump_catalog.py) and the choice of real PUMP3 models in the optimizer."""

import os

import pytest
from swmm.toolkit import solver

from conftest import FakeDialog, branch_network, run_swmm
from SWMM_Sewer_Builder import optimizer, pump_catalog

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "docs", "catalogo_pompe_esempio.csv")


def _run(i, r, o):
    solver.swmm_run(i, r, o)


def parabola(name, h0, qmax, impeller="A", points=7, power=None):
    rows = []
    for i in range(points):
        q = qmax * i / (points - 1)
        h = h0 * (1 - (q / qmax) ** 2)
        p = "" if power is None else "{:.2f}".format(power * (0.5 + q / qmax)).replace(".", ",")
        rows.append("TEST;{};{};100;{};{};{}".format(name, impeller, "{:.3f}".format(h).replace(".", ","),
                                                   "{:.3f}".format(q).replace(".", ","), p))
    return rows


HEADER = "costruttore;modello;girante;dn_mandata_mm;prevalenza_m;portata_l_s;potenza_kw"


def test_reads_italian_csv_with_decimal_comma():
    text = "\n".join([HEADER] + parabola("P1", 10.0, 20.0, power=2.0) + parabola("P2", 15.0, 50.0))
    models, warnings = pump_catalog.read_catalog_text(text)
    assert [m.label for m in models] == ["TEST P1 (girante A)", "TEST P2 (girante A)"]
    p1 = models[0]
    # PUMP3: head increasing, flow decreasing.
    heads = [h for h, _q in p1.points]
    flows = [q for _h, q in p1.points]
    assert heads == sorted(heads) and flows == sorted(flows, reverse=True)
    assert p1.flow_at(10.0) == pytest.approx(0.0)
    assert p1.flow_at(0.0) == pytest.approx(20.0)
    assert p1.flow_at(7.5) == pytest.approx(10.0, rel=0.05)
    assert p1.flow_at(11.0) == 0.0
    assert p1.power_at(10.0) == pytest.approx(2.0, rel=0.05)
    assert p1.dn_mm == 100
    assert not warnings


def test_english_headers_m3h_and_comma_separator():
    text = "manufacturer,model,impeller,head_m,flow_m3_h\nX,M1,,8,0\nX,M1,,6,36\nX,M1,,0,72\n"
    models, _w = pump_catalog.read_catalog_text(text)
    assert models[0].flow_at(6.0) == pytest.approx(10.0)
    assert models[0].max_flow == pytest.approx(20.0)


def test_hump_and_bad_rows_are_reported():
    text = "\n".join([HEADER, "T;H;A;;9;0;", "T;H;A;;10;5;", "T;H;A;;8;10;", "T;H;A;;8,5;12;", "T;H;A;;0;20;",
                      "T;H;A;;abc;3;", "T;ONE;A;;5;1;"])
    models, warnings = pump_catalog.read_catalog_text(text)
    assert [m.model for m in models] == ["H"]
    assert models[0].points == [(0.0, 20.0), (8.0, 10.0), (10.0, 5.0)]
    joined = " ".join(warnings)
    assert "unstable branch" in joined and "Line 7" in joined and "ONE" in joined and "falling head" not in joined


def test_missing_columns_are_an_error():
    with pytest.raises(pump_catalog.CatalogError, match="prevalenza_m"):
        pump_catalog.read_catalog_text("modello;portata_l_s\nA;1\n")


def test_candidates_smallest_first():
    models, _w = pump_catalog.read_catalog_text("\n".join(
        [HEADER] + parabola("BIG", 20.0, 80.0) + parabola("SMALL", 10.0, 20.0) + parabola("MID", 15.0, 40.0)))
    order = pump_catalog.candidates(models, 15.0, 5.0)
    assert [models[i].model for i in order] == ["MID", "BIG"]
    assert pump_catalog.candidates(models, 200.0, 5.0) == []


def test_example_catalogue_is_valid():
    models, warnings = pump_catalog.read_catalog(EXAMPLE)
    assert len(models) == 5 and not warnings


def pump3_model(tmp_path, name, curve):
    """Branch N1-N2 -> wet well N3 (2 m deeper) -> PUMP3 pump P1 -> N4 -> N5."""
    nodes, conduits, subs, basin = branch_network(0.6)
    nodes["N3"]["quota_fondo"] -= 2.0
    nodes["N3"]["max_depth"] += 2.0
    # The pump lifts the water: N4 above the wet well.
    nodes["N4"]["quota_fondo"] += 2.0
    nodes["N4"]["quota_terr"] += 2.0
    for c in conduits:
        if c["cond_id"] == "C2":
            c["out_offset"] = 2.0
    pump = dict(pump_id="P1", from_node="N3", to_node="N4", curve="PC1", curve_type="PUMP3",
                curve_points=curve, startup=1.0, shutoff=0.3, status="ON", replace_link="C3", rules=[])
    storage = dict(node_id="N3", curve_name="WW", curve=[(0.0, 12.0), (4.5, 12.0)])
    text = FakeDialog().build_inp(nodes, conduits, subs, basin, "N5", storage_defs=[storage], pump_defs=[pump])
    inp, rpt, _out, error = run_swmm(text, tmp_path, name)
    assert error is None, error
    return inp, rpt


def catalogue():
    rows = [HEADER]
    for name, h0, qmax in (("C020", 8.0, 30.0), ("C060", 9.0, 90.0), ("C120", 10.0, 180.0),
                           ("C250", 12.0, 380.0), ("C500", 14.0, 760.0)):
        rows += parabola(name, h0, qmax, power=qmax / 10.0)
    return pump_catalog.read_catalog_text("\n".join(rows))[0]


def test_optimizer_picks_the_smallest_catalogue_pump(tmp_path):
    # User's PUMP3 curve: 40 L/s at low head, too small for the catchment.
    inp, rpt = pump3_model(tmp_path, "p3", [(0.0, 40.0), (4.0, 35.0), (8.0, 0.0)])
    models = catalogue()
    settings = optimizer.OptimizerSettings(pump_catalog=tuple(models))
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    info = result.pumps["P1"]
    assert result.feasible
    assert info["catalog_model"], info["catalog_search"]
    search = info["catalog_search"]
    q_req, head = search["duty_flow_lps"], search["duty_head_m"]
    chosen = next(m for m in models if m.label == info["catalog_model"])
    assert chosen.flow_at(head) >= q_req * (1 - pump_catalog.FLOW_TOLERANCE)
    # Every smaller model either cannot reach the duty point or was simulated and refused.
    tried = {t["model"]: t for t in search["tried"]}
    for model in models:
        if model.flow_at(head) < chosen.flow_at(head) and model.flow_at(head) >= q_req * (1 - pump_catalog.FLOW_TOLERANCE):
            assert not tried[model.label]["ok"]
    # The delivered INP pumps with the catalogue curve (PUMP3, head - flow).
    doc = optimizer.InpDocument.read(result.best_inp)
    pumps = [t for _i, t, _c in doc.rows("PUMPS")]
    assert all(t[3] == "CAT_P1" for t in pumps if t[0].startswith("P1"))
    rows = [t for _i, t, _c in doc.rows("CURVES") if t[0] == "CAT_P1"]
    assert rows[0][1] == "PUMP3"
    assert [float(t[-1]) for t in rows] == pytest.approx([q for _h, q in chosen.points], abs=1e-3)
    assert info["catalog_power_kw"] is not None
    # The final report is a run of the delivered INP's design.
    assert optimizer.hydraulic_metrics(result.best_rpt, settings)["feasible"]


def test_no_catalogue_keeps_the_scaled_curve(tmp_path):
    inp, rpt = pump3_model(tmp_path, "p3b", [(0.0, 40.0), (4.0, 35.0), (8.0, 0.0)])
    tiny = pump_catalog.read_catalog_text("\n".join([HEADER] + parabola("TINY", 3.0, 5.0)))[0]
    settings = optimizer.OptimizerSettings(pump_catalog=tuple(tiny), optimize_conduits=False)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    info = result.pumps["P1"]
    assert info["catalog_model"] is None
    assert "no catalogue model delivers" in info["catalog_search"]["note"]
    assert info["factor"] > 1.0


def test_non_pump3_curves_are_left_scaled(tmp_path):
    from test_optimizer import pump_model

    inp, rpt = pump_model(tmp_path, "p4", 40.0, 1.0)
    settings = optimizer.OptimizerSettings(pump_catalog=tuple(catalogue()), optimize_conduits=False)
    result = optimizer.optimize(inp, rpt, str(tmp_path / "opt"), settings, _run)
    assert result.pumps["P1"]["catalog_model"] is None
    assert "not PUMP3" in result.pumps["P1"]["catalog_search"]["note"]


def test_dialogs_pass_the_catalogue_to_the_sizing(tmp_path):
    from conftest import plugin

    path = tmp_path / "cat.csv"
    path.write_text("\n".join([HEADER] + parabola("P1", 10.0, 20.0)), encoding="utf-8")
    dialog = plugin.SWMMOptimizationDialog(str(tmp_path), None, "pumps")
    dialog.pump_catalog_row.chk.setChecked(False)
    assert dialog.settings().pump_catalog == ()
    dialog.pump_catalog_row.chk.setChecked(True)
    dialog.pump_catalog_row.txt.setText(str(tmp_path / "missing.csv"))
    with pytest.raises(ValueError, match="Pump catalogue"):
        dialog.settings()
    dialog.pump_catalog_row.txt.setText(str(path))
    models = dialog.settings().pump_catalog
    assert [m.model for m in models] == ["P1"]
    # Remembered for the next window (and the coordinated sizing).
    assert plugin.pump_catalog_choice() == (True, str(path))
    assert plugin.sizing_pump_catalog(*plugin.pump_catalog_choice())[0].model == "P1"
    assert plugin.sizing_pump_catalog(False, str(path)) == ()
    plugin.save_pump_catalog_choice(False, "")


def test_pump_editor_takes_a_catalogue_curve(tmp_path):
    from conftest import plugin
    from qgis.PyQt.QtWidgets import QComboBox, QLabel, QLineEdit, QTableWidget

    D = plugin.SewerSWMMBuilderDialog

    class Editor:
        pump_curve_active_columns = D.pump_curve_active_columns
        update_pump_curve_editor = D.update_pump_curve_editor
        add_pump_curve_row = D.add_pump_curve_row
        _read_pump_curve_points = D._read_pump_curve_points
        fill_pump_curve_from_model = D.fill_pump_curve_from_model

        def __init__(self):
            self.cmb_pump_curve_type = QComboBox()
            self.cmb_pump_curve_type.addItems(["PUMP3", "PUMP1", "PUMP2", "PUMP4"])
            self.cmb_pump_curve_type.setCurrentText("PUMP4")
            self.txt_pump_curve_name = QLineEdit("OLD")
            self.tbl_pump_curve = QTableWidget(0, 4)
            self.lbl_pump_curve_note = QLabel()
            self.logged = []

        def log_msg(self, text):
            self.logged.append(text)

    editor = Editor()
    editor.add_pump_curve_row(0.0, 1.0)
    model = pump_catalog.read_catalog_text("\n".join([HEADER] + parabola("NP 3085", 10.0, 20.0, impeller="462")))[0][0]
    editor.fill_pump_curve_from_model(model)
    assert editor.cmb_pump_curve_type.currentText() == "PUMP3"
    assert editor.txt_pump_curve_name.text() == "CAT_NP_3085_462"
    points, _x, _y = editor._read_pump_curve_points()
    flat = [v for point in points for v in point]
    assert flat == pytest.approx([v for point in model.points for v in point], abs=2e-3)

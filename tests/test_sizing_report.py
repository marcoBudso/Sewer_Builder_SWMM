"""PDF reports of the sizings, built from manifests archived by real runs
(weir, storage verification, pump and conduit optimization, coordinated)."""
import shutil
from pathlib import Path

import pytest

from SWMM_Sewer_Builder import sizing_report as sr

DATA = Path(__file__).parent / "data" / "sizing_reports"
CASES = [
    ("weir", "weir_sizing.json", "Overflow weir sizing", "Dimensionamento dello sfioro"),
    ("storage", "verification.json", "Storage sizing", "Dimensionamento dell'invaso"),
    ("optimization", "optimization_pumps.json", "Pump station sizing", "Dimensionamento dei sollevamenti"),
    ("optimization", "optimization_conduits.json", "Conduit and pump sizing", "Dimensionamento di condotte e pompe"),
    ("coordinated", "coordinated_sizing.json", "Coordinated sizing", "Dimensionamento coordinato"),
    ("coordinated", "coordinated_conduits.json", "Coordinated sizing", "Dimensionamento coordinato"),
]


def _folder(tmp_path, kind, name):
    folder = tmp_path / kind
    folder.mkdir()
    shutil.copy(DATA / name, folder / sr.MANIFESTS[kind])
    return folder


@pytest.mark.parametrize("kind,name,title_en,title_it", CASES)
def test_report_in_both_languages(tmp_path, kind, name, title_en, title_it):
    folder = _folder(tmp_path, kind, name)
    assert sr.detect_kind(folder) == kind
    _kind, record = sr.load_record(folder)
    for lang, title in (("en", title_en), ("it", title_it)):
        report = sr.BUILDERS[kind](record, str(folder), lang)
        assert report.title.startswith(title)
        html = report.html(700)
        assert "@W" not in html
        path = Path(sr.export_report(folder, tmp_path / f"{kind}_{lang}.pdf", lang))
        data = path.read_bytes()
        assert data.startswith(b"%PDF") and len(data) > 20000
        assert b"/Type /Page" in data or b"/Type/Page" in data


def test_charts_and_italian_text(tmp_path):
    _kind, record = sr.load_record(_folder(tmp_path, "storage", "verification.json"))
    english = sr.build_storage(record, "x", "en")
    italian = sr.build_storage(record, "x", "it")
    assert len(italian.images) == len(english.images) >= 2
    text = italian.html(700)
    assert "Durata critica" in text and "Critical duration" not in text
    # Decimal comma and thousands point in Italian.
    assert italian.n(1234.5, 1) == "1.234,5" and english.n(1234.5, 1) == "1,234.5"
    assert italian.dur(15) == "0,25" and english.dur(15) == "0.25"


def test_warnings_are_translated():
    report = sr.Report("it")
    text = report.warning("Storage N4 reaches 101.49 m, above the crest of weir W1 (99.82 m): "
                          "the storage pushes water back to the weir.")
    assert text.startswith("L&#x27;invaso N4 arriva a quota 101,49 m")
    # Unknown text is kept as it is.
    assert report.warning("Something new.") == "Something new."
    assert sr.Report("en").warning("Storage N4 floods 2.0 m³.") == "Storage N4 floods 2.0 m³."


def test_default_file_names():
    record = {"name": "Vasca N4 · prova"}
    assert sr.default_file_name("storage", record, "it") == "report_dimensionamento_invaso_Vasca_N4_prova.pdf"
    assert sr.default_file_name("weir", {}, "en") == "report_weir_sizing.pdf"


def test_missing_manifest_is_refused(tmp_path):
    with pytest.raises(ValueError):
        sr.load_record(tmp_path)


def test_coordinated_report_with_conduits(tmp_path):
    _kind, record = sr.load_record(_folder(tmp_path, "coordinated", "coordinated_conduits.json"))
    italian = sr.build_coordinated(record, "x", "it").html(700)
    english = sr.build_coordinated(record, "x", "en").html(700)
    assert "Diametri delle condotte" in italian and "Condotte della rete" in italian
    assert "Conduit diameters" in english and "written into the conduit layer" in english
    for row in record["conduits"]:
        assert row["id"] in english


def test_conduit_warnings_are_translated():
    report = sr.Report("it")
    assert report.warning("Conduits above the 80 % filling limit with the Chicago storm: C1, C2.") == \
        "Condotte oltre il riempimento limite del 80 % con la pioggia Chicago: C1, C2."
    assert report.warning("Conduits already at the largest diameter of the catalogue (2.50 m): C9.").startswith(
        "Condotte già al diametro più grande del catalogo (2,50 m)")


def test_pump_report_has_level_and_flow_charts(tmp_path):
    from conftest import D
    from swmm.toolkit import solver
    from test_optimizer import pump_model
    from SWMM_Sewer_Builder import optimizer

    inp, rpt = pump_model(tmp_path, "start", 40.0, 1.0)
    settings = optimizer.OptimizerSettings(optimize_conduits=False, max_starts_per_hour=10, max_simulations=6)
    opt = tmp_path / "opt"
    result = optimizer.optimize(inp, rpt, str(opt), settings, solver.swmm_run)
    final_rpt, final_out = str(opt / "modello_swmm_ottimizzato.rpt"), str(opt / "modello_swmm_ottimizzato.out")
    solver.swmm_run(result.best_inp, final_rpt, final_out)
    ids = {t[0] for _i, t, _c in optimizer.InpDocument.read(inp).rows("CONDUITS") if t}
    initial = optimizer.hydraulic_metrics(rpt, settings, ids)

    class Log:
        log_msg = staticmethod(print)

    assert D._write_optimization_manifest(Log(), str(opt), "pumps", inp, rpt, result, settings, initial,
                                          final_rpt, ids)
    _kind, record = sr.load_record(opt)
    italian = sr.build_optimization(record, str(opt), "it")
    text = italian.html(700)
    assert "Sollevamento P1: pozzo N3" in text and "Livello nel pozzo N3" in text
    # Level and flow of the station, plus the search history.
    assert len(italian.images) == 3


def test_pump_wet_well_is_verified_not_sized(tmp_path):
    _kind, record = sr.load_record(_folder(tmp_path, "storage", "verification.json"))
    name = next(iter(record["runs"][0]["storages"]))
    record["pump_wet_wells"] = [name]
    text = sr.build_storage(record, "x", "it").html(700)
    assert "Pozzo di sollevamento {}".format(name) in text and "solo verificato" in text
    assert "<td>Volume richiesto</td>" not in text

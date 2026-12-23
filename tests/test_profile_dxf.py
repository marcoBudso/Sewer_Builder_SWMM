"""DXF longitudinal profile sheet (profile_dxf.py)."""

import pytest

from SWMM_Sewer_Builder.profile_dxf import (
    ProfileDxfOptions, build_profile_dxf, profile_from_rows, write_profile_dxf,
)


def _rows():
    # N1 -> N2 -> N3(drop 0.80 m, duplicated row) -> N4
    return [
        dict(node_id="N1", pk=0.0, Distance=0.0, ground_elevation=106.0, invert_elevation=104.0,
             pendenza=0.0, D=0.4, materiale="PVC SN8", salto_fondo=0.0),
        dict(node_id="N2", pk=40.0, Distance=40.0, ground_elevation=105.5, invert_elevation=103.8,
             pendenza=0.005, D=0.4, materiale="PVC SN8", salto_fondo=0.0),
        dict(node_id="N3", pk=80.0, Distance=40.0, ground_elevation=105.0, invert_elevation=103.6,
             pendenza=0.005, D=0.4, materiale="PVC SN8", salto_fondo=0.0),
        dict(node_id="N3", pk=80.0, Distance=0.0, ground_elevation=105.0, invert_elevation=102.8,
             pendenza=0.005, D=0.5, materiale="PVC SN8", salto_fondo=0.8),
        dict(node_id="N4", pk=130.0, Distance=50.0, ground_elevation=104.0, invert_elevation=102.55,
             pendenza=0.005, D=0.5, materiale="PVC SN8", salto_fondo=0.0),
    ]


def _pairs(text):
    lines = text.splitlines()
    assert len(lines) % 2 == 0
    return [(int(lines[i]), lines[i + 1]) for i in range(0, len(lines), 2)]


def _entities(text):
    """Entities of the ENTITIES section as lists of (code, value)."""
    pairs = _pairs(text)
    start = next(i for i, (c, v) in enumerate(pairs) if c == 2 and v == "ENTITIES")
    out, cur = [], None
    for code, value in pairs[start + 1:]:
        if code == 0:
            if cur:
                out.append(cur)
            if value == "ENDSEC":
                break
            cur = [(code, value)]
        else:
            cur.append((code, value))
    return out


def _get(ent, code):
    return next((v for c, v in ent if c == code), None)


def test_rows_merge_invert_drops():
    nodes, segments = profile_from_rows(_rows())
    assert [n.name for n in nodes] == ["N1", "N2", "N3", "N4"]
    n3 = nodes[2]
    assert n3.has_drop
    assert n3.z_in == pytest.approx(103.6) and n3.z_out == pytest.approx(102.8)
    assert len(segments) == 3
    last = segments[-1]
    assert last.z_up == pytest.approx(102.8) and last.z_dn == pytest.approx(102.55)
    assert last.slope == pytest.approx(0.005)
    assert last.diameter == pytest.approx(0.5)


def test_salto_on_row_without_duplicate_lowers_pipe_start():
    rows = _rows()[:3]
    rows[2]["salto_fondo"] = 0.30
    rows[2]["invert_elevation"] = 103.3
    nodes, segments = profile_from_rows(rows)
    assert segments[1].z_up == pytest.approx(103.5)
    assert nodes[1].z_in == pytest.approx(103.8) and nodes[1].z_out == pytest.approx(103.5)


def test_sheet_content_and_units(tmp_path):
    opts = ProfileDxfOptions(scale_h=1000, scale_v=100, profile_name="Collettore A",
                             title={"COMMITTENTE": "Comune di Prova", "TAVOLA": "P.03"})
    text = build_profile_dxf(_rows(), opts)
    assert "AC1009" in text
    ents = _entities(text)
    texts = [_get(e, 1) for e in ents if e[0][1] == "TEXT"]
    for value in ("POZZETTI", "QUOTE SCORRIMENTO", "103.60", "102.80", "0.80",
                  "i = 0.50 %", "DN 500 PVC SN8", "130.00", "PROFILO LONGITUDINALE - COLLETTORE A"):
        assert any(value in (t or "") for t in texts), value
    # Title block inserted with its attributes.
    attribs = {_get(e, 2): _get(e, 1) for e in ents if e[0][1] == "ATTRIB"}
    assert attribs["COMMITTENTE"] == "Comune di Prova"
    assert attribs["TAVOLA"] == "P.03"
    assert attribs["SCALA"] == "L 1:1000 - H 1:100"
    assert "SB_CARTIGLIO" in text
    # Drawing units: x = chainage in metres; the datum line is at y = datum
    # and elevations are exaggerated sh/sv = 10 times.
    ground = next(e for e in ents if e[0][1] == "POLYLINE" and _get(e, 8) == "SB-PROFILO-TERRENO")
    idx = ents.index(ground)
    verts = [e for e in ents[idx + 1: idx + 6] if e[0][1] == "VERTEX"]
    x1, y1 = float(_get(verts[0], 10)), float(_get(verts[0], 20))
    x2, y2 = float(_get(verts[1], 10)), float(_get(verts[1], 20))
    assert x1 == pytest.approx(0.0) and x2 == pytest.approx(40.0)
    datum = 101.0  # floor(min invert 102.55 - 1)
    assert y1 == pytest.approx(datum + (106.0 - datum) * 10.0)
    assert y2 - y1 == pytest.approx(-5.0)
    path = write_profile_dxf(str(tmp_path / "p.dxf"), _rows(), opts)
    raw = open(path, "rb").read()
    assert b"\r\n" in raw and raw.rstrip().endswith(b"EOF")


def test_profile_without_title_block_and_missing_values():
    rows = _rows()
    rows[1]["invert_elevation"] = None
    rows[1]["ground_elevation"] = None
    text = build_profile_dxf(rows, ProfileDxfOptions(title_block=False, datum=95.0, slope_unit="‰"))
    assert "SB_CARTIGLIO" not in text
    assert "95.00" in text
    with pytest.raises(ValueError):
        build_profile_dxf(rows[:1])


def test_ezdxf_reads_the_sheet_when_available(tmp_path):
    ezdxf = pytest.importorskip("ezdxf")
    path = write_profile_dxf(str(tmp_path / "p.dxf"), _rows(), ProfileDxfOptions())
    doc = ezdxf.readfile(path)
    assert not doc.audit().has_errors
    assert "SB-FINCATURA" in doc.layers
    insert = next(e for e in doc.modelspace() if e.dxftype() == "INSERT")
    assert insert.get_attrib_text("ELABORATO_1") == "PROFILO LONGITUDINALE"


def test_profile_editor_writes_sheet_with_saved_settings(tmp_path):
    from qgis.PyQt.QtCore import QCoreApplication, QSettings

    from SWMM_Sewer_Builder import plugin
    from SWMM_Sewer_Builder.profile_dxf_dialog import (
        ProfileDxfDialog, load_profile_dxf_options, save_profile_dxf_options,
    )

    old_names = (QCoreApplication.organizationName(), QCoreApplication.applicationName())
    QCoreApplication.setOrganizationName("SewerBuilderTests")
    QCoreApplication.setApplicationName("profile_dxf")
    QSettings().clear()
    opts = load_profile_dxf_options("Collettore B")
    assert opts.scale_h == 1000 and opts.scale_v == 100 and opts.datum is None
    dlg = ProfileDxfDialog(opts)
    dlg.cmb_h.setCurrentText("500")
    dlg.chk_auto_datum.setChecked(False)
    dlg.spn_datum.setValue(98.5)
    dlg.title_edits["COMMITTENTE"].setText("Comune di Prova")
    save_profile_dxf_options(dlg.options())
    again = load_profile_dxf_options("Collettore B")
    assert again.scale_h == 500 and again.datum == pytest.approx(98.5)
    assert again.title["COMMITTENTE"] == "Comune di Prova"

    P = plugin.ProfileEditorDialog

    class Fake:
        rows = _rows()
        _profile_dxf_name = P._profile_dxf_name

    path = str(tmp_path / "manhole_calculated_B_profilo.dxf")
    P._write_simple_dxf(Fake(), path)
    text = open(path, encoding="cp1252").read()
    assert "PROFILO LONGITUDINALE - COLLETTORE B" in text
    assert "Comune di Prova" in text and "L 1:500 - H 1:100" in text
    assert "manhole_calculated_B_profilo.dxf" in text
    QSettings().clear()
    QCoreApplication.setOrganizationName(old_names[0])
    QCoreApplication.setApplicationName(old_names[1])

"""Conduit velocity checks: minimum self-cleaning and maximum velocity."""

import pytest

from conftest import FakeDialog
from SWMM_Sewer_Builder import coordinated, optimizer, sizing_report as sr, velocity_checks as vc
from test_optimizer import _model, y_network


@pytest.fixture(scope="module")
def y_model(tmp_path_factory):
    folder = tmp_path_factory.mktemp("velocity")
    nodes, conduits, subs, basin = y_network(0.4)
    return _model(folder, "y", nodes, conduits, subs, basin, outfall="OUT")


def test_velocities_read_from_the_report(y_model):
    _inp, rpt = y_model
    speeds = vc.conduit_velocities(rpt)
    assert set(speeds) == {"CA1", "CA2", "CB1", "CB2", "CJ", "CK"}
    assert all(0.0 < v < 10.0 for v in speeds.values())
    # Same values the results layer shows (vmax_ms).
    links, _nodes = FakeDialog().parse_swmm_rpt_results(rpt)
    for conduit, speed in speeds.items():
        assert speed == pytest.approx(links[conduit]["vmax_ms"])


def test_limits_split_slow_and_fast(y_model):
    _inp, rpt = y_model
    speeds = vc.conduit_velocities(rpt)
    lowest, highest = min(speeds.values()), max(speeds.values())
    middle = lowest + (highest - lowest) * 0.37
    check = vc.check_velocities(speeds, middle, middle)
    assert set(check["slow"]) | set(check["fast"]) == {c for c, v in speeds.items() if v != middle}
    assert check["slow"] and check["fast"]
    assert all(v < middle for v in check["slow"].values())
    assert all(v > middle for v in check["fast"].values())
    # 0 = limit not checked.
    off = vc.check_velocities(speeds, 0, 0)
    assert not off["slow"] and not off["fast"]
    assert vc.velocity_warnings(off) == []
    warnings = vc.velocity_warnings(check, "the Chicago storm")
    assert warnings[0].startswith("Conduits below the {:g} m/s self-cleaning velocity with the Chicago storm".format(
        middle))
    assert vc.status(lowest, middle, middle) == "low" and vc.status(highest, middle, middle) == "high"
    assert vc.status(None) is None and vc.status(1.0) == "ok"


def test_metrics_report_velocity_without_changing_the_score(y_model):
    _inp, rpt = y_model
    normal = optimizer.hydraulic_metrics(rpt, optimizer.OptimizerSettings())
    strict = optimizer.hydraulic_metrics(rpt, optimizer.OptimizerSettings(min_velocity_ms=9.0, max_velocity_ms=9.5))
    assert strict["slow_links"] == sorted(vc.conduit_velocities(rpt))
    assert strict["score"] == normal["score"] and strict["feasible"] == normal["feasible"]


def test_us_units_are_converted(tmp_path):
    rpt = tmp_path / "us.rpt"
    rpt.write_text(
        "  Flow Units ............... CFS\n\n"
        "  ***********************\n  Link Flow Summary\n  ***********************\n\n"
        "  -----------------------------------------------------------------------------\n"
        "                                 Maximum  Time of Max   Maximum    Max/    Max/\n"
        "                                  |Flow|   Occurrence   |Veloc|    Full    Full\n"
        "  Link                 Type          CFS  days hr:min    ft/sec    Flow   Depth\n"
        "  -----------------------------------------------------------------------------\n"
        "  C1                   CONDUIT      1.00     0  00:45     10.00    0.50    0.60\n"
        "  P1                   PUMP         0.50     0  00:40                0.80\n\n")
    assert vc.conduit_velocities(str(rpt)) == {"C1": pytest.approx(3.048)}


def test_warnings_in_italian():
    report = sr.Report("it")
    text = report.warning("Conduits above the 4 m/s maximum velocity with the Chicago storm: C1 (4.52 m/s).")
    assert text == "Condotte oltre la velocità massima di 4 m/s con la pioggia Chicago: C1 (4,52 m/s)."
    text = report.warning("Conduits below the 0.5 m/s self-cleaning velocity with the design storm: "
                          "C2 (0.31 m/s), C3 (0.12 m/s).")
    assert text.startswith("Condotte sotto la velocità di autopulizia di 0,5 m/s con la pioggia di progetto")


def test_report_section(y_model):
    _inp, rpt = y_model
    speeds = vc.conduit_velocities(rpt)
    check = vc.check_velocities(speeds, max(speeds.values()) - 1e-3, 0)
    report = sr.Report("it")
    sr.velocity_section(report, check, "Pioggia Chicago", ["CA1"])
    html = report.html(700)
    assert "Velocità nelle condotte" in html and "sotto il minimo" in html
    assert len(report.images) == 1


def test_coordinated_csv_has_the_velocity(tmp_path):
    record = {"velocity": {"min_ms": 0.5, "max_ms": 4.0},
              "conduits": [{"id": "C1", "length_m": 50.0, "input_m": 0.3, "final_m": 0.4, "changed": True,
                            "v_max_ms": 0.31},
                           {"id": "C2", "length_m": 40.0, "input_m": 0.3, "final_m": 0.3, "changed": False,
                            "v_max_ms": 1.2}]}
    path = coordinated.write_conduits_csv(str(tmp_path / "d.csv"), record)
    lines = open(path, encoding="utf-8").read().splitlines()
    assert lines[0].endswith("v_max_m_s;velocity_check")
    assert lines[1].endswith("0.31;low") and lines[2].endswith("1.20;ok")

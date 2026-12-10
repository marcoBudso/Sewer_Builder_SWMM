"""SWMM simulations in worker processes, in parallel (parallel_runs.py)."""
import os
import re
import pytest
from swmm.toolkit import solver

from SWMM_Sewer_Builder import coordinated as co
from SWMM_Sewer_Builder import optimizer
from SWMM_Sewer_Builder import parallel_runs as pr

from test_coordinated import network, storms

pytestmark = pytest.mark.skipif(pr.find_python() is None, reason="no interpreter with swmm-toolkit")

TIMESTAMPS = re.compile(r"^\s*(Analysis begun on|Analysis ended on|Total elapsed time).*$", re.M)


def _stable(inp, rpt, out):
    optimizer.run_stable(solver.swmm_run, inp, rpt, out)


def _report(path):
    with open(path, encoding="utf-8", errors="ignore") as handle:
        return TIMESTAMPS.sub("", handle.read())


def _models(tmp_path, durations=(60, 240, 720)):
    tmp_path.mkdir(parents=True, exist_ok=True)
    doc, chicago, rect = storms(network(), durations=durations)
    jobs = []
    for index, storm in enumerate([chicago] + rect):
        folder = tmp_path / "{}_D{}".format(index, storm.duration_min)
        folder.mkdir()
        inp = str(folder / "m.inp")
        co.compose(doc, co.initial_state(doc), storm).write(inp)
        jobs.append((inp, inp[:-4] + ".rpt", inp[:-4] + ".out"))
    return jobs


def test_parallel_runs_give_the_same_files(tmp_path):
    serial = _models(tmp_path / "serial")
    parallel = _models(tmp_path / "parallel")
    for job in serial:
        _stable(*job)
    polls = []
    with pr.SwmmPool(workers=3, poll=lambda: polls.append(1)) as pool:
        pool.run_many(parallel)
        assert pool.simulations == len(parallel)
        assert len(pool.workers) == 3
    assert polls  # QGIS is kept alive while the workers run
    for (s_inp, s_rpt, s_out), (p_inp, p_rpt, p_out) in zip(serial, parallel):
        with open(s_out, "rb") as a, open(p_out, "rb") as b:
            assert a.read() == b.read()
        assert _report(s_rpt) == _report(p_rpt)


def test_error_is_reported_and_the_pool_goes_on(tmp_path):
    jobs = _models(tmp_path)
    bad = str(tmp_path / "bad.inp")
    with open(bad, "w") as handle:
        handle.write("[TITLE]\nnot a model\n[JUNCTIONS]\nX 1 2 3 4 5 6 7 8\n")
    with pr.SwmmPool(workers=2) as pool:
        with pytest.raises(pr.SwmmError, match="bad.inp"):
            pool.run_many([jobs[0], (bad, bad[:-4] + ".rpt", bad[:-4] + ".out")])
        pool.run(*jobs[1])
    assert os.path.getsize(jobs[1][2]) > 0


def test_cancel_stops_the_running_simulations(tmp_path):
    jobs = _models(tmp_path, durations=(1440, 2880))
    pool = None

    def poll():
        # Cancel pressed while the simulations are running.
        if pool is not None and any(w.job is not None for w in pool.workers):
            raise InterruptedError("cancelled")

    pool = pr.SwmmPool(workers=2, poll=poll)
    pool._start(2)
    processes = [w.process for w in pool.workers]
    with pytest.raises(InterruptedError):
        pool.run_many(jobs)
    assert not pool.workers
    assert all(p.poll() is not None for p in processes)
    # The next batch starts new workers.
    pool.poll = lambda: None
    pool.run(*jobs[0])
    pool.close()


def test_coordinated_sizing_is_unchanged_with_parallel_runs(tmp_path):
    doc, chicago, rect = storms(network(), durations=(60, 240, 720, 1440))
    params = {"weirs": {"W1": {"q_att_lps": 60.0, "max_head_m": 0.3}}, "max_passes": 5}
    serial = co.Coordinator(doc, str(tmp_path / "serial"), chicago, rect, params, _stable).run()
    with pr.SwmmPool(workers=4) as pool:
        parallel = co.Coordinator(doc, str(tmp_path / "parallel"), chicago, rect, params, pool.run,
                                  run_many=pool.run_many).run()
    for record in (serial, parallel):
        record.pop("files")
    assert parallel == serial


def test_workers_from_the_environment(monkeypatch):
    monkeypatch.setenv(pr.WORKERS_ENV, "0")
    assert pr.default_workers() == 0
    monkeypatch.setenv(pr.WORKERS_ENV, "3")
    assert pr.default_workers() == 3
    monkeypatch.delenv(pr.WORKERS_ENV)
    assert 1 <= pr.default_workers() <= pr.MAX_WORKERS

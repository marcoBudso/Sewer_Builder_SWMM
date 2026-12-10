"""SWMM simulations in separate worker processes, in parallel.

The SWMM engine is a C library with global state: two simulations cannot run
at the same time in one process, and while it runs inside QGIS the whole
interface is frozen.  ``SwmmPool`` starts a few worker processes
(swmm_worker.py, with the Python interpreter of QGIS) that stay alive for the
whole sizing, so

* independent simulations (the rectangular storms of a storage, the final
  verification) run at the same time, one per worker;
* while any simulation runs, QGIS keeps redrawing and the Cancel button of
  the progress window stops the work at once (``poll`` is called about 20
  times a second and may raise InterruptedError);
* every run uses the same ``optimizer.run_stable`` as before, so the INP,
  RPT and OUT files are the same as with the old in-process run.

When no interpreter with swmm-toolkit can be started (or workers are set to
0) the callers fall back to the old in-process run.

The module has no QGIS imports, so it can be tested with plain Python.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "swmm_worker.py")
# Environment variables: the interpreter to use and the number of workers
# (0 = old in-process run).
PYTHON_ENV = "SWMM_SEWER_BUILDER_PYTHON"
WORKERS_ENV = "SWMM_SEWER_BUILDER_WORKERS"
MAX_WORKERS = 8
POLL_S = 0.05
START_TIMEOUT_S = 60.0

_python_cache = {}


def default_workers():
    """Workers to start: one per processor (the QGIS process only waits),
    at most MAX_WORKERS; the environment variable wins."""
    value = os.environ.get(WORKERS_ENV, "").strip()
    if value:
        try:
            return max(0, int(value))
        except ValueError:
            pass
    return max(1, min(MAX_WORKERS, os.cpu_count() or 1))


def _no_window():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def python_candidates():
    """Interpreters that may be the Python of QGIS, best first."""
    names = ["python.exe", "python3.exe"] if os.name == "nt" else [
        "python{}.{}".format(*sys.version_info[:2]), "python3", "python"]
    found = []

    def add(path):
        if path and path not in found and os.path.isfile(path):
            found.append(path)

    add(os.environ.get(PYTHON_ENV))
    for exe in (getattr(sys, "_base_executable", None), sys.executable):
        if exe and os.path.basename(exe).lower().startswith("python"):
            add(exe)
    for root in (sys.exec_prefix, sys.prefix, getattr(sys, "base_prefix", None), os.environ.get("PYTHONHOME"),
                 os.path.dirname(sys.executable or "")):
        if not root:
            continue
        for name in names:
            add(os.path.join(root, name))
            add(os.path.join(root, "bin", name))
    for name in names:
        add(shutil.which(name))
    return found


def _probe(exe):
    """(major, minor, swmm-toolkit version) of ``exe``, or None."""
    code = ("import sys, json; from swmm.toolkit import solver; import swmm.toolkit as t; "
            "print(json.dumps([sys.version_info[0], sys.version_info[1], getattr(t, '__version__', '')]))")
    try:
        done = subprocess.run([exe, "-c", code], capture_output=True, text=True, timeout=60,
                              creationflags=_no_window())
        if done.returncode != 0:
            return None
        return tuple(json.loads(done.stdout.strip().splitlines()[-1]))
    except Exception:
        return None


def _local_toolkit():
    try:
        import swmm.toolkit as toolkit
        from swmm.toolkit import solver  # noqa: F401
    except Exception:
        return None
    return getattr(toolkit, "__version__", "")


def find_python():
    """An interpreter that runs the same Python and swmm-toolkit as QGIS
    (so results do not change), or None."""
    if "python" in _python_cache:
        return _python_cache["python"]
    local = _local_toolkit()
    chosen = None
    for exe in python_candidates():
        probe = _probe(exe)
        if not probe:
            continue
        same_python = tuple(probe[:2]) == tuple(sys.version_info[:2])
        same_engine = local is None or probe[2] == local
        if same_python and same_engine:
            chosen = exe
            break
    _python_cache["python"] = chosen
    return chosen


def simulated_seconds(inp):
    """Simulated time of a model (START/END in [OPTIONS]), used to start the
    longest runs first; 0 when it cannot be read."""
    import datetime
    import re

    try:
        with open(inp, "r", encoding="utf-8", errors="ignore") as handle:
            text = handle.read(200000)
        values = {}
        for key in ("START_DATE", "START_TIME", "END_DATE", "END_TIME"):
            match = re.search(r"^\s*{}\s+(\S+)".format(key), text, re.M | re.I)
            values[key] = match.group(1) if match else None

        def moment(date, clock):
            day = datetime.datetime.strptime(date, "%m/%d/%Y")
            parts = [int(float(x)) for x in (clock or "0:0:0").split(":")] + [0, 0]
            return day + datetime.timedelta(hours=parts[0], minutes=parts[1], seconds=parts[2])

        start = moment(values["START_DATE"], values["START_TIME"])
        end = moment(values["END_DATE"], values["END_TIME"])
        return max(0.0, (end - start).total_seconds())
    except Exception:
        return 0.0


class SwmmError(Exception):
    pass


class _Worker:
    def __init__(self, python, answers):
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        self.process = subprocess.Popen(
            [python, "-u", WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1, env=env, creationflags=_no_window())
        self.job = None
        self.ready = False
        self.thread = threading.Thread(target=self._read, args=(answers,), daemon=True)
        self.thread.start()

    def _read(self, answers):
        try:
            for line in self.process.stdout:
                line = line.strip()
                if line:
                    try:
                        answers.put((self, json.loads(line)))
                    except ValueError:
                        pass
        except Exception:
            pass
        answers.put((self, None))  # end of output: the process stopped

    def send(self, job):
        self.job = job
        self.process.stdin.write(json.dumps(job) + "\n")
        self.process.stdin.flush()

    def stop(self, kill=False):
        try:
            if kill:
                self.process.kill()
            else:
                self.process.stdin.write("\n")
                self.process.stdin.flush()
                self.process.stdin.close()
        except Exception:
            pass

    def wait(self, timeout=5.0):
        try:
            self.process.wait(timeout=timeout)
        except Exception:
            self.process.kill()
            self.process.wait()
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except Exception:
                pass


class SwmmPool:
    """Worker processes that run SWMM simulations (see the module docstring).

    poll(): called while waiting, may raise InterruptedError to cancel.
    log(text): receives the lines of ``run_stable`` (repeated unstable runs).
    """

    def __init__(self, workers=None, python=None, poll=None, log=None):
        self.size = default_workers() if workers is None else max(1, int(workers))
        self.python = python or find_python()
        if not self.python:
            raise SwmmError("no Python interpreter with swmm-toolkit found for the SWMM workers")
        self.poll = poll or (lambda: None)
        self.log = log or (lambda text: None)
        self.answers = queue.Queue()
        self.workers = []
        self.simulations = 0
        self._next_id = 0

    # ------------------------------------------------------------ helpers --
    def _start(self, count):
        while len(self.workers) < min(count, self.size):
            self.workers.append(_Worker(self.python, self.answers))
        deadline = time.monotonic() + START_TIMEOUT_S
        while not all(w.ready for w in self.workers):
            worker, answer = self._next_answer(deadline)
            if answer is None:
                self._drop(worker)
                raise SwmmError("a SWMM worker process stopped while starting")
            if answer.get("ready"):
                worker.ready = True

    def _next_answer(self, deadline=None):
        while True:
            self.poll()
            try:
                return self.answers.get(timeout=POLL_S)
            except queue.Empty:
                if deadline is not None and time.monotonic() > deadline:
                    raise SwmmError("the SWMM worker processes did not start")

    def _drop(self, worker):
        worker.stop(kill=True)
        if worker in self.workers:
            self.workers.remove(worker)

    # ---------------------------------------------------------------- API --
    def run(self, inp, rpt, out):
        """Run one simulation (QGIS stays responsive while it runs)."""
        self.run_many([(inp, rpt, out)])

    def run_many(self, jobs):
        """Run (inp, rpt, out) simulations, up to ``size`` at a time; return
        when all are done.  The log lines come in the order of ``jobs``; the
        first error stops the batch."""
        jobs = [tuple(job) for job in jobs]
        if not jobs:
            return
        try:
            self._start(len(jobs))
            pending = list(enumerate(jobs))
            if len(jobs) > len(self.workers):
                # Longest simulations first: the batch ends sooner (the
                # results and log lines keep the order of ``jobs``).
                pending.sort(key=lambda item: -simulated_seconds(item[1][0]))
            logs, errors, busy = {}, {}, {}
            idle = [w for w in self.workers if w.job is None]
            while pending or busy:
                while pending and idle:
                    index, (inp, rpt, out) = pending.pop(0)
                    worker = idle.pop(0)
                    self._next_id += 1
                    worker.send({"id": self._next_id, "inp": str(inp), "rpt": str(rpt), "out": str(out)})
                    busy[worker] = index
                worker, answer = self._next_answer()
                if worker not in busy:
                    continue
                index = busy.pop(worker)
                worker.job = None
                if answer is None:
                    self._drop(worker)
                    errors[index] = "the SWMM worker process stopped (engine crash?)"
                    if not self.workers and (pending or busy):
                        break
                    continue
                logs[index] = answer.get("log") or []
                if not answer.get("ok"):
                    errors[index] = answer.get("error") or "unknown error"
                    pending = []  # stop launching; wait for the running ones
                idle.append(worker)
            self.simulations += len(logs)
            for index in sorted(logs):
                for line in logs[index]:
                    self.log(line)
            if errors:
                index = min(errors)
                raise SwmmError("{}: {}".format(jobs[index][0], errors[index]))
            if len(logs) < len(jobs):
                raise SwmmError("the SWMM worker processes stopped")
        except BaseException:
            if any(w.job is not None for w in self.workers) or not self.workers:
                # Cancelled (or failed) while simulations were running: stop
                # them now, new workers are started at the next call.
                self.close(kill=True)
            raise

    def close(self, kill=False):
        for worker in self.workers:
            worker.stop(kill=kill)
        for worker in self.workers:
            worker.wait()
        self.workers = []
        # Answers of stopped workers are of no use any more.
        self.answers = queue.Queue()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close(kill=exc[0] is not None)
        return False

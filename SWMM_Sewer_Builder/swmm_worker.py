"""SWMM worker process of the plugin (see parallel_runs.py).

Started with the Python interpreter of QGIS; it reads one job per line on
stdin (JSON: {"id", "inp", "rpt", "out"}), runs it with the same
``optimizer.run_stable`` used inside QGIS (same engine, same retry of
unstable runs) and answers one JSON line per job on stdout:
{"id", "ok", "log": [lines], "error"}.  An empty line or end of input stops it.

The plugin modules are loaded as a package without its ``__init__`` (which
needs QGIS), so the worker only needs swmm-toolkit.
"""

import importlib
import importlib.machinery
import importlib.util
import json
import os
import sys
import traceback

PACKAGE = "_ssb_worker_pkg"


def _load_optimizer():
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.machinery.ModuleSpec(PACKAGE, None, is_package=True)
    package = importlib.util.module_from_spec(spec)
    package.__path__ = [here]
    sys.modules[PACKAGE] = package
    return importlib.import_module(PACKAGE + ".optimizer")


def main():
    # Keep the protocol channel clean: anything printed by the engine goes
    # to stderr, only the answers go to the real stdout.
    channel = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    from swmm.toolkit import solver

    runner = getattr(solver, "run", None) or getattr(solver, "swmm_run")
    run_stable = _load_optimizer().run_stable
    channel.write(json.dumps({"ready": True, "pid": os.getpid()}) + "\n")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            break
        job = json.loads(line)
        lines = []
        answer = {"id": job.get("id"), "ok": True}
        try:
            run_stable(runner, job["inp"], job["rpt"], job["out"], log=lines.append)
        except Exception as error:  # reported to the plugin, the worker goes on
            answer.update(ok=False, error="{}: {}".format(type(error).__name__, error),
                          trace=traceback.format_exc())
        answer["log"] = lines
        channel.write(json.dumps(answer) + "\n")


if __name__ == "__main__":
    main()

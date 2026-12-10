"""Velocity checks of the conduits (pure Python, no QGIS needed).

Two limits are checked on the maximum velocity SWMM computes in every
conduit (Link Flow Summary, "Maximum |Velocity|"):

* minimum (self-cleaning), default 0.5 m/s: below it sediment settles. With
  the design storm this is a necessary condition only: a conduit that does
  not reach it even at the design peak never cleans itself;
* maximum, default 4 m/s: above it the pipe wall wears (abrasion) and the
  drops and manholes are stressed.

The checks only warn: the velocity depends mostly on the slope, so the
diameter sizing (filling and flooding) does not change because of them. A
conduit too slow needs a steeper slope (or a smaller diameter when the
filling allows it); a conduit too fast needs drops that lower the slope or
a wear-resistant material.
"""

import re

MIN_VELOCITY_MS = 0.5
MAX_VELOCITY_MS = 4.0
# Conduits listed one by one in a warning; the rest are counted.
WARNING_LIST_LIMIT = 15

_FT_TO_M = 0.3048
_US_UNITS = ("CFS", "GPM", "MGD")
_NUMBER = re.compile(r"^[+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?$")


def _flow_units(lines):
    for line in lines[:200]:
        match = re.match(r"\s*Flow Units\s*\.*\s*(\w+)", line, re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return None


def conduit_velocities(rpt_path):
    """{conduit: maximum velocity [m/s]} from the Link Flow Summary of a
    SWMM report. Pumps, orifices and weirs have no velocity and are left out.
    """
    with open(rpt_path, "r", encoding="utf-8", errors="ignore") as handle:
        lines = handle.readlines()
    factor = _FT_TO_M if _flow_units(lines) in _US_UNITS else 1.0
    start = None
    for index, line in enumerate(lines):
        if "link flow summary" in line.lower():
            start = index + 1
            break
    if start is None:
        return {}
    velocities = {}
    separators = 0
    for line in lines[start:]:
        stripped = line.strip()
        if stripped and set(stripped) <= set("- "):
            separators += 1
            continue
        if separators < 2:
            continue  # header block
        if not stripped:
            if velocities:
                break
            continue
        if stripped.startswith("*") or "summary" in stripped.lower():
            break
        parts = stripped.split()
        if len(parts) < 2 or parts[1].upper() != "CONDUIT":
            continue
        values = [float(t) for t in parts[2:] if _NUMBER.match(t)]
        # Maximum |Flow|, day, (hr:min is not numeric), Maximum |Velocity|,
        # Max/Full Flow, Max/Full Depth.
        if len(values) >= 5:
            velocities[parts[0]] = values[2] * factor
    return velocities


def check_velocities(velocities, min_ms=MIN_VELOCITY_MS, max_ms=MAX_VELOCITY_MS, conduit_ids=None):
    """Compare the velocities with the limits.

    Returns {"min_ms", "max_ms", "velocities", "slow", "fast", "lowest",
    "highest"}: ``slow``/``fast`` map the conduits outside the limits to
    their velocity. A limit of 0 (or None) is not checked.
    """
    if conduit_ids is not None:
        wanted = {str(c).casefold() for c in conduit_ids}
        velocities = {k: v for k, v in velocities.items() if str(k).casefold() in wanted}
    min_ms = float(min_ms or 0.0)
    max_ms = float(max_ms or 0.0)
    slow = {k: v for k, v in velocities.items() if min_ms > 0 and v < min_ms - 1e-9}
    fast = {k: v for k, v in velocities.items() if max_ms > 0 and v > max_ms + 1e-9}
    return {
        "min_ms": min_ms, "max_ms": max_ms,
        "velocities": {k: round(v, 3) for k, v in sorted(velocities.items())},
        "slow": {k: round(v, 3) for k, v in sorted(slow.items())},
        "fast": {k: round(v, 3) for k, v in sorted(fast.items())},
        "lowest": min(velocities.values()) if velocities else None,
        "highest": max(velocities.values()) if velocities else None,
    }


def check_report(rpt_path, min_ms=MIN_VELOCITY_MS, max_ms=MAX_VELOCITY_MS, conduit_ids=None):
    """check_velocities() on the conduits of a SWMM report."""
    return check_velocities(conduit_velocities(rpt_path), min_ms, max_ms, conduit_ids)


def status(velocity, min_ms=MIN_VELOCITY_MS, max_ms=MAX_VELOCITY_MS):
    """"low", "high", "ok", or None without a velocity."""
    if velocity is None:
        return None
    if min_ms and velocity < min_ms - 1e-9:
        return "low"
    if max_ms and velocity > max_ms + 1e-9:
        return "high"
    return "ok"


def _listing(values):
    items = sorted(values.items(), key=lambda kv: kv[0])
    shown = ", ".join("{} ({:.2f} m/s)".format(k, v) for k, v in items[:WARNING_LIST_LIMIT])
    more = len(items) - WARNING_LIST_LIMIT
    return shown + (" … (+{})".format(more) if more > 0 else "")


def velocity_warnings(check, storm="the design storm"):
    """Warning texts for the conduits outside the limits (empty when none)."""
    if not check:
        return []
    warnings = []
    if check.get("slow"):
        warnings.append("Conduits below the {:g} m/s self-cleaning velocity with {}: {}.".format(
            check["min_ms"], storm, _listing(check["slow"])))
    if check.get("fast"):
        warnings.append("Conduits above the {:g} m/s maximum velocity with {}: {}.".format(
            check["max_ms"], storm, _listing(check["fast"])))
    return warnings

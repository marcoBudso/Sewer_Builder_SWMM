"""Geometric rules for the generated network (pure Python, no QGIS)."""

# Shortest conduit the plugin creates. SWMM's dynamic-wave routing cannot step
# below 0.5 s, so a wave crosses a shorter conduit faster than one time step
# and the mass balance breaks down (0.1 m gave a -445 % routing continuity
# error, 0.5 m -17 %, 1 m and longer about -0.05 % on the test network).
# 5 m keeps a safety margin for larger pipes and velocities.
MIN_CONDUIT_LENGTH_M = 5.0


def manhole_chainages(line_length, interval, min_length=MIN_CONDUIT_LENGTH_M, eps=1e-7):
    """Chainages of the manholes placed along an alignment.

    A manhole at 0, one every ``interval`` metres and one at the end of the
    alignment. When the last stretch would be shorter than ``min_length`` the
    manhole before it is removed, so the remainder is added to the previous
    stretch (e.g. 500.1 m at 50 m spacing ends ... 400, 500.1 instead of
    ... 450, 500, 500.1).
    """
    line_length = float(line_length)
    interval = float(interval)
    if interval <= 0:
        raise ValueError("The manhole spacing must be greater than zero.")
    distances = [0.0]
    d = interval
    while d < line_length - eps:
        distances.append(float(d))
        d += interval
    if abs(distances[-1] - line_length) <= eps and len(distances) > 1:
        distances[-1] = line_length
    else:
        distances.append(line_length)
    if len(distances) > 2 and distances[-1] - distances[-2] < min_length - eps:
        del distances[-2]
    return distances


def short_conduits(conduits, min_length=MIN_CONDUIT_LENGTH_M):
    """IDs and lengths of the conduits shorter than ``min_length``."""
    out = []
    for c in conduits:
        try:
            length = float(c.get("length"))
        except (TypeError, ValueError):
            continue
        if length < min_length:
            out.append((str(c.get("cond_id")), length))
    return out

"""Quality checks on a SWMM report file (pure Python, no QGIS needed)."""

import re

# Above this absolute continuity error (%) the results are not trustworthy.
# SWMM itself does not stop the run, so the plugin has to warn the user.
CONTINUITY_WARNING_PCT = 5.0

_SECTIONS = (
    ("runoff", "Runoff Quantity Continuity"),
    ("routing", "Flow Routing Continuity"),
)


def continuity_errors(rpt_path):
    """Return {"runoff": pct or None, "routing": pct or None} from an RPT."""
    with open(rpt_path, "r", encoding="utf-8", errors="ignore") as handle:
        text = handle.read()
    result = {}
    for key, title in _SECTIONS:
        result[key] = None
        section = re.search(re.escape(title) + r"\b", text, re.IGNORECASE)
        if not section:
            continue
        match = re.search(
            r"Continuity Error\s*\(%\)\s*\.*\s*([+-]?\d+(?:\.\d+)?)",
            text[section.end():section.end() + 2500],
            re.IGNORECASE,
        )
        if match:
            result[key] = float(match.group(1))
    return result


def report_errors(rpt_path):
    """Return the "ERROR nnn: ..." lines SWMM wrote into the report."""
    with open(rpt_path, "r", encoding="utf-8", errors="ignore") as handle:
        return [line.strip() for line in handle if re.match(r"\s*ERROR\s+\d+", line)]


def continuity_warning(rpt_path, threshold=CONTINUITY_WARNING_PCT):
    """Return a warning text when a continuity error exceeds ``threshold``.

    Returns None when the model balances within the threshold.
    """
    errors = continuity_errors(rpt_path)
    bad = []
    labels = {"runoff": "runoff", "routing": "flow routing"}
    for key, value in errors.items():
        if value is not None and abs(value) > threshold:
            bad.append("{} continuity error {:+.2f} %".format(labels[key], value))
    if not bad:
        return None
    return (
        "SWMM finished, but the results are NOT reliable: "
        + "; ".join(bad)
        + " (limit {:.0f} %). The model is numerically unstable. Check very "
        "short conduits, sudden diameter or slope changes, and reduce the "
        "routing time step before using these results.".format(threshold)
    )

"""Checks on model data before an INP file is written (pure Python)."""

import re

# SWMM splits every INP line on whitespace and treats ";" as a comment, so an
# ID with a space or a semicolon is read as two tokens and the object ends up
# undefined (ERROR 200 / ERROR 209).  A leading double quote is also refused
# because SWMM 5.2 reads quoted tokens specially.
_BAD_ID = re.compile(r'[\s;]|^"')


def invalid_swmm_id(value):
    """Return the reason why ``value`` cannot be a SWMM ID, or None."""
    text = "" if value is None else str(value)
    if not text.strip():
        return "empty ID"
    if _BAD_ID.search(text):
        return "contains spaces, tabs or ';'"
    return None


def validate_model_ids(nodes=None, conduits=None, subcatchments=None, storage=None,
                       orifices=None, weirs=None, pumps=None, outfalls=None):
    """Raise ValueError listing every ID that SWMM would not read correctly.

    Node and link IDs are also checked for duplicates that differ only by
    letter case, because SWMM compares object names case-insensitively.
    """
    problems = []

    def check(kind, ids):
        seen = {}
        for raw in ids:
            text = "" if raw is None else str(raw)
            reason = invalid_swmm_id(text)
            if reason:
                problems.append("{} '{}': {}".format(kind, text, reason))
                continue
            key = text.upper()
            if key in seen and seen[key] != text:
                problems.append("{} '{}' and '{}' differ only by upper/lower case; "
                                "SWMM treats them as the same object".format(kind, seen[key], text))
            seen.setdefault(key, text)

    node_ids = [n.get("node_id", key) if isinstance(n, dict) else key
                for key, n in (nodes or {}).items()]
    node_ids += [d.get("node_id") for d in (outfalls or []) if str(d.get("node_id")) not in set(map(str, node_ids))]
    check("Node", node_ids)
    check("Conduit", [c.get("cond_id") for c in (conduits or [])])
    check("Subcatchment", [s.get("sub_id") for s in (subcatchments or [])])
    check("Storage node", [d.get("node_id") for d in (storage or [])])
    check("Orifice", [d.get("link_id") for d in (orifices or [])])
    check("Weir", [d.get("link_id") for d in (weirs or [])])
    check("Pump", [d.get("pump_id") for d in (pumps or [])])
    if problems:
        shown = problems[:15]
        more = len(problems) - len(shown)
        raise ValueError(
            "Some IDs cannot be written to the SWMM INP file. Rename them in the "
            "layers (no spaces, tabs or ';') and try again:\n- " + "\n- ".join(shown)
            + ("\n- ... and {} more".format(more) if more > 0 else "")
        )

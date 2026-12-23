"""Surface ponding above manholes (SWMM ALLOW_PONDING + junction Aponded).

With ALLOW_PONDING = YES, the water that rises above a junction's rim stays
on top of it as a prism of area Aponded: the surface depth is V / Aponded and
the water flows back into the network as soon as the head in the manhole
drops. Without it (and with Aponded = 0) SWMM counts the overflow as flooding
and the water is lost.

The ponded area of each manhole is chosen in this order:

1. manual: a value in the node layer field ``a_ponded`` [m2];
2. DTM: the part of the manhole's subcatchment whose ground lies at or below
   the rim plus the allowed surface depth (default 0.20 m, about a kerb);
3. roads: the road area of the subcatchment (impervious-surface layers);
4. fraction: a share of the subcatchment area (default 10 %).

Automatic values are never below a minimum area (default 10 m2), so a
manhole on a crest does not get unrealistic surface depths. This module has
no QGIS imports so the rules can be tested alone.
"""

from dataclasses import dataclass

MANUAL_FIELDS = ("a_ponded", "A_PONDED", "ponded_m2", "ponded_area", "Aponded")
SOURCES = ("manual", "dtm", "roads", "fraction", "minimum")


@dataclass
class PondingSettings:
    enabled: bool = False
    depth_m: float = 0.20      # allowed surface depth above the rim (DTM criterion)
    fraction_pct: float = 10.0  # share of the subcatchment when there is no DTM / road data
    min_area_m2: float = 10.0


def dtm_fraction(ground_values, threshold):
    """Share of valid DTM samples at or below threshold, or None without samples."""
    valid = [v for v in ground_values if v is not None and v == v]
    if not valid:
        return None
    return sum(1 for v in valid if v <= threshold) / len(valid)


def rim_elevation(node):
    """Elevation where SWMM starts ponding: invert + full depth."""
    return float(node["quota_fondo"]) + float(node["max_depth"])


def node_ponded_areas(nodes, subcatchments, settings, excluded=()):
    """{node_id: (area_m2, source)} for every junction.

    ``subcatchments`` are the plugin's dicts: ``outlet``, ``area_ha`` and,
    when available, ``area_strade`` [m2] and ``pond_dtm_m2`` (area below the
    threshold measured on the DTM). A node may drain several parts: their
    areas are summed.
    """
    excluded = {str(n) for n in excluded}
    totals = {}
    for sub in subcatchments:
        node = str(sub.get("outlet"))
        t = totals.setdefault(node, {"area": 0.0, "roads": 0.0, "dtm": 0.0, "has_dtm": False})
        t["area"] += float(sub.get("area_ha") or 0.0) * 10000.0
        t["roads"] += float(sub.get("area_strade") or 0.0)
        if sub.get("pond_dtm_m2") is not None:
            t["dtm"] += float(sub["pond_dtm_m2"])
            t["has_dtm"] = True
    result = {}
    for node_id, node in nodes.items():
        node_id = str(node_id)
        if node_id in excluded:
            continue
        manual = node.get("ponded_manual")
        if manual is not None and float(manual) > 0:
            result[node_id] = (float(manual), "manual")
            continue
        t = totals.get(node_id)
        area, source = 0.0, "minimum"
        if t:
            if t["has_dtm"]:
                area, source = t["dtm"], "dtm"
            elif t["roads"] > 0:
                area, source = t["roads"], "roads"
            else:
                area, source = t["area"] * settings.fraction_pct / 100.0, "fraction"
        if area < settings.min_area_m2:
            area, source = settings.min_area_m2, "minimum"
        result[node_id] = (area, source)
    return result


def junction_ponding_from_inp(text):
    """{node: (Aponded m2, source)} read back from an INP's [JUNCTIONS].

    The source is the ``; pond=<source>`` comment written by the plugin
    (empty for INPs written by hand or by older versions).
    """
    result = {}
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line.upper()
            continue
        if section != "[JUNCTIONS]" or not line or line.startswith(";"):
            continue
        data, _sep, comment = line.partition(";")
        parts = data.split()
        if len(parts) < 6:
            continue
        try:
            area = float(parts[5])
        except ValueError:
            continue
        source = ""
        if "pond=" in comment:
            source = comment.split("pond=", 1)[1].split()[0]
        result[parts[0]] = (area, source)
    return result

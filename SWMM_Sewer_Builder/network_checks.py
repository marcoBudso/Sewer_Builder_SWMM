"""Preliminary checks on the network before SWMM runs (pure Python, no QGIS).

The plugin builds the model from the layers and the manual additions; some
data problems do not stop SWMM but make every result wrong (an outfall at
elevation 0, a branch that drains nowhere, a conduit without a diameter that
silently becomes DN 300).  ``network_issues`` lists them so the user can see
and fix them before the simulations start.
"""

from .network_rules import MIN_CONDUIT_LENGTH_M

ERROR = "error"
WARNING = "warning"

# A conduit end this much higher downstream than upstream is an adverse slope.
ADVERSE_SLOPE_TOLERANCE_M = 0.01
# An elevation of exactly 0 is taken as a missing value when the rest of the
# network lies at least this far from 0 (median of the ground elevations).
ZERO_ELEVATION_MEDIAN_M = 1.0


def _issue(severity, element, object_id, kind, message, x=None, y=None):
    return {
        "severity": severity,
        "element": element,
        "id": str(object_id),
        "kind": kind,
        "message": message,
        "x": x,
        "y": y,
    }


def _median(values):
    values = sorted(values)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else 0.5 * (values[mid - 1] + values[mid])


def _conduit_point(conduit, nodes):
    vertices = conduit.get("vertices") or []
    if vertices:
        a, b = vertices[0], vertices[-1]
        return 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
    ends = [nodes.get(str(conduit.get(k))) for k in ("from_node", "to_node")]
    ends = [n for n in ends if n]
    if not ends:
        return None, None
    return (sum(n["x"] for n in ends) / len(ends), sum(n["y"] for n in ends) / len(ends))


def network_issues(nodes, conduits, outfall_ids, regulator_links=(), replaced_links=(),
                   storage_ids=()):
    """Return the list of problems found in the model data.

    ``nodes``: {node_id: {"x", "y", "quota_terr", "quota_fondo", ...}} as read
    by the plugin (optional flags ``ground_missing`` / ``invert_missing``).
    ``conduits``: conduit dicts (``cond_id``, ``from_node``, ``to_node``,
    ``length``, ``in_offset``, ``out_offset``, optional ``diam_missing``,
    ``in_offset_clipped`` / ``out_offset_clipped``, ``vertices``).
    ``regulator_links``: (link_id, kind, from_node, to_node) of orifices,
    weirs and pumps. ``replaced_links``: conduits replaced by one of them.

    Every issue is a dict: severity (error / warning), element (Node /
    Conduit / Network), id, kind, message and the map position x, y.
    """
    nodes = {str(k): v for k, v in (nodes or {}).items()}
    outfalls = {str(o) for o in (outfall_ids or ()) if o}
    storages = {str(s) for s in (storage_ids or ())}
    replaced = {str(r) for r in (replaced_links or ())}
    issues = []

    def node_xy(node_id):
        n = nodes.get(str(node_id)) or {}
        return n.get("x"), n.get("y")

    # Outfall.
    if not outfalls:
        issues.append(_issue(
            ERROR, "Network", "-", "no_outfall",
            "The model has no outfall: enter the outfall node in tab 4 or draw one "
            "in Manual SWMM additions. Without it the water can only leave by flooding."))

    # Elevations.
    grounds = [float(n["quota_terr"]) for n in nodes.values()
               if n.get("quota_terr") is not None and not n.get("ground_missing")
               and float(n["quota_terr"]) != 0.0]
    median_ground = _median(grounds)
    zero_suspect = median_ground is not None and abs(median_ground) >= ZERO_ELEVATION_MEDIAN_M
    for node_id, n in sorted(nodes.items()):
        x, y = n.get("x"), n.get("y")
        ground = n.get("quota_terr")
        invert = n.get("quota_fondo")
        is_outfall = node_id in outfalls
        label = "Outfall" if is_outfall else ("Storage" if node_id in storages else "Node")
        if n.get("ground_missing") and not is_outfall:
            issues.append(_issue(
                WARNING, label, node_id, "ground_missing",
                "No ground elevation in the layer: 0 is used, so the manhole depth and "
                "flooding are wrong. Sample it from the DTM or enter it.", x, y))
        elif zero_suspect and ground is not None and float(ground) == 0.0 and not is_outfall:
            issues.append(_issue(
                WARNING, label, node_id, "ground_zero",
                "Ground elevation 0.00 m while the network lies around {:.2f} m: "
                "probably a missing value.".format(median_ground), x, y))
        if invert is not None and zero_suspect and float(invert) == 0.0:
            issues.append(_issue(
                ERROR if is_outfall else WARNING, label, node_id, "invert_zero",
                "Invert elevation 0.00 m while the network lies around {:.2f} m: "
                "probably a missing value{}.".format(
                    median_ground,
                    " (the outfall then sits far below the network and the last "
                    "conduit drains into a hole)" if is_outfall else ""), x, y))
        elif n.get("invert_missing") and not is_outfall:
            issues.append(_issue(
                WARNING, label, node_id, "invert_missing",
                "No invert elevation in the layer: ground - 2.00 m is used.", x, y))
        if (ground is not None and invert is not None and not n.get("ground_missing")
                and not (zero_suspect and float(ground) == 0.0)
                and float(invert) > float(ground) + 1e-6):
            issues.append(_issue(
                ERROR, label, node_id, "invert_above_ground",
                "Invert {:.2f} m is above the ground {:.2f} m.".format(float(invert), float(ground)),
                x, y))

    # Links actually exported.
    links = []
    for c in conduits or []:
        cid = str(c.get("cond_id"))
        if cid in replaced:
            continue
        links.append((cid, "Conduit", str(c.get("from_node")), str(c.get("to_node"))))
    for link_id, kind, from_node, to_node in regulator_links or ():
        links.append((str(link_id), kind, str(from_node), str(to_node)))

    for c in conduits or []:
        cid = str(c.get("cond_id"))
        if cid in replaced:
            continue
        x, y = _conduit_point(c, nodes)
        if c.get("diam_missing"):
            issues.append(_issue(
                WARNING, "Conduit", cid, "diameter_missing",
                "No diameter in the layer: DN {:.0f} is used.".format(1000.0 * float(c.get("diam_m") or 0.3)),
                x, y))
        try:
            length = float(c.get("length"))
        except (TypeError, ValueError):
            length = None
        if length is not None and length < MIN_CONDUIT_LENGTH_M:
            issues.append(_issue(
                WARNING, "Conduit", cid, "short_conduit",
                "Length {:.2f} m, shorter than {:g} m: it can make SWMM unstable. "
                "Merge it with the adjacent conduit.".format(length, MIN_CONDUIT_LENGTH_M), x, y))
        for end, key in (("upstream", "in_offset_clipped"), ("downstream", "out_offset_clipped")):
            clipped = c.get(key)
            if clipped:
                issues.append(_issue(
                    WARNING, "Conduit", cid, "offset_below_node",
                    "The {} invert is {:.2f} m below the manhole invert: it is raised to the "
                    "manhole invert.".format(end, abs(float(clipped))), x, y))
        up_node, down_node = nodes.get(str(c.get("from_node"))), nodes.get(str(c.get("to_node")))
        if up_node and down_node:
            try:
                z_up = float(up_node["quota_fondo"]) + float(c.get("in_offset") or 0.0)
                z_down = float(down_node["quota_fondo"]) + float(c.get("out_offset") or 0.0)
            except (TypeError, ValueError, KeyError):
                continue
            if z_down - z_up > ADVERSE_SLOPE_TOLERANCE_M:
                text = "Adverse slope: invert {:.2f} m upstream ({}) and {:.2f} m downstream ({})".format(
                    z_up, c.get("from_node"), z_down, c.get("to_node"))
                if length:
                    text += ", slope {:+.2f} %".format(100.0 * (z_up - z_down) / length)
                issues.append(_issue(WARNING, "Conduit", cid, "adverse_slope",
                                     text + ". Check the elevations or the drawing direction.", x, y))

    # Connectivity.
    neighbours = {node_id: set() for node_id in nodes}
    outgoing = {node_id: 0 for node_id in nodes}
    incoming = {node_id: 0 for node_id in nodes}
    for _link_id, _kind, a, b in links:
        if a in neighbours and b in neighbours:
            neighbours[a].add(b)
            neighbours[b].add(a)
        if a in outgoing:
            outgoing[a] += 1
        if b in incoming:
            incoming[b] += 1

    for node_id in sorted(nodes):
        if node_id in outfalls:
            continue
        x, y = node_xy(node_id)
        if not neighbours[node_id]:
            issues.append(_issue(
                WARNING, "Node", node_id, "isolated_node",
                "Not connected to any conduit: the runoff of its subcatchment is lost "
                "as flooding.", x, y))
        elif outgoing[node_id] == 0:
            issues.append(_issue(
                WARNING, "Node", node_id, "dead_end",
                "No link leaves this node ({} entering): water can leave only by flooding. "
                "Check the drawing direction of the conduits.".format(incoming[node_id]), x, y))

    if outfalls:
        seen = set()
        for start in sorted(nodes):
            if start in seen or not neighbours[start]:
                continue
            component, stack = set(), [start]
            while stack:
                current = stack.pop()
                if current in component:
                    continue
                component.add(current)
                stack.extend(neighbours[current] - component)
            seen |= component
            if component & outfalls:
                continue
            first = sorted(component)[0]
            x, y = node_xy(first)
            issues.append(_issue(
                ERROR, "Network", first, "no_outfall_reached",
                "{} connected nodes ({}{}) reach no outfall.".format(
                    len(component), ", ".join(sorted(component)[:5]),
                    ", ..." if len(component) > 5 else ""), x, y))

    order = {ERROR: 0, WARNING: 1}
    issues.sort(key=lambda i: (order.get(i["severity"], 2), i["kind"], i["id"]))
    return issues


def issue_summary(issues):
    """Short text such as '2 errors, 5 warnings'."""
    errors = sum(1 for i in issues if i["severity"] == ERROR)
    warnings = sum(1 for i in issues if i["severity"] == WARNING)
    parts = []
    if errors:
        parts.append("{} error{}".format(errors, "" if errors == 1 else "s"))
    if warnings:
        parts.append("{} warning{}".format(warnings, "" if warnings == 1 else "s"))
    return ", ".join(parts) or "no problems"

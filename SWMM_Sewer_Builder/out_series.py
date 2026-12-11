"""Time series read from a SWMM binary output, kept small enough to be
archived in a sizing manifest and drawn in the PDF reports."""

MAX_POINTS = 600


def _thin(values, stride):
    return [round(v, 4) for v in values[::stride]]


def read_series(out_path, nodes=(), links=(), max_points=MAX_POINTS):
    """{"t_h": [...], "nodes": {id: {"depth_m", "inflow_lps", "flooding_lps"}},
    "links": {id: [flow L/s]}} from a SWMM .out, or None if unreadable.

    Elements missing from the output are left out. Long runs are thinned to
    at most ``max_points`` steps; the peak of every series is kept apart
    (``peaks``) so that the thinning never hides it."""
    try:
        from swmm.toolkit import output, shared_enum
    except ImportError:
        return None
    from .flow_direction import FLOW_TO_LPS

    handle = output.init()
    try:
        output.open(handle, str(out_path))
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        step = output.get_times(handle, shared_enum.Time.REPORT_STEP)
        units = output.get_units(handle)
        length = 0.3048 if units[0] == 0 else 1.0
        factor = FLOW_TO_LPS[units[1]]
        sizes = output.get_proj_size(handle)
        node_index = {output.get_elem_name(handle, shared_enum.ElementType.NODE, i).casefold(): i
                      for i in range(sizes[shared_enum.ElementType.NODE.value])}
        link_index = {output.get_elem_name(handle, shared_enum.ElementType.LINK, i).casefold(): i
                      for i in range(sizes[shared_enum.ElementType.LINK.value])}
        stride = max(1, -(-count // max_points))
        result = {"t_h": [round((i + 1) * step / 3600.0, 4) for i in range(0, count, stride)],
                  "step_s": step, "nodes": {}, "links": {}, "peaks": {}}
        attrs = (("depth_m", shared_enum.NodeAttribute.INVERT_DEPTH, length),
                 ("inflow_lps", shared_enum.NodeAttribute.TOTAL_INFLOW, factor),
                 ("flooding_lps", shared_enum.NodeAttribute.FLOODING_LOSSES, factor),
                 # Stored (and ponded) volume: of a storage unit, its content.
                 ("volume_m3", shared_enum.NodeAttribute.PONDED_VOLUME, length ** 3))
        for node in nodes:
            index = node_index.get(str(node).casefold())
            if index is None:
                continue
            values = {}
            for key, attribute, scale in attrs:
                full = [v * scale for v in output.get_node_series(handle, index, attribute, 0, count - 1)]
                values[key] = _thin(full, stride)
                result["peaks"]["{}:{}".format(node, key)] = round(max(full, default=0.0), 4)
            result["nodes"][node] = values
        for link in links:
            index = link_index.get(str(link).casefold())
            if index is None:
                continue
            full = [v * factor for v in output.get_link_series(
                handle, index, shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)]
            result["links"][link] = _thin(full, stride)
            result["peaks"][link] = round(max(full, default=0.0), 4)
        return result
    except Exception:
        return None
    finally:
        try:
            output.close(handle)
        except Exception:
            pass


def thin_series(series, max_points=MAX_POINTS):
    """The weir series of weir_sizing.summarize(), thinned for a manifest."""
    if not series:
        return series
    count = len(series.get("t_h") or [])
    stride = max(1, -(-count // max_points))
    return {key: _thin(list(values), stride) for key, values in series.items()}

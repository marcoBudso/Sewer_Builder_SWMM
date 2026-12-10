"""Flow directions derived from signed SWMM link discharges."""
import math
import os

from qgis.core import QgsMarkerLineSymbolLayer, QgsMarkerSymbol, QgsProperty, QgsSymbolLayer

FLOW_TO_LPS = (28.316846592, 0.0630901964, 43.8126364, 1000., 1., 11.5740741)
FLOW_EPSILON_LPS = 1e-6


def flow_direction(flow):
    if flow is None or not math.isfinite(flow):
        return None
    if abs(flow) <= FLOW_EPSILON_LPS:
        return 0
    return 1 if flow > 0 else -1


def peak_link_flows(path):
    """Return signed peak by magnitude and reversal flags from saved report steps."""
    from swmm.toolkit import output, shared_enum

    handle = output.init()
    try:
        output.open(handle, str(path))
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        if count == 0:
            return {}
        factor = FLOW_TO_LPS[output.get_units(handle)[1]]
        links = {}
        for index in range(output.get_proj_size(handle)[shared_enum.ElementType.LINK.value]):
            name = output.get_elem_name(handle, shared_enum.ElementType.LINK, index)
            samples = output.get_link_series(handle, index, shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)
            valid = [value * factor for value in samples if math.isfinite(value)]
            if valid:
                reversed_during_run = min(valid) < -FLOW_EPSILON_LPS and max(valid) > FLOW_EPSILON_LPS
                links[name.casefold()] = (max(valid, key=abs), reversed_during_run)
        return links
    finally:
        output.close(handle)


OUT_MAGIC = 516114522


def _link_flow_block(path, handle, output, shared_enum, count):
    """Flow rate of every link at every report step, read in one go from the
    binary output (numpy), as a (periods, links) float32 array; None when
    the layout is not the expected one (the caller then reads link by link).

    The swmm-toolkit API reads one value per file seek, which makes a large
    model take most of the time of a sizing; the values are the same float32
    numbers, checked against the API on a few samples."""
    try:
        import numpy as np
        import struct

        size = os.path.getsize(path)
        with open(path, "rb") as handle_file:
            head = struct.unpack("<7i", handle_file.read(28))
            handle_file.seek(size - 24)
            tail = struct.unpack("<6i", handle_file.read(24))
        magic, _version, _units, n_sub, n_node, n_link, n_poll = head
        start, periods = tail[2], tail[3]
        if magic != OUT_MAGIC or tail[5] != OUT_MAGIC or periods != count or periods <= 0 or n_link <= 0:
            return None
        period_bytes = (size - 24 - start) // periods
        if period_bytes * periods != size - 24 - start:
            return None
        link_vars = 5 + n_poll
        link_start = 8 + 4 * (n_sub * (8 + n_poll) + n_node * (6 + n_poll))
        if link_start + 4 * n_link * link_vars > period_bytes:
            return None
        data = np.memmap(path, dtype="<f4", mode="r", offset=start, shape=(periods, period_bytes // 4))
        if period_bytes % 4:
            return None
        first = link_start // 4
        block = np.array(data[:, first:first + n_link * link_vars:link_vars])
        del data
        # Same numbers as the API on the first, middle and last link.
        for index in sorted({0, n_link // 2, n_link - 1}):
            check = output.get_link_series(handle, index, shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)
            if len(check) != periods or not np.array_equal(
                    np.asarray(check, dtype=np.float32), block[:, index], equal_nan=True):
                return None
        return block
    except Exception:
        return None


def peak_forward_flows(path):
    """{link (casefolded): largest flow [L/s] in the link's own direction}.

    Backflow (negative flow) is ignored: a flow-limited outlet must respect
    its limit downstream, while water pushed back through it from a surcharged
    downstream network must not size it."""
    from swmm.toolkit import output, shared_enum

    handle = output.init()
    try:
        output.open(handle, str(path))
        count = output.get_times(handle, shared_enum.Time.NUM_PERIODS)
        if count == 0:
            return {}
        factor = FLOW_TO_LPS[output.get_units(handle)[1]]
        links = {}
        n_link = output.get_proj_size(handle)[shared_enum.ElementType.LINK.value]
        block = _link_flow_block(str(path), handle, output, shared_enum, count)
        for index in range(n_link):
            name = output.get_elem_name(handle, shared_enum.ElementType.LINK, index)
            if block is not None:
                # value * factor in double precision, as below: same result.
                column = block[:, index].astype("float64") * factor
                column = column[column == column]
                column = column[abs(column) != float("inf")]
                links[name.casefold()] = max(0.0, float(column.max())) if column.size else 0.0
                continue
            samples = output.get_link_series(handle, index, shared_enum.LinkAttribute.FLOW_RATE, 0, count - 1)
            valid = [value * factor for value in samples if math.isfinite(value)]
            links[name.casefold()] = max([0.0] + valid)
        return links
    finally:
        output.close(handle)


def add_flow_arrow(symbol, direction_field, lateral_offset=0):
    """Place one arrow relative to the stored geometry, with no arrow at zero flow."""
    field = '"' + direction_field.replace('"', '""') + '"'
    marker = QgsMarkerSymbol.createSimple({
        "name": "filled_arrowhead", "color": "#172233", "outline_style": "no",
        "size": "3.6",
    })
    shape = marker.symbolLayer(0)
    shape.setDataDefinedProperty(QgsSymbolLayer.PropertySize,
                                 QgsProperty.fromExpression(f"CASE WHEN abs({field}) = 1 THEN 3.6 ELSE 0 END"))
    shape.setDataDefinedProperty(QgsSymbolLayer.PropertyAngle,
                                 QgsProperty.fromExpression(f"CASE WHEN {field} = -1 THEN 180 ELSE 0 END"))
    marker_line = QgsMarkerLineSymbolLayer()
    marker_line.setPlacement(QgsMarkerLineSymbolLayer.CentralPoint)
    marker_line.setRotateMarker(True)
    marker_line.setOffset(lateral_offset)
    marker_line.setSubSymbol(marker)
    symbol.appendSymbolLayer(marker_line)

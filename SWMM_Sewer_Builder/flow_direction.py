"""Flow directions derived from signed SWMM link discharges."""
import math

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
        for index in range(output.get_proj_size(handle)[shared_enum.ElementType.LINK.value]):
            name = output.get_elem_name(handle, shared_enum.ElementType.LINK, index)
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

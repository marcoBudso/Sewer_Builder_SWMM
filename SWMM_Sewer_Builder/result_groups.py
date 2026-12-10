"""One QGIS layer-tree group per simulation for the result layers.

Every layer that the plugin loads into the project for a run (subcatchments
and added elements of the model, maximum results, additional link flows,
temporal map layers) goes into a group named like the
simulation, so the whole simulation can be shown or hidden at once. The group
is tied to the simulation folder: loading the same simulation again reuses
its group and replaces the layers of the same role instead of adding copies.
"""
import re
from pathlib import Path

from qgis.core import QgsLayerTreeGroup, QgsProject

from .scenarios import read_manifest

GROUP_PROPERTY = "swmm_sewer_builder/simulation"
ROLE_PROPERTY = "swmm_sewer_builder/result_role"
TEMPORAL_PREFIX = "temporal:"
MODEL_PREFIX = "model:"
_STAMP = re.compile(r"^(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})(\d{2})__")


def simulation_key(folder):
    return str(Path(folder).resolve())


def simulation_name(folder, fallback=None):
    """Name of the archived simulation in folder (simulation.json), else fallback or the folder name."""
    folder = Path(folder)
    try:
        name = read_manifest(folder / "simulation.json").get("name")
    except (ValueError, OSError, AttributeError):
        name = None
    return name or fallback or folder.name


def _groups(node):
    for child in node.children():
        if isinstance(child, QgsLayerTreeGroup):
            yield child
            yield from _groups(child)


def find_simulation_group(folder, project=None):
    project = project or QgsProject.instance()
    key = simulation_key(folder)
    for group in _groups(project.layerTreeRoot()):
        if group.customProperty(GROUP_PROPERTY) == key:
            return group
    return None


def simulation_group(folder, name=None, project=None):
    """The group of the simulation in folder, created on top of the layer tree when missing."""
    project = project or QgsProject.instance()
    group = find_simulation_group(folder, project)
    if group is not None:
        return group
    root = project.layerTreeRoot()
    label = name or simulation_name(folder)
    taken = {group.name() for group in _groups(root)}
    if label in taken:
        # Two archived runs with the same name: tell them apart by date and time, as in Results.
        match = _STAMP.match(Path(folder).name)
        if match:
            label += " · {}-{}-{} {}:{}:{}".format(*match.groups())
        base, count = label, 2
        while label in taken:
            label = f"{base} ({count})"
            count += 1
    group = root.insertGroup(0, label)
    group.setCustomProperty(GROUP_PROPERTY, simulation_key(folder))
    return group


def _role(layer):
    return layer.customProperty(ROLE_PROPERTY) if layer is not None else None


def add_result_layer(folder, layer, role, name=None, project=None):
    """Add layer to the simulation's group, replacing a layer loaded before with the same role.

    Temporal map layers stay on top of the group, maximum results below them
    (a later one above the earlier ones, as addMapLayer does) and the model
    layers of the run (subcatchments, added elements) at the bottom, in order.
    """
    project = project or QgsProject.instance()
    group = simulation_group(folder, name, project)
    old = [node.layerId() for node in group.findLayers() if _role(node.layer()) == role]
    if old:
        project.removeMapLayers(old)
    layer.setCustomProperty(ROLE_PROPERTY, role)
    project.addMapLayer(layer, False)
    position = 0
    if role.startswith(MODEL_PREFIX):
        position = len(group.children())
    elif not role.startswith(TEMPORAL_PREFIX):
        for node in group.children():
            node_layer = node.layer() if hasattr(node, "layer") else None
            if not str(_role(node_layer) or "").startswith(TEMPORAL_PREFIX):
                break
            position += 1
    group.insertLayer(position, layer)
    return group


def remove_result_layers(layer_ids, project=None):
    """Remove the given layers; a simulation group left empty is removed too."""
    project = project or QgsProject.instance()
    if project is None:
        return
    groups = []
    for layer_id in layer_ids:
        node = project.layerTreeRoot().findLayer(layer_id)
        parent = node.parent() if node is not None else None
        if parent is not None and parent.customProperty(GROUP_PROPERTY) and parent not in groups:
            groups.append(parent)
    present = [layer_id for layer_id in layer_ids if project.mapLayer(layer_id) is not None]
    if present:
        project.removeMapLayers(present)
    for group in groups:
        if not group.children() and group.parent() is not None:
            group.parent().removeChildNode(group)

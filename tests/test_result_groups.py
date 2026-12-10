"""Result layers go into one layer-tree group per simulation."""
import json

from qgis.core import QgsProject, QgsVectorLayer

from SWMM_Sewer_Builder.result_groups import (
    GROUP_PROPERTY, add_result_layer, find_simulation_group, remove_result_layers, simulation_group)


def _simulation(tmp_path, folder_name, name):
    folder = tmp_path / "Simulations" / folder_name
    folder.mkdir(parents=True)
    (folder / "simulation.json").write_text(json.dumps({"schema": 1, "name": name}), encoding="utf-8")
    return folder


def _layer(title):
    return QgsVectorLayer("Point?crs=EPSG:3003", title, "memory")


def _names(group):
    return [node.name() for node in group.children()]


def setup_function(_function):
    QgsProject.instance().clear()


def test_layers_go_into_a_group_named_like_the_simulation(tmp_path):
    folder = _simulation(tmp_path, "2026-12-10_101500__a__x1", "STORAGE NODE IN 14 E 17 · D 48 h")
    for role, title in (("max:conduits", "condotte_swmm_risultati"), ("max:nodes", "nodi_swmm_risultati")):
        add_result_layer(folder, _layer(title), role)
    root = QgsProject.instance().layerTreeRoot()
    assert [child.name() for child in root.children()] == ["STORAGE NODE IN 14 E 17 · D 48 h"]
    group = root.children()[0]
    assert _names(group) == ["nodi_swmm_risultati", "condotte_swmm_risultati"]
    # Hiding the group hides every result layer of the simulation.
    group.setItemVisibilityChecked(False)
    assert all(not node.isVisible() for node in group.findLayers())


def test_reloading_the_same_simulation_replaces_its_layers(tmp_path):
    folder = _simulation(tmp_path, "2026-12-10_101500__a__x1", "Base")
    for _ in range(3):
        add_result_layer(folder, _layer("condotte_swmm_risultati"), "max:conduits")
        add_result_layer(folder, _layer("nodi_swmm_risultati"), "max:nodes")
    root = QgsProject.instance().layerTreeRoot()
    assert len(root.children()) == 1
    assert _names(root.children()[0]) == ["nodi_swmm_risultati", "condotte_swmm_risultati"]
    assert len(QgsProject.instance().mapLayers()) == 2


def test_runs_with_the_same_name_get_separate_groups(tmp_path):
    first = _simulation(tmp_path, "2026-12-10_101500__a__x1", "Base")
    second = _simulation(tmp_path, "2026-12-10_111500__a__x2", "Base")
    add_result_layer(first, _layer("nodi_swmm_risultati"), "max:nodes")
    add_result_layer(second, _layer("nodi_swmm_risultati"), "max:nodes")
    names = sorted(child.name() for child in QgsProject.instance().layerTreeRoot().children())
    assert names == ["Base", "Base · 2026-12-10 11:15:00"]
    assert find_simulation_group(second).name() == "Base · 2026-12-10 11:15:00"


def test_temporal_layers_share_the_group_and_leave_it_on_close(tmp_path):
    folder = _simulation(tmp_path, "2026-12-10_101500__a__x1", "Base")
    add_result_layer(folder, _layer("condotte_swmm_risultati"), "max:conduits")
    add_result_layer(folder, _layer("nodi_swmm_risultati"), "max:nodes")
    temporal = [_layer("SWMM · Temporal links"), _layer("SWMM · Temporal nodes")]
    add_result_layer(folder, temporal[0], "temporal:links")
    add_result_layer(folder, temporal[1], "temporal:nodes")
    group = find_simulation_group(folder)
    assert _names(group) == ["SWMM · Temporal nodes", "SWMM · Temporal links",
                             "nodi_swmm_risultati", "condotte_swmm_risultati"]
    # Maximum results loaded again stay below the temporal layers.
    add_result_layer(folder, _layer("nodi_swmm_risultati"), "max:nodes")
    assert _names(group)[:3] == ["SWMM · Temporal nodes", "SWMM · Temporal links", "nodi_swmm_risultati"]
    remove_result_layers([layer.id() for layer in temporal])
    assert _names(group) == ["nodi_swmm_risultati", "condotte_swmm_risultati"]


def test_a_group_left_empty_is_removed(tmp_path):
    folder = _simulation(tmp_path, "2026-12-10_101500__a__x1", "Base")
    layer = _layer("SWMM · Temporal nodes")
    add_result_layer(folder, layer, "temporal:nodes")
    remove_result_layers([layer.id()])
    assert QgsProject.instance().layerTreeRoot().children() == []
    assert find_simulation_group(folder) is None


def test_group_is_found_again_after_renaming(tmp_path):
    folder = _simulation(tmp_path, "2026-12-10_101500__a__x1", "Base")
    group = simulation_group(folder)
    group.setName("Renamed by the user")
    add_result_layer(folder, _layer("nodi_swmm_risultati"), "max:nodes")
    assert len(QgsProject.instance().layerTreeRoot().children()) == 1
    assert group.customProperty(GROUP_PROPERTY)


def test_model_layers_of_the_run_stay_at_the_bottom(tmp_path):
    folder = _simulation(tmp_path, "2026-12-10_101500__a__x1", "Base")
    add_result_layer(folder, _layer("swmm_elementi_aggiunti_punti"), "model:punti")
    add_result_layer(folder, _layer("sottobacini_swmm"), "model:subcatchments")
    add_result_layer(folder, _layer("condotte_swmm_risultati"), "max:conduits")
    add_result_layer(folder, _layer("nodi_swmm_risultati"), "max:nodes")
    add_result_layer(folder, _layer("SWMM · Temporal nodes"), "temporal:nodes")
    assert _names(find_simulation_group(folder)) == [
        "SWMM · Temporal nodes", "nodi_swmm_risultati", "condotte_swmm_risultati",
        "swmm_elementi_aggiunti_punti", "sottobacini_swmm"]

import os
import math
import datetime
import subprocess
import re
import json
from pathlib import Path

from .scenarios import new_archive, write_manifest, read_manifest, saved_archives
from .storage_verification import DEFAULT_DURATIONS as DEFAULT_STORAGE_DURATIONS, parse_durations
from .flow_direction import add_flow_arrow, flow_direction, peak_forward_flows, peak_link_flows
from .rpt_checks import continuity_warning
from . import stability_checks
from . import velocity_checks
from . import ponding
from .inp_checks import validate_model_ids
from .network_rules import MIN_CONDUIT_LENGTH_M, manhole_chainages, short_conduits
from . import network_checks

from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, QVariant, QSize, QUrl, QTimer
from qgis.PyQt.QtWidgets import (
    QAction, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QDoubleSpinBox, QSpinBox, QLineEdit, QFileDialog, QMessageBox,
    QCheckBox, QGroupBox, QTextEdit, QTableWidget, QTableWidgetItem,
    QHeaderView, QSplitter, QScrollArea, QFormLayout, QGridLayout, QTabWidget, QWidget,
    QStackedWidget,
    QListWidget, QListWidgetItem, QDialogButtonBox, QProgressDialog,
    QApplication, QInputDialog, QMenu, QFrame
)
from qgis.PyQt.QtGui import QColor, QIcon, QDesktopServices
from qgis.gui import QgsFieldComboBox, QgsMapLayerComboBox, QgsMapToolEmitPoint, QgsRubberBand, QgsVertexMarker
from qgis.core import (
    QgsProject, QgsVectorLayer, QgsWkbTypes, QgsFeature, QgsField, QgsFields,
    QgsGeometry, QgsPointXY, QgsSpatialIndex, QgsFeatureRequest,
    QgsCoordinateTransform, QgsCoordinateReferenceSystem, QgsVectorFileWriter,
    QgsProcessingFeedback, QgsRasterLayer, QgsRaster, QgsPoint,
    QgsGraduatedSymbolRenderer, QgsRendererRange, QgsSymbol, QgsMapLayerProxyModel, QgsFieldProxyModel,
    QgsRectangle,
)
import processing


class BasinDrawTool(QgsMapToolEmitPoint):
    def __init__(self, canvas, finished_callback, message_callback=None):
        super().__init__(canvas)
        self.canvas = canvas
        self.finished_callback = finished_callback
        self.message_callback = message_callback
        self._active = True
        self.points = []
        self.rubber = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        self.rubber.setColor(QColor(0, 120, 255, 80))
        self.rubber.setFillColor(QColor(0, 120, 255, 40))
        self.rubber.setWidth(2)

    def canvasPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.button() == Qt.LeftButton:
            p = self.toMapCoordinates(event.pos())
            self.points.append(QgsPointXY(p))
            self._refresh()
            if self.message_callback:
                self.message_callback(f"Catchment vertices: {len(self.points)}. Right-click to finish.")
        elif event.button() == Qt.RightButton:
            self.finish_polygon()

    def canvasMoveEvent(self, event):
        # Display the polygon being sketched in real time, including the
        # current mouse position as a temporary vertex.
        if not getattr(self, "_active", True):
            return
        if not self.points or self.rubber is None:
            return
        p = self.toMapCoordinates(event.pos())
        self._refresh(QgsPointXY(p))

    def keyPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.key() == Qt.Key_Escape:
            self.reset()
            if self.message_callback:
                self.message_callback('Catchment drawing cancelled.')
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.finish_polygon()

    def _refresh(self, preview_point=None):
        if self.rubber is None:
            return
        self.rubber.reset(QgsWkbTypes.PolygonGeometry)
        if not self.points:
            return
        pts = list(self.points)
        if preview_point is not None:
            pts.append(QgsPointXY(preview_point))
        # Close the polygon while sketching so the user can preview the
        # catchment area that will be captured on right-click.
        if len(pts) > 2:
            pts.append(pts[0])
        for p in pts:
            self.rubber.addPoint(p, False)
        self.rubber.show()
        self.canvas.refresh()

    def reset(self):
        self.points = []
        if self.rubber:
            self.rubber.reset(QgsWkbTypes.PolygonGeometry)
        self.canvas.refresh()

    def clear_drawing(self):
        """Remove the temporary RubberBand polygon from the map canvas."""
        self._active = False
        self.points = []
        if self.rubber:
            try:
                self.rubber.reset(QgsWkbTypes.PolygonGeometry)
                self.canvas.scene().removeItem(self.rubber)
            except Exception:
                pass
            self.rubber = None
        self.canvas.refresh()

    def finish_polygon(self):
        if len(self.points) < 3:
            if self.message_callback:
                self.message_callback('At least 3 points are required to create the catchment.')
            return
        # Disable the one-shot tool before the callback.  The callback may
        # switch map tool synchronously and QGIS can still dispatch a final
        # mouse-move event while the temporary canvas items are being removed.
        self._active = False
        geom = QgsGeometry.fromPolygonXY([self.points + [self.points[0]]])
        self.finished_callback(geom, self.canvas.mapSettings().destinationCrs())
        # After the right-click, the polygon remains stored in the plugin as
        # geometry, while the temporary map sketch is removed.
        self.clear_drawing()
        if self.message_callback:
            self.message_callback('Catchment polygon acquired and temporary sketch cleared.')


class ProjectTraceDrawTool(QgsMapToolEmitPoint):
    """Interactive map tool used to draw a proposed sewer alignment.

    While the mouse is moving, the tool displays the nearest snap point on
    existing conduits so the user can preview the connection before
    completing the sketch with a right-click.
    """
    def __init__(self, canvas, finished_callback, message_callback=None, snap_layer=None, snap_tolerance=2.0, snap_node_layer=None):
        super().__init__(canvas)
        self.canvas = canvas
        self.finished_callback = finished_callback
        self.message_callback = message_callback
        self.snap_layer = snap_layer
        self.snap_node_layer = snap_node_layer
        self.snap_tolerance = float(snap_tolerance or 2.0)
        self._active = True
        self.points = []
        self.rubber = QgsRubberBand(canvas, QgsWkbTypes.LineGeometry)
        self.rubber.setColor(QColor(255, 80, 0, 180))
        self.rubber.setWidth(3)

        self.snap_line = QgsRubberBand(canvas, QgsWkbTypes.LineGeometry)
        self.snap_line.setColor(QColor(0, 180, 0, 190))
        self.snap_line.setWidth(2)

        self.snap_marker = QgsVertexMarker(canvas)
        self.snap_marker.setIconType(QgsVertexMarker.ICON_CROSS)
        self.snap_marker.setIconSize(18)
        self.snap_marker.setPenWidth(4)
        self.snap_marker.setColor(QColor(0, 180, 0, 220))
        self.snap_marker.hide()

    def _transform_point(self, point, src_crs, dst_crs):
        if not src_crs or not dst_crs or src_crs == dst_crs:
            return QgsPointXY(point)
        tr = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())
        return QgsPointXY(tr.transform(QgsPointXY(point)))

    def _nearest_snap_point(self, p_canvas):
        """Return the nearest snap candidate by checking conduits and nodes.

        ``type='line'`` indicates a snap to a conduit, while ``type='node'``
        indicates a snap to a manhole or junction.

        If a node is within the snap tolerance, node snapping takes priority
        over line snapping. This keeps intermediate manholes placed on a
        conduit selectable, because the line snap could otherwise prevail
        when the distance to the conduit is zero.
        """
        try:
            canvas_crs = self.canvas.mapSettings().destinationCrs()
            best_line = None
            best_node = None

            if self.snap_layer is not None:
                p_layer = self._transform_point(p_canvas, canvas_crs, self.snap_layer.crs())
                p_geom = QgsGeometry.fromPointXY(p_layer)
                for f in self.snap_layer.getFeatures():
                    g = f.geometry()
                    if not g or g.isEmpty():
                        continue
                    near = g.nearestPoint(p_geom)
                    if not near or near.isEmpty():
                        continue
                    d = near.distance(p_geom)
                    if best_line is None or d < best_line["distance"]:
                        near_pt_layer = QgsPointXY(near.asPoint())
                        near_pt_canvas = self._transform_point(near_pt_layer, self.snap_layer.crs(), canvas_crs)
                        best_line = {"point_canvas": near_pt_canvas, "distance": float(d), "type": "line"}

            if self.snap_node_layer is not None:
                p_node = self._transform_point(p_canvas, canvas_crs, self.snap_node_layer.crs())
                p_geom_node = QgsGeometry.fromPointXY(p_node)
                for f in self.snap_node_layer.getFeatures():
                    g = f.geometry()
                    if not g or g.isEmpty():
                        continue
                    try:
                        if g.isMultipart():
                            pts = g.asMultiPoint()
                            node_pt = QgsPointXY(pts[0]) if pts else None
                        else:
                            node_pt = QgsPointXY(g.asPoint())
                    except Exception:
                        node_pt = None
                    if node_pt is None:
                        continue
                    d = QgsGeometry.fromPointXY(node_pt).distance(p_geom_node)
                    if best_node is None or d < best_node["distance"]:
                        node_canvas = self._transform_point(node_pt, self.snap_node_layer.crs(), canvas_crs)
                        best_node = {"point_canvas": node_canvas, "distance": float(d), "type": "node"}

            # Prioritize nodes when they fall within the configured snap
            # tolerance. This allows snapping to intermediate manholes as
            # well as to conduit endpoints.
            if best_node is not None and best_node["distance"] <= self.snap_tolerance:
                return best_node
            if best_line is not None and best_line["distance"] <= self.snap_tolerance:
                return best_line
            # Outside the tolerance, still display the nearest candidate so
            # the red marker helps the user understand the snap target.
            if best_node is not None and best_line is not None:
                return best_node if best_node["distance"] <= best_line["distance"] else best_line
            return best_node or best_line
        except Exception:
            return None

    def canvasMoveEvent(self, event):
        if not getattr(self, "_active", True):
            return
        p = QgsPointXY(self.toMapCoordinates(event.pos()))
        snap = self._nearest_snap_point(p)

        # Display the proposed conduit in real time using the vertices already
        # clicked plus the current mouse position as a temporary vertex.
        preview_point = p

        if self.snap_line is not None:
            self.snap_line.reset(QgsWkbTypes.LineGeometry)

        if snap:
            ok = snap["distance"] <= self.snap_tolerance
            if ok and snap.get("type") == "node":
                color = QColor(0, 90, 255, 230)  # blue = snap to an existing node
            elif ok:
                color = QColor(0, 180, 0, 220)   # green = snap to a conduit
            else:
                color = QColor(220, 0, 0, 220)   # red = outside tolerance
            if self.snap_marker is not None:
                self.snap_marker.setColor(color)
                # Node = blue circle, conduit = green cross, so the user can
                # immediately identify the snap type.
                if snap.get("type") == "node":
                    self.snap_marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
                    self.snap_marker.setIconSize(24)
                else:
                    self.snap_marker.setIconType(QgsVertexMarker.ICON_CROSS)
                    self.snap_marker.setIconSize(18)
                self.snap_marker.setCenter(snap["point_canvas"])
                self.snap_marker.show()
            if self.snap_line is not None:
                self.snap_line.setColor(color)
                self.snap_line.addPoint(p, False)
                self.snap_line.addPoint(snap["point_canvas"], True)
                self.snap_line.show()

            # If the point is within tolerance, end the preview line exactly
            # at the snap point to make the connection visible.
            if ok:
                preview_point = snap["point_canvas"]
        else:
            if self.snap_marker is not None:
                self.snap_marker.hide()

        if self.points and self.rubber is not None:
            self._refresh(preview_point=preview_point)

    def canvasPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.button() == Qt.LeftButton:
            if self.rubber is None:
                return
            p = self.toMapCoordinates(event.pos())
            self.points.append(QgsPointXY(p))
            self._refresh()
            if self.message_callback:
                self.message_callback(f"New alignment vertices: {len(self.points)}. Right-click to finish.")
        elif event.button() == Qt.RightButton:
            self.finish_line()

    def keyPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.key() == Qt.Key_Escape:
            self.clear_drawing()
            if self.message_callback:
                self.message_callback('New alignment drawing cancelled.')
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.finish_line()

    def _refresh(self, preview_point=None):
        if self.rubber is None:
            return
        self.rubber.reset(QgsWkbTypes.LineGeometry)
        pts = list(self.points)
        if preview_point is not None:
            pts.append(QgsPointXY(preview_point))
        for p in pts:
            self.rubber.addPoint(p, False)
        self.rubber.show()
        self.canvas.refresh()

    def clear_drawing(self):
        self._active = False
        self.points = []
        if self.rubber:
            try:
                self.rubber.reset(QgsWkbTypes.LineGeometry)
                self.canvas.scene().removeItem(self.rubber)
            except Exception:
                pass
            self.rubber = None
        if getattr(self, "snap_line", None):
            try:
                self.snap_line.reset(QgsWkbTypes.LineGeometry)
                self.canvas.scene().removeItem(self.snap_line)
            except Exception:
                pass
            self.snap_line = None
        if getattr(self, "snap_marker", None):
            try:
                self.canvas.scene().removeItem(self.snap_marker)
            except Exception:
                pass
            self.snap_marker = None
        self.canvas.refresh()

    def finish_line(self):
        if len(self.points) < 2:
            if self.message_callback:
                self.message_callback('At least 2 points are required to create the new alignment.')
            return
        self._active = False
        geom = QgsGeometry.fromPolylineXY(self.points)
        self.finished_callback(geom, self.canvas.mapSettings().destinationCrs())
        self.clear_drawing()
        if self.message_callback:
            self.message_callback('New alignment acquired and temporary sketch cleared.')


class PumpLinkDrawTool(QgsMapToolEmitPoint):
    """Interactive map tool used to draw a control link between existing nodes."""
    def __init__(self, canvas, node_layer, finished_callback, message_callback=None, snap_tolerance=2.0, link_label='pump', extra_nodes_provider=None):
        super().__init__(canvas)
        self.canvas = canvas
        self.node_layer = node_layer
        self.finished_callback = finished_callback
        self.message_callback = message_callback
        self.snap_tolerance = float(snap_tolerance or 2.0)
        self.link_label = str(link_label or "link")
        self.extra_nodes_provider = extra_nodes_provider
        self._active = True
        self.points = []
        self.points_layer = []
        self.nodes = []
        self.rubber = QgsRubberBand(canvas, QgsWkbTypes.LineGeometry)
        self.rubber.setColor(QColor(180, 0, 180, 200))
        self.rubber.setWidth(3)
        self.marker = QgsVertexMarker(canvas)
        self.marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
        self.marker.setIconSize(22)
        self.marker.setPenWidth(4)
        self.marker.hide()

    def _transform_point(self, point, src_crs, dst_crs):
        if not src_crs or not dst_crs or src_crs == dst_crs:
            return QgsPointXY(point)
        tr = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())
        return QgsPointXY(tr.transform(QgsPointXY(point)))

    def _canvas_to_layer_point(self, point_canvas):
        canvas_crs = self.canvas.mapSettings().destinationCrs()
        return self._transform_point(point_canvas, canvas_crs, self.node_layer.crs())

    def _attr(self, f, names, default=None):
        for n in names:
            try:
                idx = f.fields().indexFromName(n)
                if idx >= 0:
                    v = f.attribute(idx)
                    if v not in [None, ""]:
                        return v
            except Exception:
                pass
        return default

    def _nearest_node(self, p_canvas):
        if self.node_layer is None:
            return None
        try:
            canvas_crs = self.canvas.mapSettings().destinationCrs()
            p_layer = self._transform_point(p_canvas, canvas_crs, self.node_layer.crs())
            p_geom = QgsGeometry.fromPointXY(p_layer)
            best = None
            for f in self.node_layer.getFeatures():
                g = f.geometry()
                if not g or g.isEmpty():
                    continue
                node_pt = QgsPointXY(g.asMultiPoint()[0]) if g.isMultipart() else QgsPointXY(g.asPoint())
                d = QgsGeometry.fromPointXY(node_pt).distance(p_geom)
                if best is None or d < best["distance"]:
                    node_canvas = self._transform_point(node_pt, self.node_layer.crs(), canvas_crs)
                    node_id = self._attr(f, ["node_id", "NODE_ID", "id", "ID", "nome"], f.id())
                    best = {
                        "node_id": str(node_id),
                        "point_canvas": node_canvas,
                        "point_layer": node_pt,
                        "distance": float(d),
                    }
            # Also include manually created nodes/outfalls that have not yet
            # been added to the input point layer.
            try:
                extra_nodes = self.extra_nodes_provider() if callable(self.extra_nodes_provider) else []
            except Exception:
                extra_nodes = []
            for item in extra_nodes or []:
                try:
                    node_id = str(item.get("node_id") or item.get("id") or "")
                    if not node_id:
                        continue
                    node_pt = QgsPointXY(float(item.get("x")), float(item.get("y")))
                    src_crs = item.get("crs") or self.node_layer.crs()
                    node_canvas = self._transform_point(node_pt, src_crs, canvas_crs)
                    node_layer_pt = self._transform_point(node_pt, src_crs, self.node_layer.crs())
                    d = QgsGeometry.fromPointXY(node_layer_pt).distance(p_geom)
                    if best is None or d < best["distance"]:
                        best = {
                            "node_id": node_id,
                            "point_canvas": node_canvas,
                            "point_layer": node_layer_pt,
                            "distance": float(d),
                        }
                except Exception:
                    pass
            return best
        except Exception:
            return None

    def canvasMoveEvent(self, event):
        if not getattr(self, "_active", True):
            return
        p = QgsPointXY(self.toMapCoordinates(event.pos()))
        snap = self._nearest_node(p)
        if snap:
            ok = snap["distance"] <= self.snap_tolerance
            if self.marker is not None:
                self.marker.setColor(QColor(0, 90, 255, 230) if ok else QColor(220, 0, 0, 220))
                self.marker.setCenter(snap["point_canvas"])
                self.marker.show()
            if self.points and self.rubber is not None:
                self.rubber.reset(QgsWkbTypes.LineGeometry)
                for pt in self.points:
                    self.rubber.addPoint(pt, False)
                self.rubber.addPoint(snap["point_canvas"] if ok else p, True)
                self.rubber.show()
        elif self.marker:
            self.marker.hide()
            if self.points and self.rubber is not None:
                self.rubber.reset(QgsWkbTypes.LineGeometry)
                for pt in self.points:
                    self.rubber.addPoint(pt, False)
                self.rubber.addPoint(p, True)
                self.rubber.show()

    def canvasPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.button() == Qt.LeftButton:
            if self.rubber is None or self.marker is None:
                return
            p = QgsPointXY(self.toMapCoordinates(event.pos()))
            snap = self._nearest_node(p)
            if not self.nodes and (not snap or snap["distance"] > self.snap_tolerance):
                if self.message_callback:
                    self.message_callback(f"{self.link_label.capitalize()} was not added: the first point must be an existing node.")
                return

            if not self.nodes:
                self.nodes.append(snap)
                self.points.append(snap["point_canvas"])
                self.points_layer.append(snap["point_layer"])
                if self.message_callback:
                    self.message_callback(
                        f"Upstream node selected for {self.link_label}: {snap['node_id']}. "
                        'Now click any intermediate vertices, then click the downstream node.'
                    )
            elif snap and snap["distance"] <= self.snap_tolerance:
                if snap["node_id"] == self.nodes[0]["node_id"]:
                    if self.message_callback:
                        self.message_callback(f"{self.link_label.capitalize()} must connect two distinct nodes.")
                    return
                self.nodes.append(snap)
                self.points.append(snap["point_canvas"])
                self.points_layer.append(snap["point_layer"])
                self.finish()
                return
            else:
                self.points.append(p)
                self.points_layer.append(self._canvas_to_layer_point(p))
                if self.message_callback:
                    self.message_callback(f"Intermediate {self.link_label} vertex added ({len(self.points) - 1}). Click the downstream node to finish.")

            self.rubber.reset(QgsWkbTypes.LineGeometry)
            for pt in self.points:
                self.rubber.addPoint(pt, False)
            self.rubber.show()
        elif event.button() == Qt.RightButton:
            self.clear_drawing()

    def keyPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.key() == Qt.Key_Escape:
            self.clear_drawing()

    def finish(self):
        # Mark the tool inactive before the callback, because the callback
        # normally calls unsetMapTool().  A late canvasMoveEvent must not touch
        # marker/rubber items after they have been removed from the scene.
        self._active = False
        self.finished_callback(self.nodes, self.points_layer)
        self.clear_drawing()

    def clear_drawing(self):
        self._active = False
        self.points = []
        self.points_layer = []
        self.nodes = []
        if self.rubber:
            try:
                self.rubber.reset(QgsWkbTypes.LineGeometry)
                self.canvas.scene().removeItem(self.rubber)
            except Exception:
                pass
            self.rubber = None
        if self.marker:
            try:
                self.canvas.scene().removeItem(self.marker)
            except Exception:
                pass
            self.marker = None
        self.canvas.refresh()

    def deactivate(self):
        """Stop receiving canvas events before destroying temporary items."""
        self.clear_drawing()
        super().deactivate()


class ManualSWMMNodeDrawTool(QgsMapToolEmitPoint):
    """Interactive map tool used to add a manual SWMM node or outfall at the model outlet."""
    def __init__(self, canvas, target_crs, finished_callback, message_callback=None, label='node'):
        super().__init__(canvas)
        self.canvas = canvas
        self.target_crs = target_crs
        self.finished_callback = finished_callback
        self.message_callback = message_callback
        self.label = str(label or 'node')
        self._active = True
        self.marker = QgsVertexMarker(canvas)
        self.marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
        self.marker.setIconSize(18)
        self.marker.setPenWidth(3)
        self.marker.setColor(QColor(0, 160, 90, 230))
        self.marker.hide()

    def _transform_point(self, point, src_crs, dst_crs):
        if not src_crs or not dst_crs or src_crs == dst_crs:
            return QgsPointXY(point)
        tr = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())
        return QgsPointXY(tr.transform(QgsPointXY(point)))

    def canvasMoveEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if self.marker is None:
            return
        p = QgsPointXY(self.toMapCoordinates(event.pos()))
        self.marker.setCenter(p)
        self.marker.show()

    def canvasPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.button() == Qt.LeftButton:
            if self.marker is None:
                return
            p_canvas = QgsPointXY(self.toMapCoordinates(event.pos()))
            canvas_crs = self.canvas.mapSettings().destinationCrs()
            p_target = self._transform_point(p_canvas, canvas_crs, self.target_crs)
            # Disable before the callback: it unsets this tool immediately.
            self._active = False
            self.finished_callback(p_target, self.target_crs)
            self.clear_drawing()
            if self.message_callback:
                self.message_callback(f"{self.label.capitalize()} added from the map.")
        elif event.button() == Qt.RightButton:
            self.clear_drawing()

    def keyPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.key() == Qt.Key_Escape:
            self.clear_drawing()

    def clear_drawing(self):
        self._active = False
        if self.marker:
            try:
                self.canvas.scene().removeItem(self.marker)
            except Exception:
                pass
            self.marker = None
        self.canvas.refresh()

    def deactivate(self):
        """Stop late move events from accessing an already removed marker."""
        self.clear_drawing()
        super().deactivate()


class ManualProfileNodeTool(QgsMapToolEmitPoint):
    """Interactive map tool used to add a manual node in the profile editor.

    The point is visually snapped to the reference alignment selected in the
    profile editor. The node is created only when the click falls within the
    snap tolerance, keeping chainage and distance consistent with the polyline.
    """
    def __init__(self, canvas, finished_callback, message_callback=None, previous_tool=None, snap_layer=None, snap_tolerance=2.0):
        super().__init__(canvas)
        self.canvas = canvas
        self.finished_callback = finished_callback
        self.message_callback = message_callback
        self.previous_tool = previous_tool
        self.snap_layer = snap_layer
        self.snap_tolerance = float(snap_tolerance or 2.0)
        self.last_snap = None
        self._active = True

        self.marker = QgsVertexMarker(canvas)
        self.marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
        self.marker.setIconSize(22)
        self.marker.setPenWidth(4)
        self.marker.setColor(QColor(0, 150, 255, 230))
        self.marker.hide()

        self.snap_line = QgsRubberBand(canvas, QgsWkbTypes.LineGeometry)
        self.snap_line.setColor(QColor(0, 150, 255, 180))
        self.snap_line.setWidth(2)

    def _ensure_canvas_items(self):
        """Recreate marker and RubberBand items after a clear operation.

        QGIS may still emit a canvasMoveEvent after the marker has been removed
        from the scene during a map tool switch. Without this guard, the tool
        can raise AttributeError: 'NoneType' object has no attribute 'setColor'.
        """
        if not getattr(self, "_active", True):
            return
        if getattr(self, "marker", None) is None:
            self.marker = QgsVertexMarker(self.canvas)
            self.marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
            self.marker.setIconSize(22)
            self.marker.setPenWidth(4)
            self.marker.setColor(QColor(0, 150, 255, 230))
            self.marker.hide()
        if getattr(self, "snap_line", None) is None:
            self.snap_line = QgsRubberBand(self.canvas, QgsWkbTypes.LineGeometry)
            self.snap_line.setColor(QColor(0, 150, 255, 180))
            self.snap_line.setWidth(2)

    def _safe_message(self, text):
        """Send a status message only if the callback target is still valid."""
        if not self.message_callback:
            return
        try:
            self.message_callback(text)
        except RuntimeError:
            # The profile editor/status QLabel may have already been destroyed
            # while QGIS is still dispatching map canvas events. Ignore the
            # stale callback to avoid non-critical warnings.
            pass

    def _transform_point(self, point, src_crs, dst_crs):
        if not src_crs or not dst_crs or src_crs == dst_crs:
            return QgsPointXY(point)
        tr = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())
        return QgsPointXY(tr.transform(QgsPointXY(point)))

    def _candidate_line_geometries(self):
        """Return candidate line geometries for snapping.

        If the layer contains selected features, use them; otherwise, use all
        layer features. This keeps snapping visible even when the alignment is
        made of multiple elements.
        """
        if self.snap_layer is None:
            return []
        feats = []
        try:
            selected = list(self.snap_layer.selectedFeatures())
            feats = selected if selected else list(self.snap_layer.getFeatures())
        except Exception:
            feats = []
        geoms = []
        for f in feats:
            try:
                g = f.geometry()
                if g and not g.isEmpty():
                    geoms.append(g)
            except Exception:
                pass
        return geoms

    def _nearest_snap_point(self, p_canvas):
        """Return ``{'point_canvas': QgsPointXY, 'distance': float}`` on the alignment."""
        try:
            if self.snap_layer is None:
                return None
            canvas_crs = self.canvas.mapSettings().destinationCrs()
            p_layer = self._transform_point(p_canvas, canvas_crs, self.snap_layer.crs())
            p_geom = QgsGeometry.fromPointXY(p_layer)
            best = None
            for line_geom in self._candidate_line_geometries():
                try:
                    near = line_geom.nearestPoint(p_geom)
                    if not near or near.isEmpty():
                        continue
                    d = float(near.distance(p_geom))
                    if best is None or d < best["distance"]:
                        near_pt_layer = QgsPointXY(near.asPoint())
                        near_pt_canvas = self._transform_point(near_pt_layer, self.snap_layer.crs(), canvas_crs)
                        best = {"point_canvas": near_pt_canvas, "distance": d}
                except Exception:
                    continue
            # Also include manually created nodes/outfalls that have not yet
            # been added to the input point layer.
            try:
                extra_nodes = self.extra_nodes_provider() if callable(self.extra_nodes_provider) else []
            except Exception:
                extra_nodes = []
            for item in extra_nodes or []:
                try:
                    node_id = str(item.get("node_id") or item.get("id") or "")
                    if not node_id:
                        continue
                    node_pt = QgsPointXY(float(item.get("x")), float(item.get("y")))
                    src_crs = item.get("crs") or self.node_layer.crs()
                    node_canvas = self._transform_point(node_pt, src_crs, canvas_crs)
                    node_layer_pt = self._transform_point(node_pt, src_crs, self.node_layer.crs())
                    d = QgsGeometry.fromPointXY(node_layer_pt).distance(p_geom)
                    if best is None or d < best["distance"]:
                        best = {
                            "node_id": node_id,
                            "point_canvas": node_canvas,
                            "point_layer": node_layer_pt,
                            "distance": float(d),
                        }
                except Exception:
                    pass
            return best
        except Exception:
            return None

    def canvasMoveEvent(self, event):
        if not getattr(self, "_active", True):
            return
        p = QgsPointXY(self.toMapCoordinates(event.pos()))
        snap = self._nearest_snap_point(p)
        self.last_snap = snap

        self._ensure_canvas_items()

        if getattr(self, "snap_line", None) is not None:
            self.snap_line.reset(QgsWkbTypes.LineGeometry)

        if snap:
            ok = snap["distance"] <= self.snap_tolerance
            color = QColor(0, 150, 255, 230) if ok else QColor(220, 0, 0, 220)
            if getattr(self, "marker", None) is None:
                return
            self.marker.setColor(color)
            self.marker.setIconType(QgsVertexMarker.ICON_CIRCLE)
            self.marker.setIconSize(24 if ok else 20)
            self.marker.setCenter(snap["point_canvas"])
            self.marker.show()

            if getattr(self, "snap_line", None) is not None:
                self.snap_line.setColor(color)
                self.snap_line.addPoint(p, False)
                self.snap_line.addPoint(snap["point_canvas"], True)
                self.snap_line.show()

            if ok:
                self._safe_message(f"Valid snap on alignment - distance {snap['distance']:.2f} m. Left-click to insert the node.")
            else:
                self._safe_message(f"Outside snap tolerance ({snap['distance']:.2f} m > {self.snap_tolerance:.2f} m). Move closer to the alignment.")
        else:
            if getattr(self, "marker", None) is not None:
                self.marker.hide()
            self._safe_message('No valid alignment available for manual node snapping.')
        self.canvas.refresh()

    def canvasPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.button() == Qt.LeftButton:
            p = QgsPointXY(self.toMapCoordinates(event.pos()))
            snap = self._nearest_snap_point(p)
            self.last_snap = snap
            if not snap:
                self._safe_message("Node not inserted: no snap is available. Select the reference alignment in the profile editor.")
                return
            if snap["distance"] > self.snap_tolerance:
                self._safe_message(f"Node not inserted: outside snap tolerance ({snap['distance']:.2f} m > {self.snap_tolerance:.2f} m).")
                return
            self.finished_callback(snap["point_canvas"], self.canvas.mapSettings().destinationCrs())
            self.clear_drawing(restore_tool=True)
            self._safe_message('Manual node acquired and snapped to the alignment.')
        elif event.button() == Qt.RightButton:
            self.clear_drawing(restore_tool=True)
            self._safe_message('Manual node insertion cancelled.')

    def keyPressEvent(self, event):
        if not getattr(self, "_active", True):
            return
        if event.key() == Qt.Key_Escape:
            self.clear_drawing(restore_tool=True)
            self._safe_message('Manual node insertion cancelled.')

    def clear_drawing(self, restore_tool=False):
        self._active = False
        self.message_callback = None
        if getattr(self, "marker", None):
            try:
                self.canvas.scene().removeItem(self.marker)
            except Exception:
                pass
            self.marker = None
        if getattr(self, "snap_line", None):
            try:
                self.snap_line.reset(QgsWkbTypes.LineGeometry)
                self.canvas.scene().removeItem(self.snap_line)
            except Exception:
                pass
            self.snap_line = None
        if restore_tool and getattr(self, "previous_tool", None) is not None:
            try:
                if self.canvas.mapTool() is self:
                    self.canvas.setMapTool(self.previous_tool)
            except Exception:
                pass
        try:
            if self.canvas.mapTool() is self:
                self.canvas.unsetMapTool(self)
        except Exception:
            pass
        self.canvas.refresh()

    def deactivate_tool(self, restore_tool=True):
        """Fully disable this temporary map tool and remove canvas overlays."""
        self.clear_drawing(restore_tool=restore_tool)


# =========================================================
# PROFILE EDITOR - PyQt version embedded in QGIS
# =========================================================
try:
    from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
    from matplotlib.figure import Figure
    MATPLOTLIB_OK = True
except Exception:
    FigureCanvas = None
    Figure = None
    MATPLOTLIB_OK = False


class CurvePreviewDialog(QDialog):
    """Simple dialog used to preview a user-defined tabular curve."""
    def __init__(self, parent, title, x_label, y_label, points):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(760, 520)
        layout = QVBoxLayout(self)

        if not MATPLOTLIB_OK:
            msg = QLabel('Matplotlib is not available in the QGIS Python environment: the chart cannot be displayed.')
            msg.setWordWrap(True)
            layout.addWidget(msg)
        else:
            fig = Figure(figsize=(7.5, 4.8), dpi=100)
            ax = fig.add_subplot(111)
            pts = sorted([(float(x), float(y)) for x, y in points], key=lambda p: p[0])
            xs = [x for x, _y in pts]
            ys = [y for _x, y in pts]
            ax.plot(xs, ys, marker="o", linewidth=1.8)
            ax.set_title(title)
            ax.set_xlabel(x_label)
            ax.set_ylabel(y_label)
            ax.grid(True, alpha=0.30)
            for x, y in pts:
                ax.annotate(f"{x:g}; {y:g}", (x, y), textcoords="offset points", xytext=(5, 5), fontsize=8)
            fig.tight_layout()
            canvas = FigureCanvas(fig)
            layout.addWidget(canvas)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class ExistingNetworkFieldMappingDialog(QDialog):
    """Map arbitrary existing-network fields to Sewer Builder canonical fields."""

    NODE_FIELDS = [
        ("node_id", "Node ID", ["node_id", "id_nodo", "nodo", "id", "name", "nome"]),
        ("ground", "Ground elevation", ["ground_elevation", "elevaz", "quota_terr", "quota_t", "elevation", "q_terr"]),
        ("invert", "Invert level", ["invert_elevation", "q_scorr", "quota_fondo", "invert", "q_fondo"]),
        ("depth", "Excavation depth", ["prof_scav", "excavation_depth", "max_depth", "depth", "prof"]),
    ]
    CONDUIT_FIELDS = [
        ("link_id", "Conduit ID", ["cond_id", "link_id", "id_cond", "id", "name", "nome"]),
        ("from_node", "Upstream node ID", ["id_monte", "from_node", "nodo_monte", "from", "da"]),
        ("to_node", "Downstream node ID", ["id_valle", "to_node", "nodo_valle", "to", "a"]),
        ("z_from", "Upstream invert", ["z_monte", "invert_up", "up_invert", "inlet_elev"]),
        ("z_to", "Downstream invert", ["z_valle", "invert_down", "down_invert", "outlet_elev"]),
        ("diameter", "Diameter [m]", ["diam_m", "diameter", "diametro", "geom1", "d"]),
        ("slope", "Slope [m/m]", ["slope", "pendenza", "i"]),
        ("length", "Length [m]", ["length", "lenght", "lunghezza", "len"]),
        ("roughness", "Manning roughness", ["roughness", "manning", "n"]),
        ("material", "Material", ["materiale", "material", "mat"]),
    ]

    def __init__(self, parent, node_layer, conduit_layer):
        super().__init__(parent)
        self.setWindowTitle("Existing network - field mapping")
        self.resize(720, 650)
        self.node_layer = node_layer
        self.conduit_layer = conduit_layer
        self.combos = {}
        layout = QVBoxLayout(self)
        note = QLabel(
            "Confirm the fields used by the existing network. Leave a field on <Not available> "
            "when the information is missing: Sewer Builder will reconstruct it where possible and record its source."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.addWidget(self._mapping_group("Node layer", "node", node_layer, self.NODE_FIELDS))
        page_layout.addWidget(self._mapping_group("Conduit layer", "conduit", conduit_layer, self.CONDUIT_FIELDS))
        page_layout.addStretch(1)
        scroll.setWidget(page)
        layout.addWidget(scroll)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _mapping_group(self, title, prefix, layer, definitions):
        box = QGroupBox(title)
        form = QFormLayout(box)
        names = list(layer.fields().names())
        lowered = {str(name).strip().lower(): name for name in names}
        for key, label, aliases in definitions:
            combo = QComboBox()
            combo.addItem("<Not available>", "")
            for name in names:
                combo.addItem(name, name)
            guessed = next((lowered[a.lower()] for a in aliases if a.lower() in lowered), "")
            if guessed:
                combo.setCurrentIndex(combo.findData(guessed))
            self.combos[f"{prefix}.{key}"] = combo
            form.addRow(label + ":", combo)
        return box

    def mapping(self):
        return {key: str(combo.currentData() or "") for key, combo in self.combos.items()}


class ExistingConduitEditorDialog(QDialog):
    """Editable table for the normalized conduits of an imported network."""

    COLUMNS = [
        ("cond_id", "Conduit ID", False),
        ("id_monte", "Upstream node", False),
        ("id_valle", "Downstream node", False),
        ("z_monte", "Upstream invert [m]", True),
        ("z_valle", "Downstream invert [m]", True),
        ("length", "Length [m]", True),
        ("pendenza", "Slope [m/m]", True),
        ("diam_m", "Diameter [m]", True),
        ("roughness", "Manning n", True),
        ("materiale", "Material", False),
    ]

    def __init__(self, parent, conduit_layer, node_layer):
        super().__init__(parent)
        self.conduit_layer = conduit_layer
        self.node_ids = {
            str(parent.attr(feature, ["node_id", "NODE_ID", "id", "ID"]))
            for feature in node_layer.getFeatures()
            if parent.attr(feature, ["node_id", "NODE_ID", "id", "ID"]) is not None
        }
        self.original_by_fid = {}
        self.previous_manual_by_fid = {}
        self.setWindowTitle("Existing network - edit conduit fields")
        self.resize(1200, 620)
        layout = QVBoxLayout(self)
        note = QLabel(
            "Edit the imported conduit attributes directly. Decimal commas are accepted. "
            "Conduit IDs must be unique and the upstream/downstream IDs must exist in the verified node layer."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels([label for _field, label, _numeric in self.COLUMNS])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        self._load_rows()
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save_changes)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _load_rows(self):
        features = list(self.conduit_layer.getFeatures())
        self.table.setRowCount(len(features))
        for row, feature in enumerate(features):
            self.original_by_fid[int(feature.id())] = {
                field_name: (feature[field_name] if field_name in feature.fields().names() else None)
                for field_name, _label, _numeric in self.COLUMNS
            }
            previous_manual = feature["manual_fields"] if "manual_fields" in feature.fields().names() else ""
            self.previous_manual_by_fid[int(feature.id())] = {
                value.strip() for value in str(previous_manual or "").split(",") if value.strip()
            }
            for col, (field_name, _label, _numeric) in enumerate(self.COLUMNS):
                value = feature[field_name] if field_name in feature.fields().names() else ""
                item = QTableWidgetItem("" if value is None else str(value))
                if col == 0:
                    item.setData(Qt.UserRole, int(feature.id()))
                self.table.setItem(row, col, item)

    def _cell(self, row, col):
        item = self.table.item(row, col)
        return str(item.text()).strip() if item is not None else ""

    def save_changes(self):
        try:
            parsed_rows = []
            used_ids = set()
            for row in range(self.table.rowCount()):
                conduit_id = self._cell(row, 0)
                from_node = self._cell(row, 1)
                to_node = self._cell(row, 2)
                if not conduit_id:
                    raise Exception(f"Row {row + 1}: conduit ID is required.")
                if conduit_id in used_ids:
                    raise Exception(f"Duplicate conduit ID: '{conduit_id}'.")
                used_ids.add(conduit_id)
                if from_node not in self.node_ids:
                    raise Exception(f"Conduit '{conduit_id}': upstream node '{from_node}' does not exist.")
                if to_node not in self.node_ids:
                    raise Exception(f"Conduit '{conduit_id}': downstream node '{to_node}' does not exist.")
                if from_node == to_node:
                    raise Exception(f"Conduit '{conduit_id}': upstream and downstream nodes cannot coincide.")
                values = {
                    "cond_id": conduit_id, "id_monte": from_node, "id_valle": to_node,
                    "from_node": from_node, "to_node": to_node,
                }
                for col, (field_name, _label, numeric) in enumerate(self.COLUMNS[3:], start=3):
                    text_value = self._cell(row, col)
                    if numeric:
                        value = _to_float(text_value, None)
                        if text_value and value is None:
                            raise Exception(f"Conduit '{conduit_id}': invalid numeric value in '{field_name}'.")
                        values[field_name] = value
                    else:
                        values[field_name] = text_value
                if values.get("length") is not None and values["length"] <= 0:
                    raise Exception(f"Conduit '{conduit_id}': length must be greater than zero.")
                if values.get("diam_m") is not None and values["diam_m"] <= 0:
                    raise Exception(f"Conduit '{conduit_id}': diameter must be greater than zero.")
                if values.get("roughness") is not None and values["roughness"] <= 0:
                    raise Exception(f"Conduit '{conduit_id}': Manning roughness must be greater than zero.")
                feature_id = int(self.table.item(row, 0).data(Qt.UserRole))
                original = self.original_by_fid.get(feature_id, {})
                changed_fields = []
                for field_name, _label, numeric in self.COLUMNS:
                    new_value = values.get(field_name)
                    old_value = original.get(field_name)
                    if numeric:
                        new_number = _to_float(new_value, None)
                        old_number = _to_float(old_value, None)
                        if (new_number is None) != (old_number is None) or (
                            new_number is not None and old_number is not None and abs(new_number - old_number) > 1e-12
                        ):
                            changed_fields.append(field_name)
                    elif str(new_value or "").strip() != str(old_value or "").strip():
                        changed_fields.append(field_name)
                changed_fields = sorted(set(changed_fields) | self.previous_manual_by_fid.get(feature_id, set()))
                parsed_rows.append((feature_id, values, changed_fields))

            indexes = {
                name: self.conduit_layer.fields().indexFromName(name)
                for name in self.conduit_layer.fields().names()
            }
            self.conduit_layer.startEditing()
            for feature_id, values, changed_fields in parsed_rows:
                aliases = {
                    "length": ["length", "Lenght"],
                    "pendenza": ["pendenza", "Slope"],
                }
                for field_name, value in values.items():
                    targets = aliases.get(field_name, [field_name])
                    for target in targets:
                        field_index = indexes.get(target, -1)
                        if field_index >= 0:
                            self.conduit_layer.changeAttributeValue(feature_id, field_index, value)
                for target, value in [
                    ("diameter_src", "manual"), ("edit_source", "manual"),
                    ("manual_fields", ",".join(changed_fields)), ("qa_status", "MANUAL_EDIT")
                ]:
                    field_index = indexes.get(target, -1)
                    if field_index >= 0:
                        self.conduit_layer.changeAttributeValue(feature_id, field_index, value)
            if not self.conduit_layer.commitChanges():
                self.conduit_layer.rollBack()
                raise Exception("The manual conduit changes could not be saved.")
            self.conduit_layer.triggerRepaint()
            self.accept()
        except Exception as error:
            QMessageBox.critical(self, "Conduit field editor", str(error))


MATERIALI_DIAMETRI = {
    "PVC": [160, 200, 250, 315, 400, 500, 630, 800],
    "CLS": [300, 400, 500, 600, 800, 1200, 1500, 1800, 2000],
    "GRES": [150, 200, 250, 300, 350, 400, 500, 600],
    "Polietilene strutturato AD": [170, 218, 273, 300, 344, 400, 427, 500, 533, 600, 691, 800, 855, 1024],
}

COEFF_K_MATERIALE = {
    "PVC": 100.0,
    "CLS": 80.0,
    "GRES": 80.0,
    "Polietilene strutturato AD": 80.0,
}

COSTO_SCAVO = {
    "A": [
        (0.0, 1.5, 0, 315, 35.11, "E.3.06.01"), (0.0, 1.5, 315, 630, 43.31, "E.3.06.05"),
        (1.5, 2.0, 0, 350, 65.38, "E.3.06.21"), (1.5, 2.0, 350, 630, 73.02, "E.3.06.15"),
        (2.0, 2.5, 0, 350, 76.47, "E.3.06.21"), (2.0, 2.5, 350, 630, 97.83, "E.3.06.25"),
        (2.5, 3.0, 0, 350, 87.60, "E.3.06.31"), (2.5, 3.0, 350, 630, 111.44, "E.3.06.35"),
        (3.0, 3.5, 0, 350, 109.89, "E.3.06.41"), (3.0, 3.5, 350, 630, 128.69, "E.3.06.45"),
        (3.5, 4.0, 0, 350, 122.31, "E.3.06.51"), (3.5, 4.0, 350, 630, 142.78, "E.3.06.55"),
        (4.0, 4.5, 0, 350, 144.10, "E.3.06.61"), (4.0, 4.5, 350, 630, 166.21, "E.3.06.65"),
    ],
    "B": [
        (0.0, 1.5, 0, 315, 81.89, "E.3.06.02"), (0.0, 1.5, 315, 630, 86.61, "E.3.06.06"),
        (1.5, 2.0, 0, 350, 144.61, "E.3.06.12"), (1.5, 2.0, 350, 630, 153.54, "E.3.06.16"),
        (2.0, 2.5, 0, 350, 183.52, "E.3.06.22"), (2.0, 2.5, 350, 630, 228.29, "E.3.06.26"),
        (2.5, 3.0, 0, 350, 222.47, "E.3.06.32"), (2.5, 3.0, 350, 630, 277.80, "E.3.06.36"),
        (3.0, 3.5, 0, 350, 288.22, "E.3.06.42"), (3.0, 3.5, 350, 630, 330.94, "E.3.06.46"),
        (3.5, 4.0, 0, 350, 331.12, "E.3.06.52"), (3.5, 4.0, 350, 630, 380.91, "E.3.06.56"),
        (4.0, 4.5, 0, 350, 396.52, "E.3.06.62"), (4.0, 4.5, 350, 630, 453.21, "E.3.06.66"),
    ],
    "C": [
        (0.0, 1.5, 0, 315, 115.16, "E.3.06.03"), (0.0, 1.5, 315, 630, 123.47, "E.3.06.07"),
        (1.5, 2.0, 0, 350, 181.17, "E.3.06.13"), (1.5, 2.0, 350, 630, 193.73, "E.3.06.17"),
        (2.0, 2.5, 0, 350, 220.09, "E.3.06.23"), (2.0, 2.5, 350, 630, 275.72, "E.3.06.27"),
        (2.5, 3.0, 0, 350, 259.03, "E.3.06.33"), (2.5, 3.0, 350, 630, 325.25, "E.3.06.37"),
        (3.0, 3.5, 0, 350, 328.42, "E.3.06.43"), (3.0, 3.5, 350, 630, 378.38, "E.3.06.47"),
        (3.5, 4.0, 0, 350, 371.33, "E.3.06.53"), (3.5, 4.0, 350, 630, 428.33, "E.3.06.57"),
        (4.0, 4.5, 0, 350, 439.14, "E.3.06.53"), (4.0, 4.5, 350, 630, 503.21, "E.3.06.67"),
    ],
}

COSTO_CONDOTTA = {
    "CLS": [(300, 66.17, "G.1.12.03"), (400, 79.35, "G.1.12.04"), (500, 99.27, "G.1.12.05"), (600, 124.05, "G.1.12.06"), (800, 276.12, "G.1.12.08"), (1000, 314.07, "G.1.12.10"), (1200, 462.08, "G.1.12.12"), (1400, 628.13, "G.1.12.14")],
    "PVC": [(160, 27.13, "G.1.13.90"), (200, 39.69, "G.1.13.91"), (250, 57.56, "G.1.13.92"), (315, 88.43, "G.1.13.93"), (400, 139.82, "G.1.13.94"), (500, 286.13, "G.1.13.95"), (630, 340.90, "G.1.13.96"), (800, 702.95, "G.1.13.97")],
    "GRES": [(150, 32.18, "G.1.11.100"), (200, 50.66, "G.1.11.101"), (250, 75.96, "G.1.11.102"), (300, 98.78, "G.1.11.103"), (350, 141.75, "G.1.11.104"), (400, 162.82, "G.1.11.105"), (500, 215.84, "G.1.11.106"), (630, 284.12, "G.1.11.107")],
}


_VELOCITY_KEYS = ("SWMMSewerBuilder/velocity_min_ms", "SWMMSewerBuilder/velocity_max_ms")


def velocity_limits():
    """(minimum self-cleaning, maximum) conduit velocity [m/s], shared by the
    profile checks, the SWMM runs, the optimizer and the coordinated sizing
    (remembered between sessions)."""
    from qgis.PyQt.QtCore import QSettings

    store = QSettings()
    values = []
    for key, default in zip(_VELOCITY_KEYS, (velocity_checks.MIN_VELOCITY_MS, velocity_checks.MAX_VELOCITY_MS)):
        values.append(_to_float(store.value(key, default), default))
    return values[0], values[1]


def save_velocity_limits(min_ms, max_ms):
    from qgis.PyQt.QtCore import QSettings

    store = QSettings()
    store.setValue(_VELOCITY_KEYS[0], float(min_ms))
    store.setValue(_VELOCITY_KEYS[1], float(max_ms))


def velocity_spinboxes(parent=None):
    """Two spin boxes (minimum, maximum velocity) loaded with the shared limits."""
    low, high = velocity_limits()
    boxes = []
    for value, tip in ((low, "Minimum (self-cleaning) velocity that every conduit must reach with the design "
                             "storm. 0 = not checked."),
                       (high, "Maximum velocity allowed in the conduits (wear of the pipe wall). 0 = not checked.")):
        box = QDoubleSpinBox(parent)
        box.setRange(0.0, 20.0)
        box.setDecimals(2)
        box.setSingleStep(0.1)
        box.setSuffix(" m/s")
        box.setSpecialValueText("no check")
        box.setValue(value)
        box.setToolTip(tip)
        boxes.append(box)
    return boxes


def velocity_row(min_box, max_box):
    row = QHBoxLayout()
    row.addWidget(QLabel("min"))
    row.addWidget(min_box)
    row.addWidget(QLabel("max"))
    row.addWidget(max_box)
    return row


def _to_float(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(str(v).replace(",", "."))
    except Exception:
        return default


def _geom_circolare(D, h_rel):
    r = D / 2.0
    if h_rel <= 0:
        return 0.0, 0.0, 0.0
    if h_rel >= 1:
        A = math.pi * r ** 2
        P = 2.0 * math.pi * r
        return A, P, A / P if P > 0 else 0.0
    h = h_rel * D
    theta = 2.0 * math.acos((r - h) / r)
    A = 0.5 * r ** 2 * (theta - math.sin(theta))
    P = r * theta
    return A, P, A / P if P > 0 else 0.0


def _portata_circolare(D, K, pendenza, h_rel):
    A, P, R = _geom_circolare(D, h_rel)
    if A <= 0 or R <= 0 or pendenza <= 0 or K <= 0:
        return 0.0
    return K * A * (R ** (2.0 / 3.0)) * math.sqrt(pendenza)


def _trova_tirante_reale(D, K, pendenza, Q, tol=1e-8, max_iter=100):
    if D <= 0 or K <= 0 or pendenza <= 0 or Q <= 0:
        return None, None, False
    q_full = _portata_circolare(D, K, pendenza, 1.0)
    if q_full <= 0 or Q > q_full:
        return None, q_full, False
    lo, hi = 1e-6, 1.0
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        q_mid = _portata_circolare(D, K, pendenza, mid)
        if abs(q_mid - Q) < tol:
            return mid, q_mid, True
        if q_mid < Q:
            lo = mid
        else:
            hi = mid
    mid = 0.5 * (lo + hi)
    q_mid = _portata_circolare(D, K, pendenza, mid)
    return mid, q_mid, True


def _costo_scavo_stratificato(tipo_raw, prof_valle, prof_monte, lunghezza, diam_m):
    tipo = str(tipo_raw or "").strip().upper()
    if tipo not in COSTO_SCAVO:
        return None, "", ""
    try:
        prof_valle = float(prof_valle); prof_monte = float(prof_monte); lunghezza = float(lunghezza); diam_m = float(diam_m)
    except Exception:
        return None, "", ""
    if lunghezza <= 0 or diam_m <= 0:
        return None, "", ""
    diam_mm = diam_m * 1000.0
    fasce = [(a, b, c, cod) for a, b, dmin, dmax, c, cod in COSTO_SCAVO[tipo] if dmin <= diam_mm <= dmax]
    if not fasce:
        return None, "", ""
    fasce.sort(key=lambda x: x[0])
    p0, p1 = min(prof_valle, prof_monte), max(prof_valle, prof_monte)
    if abs(p1 - p0) < 1e-9:
        for a, b, costo_ml, cod in fasce:
            if a <= prof_valle <= b:
                tot = lunghezza * costo_ml
                return round(tot, 2), cod, f"DEPTH BAND {a:.2f}-{b:.2f} m | L={lunghezza:.2f} m | {cod} | {lunghezza:.2f} x {costo_ml:.2f} = {tot:.2f} EUR"
        return None, "", ""
    grad = (p1 - p0) / lunghezza
    tot = 0.0; codici = []; dettagli = []
    for a, b, costo_ml, cod in fasce:
        h0, h1 = max(p0, a), min(p1, b)
        if h1 <= h0:
            continue
        li = (h1 - h0) / grad
        parz = li * costo_ml
        tot += parz; codici.append(cod)
        dettagli.append(f"DEPTH BAND {a:.2f}-{b:.2f} m | length={li:.2f} m | {cod} | {li:.2f} x {costo_ml:.2f} = {parz:.2f} EUR")
    if tot <= 0:
        return None, "", ""
    return round(tot, 2), " + ".join(codici), " || ".join(dettagli) + f" || TOTAL={tot:.2f} EUR"


def _costo_posa(materiale, diam_m):
    mat = str(materiale or "").strip().upper()
    if mat not in COSTO_CONDOTTA:
        return None, ""
    try:
        dn = int(round(float(diam_m) * 1000.0))
    except Exception:
        return None, ""
    for d, costo, cod in COSTO_CONDOTTA[mat]:
        if d == dn:
            return costo, cod
    return None, ""


class ProfileEditorDialog(QDialog):
    """Integrated sewer longitudinal profile editor for the QGIS plugin.

    Implements the main workflow of the desktop Sewer Builder application:
    downstream-to-upstream computation, invert drops, slope edits, diameter
    upgrades, undo handling, hydraulic checks, profile table, and plot.
    """
    def __init__(self, parent_builder, point_layer, outdir, parent=None, allow_manual_nodes=True, profile_mode="standard"):
        super().__init__(parent)
        self.builder = parent_builder
        self.point_layer = point_layer
        self.outdir = outdir or os.path.expanduser("~")
        self.rows = []
        self.undo_stack = []
        self.invert_drag = None
        self.output_layer = None
        self.allow_manual_nodes = True  # Keep manual GIS node insertion available in all profile editor workflows.
        self.profile_mode = str(profile_mode or "standard")
        self.setWindowTitle('Longitudinal Profile Editor - Sewer Builder QGIS')
        self.resize(1450, 850)
        self._load_rows_from_layer()
        self._prepare_existing_profile_mode()
        self._build_ui()
        # If the manhole layer already contains the connection invert at the downstream node
        # (for example, a proposed sewer snapped to an existing conduit), use it as Hi.
        try:
            if self.rows and self.rows[-1].get("invert_elevation") is not None:
                self.txt_hi_prof.setText(f"{float(self.rows[-1]['invert_elevation']):.3f}")
        except Exception:
            pass
        self._refresh_all()

    @staticmethod
    def _is_original_invert_source(source):
        """Return True only for elevations supplied by the imported network."""
        value = str(source or "").strip().lower()
        return value in ("attribute", "conduit", "new_branch") or value.startswith("profile_editor")

    def _prepare_existing_profile_mode(self):
        """Preserve imported elevations and separate rebuild/assisted workflows."""
        if self.profile_mode not in ("rebuild", "assisted", "review"):
            return
        for row in self.rows:
            known = self._is_original_invert_source(row.get("invert_source"))
            row["original_invert"] = bool(known)
            if self.profile_mode == "rebuild":
                row["quota_fissa"] = False
                row["invert_elevation"] = None
                row["profile_change_source"] = "unresolved"
            elif known:
                row["quota_fissa"] = True
                row["profile_change_source"] = "original"
            else:
                row["quota_fissa"] = False
                row["invert_elevation"] = None
                row["profile_change_source"] = "unresolved"

        if self.profile_mode == "rebuild":
            self._build_complete_profile_suggestion()
        elif self.profile_mode in ("assisted", "review"):
            self._build_assisted_suggestions()

    def _build_complete_profile_suggestion(self):
        """Display an editable initial proposal when the branch has no invert data."""
        if not self.rows:
            return
        try:
            default_depth = float(self.builder.spn_existing_depth.value())
        except Exception:
            default_depth = 1.50
        default_slope = 0.005
        last_ground = _to_float(self.rows[-1].get("ground_elevation"), 0.0) or 0.0
        self.rows[-1]["invert_elevation"] = last_ground - default_depth
        self.rows[-1]["pendenza"] = default_slope
        self.rows[-1]["profile_change_source"] = "suggested"
        for i in range(len(self.rows) - 2, -1, -1):
            x0 = float(self.rows[i].get("pk", 0.0) or 0.0)
            x1 = float(self.rows[i + 1].get("pk", x0) or x0)
            length = max(0.0, x1 - x0)
            self.rows[i]["invert_elevation"] = float(self.rows[i + 1]["invert_elevation"]) + default_slope * length
            self.rows[i]["pendenza"] = default_slope
            self.rows[i]["profile_change_source"] = "suggested"
        for row in self.rows:
            ground = _to_float(row.get("ground_elevation"), 0.0) or 0.0
            row["excavation_depth"] = ground - float(row["invert_elevation"])

    def _build_assisted_suggestions(self):
        """Interpolate gaps between known inverts and extend open ends."""
        if len(self.rows) < 2:
            return
        anchors = [i for i, row in enumerate(self.rows) if row.get("quota_fissa") and row.get("invert_elevation") is not None]
        if not anchors:
            # The user may explicitly request assisted completion even for a
            # branch without reliable constraints. Keep the editor useful by
            # showing the same blue preliminary proposal used by full rebuild.
            self._build_complete_profile_suggestion()
            return
        default_slope = 0.005

        # Intervals bounded by two measured/imported elevations.
        for left, right in zip(anchors[:-1], anchors[1:]):
            x0 = float(self.rows[left].get("pk", 0.0) or 0.0)
            x1 = float(self.rows[right].get("pk", x0) or x0)
            z0 = float(self.rows[left]["invert_elevation"])
            z1 = float(self.rows[right]["invert_elevation"])
            length = x1 - x0
            slope = (z0 - z1) / length if length > 0 else default_slope
            for i in range(left + 1, right):
                fraction = (float(self.rows[i].get("pk", x0) or x0) - x0) / length if length > 0 else 0.0
                self.rows[i]["invert_elevation"] = z0 + (z1 - z0) * fraction
                self.rows[i]["profile_change_source"] = "suggested"
            for i in range(left + 1, right + 1):
                self.rows[i]["pendenza"] = slope

        # Open upstream/downstream ends use the closest valid interval slope,
        # falling back to the project suggestion when only one anchor exists.
        first, last = anchors[0], anchors[-1]
        upstream_slope = _to_float(self.rows[first + 1].get("pendenza"), default_slope) if first + 1 < len(self.rows) else default_slope
        downstream_slope = _to_float(self.rows[last].get("pendenza"), default_slope) if last > 0 else default_slope
        upstream_slope = upstream_slope if upstream_slope is not None else default_slope
        downstream_slope = downstream_slope if downstream_slope is not None else default_slope
        for i in range(first - 1, -1, -1):
            length = float(self.rows[i + 1].get("pk", 0.0) or 0.0) - float(self.rows[i].get("pk", 0.0) or 0.0)
            self.rows[i]["invert_elevation"] = float(self.rows[i + 1]["invert_elevation"]) + upstream_slope * max(length, 0.0)
            self.rows[i + 1]["pendenza"] = upstream_slope
            self.rows[i]["profile_change_source"] = "suggested"
        for i in range(last + 1, len(self.rows)):
            length = float(self.rows[i].get("pk", 0.0) or 0.0) - float(self.rows[i - 1].get("pk", 0.0) or 0.0)
            self.rows[i]["invert_elevation"] = float(self.rows[i - 1]["invert_elevation"]) - downstream_slope * max(length, 0.0)
            self.rows[i]["pendenza"] = downstream_slope
            self.rows[i]["profile_change_source"] = "suggested"

        for row in self.rows:
            if row.get("invert_elevation") is not None:
                ground = _to_float(row.get("ground_elevation"), 0.0) or 0.0
                row["excavation_depth"] = ground - float(row["invert_elevation"])

    def _attr(self, f, names, default=None):
        fs = f.fields().names()
        for n in names:
            if n in fs and f[n] not in [None, ""]:
                return f[n]
        return default

    def _attr_float(self, f, names, default=None):
        return _to_float(self._attr(f, names, None), default)

    def _load_rows_from_layer(self):
        tmp = []
        for i, f in enumerate(self.point_layer.getFeatures()):
            g = f.geometry()
            if not g or g.isEmpty():
                continue
            pk = self._attr_float(f, ["pk", "PK"], None)
            if pk is None:
                pk = float(i)
            dist = self._attr_float(f, ["Distance", "distanza", "DISTANZA"], 0.0)
            elev = self._attr_float(f, ["ground_elevation", "elevaz", "quota_terr", "ELEVATION"], 0.0)
            nid = self._attr(f, ["node_id", "NODE_ID", "Id", "ID", "id"], str(i + 1))
            profile_source = str(self._attr(f, ["profile_src", "profile_change_source"], "") or "").strip().lower()
            manual_modified_fields = {
                value.strip() for value in str(self._attr(f, ["manual_fields"], "") or "").split(",")
                if value.strip()
            }
            invert_source = str(self._attr(f, ["source_invert"], "") or "").strip().lower()
            if not profile_source:
                if "manual" in invert_source:
                    profile_source = "manual"
                elif any(token in invert_source for token in ("interpol", "default", "conduit", "calculated", "automatic")):
                    profile_source = "automatic"
            tmp.append({
                "geometry": QgsGeometry(g), "node_id": str(nid), "pk": float(pk), "Distance": float(dist or 0.0),
                "ground_elevation": float(elev or 0.0), "invert_elevation": self._attr_float(f, ["invert_elevation", "q_scorr", "quota_fondo"], None),
                "excavation_depth": self._attr_float(f, ["excavation_depth", "prof_scav"], None), "pendenza": self._attr_float(f, ["pendenza", "Slope"], None),
                "D": self._attr_float(f, ["D", "diam_m", "diametro"], None), "Q": self._attr_float(f, ["Q", "Q_m3s"], None),
                "K": self._attr_float(f, ["K"], None), "materiale": str(self._attr(f, ["materiale", "MATERIALE"], "")),
                "tipo_scavo": str(self._attr(f, ["tipo_scavo", "tipo"], "A")), "salto_fondo": self._attr_float(f, ["salto_fondo", "salto_f"], 0.0),
                "larghezza_scavo": self._attr_float(f, ["larghezza_scavo", "largh_sc"], 1.0),
                "quota_fissa": bool(int(_to_float(self._attr(f, ["quota_fissa", "q_fissa", "fixed_q"], 0), 0) or 0)),
                "nodo_manuale": bool(int(_to_float(self._attr(f, ["nodo_man", "manuale", "manual_node"], 0), 0) or 0)),
                "profile_change_source": profile_source,
                "invert_source": invert_source,
                "manual_modified_fields": manual_modified_fields,
            })
        tmp.sort(key=lambda r: r["pk"])
        # Recompute Distanza from the difference between chainages if the field is not valid.
        prev = None
        for r in tmp:
            if prev is None:
                r["Distance"] = 0.0
            elif not r.get("Distance") or r.get("Distance") < 0:
                r["Distance"] = max(0.0, r["pk"] - prev)
            prev = r["pk"]
        self.rows = tmp

    def _build_ui(self):
        main = QVBoxLayout(self)
        splitter = QSplitter(Qt.Horizontal)
        main.addWidget(splitter)

        left_scroll = QScrollArea(); left_scroll.setWidgetResizable(True); left_scroll.setMinimumWidth(390)
        left = QGroupBox('Profile commands')
        left_layout = QVBoxLayout(left)
        left_scroll.setWidget(left)
        splitter.addWidget(left_scroll)

        if self.profile_mode in ("rebuild", "assisted", "review"):
            mode_titles = {
                "rebuild": "Complete reconstruction",
                "assisted": "Assisted completion",
                "review": "Profile verification and editing",
            }
            mode_box = QGroupBox("Existing network profile mode")
            mode_layout = QVBoxLayout(mode_box)
            self.lbl_profile_mode = QLabel(mode_titles[self.profile_mode])
            self.lbl_profile_mode.setStyleSheet("font-weight: 600;")
            self.lbl_profile_mode_help = QLabel()
            self.lbl_profile_mode_help.setWordWrap(True)
            if self.profile_mode == "rebuild":
                self.lbl_profile_mode_help.setText(
                    "No reliable invert elevation is used as a constraint. A blue preliminary profile is displayed immediately using the configured default depth and reference slope. Set the downstream elevation and slope, then compute or edit the profile as for a new network."
                )
            else:
                self.lbl_profile_mode_help.setText(
                    "Black nodes are original fixed elevations. Blue segments are suggested reconstructions between known elevations or extensions from the nearest constraint. You can edit slopes, node elevations and drops while viewing the profile."
                )
            mode_layout.addWidget(self.lbl_profile_mode)
            mode_layout.addWidget(self.lbl_profile_mode_help)
            left_layout.addWidget(mode_box)

        box1 = QGroupBox('1) Initial data')
        f1 = QFormLayout(box1)
        self.spn_q = QDoubleSpinBox(); self.spn_q.setRange(0.0, 1000000.0); self.spn_q.setDecimals(3); self.spn_q.setValue(10.0); self.spn_q.setSuffix(" l/s")
        self.txt_hi_prof = QLineEdit(""); self.txt_hi_prof.setPlaceholderText("if empty: last ground elevation - 1 m")
        self.spn_pendenza = QDoubleSpinBox(); self.spn_pendenza.setRange(0.00001, 1.0); self.spn_pendenza.setDecimals(5); self.spn_pendenza.setValue(0.005)
        self.spn_larghezza = QDoubleSpinBox(); self.spn_larghezza.setRange(0.1, 20.0); self.spn_larghezza.setDecimals(2); self.spn_larghezza.setValue(1.0)
        self.cmb_materiale = QComboBox(); self.cmb_materiale.addItems(list(MATERIALI_DIAMETRI.keys())); self.cmb_materiale.currentTextChanged.connect(self._update_dn_lists)
        self.cmb_dn = QComboBox(); self.cmb_tipo_scavo = QComboBox(); self.cmb_tipo_scavo.addItems(list(COSTO_SCAVO.keys()))
        f1.addRow('Flow Q', self.spn_q); f1.addRow('Downstream invert Hi [m]', self.txt_hi_prof); f1.addRow('Slope [m/m]', self.spn_pendenza)
        f1.addRow('Excavation width [m]', self.spn_larghezza); f1.addRow('Material', self.cmb_materiale); f1.addRow('DN diameter [mm]', self.cmb_dn); f1.addRow('Excavation type', self.cmb_tipo_scavo)
        btn_calc = QPushButton('Compute / update profile'); btn_calc.clicked.connect(self.calculate_initial_profile); f1.addRow(btn_calc)
        self.spn_v_min, self.spn_v_max = velocity_spinboxes(self)
        f1.addRow('Velocity limits', velocity_row(self.spn_v_min, self.spn_v_max))
        btn_ver = QPushButton('Run 80% filling + velocity checks'); btn_ver.clicked.connect(self.run_checks); f1.addRow(btn_ver)
        self.btn_undo = QPushButton('↶ Undo last change'); self.btn_undo.clicked.connect(self.undo); f1.addRow(self.btn_undo)
        left_layout.addWidget(box1)

        box2 = QGroupBox('2) Dynamic edits')
        g = QGridLayout(box2)
        self.txt_drop_node = QLineEdit(); self.spn_drop = QDoubleSpinBox(); self.spn_drop.setRange(-10.0, 10.0); self.spn_drop.setDecimals(3); self.spn_drop.setValue(0.20)
        self.txt_slope_from_node = QLineEdit(); self.txt_slope_from_node.setPlaceholderText("first node of interval")
        self.txt_slope_node = QLineEdit(); self.txt_slope_node.setPlaceholderText("last node of interval")
        self.spn_new_slope = QDoubleSpinBox(); self.spn_new_slope.setRange(-1.0, 1.0); self.spn_new_slope.setDecimals(5); self.spn_new_slope.setValue(0.005)
        self.txt_diam_node = QLineEdit(); self.cmb_new_dn = QComboBox(); self.spn_new_width = QDoubleSpinBox(); self.spn_new_width.setRange(0.1, 20.0); self.spn_new_width.setDecimals(2); self.spn_new_width.setValue(1.0)
        g.addWidget(QLabel('Invert drop after node_id'), 0, 0); g.addWidget(self.txt_drop_node, 0, 1); g.addWidget(QLabel('Drop [m]'), 1, 0); g.addWidget(self.spn_drop, 1, 1)
        b_drop = QPushButton('Insert invert drop'); b_drop.clicked.connect(self.insert_drop); g.addWidget(b_drop, 2, 0, 1, 2)
        g.addWidget(QLabel('Slope from node_id'), 3, 0); g.addWidget(self.txt_slope_from_node, 3, 1)
        g.addWidget(QLabel('Slope to node_id'), 4, 0); g.addWidget(self.txt_slope_node, 4, 1)
        g.addWidget(QLabel('New slope'), 5, 0); g.addWidget(self.spn_new_slope, 5, 1)
        b_sl = QPushButton('Edit slope in selected interval'); b_sl.clicked.connect(self.modify_slope); g.addWidget(b_sl, 6, 0, 1, 2)
        self.txt_invert_node = QLineEdit()
        self.spn_new_invert = QDoubleSpinBox(); self.spn_new_invert.setRange(-10000.0, 10000.0); self.spn_new_invert.setDecimals(3)
        g.addWidget(QLabel('Node_id for invert elevation'), 7, 0); g.addWidget(self.txt_invert_node, 7, 1)
        g.addWidget(QLabel('New invert elevation [m]'), 8, 0); g.addWidget(self.spn_new_invert, 8, 1)
        b_inv = QPushButton('Set node invert elevation'); b_inv.clicked.connect(self.set_node_invert); g.addWidget(b_inv, 9, 0, 1, 2)
        g.addWidget(QLabel('Diameter from node_id'), 10, 0); g.addWidget(self.txt_diam_node, 10, 1); g.addWidget(QLabel('New DN [mm]'), 11, 0); g.addWidget(self.cmb_new_dn, 11, 1)
        g.addWidget(QLabel('New width [m]'), 12, 0); g.addWidget(self.spn_new_width, 12, 1)
        b_dn = QPushButton('Increase diameter'); b_dn.clicked.connect(self.increase_diameter); g.addWidget(b_dn, 13, 0, 1, 2)

        if self.profile_mode in ("assisted", "review"):
            self.txt_slope_suggestions = QTextEdit()
            self.txt_slope_suggestions.setReadOnly(True)
            self.txt_slope_suggestions.setMaximumHeight(115)
            self.txt_slope_suggestions.setPlainText(self._slope_suggestion_text())
            g.addWidget(QLabel('Suggested slopes between fixed nodes'), 14, 0, 1, 2)
            g.addWidget(self.txt_slope_suggestions, 15, 0, 1, 2)
            b_accept = QPushButton('Accept reconstructed suggestions')
            b_accept.clicked.connect(self.accept_profile_suggestions)
            g.addWidget(b_accept, 16, 0, 1, 2)

        box_manual = QGroupBox('Manual node insertion from GIS')
        gm = QGridLayout(box_manual)
        self.cmb_manual_trace = QComboBox()
        self.cmb_manual_trace.setToolTip(
            'Linear alignment used to snap the manual node. '
            'Select the correct pipe before clicking on the map.'
        )
        self.btn_refresh_manual_trace = QPushButton('Refresh alignments')
        self.btn_refresh_manual_trace.clicked.connect(self._populate_manual_trace_combo)
        self.txt_manual_node_id = QLineEdit()
        self.txt_manual_node_id.setPlaceholderText("auto: M1, M2...")
        self.cmb_manual_node_mode = QComboBox()
        self.cmb_manual_node_mode.addItems(['Variable invert from profile', 'Fixed invert elevation'])
        self.spn_manual_fixed_q = QDoubleSpinBox()
        self.spn_manual_fixed_q.setRange(-10000.0, 10000.0)
        self.spn_manual_fixed_q.setDecimals(3)
        self.spn_manual_fixed_q.setValue(0.0)
        self.spn_manual_fixed_q.setToolTip('Manual node invert elevation, used only in fixed-elevation mode.')
        self.btn_add_manual_node = QPushButton('Add node on map')
        self.btn_add_manual_node.clicked.connect(self.start_add_manual_node)
        gm.addWidget(QLabel('Reference alignment'), 0, 0); gm.addWidget(self.cmb_manual_trace, 0, 1)
        gm.addWidget(self.btn_refresh_manual_trace, 1, 0, 1, 2)
        gm.addWidget(QLabel('New node_id'), 2, 0); gm.addWidget(self.txt_manual_node_id, 2, 1)
        gm.addWidget(QLabel('Elevation type'), 3, 0); gm.addWidget(self.cmb_manual_node_mode, 3, 1)
        gm.addWidget(QLabel('Fixed invert elevation [m]'), 4, 0); gm.addWidget(self.spn_manual_fixed_q, 4, 1)
        gm.addWidget(self.btn_add_manual_node, 5, 0, 1, 2)
        if self.allow_manual_nodes:
            self._populate_manual_trace_combo()
            g.addWidget(box_manual, 17, 0, 1, 2)
        else:
            # Manual nodes are disabled when correcting a profile after conduits have
            # already been created. The profile could be saved, but the existing
            # geometries and segments would not be regenerated from the new nodes.
            # Hide the panel to avoid inconsistent network data.
            self.cmb_manual_trace = None
            self.btn_add_manual_node = None
        left_layout.addWidget(box2)

        box3 = QGroupBox("3) Output")
        v3 = QVBoxLayout(box3)
        b_save = QPushButton('Save profile GPKG + CSV + DXF'); b_save.clicked.connect(self.save_outputs); v3.addWidget(b_save)
        b_dxf = QPushButton('DXF profile sheet (scales, title block)...')
        b_dxf.setToolTip('Longitudinal profile with data table, sheet frame and editable title block, '
                         'plotted at the chosen scales. "Save profile" reuses the last settings.')
        b_dxf.clicked.connect(self.export_profile_dxf); v3.addWidget(b_dxf)
        b_close = QPushButton('Close editor'); b_close.clicked.connect(self.accept); v3.addWidget(b_close)
        left_layout.addWidget(box3); left_layout.addStretch(1)

        right = QSplitter(Qt.Vertical)
        splitter.addWidget(right); splitter.setStretchFactor(1, 1)
        plot_box = QGroupBox('Real-time updated profile')
        p_layout = QVBoxLayout(plot_box)
        if MATPLOTLIB_OK:
            self.fig = Figure(figsize=(9, 5), dpi=100)
            self.ax = self.fig.add_subplot(111)
            self.canvas_plot = FigureCanvas(self.fig)
            self.canvas_plot.mpl_connect("button_press_event", self._start_invert_drag)
            self.canvas_plot.mpl_connect("motion_notify_event", self._preview_invert_drag)
            self.canvas_plot.mpl_connect("button_release_event", self._finish_invert_drag)
            self.canvas_plot.mpl_connect("key_press_event", self._cancel_invert_drag)
            p_layout.addWidget(QLabel("Drag an invert marker vertically to edit its elevation. Press Esc to cancel."))
            p_layout.addWidget(self.canvas_plot)
        else:
            self.fig = self.ax = self.canvas_plot = None
            p_layout.addWidget(QLabel('Matplotlib is not available in the QGIS Python environment: the profile can still be saved and viewed in the table.'))
        right.addWidget(plot_box)

        table_box = QGroupBox('Calculation table')
        t_layout = QVBoxLayout(table_box)
        self.table_cols = ["node_id", "pk", "Distance", "ground_elevation", "invert_elevation", "excavation_depth", "profile_change_source", "quota_fissa", "nodo_manuale", "pendenza", "D", "Q", "Q_max_GR80", "GR", "depth", "velocity", "ok_GR80", "OK_velocity", "salto_fondo", "excavation_cost", "pipe_cost_tot"]
        self.table = QTableWidget(0, len(self.table_cols))
        display_labels = {
            "quota_fissa": "Fixed invert", "nodo_manuale": "Manual node",
            "pendenza": "Slope", "salto_fondo": "Invert drop",
        }
        self.table.setHorizontalHeaderLabels([display_labels.get(column, column) for column in self.table_cols])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        t_layout.addWidget(self.table); right.addWidget(table_box)
        self.status = QLabel('Editor ready.'); main.addWidget(self.status)
        self._update_dn_lists()
        self._update_undo_button()

    def _update_dn_lists(self):
        mat = self.cmb_materiale.currentText() if hasattr(self, "cmb_materiale") else "PVC"
        vals = [str(d) for d in MATERIALI_DIAMETRI.get(mat, [])]
        cur = self.cmb_dn.currentText() if hasattr(self, "cmb_dn") else ""
        self.cmb_dn.clear(); self.cmb_dn.addItems(vals)
        self.cmb_new_dn.clear(); self.cmb_new_dn.addItems(vals)
        if cur and cur in vals:
            self.cmb_dn.setCurrentText(cur)
        if vals:
            self.cmb_new_dn.setCurrentIndex(min(1, len(vals) - 1))

    def _push_undo(self, label):
        self.undo_stack.append([dict(r) for r in self.rows])
        if len(self.undo_stack) > 20:
            self.undo_stack.pop(0)
        self._update_undo_button(); self.status.setText(f"Saved undo state: {label}")

    def _update_undo_button(self):
        if hasattr(self, "btn_undo"):
            self.btn_undo.setEnabled(bool(self.undo_stack))

    def undo(self):
        if not self.undo_stack:
            return
        downstream_invert = self.rows[-1].get("invert_elevation") if self.rows else None
        self.rows = self.undo_stack.pop()
        if self.rows and downstream_invert != self.rows[-1].get("invert_elevation"):
            self.txt_hi_prof.setText(self._fmt(self.rows[-1].get("invert_elevation")))
        if hasattr(self, "txt_slope_suggestions"):
            self.txt_slope_suggestions.setPlainText(self._slope_suggestion_text())
        self._refresh_all(); self._update_undo_button(); self.status.setText("Undo complete.")

    def _idx_for_node(self, node_text):
        raw = str(node_text).strip()
        if not raw:
            raise ValueError('Enter a node_id.')
        for i, r in enumerate(self.rows):
            if str(r["node_id"]) == raw:
                return i
        # Support numeric node_id values entered without decimal places.
        for i, r in enumerate(self.rows):
            try:
                if int(float(r["node_id"])) == int(float(raw)):
                    return i
            except Exception:
                pass
        raise ValueError(f"No row found with node_id = {raw}")

    def _recalculate(self, preserve_inverts=False):
        if len(self.rows) < 2:
            raise ValueError('At least 2 nodes are required.')
        # Keep chainage and segment distance values consistent.
        self.rows.sort(key=lambda r: (float(r.get("pk", 0.0)), str(r.get("node_id", ""))))
        for i, r in enumerate(self.rows):
            r["Distance"] = 0.0 if i == 0 else max(0.0, float(r["pk"]) - float(self.rows[i - 1]["pk"]))
            r["salto_fondo"] = _to_float(r.get("salto_fondo"), 0.0) or 0.0
            r["pendenza"] = _to_float(r.get("pendenza"), self.spn_pendenza.value())
            if not preserve_inverts and not r["pendenza"]:
                r["pendenza"] = self.spn_pendenza.value()
            r["quota_fissa"] = bool(r.get("quota_fissa", False))
            r["nodo_manuale"] = bool(r.get("nodo_manuale", False))

        # The downstream node remains the final constraint, unless fixed intermediate inverts exist.
        if self.rows[-1].get("invert_elevation") is None:
            last_ground = _to_float(self.rows[-1].get("ground_elevation"), 0.0) or 0.0
            self.rows[-1]["invert_elevation"] = last_ground - 1.0

        # Downstream-to-upstream pass: fixed-invert nodes are not overwritten.
        # Instead, each fixed node becomes a new elevation constraint for upstream nodes.
        for i in range(len(self.rows) - 2, -1, -1):
            for key in ["K", "D", "Q", "materiale", "tipo_scavo", "larghezza_scavo"]:
                if self.rows[i].get(key) in [None, ""]:
                    self.rows[i][key] = self.rows[i + 1].get(key)
            if (preserve_inverts or self.rows[i].get("quota_fissa")) and self.rows[i].get("invert_elevation") is not None:
                # Constrained node: preserve the fixed invert elevation.
                continue
            L = _to_float(self.rows[i + 1].get("Distance"), 0.0) or 0.0
            J = _to_float(self.rows[i + 1].get("pendenza"), self.spn_pendenza.value()) or self.spn_pendenza.value()
            salto = _to_float(self.rows[i + 1].get("salto_fondo"), 0.0) or 0.0
            if self.rows[i].get("invert_elevation") is None and str(self.rows[i + 1].get("profile_change_source") or "").lower() != "manual":
                self.rows[i + 1]["profile_change_source"] = "automatic"
            self.rows[i]["invert_elevation"] = float(self.rows[i + 1]["invert_elevation"]) + J * L + salto

        # The slope of row i belongs to the segment (i-1) -> i.  Upstream of a
        # fixed invert, or with preserved inverts, the real slope between the
        # two inverts differs from the reference slope typed in the row.  Write
        # the real one back so the 80 % / velocity checks, the table and the
        # exported conduits all use the slope that is actually built.
        for i in range(1, len(self.rows)):
            L = _to_float(self.rows[i].get("Distance"), 0.0) or 0.0
            h_up = _to_float(self.rows[i - 1].get("invert_elevation"), None)
            h_dn = _to_float(self.rows[i].get("invert_elevation"), None)
            if L <= 0 or h_up is None or h_dn is None:
                continue
            salto = _to_float(self.rows[i].get("salto_fondo"), 0.0) or 0.0
            actual = (h_up - h_dn - salto) / L
            if abs(actual - (_to_float(self.rows[i].get("pendenza"), 0.0) or 0.0)) > 1e-7:
                self.rows[i]["pendenza"] = actual

        for i, r in enumerate(self.rows):
            elev = _to_float(r.get("ground_elevation"), 0.0) or 0.0
            H = _to_float(r.get("invert_elevation"), None)
            D = _to_float(r.get("D"), None)
            r["excavation_depth"] = elev - H if H is not None else None
            r["prof_scav"] = r["excavation_depth"]
            r["q_scorr"] = H
            r["elevaz"] = elev
            r["estradosso"] = (r["excavation_depth"] - D) if (r.get("excavation_depth") is not None and D is not None) else None
            # Cost items.
            if i == 0:
                r["excavation_cost"] = None; r["excavation_code"] = ""; r["excavation_detail"] = ""; r["costo_tot"] = None
            else:
                c, cod, det = _costo_scavo_stratificato(r.get("tipo_scavo"), r.get("excavation_depth"), self.rows[i-1].get("excavation_depth"), r.get("Distance"), r.get("D"))
                r["excavation_cost"] = c; r["excavation_code"] = cod; r["excavation_detail"] = det; r["costo_tot"] = c
            cposa, codposa = _costo_posa(r.get("materiale"), r.get("D"))
            r["pipe_cost"] = cposa; r["pipe_code"] = codposa; r["pipe_cost_tot"] = cposa * (r.get("Distance") or 0.0) if cposa is not None else None
            r["ver_scorrimento"] = (r.get("excavation_depth") or 0) + (D or 0) > 1.0

    def calculate_initial_profile(self):
        try:
            self._push_undo("initial calculation")
            Q = self.spn_q.value() / 1000.0
            J = self.spn_pendenza.value()
            D = float(self.cmb_dn.currentText()) / 1000.0
            mat = self.cmb_materiale.currentText(); K = COEFF_K_MATERIALE.get(mat, 80.0)
            tipo = self.cmb_tipo_scavo.currentText(); larg = self.spn_larghezza.value()
            hi_txt = self.txt_hi_prof.text().strip().replace(",", ".")
            if hi_txt:
                hi = float(hi_txt)
            else:
                hi = (_to_float(self.rows[-1].get("ground_elevation"), 0.0) or 0.0) - 1.0
                self.txt_hi_prof.setText(f"{hi:.3f}")
            for i, r in enumerate(self.rows):
                r["pendenza"] = J if i > 0 else J
                r["D"] = D; r["diam_m"] = D; r["Q"] = Q; r["K"] = K; r["materiale"] = mat.upper(); r["tipo_scavo"] = tipo; r["larghezza_scavo"] = larg
                r["salto_fondo"] = _to_float(r.get("salto_fondo"), 0.0) or 0.0
                if not (r.get("quota_fissa") and r.get("invert_elevation") is not None):
                    r["invert_elevation"] = None
                if i > 0:
                    r["profile_change_source"] = "automatic"
            if not (self.rows[-1].get("quota_fissa") and self.rows[-1].get("invert_elevation") is not None):
                self.rows[-1]["invert_elevation"] = hi
            self._recalculate(); self.run_checks(silent=True); self._refresh_all(); self.status.setText('Profile computed. You can insert invert drops, edit slopes or increase diameters.')
        except Exception as e:
            QMessageBox.critical(self, 'Profile computation error', str(e))

    def _slope_suggestion_text(self):
        anchors = [i for i, row in enumerate(self.rows) if row.get("quota_fissa") and row.get("invert_elevation") is not None]
        lines = []
        for left, right in zip(anchors[:-1], anchors[1:]):
            length = float(self.rows[right].get("pk", 0.0) or 0.0) - float(self.rows[left].get("pk", 0.0) or 0.0)
            if length <= 0:
                continue
            slope = (float(self.rows[left]["invert_elevation"]) - float(self.rows[right]["invert_elevation"])) / length
            lines.append(f"{self.rows[left]['node_id']} → {self.rows[right]['node_id']}: i = {slope:.5f} ({slope * 100:.3f}%) over {length:.2f} m")
        return "\n".join(lines) if lines else "Only one fixed elevation is available: open ends use the current reference slope."

    def accept_profile_suggestions(self):
        self._push_undo("accept assisted reconstruction")
        accepted = 0
        for row in self.rows:
            if str(row.get("profile_change_source") or "").lower() == "suggested":
                row["profile_change_source"] = "automatic"
                accepted += 1
        self._refresh_all()
        self.status.setText(f"Accepted {accepted} reconstructed profile points.")

    def set_node_invert(self):
        try:
            idx = self._idx_for_node(self.txt_invert_node.text())
            self._push_undo("manual node invert")
            self.rows[idx]["invert_elevation"] = self.spn_new_invert.value()
            self.rows[idx]["q_scorr"] = self.spn_new_invert.value()
            self.rows[idx]["quota_fissa"] = True
            self.rows[idx]["profile_change_source"] = "manual"
            self.rows[idx].setdefault("manual_modified_fields", set()).add("invert_elevation")
            self._recalculate(); self.run_checks(silent=True); self._refresh_all()
            if hasattr(self, "txt_slope_suggestions"):
                self.txt_slope_suggestions.setPlainText(self._slope_suggestion_text())
            self.status.setText(f"Invert elevation fixed manually at node {self.rows[idx]['node_id']}.")
        except Exception as e:
            QMessageBox.critical(self, 'Invert elevation error', str(e))


    def _next_manual_node_id(self):
        existing = {str(r.get("node_id")) for r in self.rows}
        base = "M"
        n = 1
        while f"{base}{n}" in existing:
            n += 1
        return f"{base}{n}"

    def _populate_manual_trace_combo(self):
        """Populate the alignment selector used for manual node insertion.

        The alignment was previously inferred from tab 2. If the active
        alignment was not the correct one, or if the editor was reopened to
        modify an existing profile, the user had no way to choose which
        alignment the new node should snap to. The selection is now explicit
        within the profile editor.
        """
        if not hasattr(self, "cmb_manual_trace"):
            return
        current = self.cmb_manual_trace.currentData()
        builder_trace_id = None
        imported_conduit_id = None
        try:
            if hasattr(self.builder, "cmb_tracciato"):
                builder_trace_id = self.builder.cmb_tracciato.currentData()
            if str(self.point_layer.customProperty("sewerbuilder/existing_branch", "") or ""):
                imported_conduit_id = getattr(self.builder, "imported_existing_conduit_layer_id", None)
        except Exception:
            builder_trace_id = None

        self.cmb_manual_trace.blockSignals(True)
        self.cmb_manual_trace.clear()
        self.cmb_manual_trace.addItem('-- select alignment --', "")
        for lyr in QgsProject.instance().mapLayers().values():
            try:
                if isinstance(lyr, QgsVectorLayer) and QgsWkbTypes.geometryType(lyr.wkbType()) == QgsWkbTypes.LineGeometry:
                    self.cmb_manual_trace.addItem(lyr.name(), lyr.id())
            except Exception:
                pass
        self.cmb_manual_trace.blockSignals(False)

        # Preserve the previous selection; otherwise propose the active alignment
        # from tab 2 when available.
        for wanted in [current, imported_conduit_id, builder_trace_id]:
            if wanted:
                idx = self.cmb_manual_trace.findData(wanted)
                if idx >= 0:
                    self.cmb_manual_trace.setCurrentIndex(idx)
                    return

    def _manual_trace_layer(self):
        """Return the alignment selected in the editor for manual node insertion."""
        layer_id = self.cmb_manual_trace.currentData() if hasattr(self, "cmb_manual_trace") else None
        lyr = QgsProject.instance().mapLayer(layer_id) if layer_id else None
        if lyr and isinstance(lyr, QgsVectorLayer) and QgsWkbTypes.geometryType(lyr.wkbType()) == QgsWkbTypes.LineGeometry:
            return lyr
        # Backward-compatible fallback: use the active alignment from tab 2.
        try:
            lyr = self.builder.get_layer(self.builder.cmb_tracciato) if hasattr(self.builder, "cmb_tracciato") else None
            if lyr and QgsWkbTypes.geometryType(lyr.wkbType()) == QgsWkbTypes.LineGeometry:
                return lyr
        except Exception:
            pass
        return None

    def start_add_manual_node(self):
        """Start inserting a new manual node from the QGIS map canvas."""
        try:
            # Refresh the alignment list and ensure that the user explicitly
            # selected the correct reference alignment.
            if hasattr(self, "cmb_manual_trace") and not self.cmb_manual_trace.currentData():
                self._populate_manual_trace_combo()
            if not self._manual_trace_layer():
                QMessageBox.warning(
                    self,
                    'Missing alignment',
                    'Before adding the node, select the line layer in the following field:\n\n'
                    'Reference alignment\n\n'
                    "in the 'Manual node insertion from GIS' section."
                )
                return
            self._cleanup_manual_tool()
            canvas = self.builder.iface.mapCanvas()
            previous_tool = canvas.mapTool()
            snap_layer = self._manual_trace_layer()
            try:
                snap_tol = float(self.builder.spn_snap_tolerance.value()) if hasattr(self.builder, "spn_snap_tolerance") else 2.0
            except Exception:
                snap_tol = 2.0
            self._manual_tool = ManualProfileNodeTool(
                canvas,
                self._finish_add_manual_node,
                self.status.setText,
                previous_tool=previous_tool,
                snap_layer=snap_layer,
                snap_tolerance=snap_tol
            )
            canvas.setMapTool(self._manual_tool)
            try:
                self.setWindowModality(Qt.NonModal)
                self.raise_()
            except Exception:
                pass
            self.status.setText('Tool active: move close to the reference alignment. Blue circle = valid snap, red = outside tolerance. Left-click inserts the node; ESC/right-click cancels.')
        except Exception as e:
            QMessageBox.critical(self, 'Manual node error', str(e))

    def _finish_add_manual_node(self, point_canvas, canvas_crs):
        try:
            self._push_undo('manual node insertion')
            trace_layer = self._manual_trace_layer()
            if not trace_layer:
                raise Exception("Select the 'Reference alignment' in the profile editor where the manual node will be inserted.")
            dtm_layer = QgsProject.instance().mapLayer(self.builder.cmb_dtm.currentData()) if hasattr(self.builder, "cmb_dtm") else None

            geom_point = QgsGeometry.fromPointXY(QgsPointXY(point_canvas))
            pk = None
            node_geom = geom_point
            if trace_layer and QgsWkbTypes.geometryType(trace_layer.wkbType()) == QgsWkbTypes.LineGeometry:
                # A verified existing network normally contains many conduit
                # features. Use the only selected conduit when available;
                # otherwise resolve the conduit nearest to the snapped click.
                selected = list(trace_layer.selectedFeatures())
                candidates = selected if len(selected) == 1 else list(trace_layer.getFeatures())
                if not candidates:
                    raise Exception("The selected reference alignment contains no valid line features.")
                p_trace = QgsPointXY(point_canvas)
                if canvas_crs != trace_layer.crs():
                    tr = QgsCoordinateTransform(canvas_crs, trace_layer.crs(), QgsProject.instance())
                    p_trace = tr.transform(QgsPointXY(point_canvas))
                p_geom_trace = QgsGeometry.fromPointXY(p_trace)
                valid_candidates = [
                    feature for feature in candidates
                    if feature.geometry() and not feature.geometry().isEmpty()
                ]
                if not valid_candidates:
                    raise Exception("The selected reference alignment contains no valid line geometry.")
                line_feat = min(
                    valid_candidates,
                    key=lambda feature: feature.geometry().distance(p_geom_trace),
                )
                line_geom = line_feat.geometry()
                local_pk = float(line_geom.lineLocatePoint(p_geom_trace))
                node_geom = line_geom.interpolate(local_pk)

                # Convert the local distance along the selected conduit to the
                # global chainage of the currently edited profile branch.
                row_by_node = {str(row.get("node_id")): row for row in self.rows}
                from_node = self.builder.attr(
                    line_feat, ["id_monte", "ID_MONTE", "id_mont", "ID_MONT", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"]
                )
                to_node = self.builder.attr(
                    line_feat, ["id_valle", "ID_VALLE", "id_vall", "ID_VALL", "to_node", "TO_NODE", "A", "nodo_valle", "to"]
                )
                from_row = row_by_node.get(str(from_node)) if from_node is not None else None
                to_row = row_by_node.get(str(to_node)) if to_node is not None else None
                line_length = float(line_geom.length())
                fraction = max(0.0, min(1.0, local_pk / line_length)) if line_length > 0 else 0.0

                def row_point_in_trace_crs(row):
                    """Return a profile-node point in the conduit layer CRS."""
                    geom = row.get("geometry") if row else None
                    if not geom or geom.isEmpty():
                        return None
                    geom = QgsGeometry(geom)
                    if self.point_layer.crs() != trace_layer.crs():
                        geom.transform(QgsCoordinateTransform(
                            self.point_layer.crs(), trace_layer.crs(), QgsProject.instance()
                        ))
                    return geom

                start_geom = line_geom.interpolate(0.0)
                end_geom = line_geom.interpolate(line_length)
                if from_row is not None and to_row is not None and line_geom.length() > 0:
                    # The feature geometry is not necessarily digitised from the
                    # upstream node to the downstream node. Reverse the local
                    # fraction when its end is closer to the declared from-node.
                    from_geom = row_point_in_trace_crs(from_row)
                    if from_geom is not None and end_geom.distance(from_geom) < start_geom.distance(from_geom):
                        fraction = 1.0 - fraction
                    pk_from = float(_to_float(from_row.get("pk"), 0.0) or 0.0)
                    pk_to = float(_to_float(to_row.get("pk"), pk_from) or pk_from)
                    pk = pk_from + fraction * (pk_to - pk_from)
                else:
                    # Empty/partially populated shapefiles may have no usable
                    # topology fields. Associate both geometric endpoints with
                    # the current branch and interpolate between their global
                    # chainages. A local distance alone is not a valid global PK
                    # in a layer containing several conduit features.
                    row_geometries = []
                    for row in self.rows:
                        row_geom = row_point_in_trace_crs(row)
                        if row_geom is not None:
                            row_geometries.append((row, row_geom))
                    if len(row_geometries) < 2 or line_length <= 0:
                        raise Exception("Unable to determine the global chainage of the new node on the selected branch.")
                    start_row = min(row_geometries, key=lambda item: start_geom.distance(item[1]))[0]
                    end_candidates = [item for item in row_geometries if item[0] is not start_row]
                    end_row = min(end_candidates, key=lambda item: end_geom.distance(item[1]))[0]
                    pk_start = float(_to_float(start_row.get("pk"), 0.0) or 0.0)
                    pk_end = float(_to_float(end_row.get("pk"), pk_start) or pk_start)
                    pk = pk_start + fraction * (pk_end - pk_start)

                # Profile rows use the point-layer CRS. Keep the newly created
                # geometry consistent even when the conduit layer differs.
                if trace_layer.crs() != self.point_layer.crs():
                    node_geom.transform(QgsCoordinateTransform(
                        trace_layer.crs(), self.point_layer.crs(), QgsProject.instance()
                    ))
            else:
                # Fallback: use the nearest available chainage, appended at the end of the list.
                pk = max([_to_float(r.get("pk"), 0.0) or 0.0 for r in self.rows] + [0.0])

            # Sample the DTM at the inserted/snapped point.
            elev_val = None
            try:
                if dtm_layer and isinstance(dtm_layer, QgsRasterLayer):
                    pt_for_sample = QgsPointXY(node_geom.asPoint())
                    # node_geom has already been converted to the profile point
                    # layer CRS above; use that CRS for the DTM transformation.
                    src_crs = self.point_layer.crs()
                    if src_crs != dtm_layer.crs():
                        tr = QgsCoordinateTransform(src_crs, dtm_layer.crs(), QgsProject.instance())
                        pt_for_sample = tr.transform(pt_for_sample)
                    ident = dtm_layer.dataProvider().identify(pt_for_sample, QgsRaster.IdentifyFormatValue)
                    if ident.isValid() and ident.results():
                        elev_val = float(list(ident.results().values())[0])
            except Exception:
                elev_val = None
            if elev_val is None:
                # Interpolate or reuse the ground elevation of nearby nodes as a fallback.
                elev_val = 0.0
                if self.rows:
                    closest = min(self.rows, key=lambda r: abs((_to_float(r.get("pk"), 0.0) or 0.0) - pk))
                    elev_val = _to_float(closest.get("ground_elevation"), 0.0) or 0.0

            node_id = self.txt_manual_node_id.text().strip() or self._next_manual_node_id()
            fixed = self.cmb_manual_node_mode.currentIndex() == 1
            h_fixed = self.spn_manual_fixed_q.value() if fixed else None
            if fixed:
                self.txt_hi_prof.setText(self.txt_hi_prof.text())  # no-op; preserve the user input.

            # Inherit technical parameters from the nearest downstream/upstream node.
            ref = min(self.rows, key=lambda r: abs((_to_float(r.get("pk"), 0.0) or 0.0) - pk)) if self.rows else {}
            if ref:
                gap = abs((_to_float(ref.get("pk"), 0.0) or 0.0) - pk)
                if gap < MIN_CONDUIT_LENGTH_M:
                    raise Exception(
                        f"The new node would be {gap:.2f} m from node {ref.get('node_id')}: conduits shorter "
                        f"than {MIN_CONDUIT_LENGTH_M:g} m make the SWMM model unstable."
                    )
            new_row = {
                "geometry": QgsGeometry(node_geom),
                "node_id": str(node_id),
                "pk": float(pk),
                "Distance": 0.0,
                "ground_elevation": float(elev_val),
                "elevaz": float(elev_val),
                "invert_elevation": float(h_fixed) if fixed else None,
                "q_scorr": float(h_fixed) if fixed else None,
                "excavation_depth": (float(elev_val) - float(h_fixed)) if fixed else None,
                "prof_scav": (float(elev_val) - float(h_fixed)) if fixed else None,
                "pendenza": ref.get("pendenza", self.spn_pendenza.value()),
                "D": ref.get("D"), "diam_m": ref.get("D"), "Q": ref.get("Q"), "K": ref.get("K"),
                "materiale": ref.get("materiale", ""), "tipo_scavo": ref.get("tipo_scavo", "A"),
                "salto_fondo": 0.0, "larghezza_scavo": ref.get("larghezza_scavo", 1.0),
                "quota_fissa": bool(fixed), "nodo_manuale": True,
                "profile_change_source": "manual",
            }
            self.rows.append(new_row)
            self.rows.sort(key=lambda r: (float(r.get("pk", 0.0)), str(r.get("node_id", ""))))
            self._recalculate(); self.run_checks(silent=True); self._refresh_all()
            self.status.setText(f"Manual node {node_id} inserted at chainage={pk:.3f}. Invert elevation {'fixed' if fixed else 'variable'}.")
            self.txt_manual_node_id.clear()
        except Exception as e:
            QMessageBox.critical(self, 'Manual node insertion error', str(e))

    def run_checks(self, silent=False):
        try:
            v_min, v_max = velocity_limits()
            if hasattr(self, "spn_v_min"):
                v_min, v_max = self.spn_v_min.value(), self.spn_v_max.value()
                save_velocity_limits(v_min, v_max)
            for r in self.rows:
                D = _to_float(r.get("D"), 0.0) or 0.0; K = _to_float(r.get("K"), 0.0) or 0.0; J = _to_float(r.get("pendenza"), 0.0) or 0.0; Q = _to_float(r.get("Q"), 0.0) or 0.0
                q80 = _portata_circolare(D, K, J, 0.8)
                r["Q_max_GR80"] = q80 if q80 > 0 else None
                r["GR"] = Q / q80 if q80 > 0 else None
                r["ok_GR80"] = bool(q80 > 0 and Q / q80 <= 1.0)
                h_rel, q_calc, ok = _trova_tirante_reale(D, K, J, Q)
                if ok and h_rel is not None:
                    A, P, R = _geom_circolare(D, h_rel)
                    v = Q / A if A > 0 else None
                    r["h_rel_reale"] = h_rel; r["depth"] = h_rel * D; r["velocity"] = v; r["OK_velocity"] = velocity_checks.status(v, v_min, v_max) == "ok"
                else:
                    r["h_rel_reale"] = None; r["depth"] = None; r["velocity"] = None; r["OK_velocity"] = False
            if not silent:
                self._refresh_all(); self.status.setText('80% filling and velocity checks updated.')
        except Exception as e:
            QMessageBox.critical(self, 'Check error', str(e))

    def insert_drop(self):
        try:
            idx = self._idx_for_node(self.txt_drop_node.text())
            self._push_undo("invert drop")

            # Invert-drop logic:
            # - duplicate the manhole at the same chainage;
            # - the upstream row represents the incoming conduit invert elevation;
            # - the duplicated downstream row represents the manhole invert after the drop.
            #
            # Important edge case for additional pipes:
            # if the drop is inserted at the last node, i.e. the connection node to the
            # pipe, the existing invert must remain the downstream constraint for
            # the pipe. For this reason the duplicated row must NOT be left with
            # altezza=None; otherwise _recalculate() would replace it with ground - 1 m
            # and the connection node depth would be wrong.
            old_h = _to_float(self.rows[idx].get("invert_elevation"), None)
            was_fixed = bool(self.rows[idx].get("quota_fissa")) and old_h is not None
            drop_value = float(self.spn_drop.value())
            new_row = dict(self.rows[idx])
            new_row["Distance"] = 0.0
            new_row["salto_fondo"] = drop_value
            new_row["profile_change_source"] = "manual"
            if idx > 0:
                self.rows[idx]["profile_change_source"] = "manual"
            if was_fixed:
                # In an imported network the fixed invert belongs to the node
                # bottom. Preserve it on the downstream copy and raise the
                # incoming conduit invert by the requested drop.
                self.rows[idx]["invert_elevation"] = old_h + drop_value
                self.rows[idx]["q_scorr"] = old_h + drop_value
                self.rows[idx]["quota_fissa"] = True
                new_row["invert_elevation"] = old_h
                new_row["q_scorr"] = old_h
                new_row["quota_fissa"] = True
            elif idx == len(self.rows) - 1 and old_h is not None:
                new_row["invert_elevation"] = old_h
                new_row["q_scorr"] = old_h
            else:
                new_row["invert_elevation"] = None
            self.rows.insert(idx + 1, new_row)
            self._recalculate(); self.run_checks(silent=True); self._refresh_all(); self.status.setText(f"Inserted an invert drop after node {self.rows[idx]['node_id']}.")
        except Exception as e:
            QMessageBox.critical(self, 'Drop error', str(e))

    def modify_slope(self):
        try:
            idx_to = self._idx_for_node(self.txt_slope_node.text())
            idx_from = self._idx_for_node(self.txt_slope_from_node.text()) if self.txt_slope_from_node.text().strip() else 0
            if idx_from == idx_to:
                raise ValueError('Select two different nodes to define the slope interval.')
            first, last = sorted((idx_from, idx_to))
            self._push_undo('slope change')
            for i in range(first + 1, last + 1):
                self.rows[i]["pendenza"] = self.spn_new_slope.value()
                self.rows[i]["profile_change_source"] = "manual"
            self._recalculate(); self.run_checks(silent=True); self._refresh_all()
            self.status.setText(
                f"Slope modified between node {self.rows[first]['node_id']} and node {self.rows[last]['node_id']}."
            )
        except Exception as e:
            QMessageBox.critical(self, 'Slope error', str(e))

    def increase_diameter(self):
        try:
            idx = self._idx_for_node(self.txt_diam_node.text())
            newD = float(self.cmb_new_dn.currentText()) / 1000.0
            curD = _to_float(self.rows[idx].get("D"), 0.0) or 0.0
            if newD <= curD:
                raise ValueError('The new diameter must be greater than the current one.')
            self._push_undo('increase diameter')
            for i in range(idx, len(self.rows)):
                self.rows[i]["D"] = newD; self.rows[i]["diam_m"] = newD; self.rows[i]["larghezza_scavo"] = self.spn_new_width.value()
                if i > 0:
                    self.rows[i]["profile_change_source"] = "manual"
            self._recalculate(); self.run_checks(silent=True); self._refresh_all(); self.status.setText(f"Diameter increased from node_id {self.rows[idx]['node_id']}.")
        except Exception as e:
            QMessageBox.critical(self, 'Diameter error', str(e))

    def _fmt(self, v, nd=3):
        if v is None:
            return ""
        try:
            return f"{float(v):.{nd}f}"
        except Exception:
            return str(v)

    def _refresh_all(self):
        self._refresh_table(); self._refresh_plot(); self._update_undo_button()

    def _refresh_table(self):
        self.table.setRowCount(len(self.rows))
        for i, r in enumerate(self.rows):
            for j, c in enumerate(self.table_cols):
                v = r.get(c)
                if c in ["ok_GR80", "OK_velocity", "ver_scorrimento", "quota_fissa", "nodo_manuale"]:
                    txt = "" if v is None else str(bool(v))
                elif c in ["node_id", "materiale", "tipo_scavo", "profile_change_source"]:
                    txt = str(v if v is not None else "")
                elif c in ["pendenza", "D", "Q", "velocity", "GR", "h_rel_reale"]:
                    txt = self._fmt(v, 4)
                else:
                    txt = self._fmt(v, 3)
                item = QTableWidgetItem(txt)
                if c in set(r.get("manual_modified_fields") or set()):
                    item.setForeground(QColor(210, 0, 0))
                self.table.setItem(i, j, item)

    def _start_invert_drag(self, event):
        if event.button != 1 or event.inaxes is not self.ax or len(self.rows) < 2 or self.invert_drag:
            return
        closest = None
        for index, row in enumerate(self.rows):
            elevation = row.get("invert_elevation")
            if elevation is None or not math.isfinite(elevation):
                continue
            x, y = self.ax.transData.transform((row["pk"], elevation))
            distance = math.hypot(x - event.x, y - event.y)
            if distance <= self.fig.dpi * 8 / 72 and (closest is None or distance < closest[0]):
                closest = (distance, index)
        if closest is None:
            return
        index = closest[1]
        row = self.rows[index]
        # Keep the view limits steady during the preview.
        preview, = self.ax.plot([], [], "o--", color="#d52323", zorder=8, scalex=False, scaley=False)
        self.invert_drag = (index, row["invert_elevation"] - event.ydata, preview)
        self._preview_invert_drag(event)

    def _preview_invert_drag(self, event):
        if self.invert_drag is None or event.inaxes is not self.ax:
            return
        index, offset, preview = self.invert_drag
        elevation = event.ydata + offset
        indices = range(max(0, index - 1), min(len(self.rows), index + 2))
        preview.set_data(
            [self.rows[i]["pk"] for i in indices],
            [elevation if i == index else self.rows[i].get("invert_elevation") for i in indices],
        )
        self.status.setText(f"Node {self.rows[index]['node_id']}: invert {elevation:.3f} m")
        self.canvas_plot.draw_idle()

    def _cancel_invert_drag(self, event):
        if self.invert_drag is not None and event.key == "escape":
            self._refresh_plot()
            self.status.setText("Invert edit cancelled.")

    def _finish_invert_drag(self, event):
        if self.invert_drag is None or event.button != 1:
            return
        index, offset, _preview = self.invert_drag
        self.invert_drag = None
        if event.inaxes is not self.ax:
            self._refresh_plot()
            self.status.setText("Invert edit cancelled.")
            return
        row = self.rows[index]
        elevation = round(event.ydata + offset, 3)
        if not math.isfinite(elevation) or abs(row["invert_elevation"] - elevation) < 0.0005:
            self._refresh_plot()
            return

        self._push_undo("drag node invert")
        row["invert_elevation"] = elevation
        row["quota_fissa"] = True
        row["profile_change_source"] = "manual"
        row["manual_modified_fields"] = set(row.get("manual_modified_fields") or ()) | {"invert_elevation"}
        for downstream in (index, index + 1):
            if not 0 < downstream < len(self.rows):
                continue
            upstream, segment = self.rows[downstream - 1:downstream + 1]
            if upstream.get("invert_elevation") is None or segment.get("invert_elevation") is None:
                continue
            length = segment["pk"] - upstream["pk"]
            difference = upstream["invert_elevation"] - segment["invert_elevation"]
            if length > 0:
                drop = _to_float(segment.get("salto_fondo"), 0.0)
                field = "pendenza"
                segment[field] = (difference - drop) / length
            else:
                field = "salto_fondo"
                segment[field] = difference
            segment["profile_change_source"] = "manual"
            segment["manual_modified_fields"] = set(segment.get("manual_modified_fields") or ()) | {field}
        if index == len(self.rows) - 1:
            self.txt_hi_prof.setText(self._fmt(elevation))
        self._recalculate(preserve_inverts=True)
        self.run_checks(silent=True)
        self._refresh_all()
        if hasattr(self, "txt_slope_suggestions"):
            self.txt_slope_suggestions.setPlainText(self._slope_suggestion_text())
        self.status.setText(f"Node {row['node_id']}: invert set to {elevation:.3f} m.")

    def _refresh_plot(self):
        if not MATPLOTLIB_OK or self.ax is None:
            return
        self.invert_drag = None
        self.ax.clear()
        if not self.rows:
            self.canvas_plot.draw_idle(); return
        xs = [_to_float(r.get("pk"), 0.0) for r in self.rows]
        ground = [_to_float(r.get("ground_elevation"), None) for r in self.rows]
        H = [_to_float(r.get("invert_elevation"), None) for r in self.rows]
        if any(v is not None for v in ground):
            self.ax.plot(xs, ground, color="#27843b", marker="o", linewidth=1.2, label="Ground level")

        material_colors = {
            "pvc": ("PVC", "#e87516"),
            "cls": ("CLS", "#72777e"),
            "gres": ("GRES", "#854721"),
            "polietilene strutturato": ("Structured polyethylene", "#000000"),
            "polietilene strutturato ad": ("Structured polyethylene", "#000000"),
            "structured polyethylene": ("Structured polyethylene", "#000000"),
        }
        source_styles = {
            "suggested": ("--", "Suggested reconstruction"),
            "automatic": ("-.", "Confirmed reconstruction"),
            "manual": (":", "Manual edit"),
            "original": ("-", "Original data"),
        }
        used_materials = {}
        used_sources = set()
        capacity_warnings = []
        for i in range(1, len(self.rows)):
            if H[i - 1] is None or H[i] is None:
                continue
            row = self.rows[i]
            material = " ".join(str(row.get("materiale") or "").casefold().split())
            material_name, color = material_colors.get(material, ("Other / unspecified material", "#667c91"))
            source = str(row.get("profile_change_source") or "").lower()
            linestyle, _label = source_styles.get(source, ("-", ""))
            self.ax.plot([xs[i - 1], xs[i]], [H[i - 1], H[i]],
                         linewidth=2.8, color=color, linestyle=linestyle)
            used_materials[material_name] = color
            if source in source_styles:
                used_sources.add(source)
            elif row.get("ok_GR80") is False:
                capacity_warnings.append(((xs[i - 1] + xs[i]) / 2, (H[i - 1] + H[i]) / 2))
        for material_name, color in used_materials.items():
            self.ax.plot([], [], color=color, linewidth=2.8, label=material_name)
        for source, (linestyle, label) in source_styles.items():
            if source in used_sources:
                self.ax.plot([], [], color="#414651", linestyle=linestyle, linewidth=2.8, label=label)
        if capacity_warnings:
            warning_x, warning_y = zip(*capacity_warnings)
            self.ax.scatter(warning_x, warning_y, color="#b62638", marker="x", label="80% capacity check failed")

        if any(v is not None for v in H):
            self.ax.scatter(xs, H, s=25, label="Invert level")
        water = []
        okw = False
        for r in self.rows:
            h = _to_float(r.get("invert_elevation"), None); d = _to_float(r.get("D"), None)
            if h is not None and d is not None:
                water.append(h + 0.8 * d); okw = True
            else:
                water.append(None)
        if okw:
            self.ax.plot(xs, water, color="#4bb9e7", linestyle="--", marker="x", linewidth=1.4, label="Water level at 80% diameter")
        # Highlight manual and fixed-invert nodes with different markers.
        try:
            fixed_x = [float(r.get("pk")) for r in self.rows if r.get("quota_fissa") and r.get("invert_elevation") is not None]
            fixed_y = [float(r.get("invert_elevation")) for r in self.rows if r.get("quota_fissa") and r.get("invert_elevation") is not None]
            if fixed_x:
                self.ax.scatter(fixed_x, fixed_y, marker="s", s=55, label='Fixed-elevation nodes')
            man_x = [float(r.get("pk")) for r in self.rows if r.get("nodo_manuale") and r.get("invert_elevation") is not None]
            man_y = [float(r.get("invert_elevation")) for r in self.rows if r.get("nodo_manuale") and r.get("invert_elevation") is not None]
            if man_x:
                self.ax.scatter(man_x, man_y, marker="D", s=42, label='Manual nodes')
        except Exception:
            pass
        for r in self.rows:
            try:
                suffix = "*" if r.get("quota_fissa") else ""
                self.ax.annotate(str(r.get("node_id")) + suffix, (float(r.get("pk")), float(r.get("ground_elevation"))), xytext=(0, 5), textcoords="offset points", ha="center", fontsize=8)
            except Exception:
                pass
        self.ax.set_title('Longitudinal profile')
        self.ax.set_xlabel("pk [m]"); self.ax.set_ylabel('Elevation [m]'); self.ax.grid(True); self.ax.legend(loc="best")
        self.fig.tight_layout(); self.canvas_plot.draw_idle()

    def _make_memory_layer(self, layer_name="manhole_calculated"):
        fields = QgsFields()
        field_defs = [
            ("node_id", QVariant.String), ("elevaz", QVariant.Double), ("ground_elevation", QVariant.Double), ("q_scorr", QVariant.Double), ("invert_elevation", QVariant.Double),
            ("prof_scav", QVariant.Double), ("excavation_depth", QVariant.Double), ("Distance", QVariant.Double), ("pk", QVariant.Double),
            ("pendenza", QVariant.Double), ("diam_m", QVariant.Double), ("D", QVariant.Double), ("materiale", QVariant.String), ("tipo_scavo", QVariant.String),
            ("Q", QVariant.Double), ("K", QVariant.Double), ("salto_fondo", QVariant.Double), ("salto_f", QVariant.Double), ("larg_scav", QVariant.Double),
            ("quota_fissa", QVariant.Int), ("nodo_man", QVariant.Int),
            ("profile_src", QVariant.String), ("manual_fields", QVariant.String),
            ("estradosso", QVariant.Double), ("Q_max_GR80", QVariant.Double), ("sat80", QVariant.Double), ("tir_reale", QVariant.Double), ("h_rel", QVariant.Double),
            ("velocity", QVariant.Double), ("ok80", QVariant.Int), ("ok_vel", QVariant.Int), ("ver_scorr", QVariant.Int),
            ("c_scavo", QVariant.Double), ("cod_scavo", QVariant.String), ("det_scavo", QVariant.String), ("c_posa", QVariant.Double), ("cod_posa", QVariant.String), ("c_posa_t", QVariant.Double)
        ]
        for n, t in field_defs:
            fields.append(QgsField(n, t))
        mem = QgsVectorLayer(f"Point?crs={self.point_layer.crs().authid()}", layer_name, "memory")
        pr = mem.dataProvider(); pr.addAttributes(fields); mem.updateFields()
        for r in self.rows:
            f = QgsFeature(mem.fields()); f.setGeometry(QgsGeometry(r["geometry"]))
            vals = {
                "node_id": r.get("node_id"), "elevaz": r.get("ground_elevation"), "ground_elevation": r.get("ground_elevation"), "q_scorr": r.get("invert_elevation"), "invert_elevation": r.get("invert_elevation"),
                "prof_scav": r.get("excavation_depth"), "excavation_depth": r.get("excavation_depth"), "Distance": r.get("Distance"), "pk": r.get("pk"),
                "pendenza": r.get("pendenza"), "diam_m": r.get("D"), "D": r.get("D"), "materiale": r.get("materiale"), "tipo_scavo": r.get("tipo_scavo"),
                "Q": r.get("Q"), "K": r.get("K"), "salto_fondo": r.get("salto_fondo"), "salto_f": r.get("salto_fondo"), "larg_scav": r.get("larghezza_scavo"),
                "quota_fissa": 1 if r.get("quota_fissa") else 0, "nodo_man": 1 if r.get("nodo_manuale") else 0,
                "profile_src": r.get("profile_change_source"),
                "manual_fields": ",".join(sorted(set(r.get("manual_modified_fields") or set()))),
                "estradosso": r.get("estradosso"), "Q_max_GR80": r.get("Q_max_GR80"), "sat80": r.get("GR"), "tir_reale": r.get("depth"), "h_rel": r.get("h_rel_reale"),
                "velocity": r.get("velocity"), "ok80": 1 if r.get("ok_GR80") else 0, "ok_vel": 1 if r.get("OK_velocity") else 0, "ver_scorr": 1 if r.get("ver_scorrimento") else 0,
                "c_scavo": r.get("excavation_cost"), "cod_scavo": r.get("excavation_code"), "det_scavo": str(r.get("excavation_detail") or "")[:254],
                "c_posa": r.get("pipe_cost"), "cod_posa": r.get("pipe_code"), "c_posa_t": r.get("pipe_cost_tot")
            }
            for k, v in vals.items():
                if k in mem.fields().names():
                    f[k] = v
            pr.addFeature(f)
        mem.updateExtents()
        return mem

    def _write_csv(self, path):
        cols = self.table_cols + ["K", "materiale", "tipo_scavo", "larghezza_scavo", "estradosso", "quota_fissa", "nodo_manuale", "excavation_code", "excavation_detail", "pipe_code"]
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(";".join(cols) + "\n")
            for r in self.rows:
                vals = []
                for c in cols:
                    v = r.get(c)
                    vals.append("" if v is None else str(v).replace(";", ","))
                f.write(";".join(vals) + "\n")

    def _profile_dxf_name(self, path=None):
        """Default sewer name shown on the DXF sheet (e.g. "Collettore A")."""
        base = os.path.splitext(os.path.basename(path or ""))[0]
        base = re.sub(r"_profilo$", "", base)
        m = re.match(r"manhole_calculated_?(.*)$", base, re.IGNORECASE)
        name = m.group(1) if m else base
        return f"Collettore {name}" if name else ""

    def _write_simple_dxf(self, path, options=None):
        """Write the longitudinal profile sheet (profile, data table, frame and
        title block) with the last DXF settings; see profile_dxf.py."""
        from .profile_dxf import write_profile_dxf
        from .profile_dxf_dialog import load_profile_dxf_options

        opts = options or load_profile_dxf_options(self._profile_dxf_name(path))
        opts.file_name = os.path.basename(path)
        write_profile_dxf(path, self.rows, opts)

    def export_profile_dxf(self):
        """Ask scales, datum and title block, then write the DXF profile sheet."""
        from .profile_dxf_dialog import (
            ProfileDxfDialog, load_profile_dxf_options, save_profile_dxf_options,
        )
        out = getattr(self, "output_layer", None)
        default_path = os.path.join(self.outdir, "manhole_calculated_profilo.dxf")
        try:
            if out is not None and out.source():
                default_path = os.path.splitext(out.source().split("|")[0])[0] + "_profilo.dxf"
        except Exception:
            pass
        dlg = ProfileDxfDialog(load_profile_dxf_options(self._profile_dxf_name(default_path)), self)
        if dlg.exec_() != QDialog.Accepted:
            return
        opts = dlg.options()
        save_profile_dxf_options(opts)
        path, _ = QFileDialog.getSaveFileName(self, 'Save DXF profile', default_path, "DXF (*.dxf)")
        if not path:
            return
        if not path.lower().endswith(".dxf"):
            path += ".dxf"
        try:
            self._write_simple_dxf(path, opts)
            self.status.setText(f"DXF profile sheet saved: {path}")
        except Exception as e:
            QMessageBox.critical(self, 'DXF profile', str(e))

    def save_outputs(self):
        try:
            self._recalculate(); self.run_checks(silent=True)
            os.makedirs(self.outdir, exist_ok=True)
            base_name = "manhole_calculated"
            try:
                lyr_name = self.point_layer.name().replace(" ", "_")
                lyr_name_clean = lyr_name.strip()
                lyr_low = lyr_name_clean.lower()

                # For additional pipes, use the prefix defined by the user in the
                # "New sewer node prefix" field. The prefix is stored in the
                # branch/branch_prefix field of the pozzetti_da_tracciato_<prefix> layer.
                # This makes the profile output name explicit, for example:
                # manhole_calculated_A.gpkg, manhole_calculated_B.gpkg, and so on.
                branch_prefix = ""
                try:
                    names = self.point_layer.fields().names()
                    for fld in ["branch", "branch_prefix", "prefisso"]:
                        if fld in names:
                            for feat in self.point_layer.getFeatures():
                                val = feat[fld]
                                if val not in [None, ""]:
                                    branch_prefix = re.sub(r"[^A-Za-z0-9]", "", str(val).strip().upper())[:10]
                                    if branch_prefix:
                                        break
                            if branch_prefix:
                                break
                except Exception:
                    branch_prefix = ""

                # Robust fallback: when working on an additional pipe, the user-selected
                # prefix remains available in the main Sewer Builder dialog even if the
                # point layer does not yet contain branch/branch_prefix fields or has a
                # generic name.
                if not branch_prefix:
                    try:
                        txt = getattr(getattr(self, "builder", None), "txt_branch_prefix", None)
                        if txt is not None:
                            v = re.sub(r"[^A-Za-z0-9]", "", txt.text().strip().upper())
                            # Use it only for layers that actually belong to additional pipes,
                            # to avoid accidentally renaming the main pipe.
                            if v and ("tracciato" in lyr_low or "pozzetti_da" in lyr_low or "ramo" in lyr_low):
                                branch_prefix = v[:10]
                    except Exception:
                        pass

                if not branch_prefix:
                    for pat in [
                        r"pozzetti_da_tracciato_([A-Za-z0-9]+)$",
                        r"tracciato_aggiunto_([A-Za-z0-9]+)$",
                        r"manhole_calculated_([A-Za-z0-9]+)$",
                    ]:
                        m = re.search(pat, lyr_name_clean, re.IGNORECASE)
                        if m:
                            branch_prefix = re.sub(r"[^A-Za-z0-9]", "", m.group(1).strip().upper())[:10]
                            if branch_prefix:
                                break

                if branch_prefix:
                    base_name = f"manhole_calculated_{branch_prefix}"
                # When reopening an already computed profile, save it with the same base name.
                # This allows profile corrections after conduits have already been created
                # without generating names such as manhole_calculated_manhole_calculated_A.
                elif lyr_low.startswith("manhole_calculated"):
                    base_name = lyr_name_clean
                elif lyr_name_clean and lyr_low not in ("pozzetti_da_tracciato", "pozzetti"):
                    base_name = "manhole_calculated_" + lyr_name_clean
            except Exception:
                pass
            out_path = os.path.join(self.outdir, base_name + ".gpkg")
            mem = self._make_memory_layer(base_name)
            driver = "GPKG"
            QgsVectorFileWriter.writeAsVectorFormat(mem, out_path, "UTF-8", mem.crs(), driver)
            lyr = QgsVectorLayer(out_path, base_name, "ogr")
            if lyr.isValid():
                QgsProject.instance().addMapLayer(lyr)
                self.output_layer = lyr
                self.builder.profile_nodes_layer = lyr
                self.builder.refresh_layers()
                idx = self.builder.cmb_nodi.findData(lyr.id())
                if idx >= 0:
                    self.builder.cmb_nodi.setCurrentIndex(idx)
            base = os.path.splitext(out_path)[0]
            self._write_csv(base + "_calcoli.csv")
            self._write_simple_dxf(base + "_profilo.dxf")
            branch_id = str(self.point_layer.customProperty("sewerbuilder/existing_branch", "") or "")
            if branch_id and hasattr(self.builder, "apply_imported_branch_profile"):
                self.builder.apply_imported_branch_profile(self.rows, branch_id)
            QMessageBox.information(self, "Outputs saved", f"Created:\n{out_path}\n{base}_calcoli.csv\n{base}_profilo.dxf")
            if branch_id:
                self.status.setText(
                    f"Profile {branch_id} saved and applied to the complete verified existing network."
                )
            else:
                self.status.setText('Profile outputs saved and layer loaded into the QGIS project.')
        except Exception as e:
            QMessageBox.critical(self, 'Save error', str(e))

    def _cleanup_manual_tool(self):
        """Disable any manual-node map tool owned by this profile editor."""
        try:
            canvas = self.builder.iface.mapCanvas() if getattr(self, "builder", None) is not None else None
        except Exception:
            canvas = None

        tools = []
        tool = getattr(self, "_manual_tool", None)
        if tool is not None:
            tools.append(tool)
        try:
            current_tool = canvas.mapTool() if canvas is not None else None
            if isinstance(current_tool, ManualProfileNodeTool) and current_tool not in tools:
                tools.append(current_tool)
        except Exception:
            current_tool = None

        for tool in tools:
            try:
                tool.message_callback = None
            except Exception:
                pass
            try:
                tool.deactivate_tool(restore_tool=True)
            except Exception:
                try:
                    tool.clear_drawing(restore_tool=True)
                except Exception:
                    pass

        try:
            if canvas is not None and isinstance(canvas.mapTool(), ManualProfileNodeTool):
                canvas.unsetMapTool(canvas.mapTool())
        except Exception:
            pass
        try:
            if canvas is not None and isinstance(canvas.mapTool(), ManualProfileNodeTool):
                self.builder.iface.actionPan().trigger()
        except Exception:
            pass
        self._manual_tool = None

    def accept(self):
        self._cleanup_manual_tool()
        super().accept()

    def reject(self):
        self._cleanup_manual_tool()
        super().reject()

    def closeEvent(self, event):
        self._cleanup_manual_tool()
        super().closeEvent(event)



class MergeSwmmInputsDialog(QDialog):
    """Dialog used to merge multiple manhole and conduit layers into one SWMM input set."""
    def __init__(self, parent, point_layers, line_layers, outdir):
        super().__init__(parent)
        self.setWindowTitle('Prepare SWMM input - merge conduits and manholes')
        self.resize(620, 520)
        self.point_layers = point_layers
        self.line_layers = line_layers
        layout = QVBoxLayout(self)

        info = QLabel(
            'Select all computed conduit and manhole layers to be used in the SWMM model. '
            "The plugin will create two consolidated GeoPackages: input_swmm_tratte and input_swmm_pozzetti."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        row = QHBoxLayout()
        box_lines = QGroupBox('Conduits / links to merge')
        l1 = QVBoxLayout(box_lines)
        self.lst_lines = QListWidget()
        for lyr in line_layers:
            it = QListWidgetItem(lyr.name())
            it.setData(Qt.UserRole, lyr.id())
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            checked = "tratte" in lyr.name().lower() or "condotte" in lyr.name().lower()
            it.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            self.lst_lines.addItem(it)
        l1.addWidget(self.lst_lines)
        row.addWidget(box_lines)

        box_pts = QGroupBox('Manholes / nodes to merge')
        l2 = QVBoxLayout(box_pts)
        self.lst_points = QListWidget()
        for lyr in point_layers:
            it = QListWidgetItem(lyr.name())
            it.setData(Qt.UserRole, lyr.id())
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            checked = "pozz" in lyr.name().lower() or "nodi" in lyr.name().lower()
            it.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            self.lst_points.addItem(it)
        l2.addWidget(self.lst_points)
        row.addWidget(box_pts)
        layout.addLayout(row)

        form = QFormLayout()
        self.txt_outdir = QLineEdit(outdir or os.path.expanduser("~"))
        btn = QPushButton("Browse")
        r = QHBoxLayout(); r.addWidget(self.txt_outdir); r.addWidget(btn)
        btn.clicked.connect(self._choose_outdir)
        form.addRow('Output folder:', r)
        self.txt_lines_name = QLineEdit("input_swmm_tratte.gpkg")
        self.txt_points_name = QLineEdit("input_swmm_pozzetti.gpkg")
        form.addRow('Merged conduit file:', self.txt_lines_name)
        form.addRow('Merged manhole file:', self.txt_points_name)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _choose_outdir(self):
        d = QFileDialog.getExistingDirectory(self, 'Select output folder', self.txt_outdir.text().strip() or os.path.expanduser("~"))
        if d:
            self.txt_outdir.setText(d)

    def _checked_ids(self, widget):
        ids = []
        for i in range(widget.count()):
            it = widget.item(i)
            if it.checkState() == Qt.Checked:
                ids.append(it.data(Qt.UserRole))
        return ids

    def selected_line_ids(self):
        return self._checked_ids(self.lst_lines)

    def selected_point_ids(self):
        return self._checked_ids(self.lst_points)

    def output_dir(self):
        return self.txt_outdir.text().strip() or os.path.expanduser("~")

    def output_lines_name(self):
        return self.txt_lines_name.text().strip() or "input_swmm_tratte.gpkg"

    def output_points_name(self):
        return self.txt_points_name.text().strip() or "input_swmm_pozzetti.gpkg"


PRIMARY_BUTTON_STYLE = (
    "QPushButton { background: #1765a8; color: white; font-weight: bold; padding: 5px 13px; border-radius: 3px; }"
    "QPushButton:hover { background: #124f85; }"
    "QPushButton:focus { border: 1px solid #0b2940; }"
)
NOTE_STYLE = "color: #55606b;"
RAIN_TAG_STYLE = "background: #e8eef5; color: #1e4a73; border-radius: 8px; padding: 1px 8px;"
RAIN_WARN_STYLE = "background: #fdf0dc; color: #8a5300; border-radius: 8px; padding: 1px 8px;"
# Sizing collection referenced by a simulation record -> (manifest key, viewer).
SIZING_LINKS = (("coordinated", "show_coordinated_sizing"), ("weir_sizing", "show_weir_sizing"),
                ("verification", "show_storage_verification"), ("optimization", "show_optimization"))


class SWMMOptimizationDialog(QDialog):
    """Collect settings for the SWMM network optimiser (optimizer.py)."""

    def __init__(self, default_dir, parent=None, mode="conduits"):
        super().__init__(parent)
        # mode "conduits": diameters (and, if ticked, pumps); "pumps": pump
        # stations only, conduit diameters left as they are.
        self.mode = mode
        self.setWindowTitle("Size pump capacity" if mode == "pumps" else "Automatic SWMM network optimization")
        self.resize(720, 760)
        layout = QVBoxLayout(self)
        note = QLabel(
            "Select the simulation report for the network to optimize. The matching INP file "
            "is suggested automatically. Each alternative is simulated, and the "
            "original model is kept intact. Critical conduits are first enlarged together, "
            "one catalogue size at a time, until the thresholds are met; then each enlarged "
            "conduit is reduced again as long as the network still meets them. Pumps can be "
            "strengthened too, split into duty pumps and checked against the start-ups per hour."
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        form = QFormLayout()
        self.txt_rpt = QLineEdit()
        self.txt_inp = QLineEdit()
        self.txt_output = QLineEdit(os.path.join(default_dir, "ottimizzazione_swmm_rete_124"))
        for label, widget, callback in (
            ("Results report (.rpt):", self.txt_rpt, self.choose_rpt),
            ("Input model (.inp):", self.txt_inp, self.choose_inp),
            ("Trial output folder:", self.txt_output, self.choose_output),
        ):
            row = QHBoxLayout()
            row.addWidget(widget)
            button = QPushButton("Browse")
            button.clicked.connect(callback)
            row.addWidget(button)
            form.addRow(label, row)

        self.spn_max_sims = QSpinBox()
        self.spn_max_sims.setRange(1, 1000)
        self.spn_max_sims.setValue(150)
        self.spn_max_sims.setToolTip("Maximum number of SWMM runs of the optimization.")
        form.addRow("Maximum simulations:", self.spn_max_sims)

        self.spn_fill = QDoubleSpinBox()
        self.spn_fill.setRange(1.0, 200.0)
        self.spn_fill.setValue(80.0)
        self.spn_fill.setSuffix(" %")
        form.addRow("Maximum allowable filling:", self.spn_fill)
        self.spn_flood = QDoubleSpinBox()
        self.spn_flood.setRange(0.0, 1000000000.0)
        self.spn_flood.setDecimals(3)
        self.spn_flood.setSuffix(" m³/node")
        form.addRow("Allowable flooding:", self.spn_flood)
        self.spn_v_min, self.spn_v_max = velocity_spinboxes(self)
        form.addRow("Conduit velocity (check only):", velocity_row(self.spn_v_min, self.spn_v_max))
        self.txt_diameters = QLineEdit("0.20, 0.25, 0.30, 0.40, 0.50, 0.60, 0.80, 1.00, 1.20, 1.50, 2.00, 2.50")
        self.txt_diameters.setToolTip(
            "Enter available internal diameters in metres, separated by commas. The algorithm "
            "automatically selects critical conduits and checks them from upstream to downstream "
            "using this catalogue.")
        form.addRow("Diameter catalogue [m]:", self.txt_diameters)
        self.chk_pumps = QCheckBox("Also optimize pump capacity")
        self.chk_pumps.setChecked(True)
        self.chk_pumps.setToolTip(
            "When a node at or upstream of a pump wet well floods, the flows of the pump curve are "
            "multiplied by the next factor, as long as the network downstream of the pump stays "
            "within the limits and no QMAX_LPS outlet limit is exceeded. Pumps are then reduced "
            "to the smallest factor that still meets the thresholds. Ideal pumps (*) are not changed.")
        form.addRow(self.chk_pumps)
        self.txt_pump_factors = QLineEdit("1.25, 1.5, 1.75, 2, 2.5, 3, 4, 5, 6, 8, 10")
        self.txt_pump_factors.setToolTip(
            "Factors applied to the flows of each pump curve, separated by commas. "
            "1 = the curve as entered; capacity is never reduced below it.")
        self.chk_pumps.toggled.connect(self.txt_pump_factors.setEnabled)
        form.addRow("Pump capacity factors:", self.txt_pump_factors)
        self.spn_max_starts = QDoubleSpinBox()
        self.spn_max_starts.setRange(0.0, 60.0)
        self.spn_max_starts.setDecimals(0)
        self.spn_max_starts.setValue(10.0)
        self.spn_max_starts.setSuffix(" /h")
        self.spn_max_starts.setToolTip(
            "Maximum start-ups per hour of each pump (typically 10-15). Start and stop levels of a "
            "strengthened pump station are planned from V = 900·Q/Z and checked against the start-ups "
            "simulated by SWMM; if exceeded, the start/stop differential is raised, then the flow is "
            "split over one more duty pump, then the wet well is enlarged. 0 = no check, keep the "
            "levels entered by the user.")
        form.addRow("Maximum start-ups per pump:", self.spn_max_starts)
        self.spn_duty_pumps = QSpinBox()
        self.spn_duty_pumps.setRange(1, 6)
        self.spn_duty_pumps.setValue(3)
        self.spn_duty_pumps.setToolTip("Identical duty pumps that can be installed in one wet well.")
        form.addRow("Installable duty pumps:", self.spn_duty_pumps)
        self.chk_standby = QCheckBox("Plus one standby pump (not counted in the capacity)")
        self.chk_standby.setChecked(True)
        form.addRow(self.chk_standby)
        self.spn_well_min = QDoubleSpinBox()
        self.spn_well_min.setRange(0.0, 50.0)
        self.spn_well_min.setDecimals(2)
        self.spn_well_min.setSuffix(" m")
        self.spn_well_min.setSpecialValueText("pump stop level")
        self.spn_well_min.setToolTip("Lowest stop level above the wet-well invert. 0 = the stop level entered for the pump.")
        form.addRow("Wet well lowest stop level:", self.spn_well_min)
        self.spn_well_max = QDoubleSpinBox()
        self.spn_well_max.setRange(0.0, 50.0)
        self.spn_well_max.setDecimals(2)
        self.spn_well_max.setSuffix(" m")
        self.spn_well_max.setSpecialValueText("inlet sewer invert")
        self.spn_well_max.setToolTip(
            "Highest start level above the wet-well invert. 0 = the invert of the lowest sewer entering "
            "the wet well (or its depth minus 0.30 m).")
        form.addRow("Wet well highest start level:", self.spn_well_max)
        for widget in (self.spn_max_starts, self.spn_duty_pumps, self.chk_standby, self.spn_well_min, self.spn_well_max):
            self.chk_pumps.toggled.connect(widget.setEnabled)
        self.chk_load_final_results = QCheckBox("Rerun the optimized model and load final results into QGIS")
        self.chk_load_final_results.setChecked(True)
        self.chk_load_final_results.setToolTip(
            "Runs a final simulation with the best INP and creates result layers using the selected node and conduit layers."
        )
        form.addRow(self.chk_load_final_results)
        layout.addLayout(form)
        if mode == "pumps":
            note.setText(
                "Select the simulation report of the network whose pump stations are to be sized (run it "
                "with the Chicago storm). Conduit diameters are not changed. When a node at or upstream of a "
                "wet well floods, the pump capacity is raised by the next factor, split into duty pumps and "
                "checked against the start-ups per hour; then it is reduced to the smallest factor that "
                "still meets the thresholds.")
            self.chk_pumps.setChecked(True)
            self.chk_pumps.hide()
            self.txt_diameters.setEnabled(False)
            form.labelForField(self.txt_diameters).hide()
            self.txt_diameters.hide()
            self.txt_output.setText(os.path.join(default_dir, "dimensionamento_pompe_swmm"))

        warning = QLabel(
            "The optimizer only changes conduit diameters from the catalogue and, if enabled, "
            "the capacity of pumps. "
            "The designer must verify elevations, cover, velocities, freeboard, constructability "
            "and the operation of special structures."
        )
        warning.setWordWrap(True)
        layout.addWidget(warning)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("OK")
        buttons.button(QDialogButtonBox.Cancel).setText("Cancel")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def choose_rpt(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select SWMM report", os.path.dirname(self.txt_rpt.text()), "SWMM report (*.rpt);;All files (*)")
        if path:
            self.txt_rpt.setText(path)
            matching_inp = os.path.splitext(path)[0] + ".inp"
            if os.path.exists(matching_inp) and not self.txt_inp.text().strip():
                self.txt_inp.setText(matching_inp)

    def choose_inp(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select SWMM model", os.path.dirname(self.txt_inp.text()), "SWMM input (*.inp);;All files (*)")
        if path:
            self.txt_inp.setText(path)

    def choose_output(self):
        path = QFileDialog.getExistingDirectory(self, "Optimization folder", self.txt_output.text())
        if path:
            self.txt_output.setText(path)

    def settings(self):
        raw = self.txt_diameters.text().replace(";", ",")
        diameters = tuple(sorted(set(float(value.strip().replace(",", ".")) for value in raw.split(",") if value.strip())))
        if not diameters:
            raise ValueError("Enter at least one available diameter.")
        values = dict(
            max_fill_pct=self.spn_fill.value(),
            max_flood_m3=self.spn_flood.value(), diameters_m=diameters,
        )
        values["max_simulations"] = int(self.spn_max_sims.value())
        values["min_velocity_ms"] = float(self.spn_v_min.value())
        values["max_velocity_ms"] = float(self.spn_v_max.value())
        save_velocity_limits(values["min_velocity_ms"], values["max_velocity_ms"])
        values["optimize_pumps"] = self.chk_pumps.isChecked()
        values["optimize_conduits"] = self.mode != "pumps"
        if values["optimize_pumps"]:
            raw = self.txt_pump_factors.text().replace(";", ",")
            try:
                factors = tuple(sorted({float(value.strip()) for value in raw.split(",") if value.strip()}))
            except ValueError:
                raise ValueError("Pump capacity factors must be numbers separated by commas.")
            factors = tuple(f for f in factors if f > 1.0)
            if not factors:
                raise ValueError("Enter at least one pump capacity factor greater than 1.")
            values["pump_factors"] = factors
            values["max_starts_per_hour"] = float(self.spn_max_starts.value())
            values["max_duty_pumps"] = int(self.spn_duty_pumps.value())
            values["standby_pump"] = self.chk_standby.isChecked()
            values["wet_well_min_level_m"] = float(self.spn_well_min.value())
            values["wet_well_max_level_m"] = float(self.spn_well_max.value())
        from .optimizer import OptimizerSettings
        return OptimizerSettings(**values)


def parse_diameter_catalogue(text):
    """Diameters [m] of a comma-separated catalogue (decimal comma accepted
    when the values are separated by semicolons or spaces)."""
    raw = str(text or "").strip()
    if ";" in raw:
        values = [v.replace(",", ".") for v in raw.split(";")]
    else:
        values = re.split(r"[,\s]+", raw)
    try:
        diameters = sorted({float(v) for v in values if v.strip()})
    except ValueError:
        raise ValueError("The diameter catalogue must be numbers in metres separated by commas.")
    if not diameters or diameters[0] <= 0:
        raise ValueError("Enter at least one available diameter greater than zero.")
    return diameters


def automatic_outfall_node(conduits, other_links, extra_outfalls):
    """The main outfall node: the single node where the network ends.

    A node is terminal when links end there and none leaves it (weirs, orifices
    and pumps count as leaving links).  Drawn outfalls are never candidates.
    With drawn outfalls and no terminal node the drawn outfalls are the only
    exits, and None is returned.  Raises ValueError when the end is ambiguous.
    """
    leaving = {str(c["from_node"]) for c in conduits} | {
        str(link.get("from_node")) for link in other_links if link.get("from_node")}
    drawn = {str(o["node_id"]) for o in extra_outfalls}
    candidates = sorted({str(c["to_node"]) for c in conduits} - leaving - drawn)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates and drawn:
        return None
    if not candidates:
        raise ValueError("Enter an outfall node ID: the network has no terminal node.")
    raise ValueError(
        "Enter an outfall node ID: the network ends in {} nodes ({}). Automatic selection "
        "requires exactly one terminal node.".format(len(candidates), ", ".join(candidates[:8])))


class SewerSWMMBuilderDialog(QDialog):
    def __init__(self, iface, plugin_dir, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.temporal_source = None
        self.temporal_dock = None
        self.active_revision = None
        self.optimized_result = None
        self.plugin_dir = plugin_dir
        self.canvas = iface.mapCanvas()
        self.basin_geom = None
        self.basin_crs = None
        self.draw_tool = None
        self.trace_draw_tool = None
        self.pump_draw_tool = None
        self.regulator_draw_tool = None
        self.extra_node_draw_tool = None
        self.manual_link_draw_tool = None
        self.orifice_definitions = []
        self.weir_definitions = []
        self.pump_definitions = []
        self.pump_edit_index = None
        self.storage_definitions = []
        self.storage_edit_index = None
        self.manual_link_definitions = []
        self.additional_preview_items = []
        self.existing_branch_highlight_items = []
        self.imported_existing_node_layer_id = ""
        self.imported_existing_conduit_layer_id = ""
        self.imported_existing_is_branched = False
        self.imported_existing_branches = []
        self.existing_branch_trace_id = ""
        self.existing_branch_nodes_id = ""
        self.subcatch_layer = None
        self.trace_nodes_layer = None
        self.profile_nodes_layer = None
        self.tratte_layer = None
        self.collector_workflow_locked = False
        self.setWindowTitle("SWMM Sewer Builder")
        self.resize(760, 650)
        self._build_ui()
        self.refresh_layers()
        self.applied_additions = self._capture_additions()

    def _build_ui(self):
        layout = QVBoxLayout(self)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        def make_scroll_tab(title):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QScrollArea.NoFrame)
            page = QWidget()
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(10, 10, 10, 10)
            page_layout.setSpacing(8)
            scroll.setWidget(page)
            self.tabs.addTab(scroll, title)
            return page_layout

        tab_input = make_scroll_tab("1 - Settings")
        tab_sewer = make_scroll_tab("2 - Sewer Builder")
        tab_swmm = make_scroll_tab('3 - Catchment / SWMM')
        tab_output = make_scroll_tab("4 - Run && Results")

        intro = QLabel('Set the main working folder. All files generated by the plugin are saved automatically in this folder, without intermediate save dialogs.')
        intro.setWordWrap(True)
        tab_input.addWidget(intro)

        box_workdir = QGroupBox('Working / output folder')
        l_workdir = QVBoxLayout(box_workdir)
        row_main_out = QHBoxLayout()
        row_main_out.addWidget(QLabel('Output folder:'))
        self.txt_outdir = QLineEdit(os.path.expanduser("~"))
        row_main_out.addWidget(self.txt_outdir)
        btn_main_out = QPushButton("Browse")
        btn_main_out.clicked.connect(self.choose_outdir)
        row_main_out.addWidget(btn_main_out)
        l_workdir.addLayout(row_main_out)
        note_out = QLabel('Used for manholes, profiles, conduits, added alignments, SWMM input, subcatchments, INP/RPT/OUT files and results.')
        note_out.setWordWrap(True)
        l_workdir.addWidget(note_out)
        tab_input.addWidget(box_workdir)
        tab_input.addStretch(1)

        box_layers = QGroupBox("① Network")
        l_layers = QVBoxLayout(box_layers)
        network_fields = QFormLayout()
        self.cmb_nodi = QComboBox()
        self.cmb_condotte = QComboBox()
        network_fields.addRow("Node layer", self.cmb_nodi)
        network_fields.addRow("Conduit layer", self.cmb_condotte)
        l_layers.addLayout(network_fields)

        box_sewer = QGroupBox('Sewer Builder')
        l_sewer = QVBoxLayout(box_sewer)

        workflow_selector = QGroupBox('Choose the operation')
        workflow_selector_layout = QHBoxLayout(workflow_selector)
        self.btn_mode_create_network = QPushButton('Create a new network')
        self.btn_mode_create_network.setCheckable(True)
        self.btn_mode_create_network.setMinimumHeight(42)
        self.btn_mode_create_network.setToolTip('Show the guided workflow for creating the main pipe and additional pipes.')
        self.btn_mode_verify_network = QPushButton('Verify existing shapefiles / GeoPackages')
        self.btn_mode_verify_network.setCheckable(True)
        self.btn_mode_verify_network.setMinimumHeight(42)
        self.btn_mode_verify_network.setToolTip('Show only the workflow for importing, correcting and validating an existing network.')
        workflow_selector_layout.addWidget(self.btn_mode_create_network)
        workflow_selector_layout.addWidget(self.btn_mode_verify_network)
        l_sewer.addWidget(workflow_selector)

        self.sewer_workflow_stack = QStackedWidget()
        self.page_create_network = QWidget()
        self.layout_create_network = QVBoxLayout(self.page_create_network)
        self.layout_create_network.setContentsMargins(0, 4, 0, 0)
        self.layout_create_network.setSpacing(8)
        self.page_verify_network = QWidget()
        self.layout_verify_network = QVBoxLayout(self.page_verify_network)
        self.layout_verify_network.setContentsMargins(0, 4, 0, 0)
        self.layout_verify_network.setSpacing(8)
        self.sewer_workflow_stack.addWidget(self.page_create_network)
        self.sewer_workflow_stack.addWidget(self.page_verify_network)
        l_sewer.addWidget(self.sewer_workflow_stack)
        self.btn_mode_create_network.clicked.connect(lambda _checked: self._switch_sewer_builder_mode(0))
        self.btn_mode_verify_network.clicked.connect(lambda _checked: self._switch_sewer_builder_mode(1))
        self._switch_sewer_builder_mode(0)

        intro_sewer = QLabel(
            'This tab is organized in two phases: first create the <b>main pipe</b>, '
            "then repeat the same steps for each <b>additional pipe</b>. "
            "Steps <b>1 → 2 → 3</b> are always required to produce layers usable in SWMM."
        )
        intro_sewer.setWordWrap(True)
        self.layout_create_network.addWidget(intro_sewer)

        box_active_trace = QGroupBox('Active alignment to process')
        l_active_trace = QVBoxLayout(box_active_trace)
        note_active_trace = QLabel(
            'Select the alignment on which steps 1 → 2 → 3 will be run. '
            'When drawing an additional pipe, the plugin automatically sets this field to the newly added alignment.'
        )
        note_active_trace.setWordWrap(True)
        l_active_trace.addWidget(note_active_trace)

        row_trace = QHBoxLayout()
        row_trace.addWidget(QLabel('Active design alignment:'))
        self.cmb_tracciato = QComboBox()
        row_trace.addWidget(self.cmb_tracciato)
        l_active_trace.addLayout(row_trace)

        row_dtm = QHBoxLayout()
        row_dtm.addWidget(QLabel("Ground DTM/raster:"))
        self.cmb_dtm = QComboBox()
        row_dtm.addWidget(self.cmb_dtm)
        row_dtm.addWidget(QLabel('Manhole spacing [m]:'))
        self.spn_node_interval = QDoubleSpinBox()
        self.spn_node_interval.setRange(MIN_CONDUIT_LENGTH_M, 1000.0)
        self.spn_node_interval.setDecimals(1)
        self.spn_node_interval.setValue(50.0)
        row_dtm.addWidget(self.spn_node_interval)
        l_active_trace.addLayout(row_dtm)
        self.layout_create_network.addWidget(box_active_trace)

        # Profile design parameters are no longer exposed in the Sewer Builder tab:
        # downstream invert Hi, flow rate, slope, diameter, material and excavation type
        # are set directly in the manhole profile editor, where they can also be edited with undo.
        self.txt_hi = QLineEdit("")
        self.txt_hi.setVisible(False)

        note_profile_params = QLabel(
            'Downstream elevation Hi, flow Q, design slope, DN, material and excavation type '
            'are set and edited only in the manhole profile editor.'
        )
        note_profile_params.setWordWrap(True)
        self.layout_create_network.addWidget(note_profile_params)

        self.box_main_workflow = QGroupBox("A) Step 1 - Main pipe (to be completed only once)")
        l_main_workflow = QVBoxLayout(self.box_main_workflow)
        self.lbl_collector_state = QLabel(
            "<b>Status:</b> main pipe not created yet.<br>"
            "Select the main alignment in the 'Active alignment' field and follow steps 1 → 2 → 3 below."
        )
        self.lbl_collector_state.setWordWrap(True)
        l_main_workflow.addWidget(self.lbl_collector_state)

        row_sewer_btn = QHBoxLayout()
        self.btn_nodes_from_trace = QPushButton('1) Create pipe manholes')
        self.btn_nodes_from_trace.setToolTip('Required step 1: generate manholes along the main alignment and sample the DEM.')
        self.btn_nodes_from_trace.clicked.connect(self.create_nodes_from_trace_dtm)
        row_sewer_btn.addWidget(self.btn_nodes_from_trace)
        self.btn_calc_profile = QPushButton('2) Open pipe profile editor')
        self.btn_calc_profile.setToolTip('Required step 2: compute/edit the main profile, then save manhole_calculated.')
        self.btn_calc_profile.clicked.connect(self.calculate_profile_from_nodes)
        row_sewer_btn.addWidget(self.btn_calc_profile)
        self.btn_segments_from_profile = QPushButton('3) Create pipe conduits')
        self.btn_segments_from_profile.setToolTip('Required step 3: create the conduits/links of the main pipe.')
        self.btn_segments_from_profile.clicked.connect(lambda _checked=False: self.create_segments_from_profile_nodes())
        row_sewer_btn.addWidget(self.btn_segments_from_profile)
        l_main_workflow.addLayout(row_sewer_btn)

        self.btn_unlock_collector = QPushButton("Unlock main pipe for corrections")
        self.btn_unlock_collector.setToolTip("Use this only if you need to repeat the main pipe steps.")
        self.btn_unlock_collector.clicked.connect(lambda: self.set_collector_workflow_locked(False, manual=True))
        self.btn_unlock_collector.setVisible(False)
        l_main_workflow.addWidget(self.btn_unlock_collector)

        box_main_edit = QGroupBox("Corrections after creating the main pipe")
        l_main_edit = QVBoxLayout(box_main_edit)
        note_main_edit = QLabel(
            'If you have already completed steps 1 → 2 → 3 but need to correct the profile, '
            'select the pipe manhole_calculated layer in the node/manhole input field, '
            'open the editor, save, and then regenerate the conduits. There is no need to recreate the manholes from the DEM.'
        )
        note_main_edit.setWordWrap(True)
        l_main_edit.addWidget(note_main_edit)

        row_main_edit_layer = QHBoxLayout()
        row_main_edit_layer.addWidget(QLabel("Computed manhole layer to edit:"))
        self.cmb_main_edit_pozzetti = QComboBox()
        self.cmb_main_edit_pozzetti.setToolTip('Select the pipe point layer manhole_calculated to reopen in the profile editor.')
        row_main_edit_layer.addWidget(self.cmb_main_edit_pozzetti)
        l_main_edit.addLayout(row_main_edit_layer)

        row_main_edit = QHBoxLayout()
        self.btn_main_edit_existing_profile = QPushButton('Edit existing pipe profile')
        self.btn_main_edit_existing_profile.clicked.connect(lambda: self.edit_existing_profile_from_combo(self.cmb_main_edit_pozzetti))
        row_main_edit.addWidget(self.btn_main_edit_existing_profile)
        self.btn_main_regen_segments = QPushButton('Regenerate pipe conduits after editing')
        self.btn_main_regen_segments.clicked.connect(lambda: self.regen_segments_from_profile_combo(self.cmb_main_edit_pozzetti))
        row_main_edit.addWidget(self.btn_main_regen_segments)
        l_main_edit.addLayout(row_main_edit)
        l_main_workflow.addWidget(box_main_edit)
        self.layout_create_network.addWidget(self.box_main_workflow)

        box_add = QGroupBox("B) Step 2 - Additional pipes")
        l_add = QVBoxLayout(box_add)
        note_branch_workflow = QLabel(
            'After creating the main pipe, select the existing conduits to connect to, '
            'draw the new pipe and then follow steps 1 → 2 → 3 below.'
        )
        note_branch_workflow.setWordWrap(True)
        l_add.addWidget(note_branch_workflow)

        row_snap_layer = QHBoxLayout()
        row_snap_layer.addWidget(QLabel('Existing conduits to connect to:'))
        self.cmb_snap_tratte = QComboBox()
        self.cmb_snap_tratte.setToolTip('Select the pipe_calculated layer of the pipe to connect the new pipe to.')
        row_snap_layer.addWidget(self.cmb_snap_tratte)
        l_add.addLayout(row_snap_layer)

        row_snap_nodes = QHBoxLayout()
        row_snap_nodes.addWidget(QLabel('Existing nodes to connect to (optional):'))
        self.cmb_snap_nodi = QComboBox()
        self.cmb_snap_nodi.setToolTip('Select the already computed manhole/node layer. While drawing, the pipe can snap directly to an existing node without splitting the conduit.')
        row_snap_nodes.addWidget(self.cmb_snap_nodi)
        l_add.addLayout(row_snap_nodes)

        row_add1 = QHBoxLayout()
        row_add1.addWidget(QLabel('New sewer node prefix:'))
        self.txt_branch_prefix = QLineEdit("")
        self.txt_branch_prefix.setPlaceholderText("auto: A, B, C...")
        row_add1.addWidget(self.txt_branch_prefix)
        row_add1.addWidget(QLabel("Snap tolerance [m]:"))
        self.spn_snap_tolerance = QDoubleSpinBox()
        self.spn_snap_tolerance.setRange(0.01, 100.0)
        self.spn_snap_tolerance.setDecimals(2)
        self.spn_snap_tolerance.setValue(2.00)
        row_add1.addWidget(self.spn_snap_tolerance)
        l_add.addLayout(row_add1)
        self.btn_draw_new_trace = QPushButton('Draw new connected pipe')
        self.btn_draw_new_trace.setToolTip('Draw a new polyline; while drawing, the snap point is displayed. Green = valid snap, red = outside tolerance.')
        self.btn_draw_new_trace.clicked.connect(self.start_draw_connected_trace)
        l_add.addWidget(self.btn_draw_new_trace)

        note_branch_steps = QLabel(
            "<b>Required steps for the newly drawn pipe:</b> "
            'after right-clicking, the new alignment automatically becomes the active alignment; '
            "click steps 1 → 2 → 3 in sequence."
        )
        note_branch_steps.setWordWrap(True)
        l_add.addWidget(note_branch_steps)

        row_branch_btn = QHBoxLayout()
        self.btn_branch_nodes_from_trace = QPushButton('1) Create pipe manholes')
        self.btn_branch_nodes_from_trace.setToolTip('Step 1 for the pipe: generate manholes on the active alignment and sample the DEM.')
        self.btn_branch_nodes_from_trace.clicked.connect(self.create_nodes_from_trace_dtm)
        row_branch_btn.addWidget(self.btn_branch_nodes_from_trace)
        self.btn_branch_calc_profile = QPushButton('2) Open pipe profile editor')
        self.btn_branch_calc_profile.setToolTip('Step 2 for the pipe: compute/edit the profile and save the pipe manhole_calculated layer.')
        self.btn_branch_calc_profile.clicked.connect(self.calculate_profile_from_nodes)
        row_branch_btn.addWidget(self.btn_branch_calc_profile)
        self.btn_branch_segments_from_profile = QPushButton('3) Create pipe conduits')
        self.btn_branch_segments_from_profile.setToolTip('Step 3 for the pipe: create pipe conduits from the saved profile.')
        self.btn_branch_segments_from_profile.clicked.connect(lambda _checked=False: self.create_segments_from_profile_nodes())
        row_branch_btn.addWidget(self.btn_branch_segments_from_profile)
        l_add.addLayout(row_branch_btn)

        box_branch_edit = QGroupBox('Corrections after creating pipe conduits')
        l_branch_edit = QVBoxLayout(box_branch_edit)
        note_branch_edit = QLabel(
            'If you need to make changes after creating the pipe manholes, profile and conduits, '
            'do not recreate the pipe: select the related manhole_calculated layer, reopen the editor, save, '
            'then regenerate the pipe conduits. The plugin reuses the active alignment and overwrites the pipe pipe_calculated file.'
        )
        note_branch_edit.setWordWrap(True)
        l_branch_edit.addWidget(note_branch_edit)

        row_branch_edit_layer = QHBoxLayout()
        row_branch_edit_layer.addWidget(QLabel("Pipe computed manhole layer to edit:"))
        self.cmb_branch_edit_pozzetti = QComboBox()
        self.cmb_branch_edit_pozzetti.setToolTip('Select the pipe point layer manhole_calculated to reopen in the profile editor.')
        row_branch_edit_layer.addWidget(self.cmb_branch_edit_pozzetti)
        l_branch_edit.addLayout(row_branch_edit_layer)

        row_branch_edit = QHBoxLayout()
        self.btn_branch_edit_existing_profile = QPushButton('Edit existing pipe profile')
        self.btn_branch_edit_existing_profile.clicked.connect(lambda: self.edit_existing_profile_from_combo(self.cmb_branch_edit_pozzetti))
        row_branch_edit.addWidget(self.btn_branch_edit_existing_profile)
        self.btn_branch_regen_segments = QPushButton('Regenerate pipe conduits after editing')
        self.btn_branch_regen_segments.clicked.connect(lambda: self.regen_segments_from_profile_combo(self.cmb_branch_edit_pozzetti))
        row_branch_edit.addWidget(self.btn_branch_regen_segments)
        l_branch_edit.addLayout(row_branch_edit)
        l_add.addWidget(box_branch_edit)
        self.layout_create_network.addWidget(box_add)

        box_existing = QGroupBox("C) Verify and complete an existing network")
        l_existing = QVBoxLayout(box_existing)
        note_existing = QLabel(
            "Import existing node and conduit layers from the QGIS project. Sewer Builder creates a new normalized GeoPackage, "
            "reconstructs missing topology and elevations where possible, then uses the resulting layers in the usual catchment and SWMM workflow. "
            "Original layers are never modified."
        )
        note_existing.setWordWrap(True)
        l_existing.addWidget(note_existing)

        existing_grid = QGridLayout()
        existing_grid.addWidget(QLabel("Existing node layer:"), 0, 0)
        self.cmb_existing_nodes = QComboBox()
        existing_grid.addWidget(self.cmb_existing_nodes, 0, 1)
        existing_grid.addWidget(QLabel("Existing conduit layer:"), 1, 0)
        self.cmb_existing_conduits = QComboBox()
        existing_grid.addWidget(self.cmb_existing_conduits, 1, 1)
        existing_grid.addWidget(QLabel("DTM for missing ground elevations:"), 2, 0)
        self.cmb_existing_dtm = QComboBox()
        self.cmb_existing_dtm.addItem("No DTM", "")
        existing_grid.addWidget(self.cmb_existing_dtm, 2, 1)
        l_existing.addLayout(existing_grid)

        defaults_row = QHBoxLayout()
        defaults_row.addWidget(QLabel("Snap tolerance [m]:"))
        self.spn_existing_snap = QDoubleSpinBox()
        self.spn_existing_snap.setRange(0.01, 100.0)
        self.spn_existing_snap.setDecimals(2)
        self.spn_existing_snap.setValue(2.0)
        defaults_row.addWidget(self.spn_existing_snap)
        defaults_row.addWidget(QLabel("Default depth [m]:"))
        self.spn_existing_depth = QDoubleSpinBox()
        self.spn_existing_depth.setRange(0.10, 20.0)
        self.spn_existing_depth.setDecimals(2)
        self.spn_existing_depth.setValue(1.50)
        defaults_row.addWidget(self.spn_existing_depth)
        diameter_rule = QLabel(
            "Missing diameter: use the larger value between the immediately upstream and downstream conduits."
        )
        diameter_rule.setWordWrap(True)
        defaults_row.addWidget(diameter_rule, 1)
        l_existing.addLayout(defaults_row)

        existing_buttons = QHBoxLayout()
        self.btn_import_existing_network = QPushButton("1) Import, map fields and verify network")
        self.btn_import_existing_network.clicked.connect(self.import_existing_network)
        existing_buttons.addWidget(self.btn_import_existing_network)
        self.btn_edit_imported_profile = QPushButton("2) Open selected branch profile")
        self.btn_edit_imported_profile.setEnabled(False)
        self.btn_edit_imported_profile.clicked.connect(self.open_imported_network_profile)
        existing_buttons.addWidget(self.btn_edit_imported_profile)
        l_existing.addLayout(existing_buttons)
        branch_row = QHBoxLayout()
        branch_row.addWidget(QLabel("Profile branch to correct:"))
        self.cmb_existing_branch = QComboBox()
        self.cmb_existing_branch.setEnabled(False)
        self.cmb_existing_branch.setToolTip(
            "Branches are continuous topological paths between upstream ends, junctions, splits and terminal nodes."
        )
        self.cmb_existing_branch.currentIndexChanged.connect(self._update_existing_branch_profile_mode)
        branch_row.addWidget(self.cmb_existing_branch, 1)
        l_existing.addLayout(branch_row)

        profile_mode_row = QHBoxLayout()
        profile_mode_row.addWidget(QLabel("Profile editing mode:"))
        self.cmb_existing_profile_mode = QComboBox()
        self.cmb_existing_profile_mode.addItem("Automatic (recommended from available data)", "auto")
        self.cmb_existing_profile_mode.addItem("Complete reconstruction - no invert data", "rebuild")
        self.cmb_existing_profile_mode.addItem("Assisted completion - partial invert data", "assisted")
        self.cmb_existing_profile_mode.addItem("Verify/edit - complete invert data", "review")
        self.cmb_existing_profile_mode.currentIndexChanged.connect(self._update_existing_branch_profile_mode)
        profile_mode_row.addWidget(self.cmb_existing_profile_mode, 1)
        l_existing.addLayout(profile_mode_row)
        self.lbl_existing_profile_mode = QLabel(
            "Import the network and select a branch: Sewer Builder will analyse only that branch."
        )
        self.lbl_existing_profile_mode.setWordWrap(True)
        self.lbl_existing_profile_mode.setStyleSheet(
            "QLabel { background: #eef5fb; border: 1px solid #b8d2e8; border-radius: 4px; padding: 6px; }"
        )
        l_existing.addWidget(self.lbl_existing_profile_mode)

        box_existing_conduits = QGroupBox("3) Create/update conduits for SWMM simulation")
        existing_conduits_layout = QVBoxLayout(box_existing_conduits)
        existing_conduits_note = QLabel(
            "After saving the corrected profiles, rebuild the hydraulic attributes of all verified conduits. "
            "The command updates endpoints, invert elevations, lengths, slopes and diameters, then selects the complete network as the SWMM input."
        )
        existing_conduits_note.setWordWrap(True)
        existing_conduits_layout.addWidget(existing_conduits_note)
        self.btn_build_existing_conduits = QPushButton("3) Create/update verified conduits")
        self.btn_build_existing_conduits.setEnabled(False)
        self.btn_build_existing_conduits.clicked.connect(self.create_or_update_imported_network_conduits)
        existing_conduits_layout.addWidget(self.btn_build_existing_conduits)
        self.btn_edit_existing_conduit_fields = QPushButton("Edit imported conduit fields manually")
        self.btn_edit_existing_conduit_fields.setEnabled(False)
        self.btn_edit_existing_conduit_fields.clicked.connect(self.open_imported_conduit_editor)
        existing_conduits_layout.addWidget(self.btn_edit_existing_conduit_fields)
        l_existing.addWidget(box_existing_conduits)

        box_existing_new = QGroupBox("D) Add new branches to the existing network")
        existing_new_layout = QVBoxLayout(box_existing_new)
        existing_new_note = QLabel(
            "Draw a new pipe with the same tools as <b>Create a new network</b>. The last vertex snaps to a verified "
            "conduit (the conduit is split and the invert at the connection point is kept) or to a verified node "
            "(its invert is kept). Manholes take their ground level from the DTM selected above; the profile editor "
            "computes the new branch upstream from the connection invert. Step 3 adds the new manholes and conduits "
            "to the verified network layers, which stay the SWMM input."
        )
        existing_new_note.setWordWrap(True)
        existing_new_layout.addWidget(existing_new_note)
        existing_new_row = QHBoxLayout()
        existing_new_row.addWidget(QLabel("Node prefix:"))
        self.txt_existing_branch_prefix = QLineEdit("")
        self.txt_existing_branch_prefix.setPlaceholderText("auto: A, B, C...")
        existing_new_row.addWidget(self.txt_existing_branch_prefix)
        existing_new_row.addWidget(QLabel("Manhole spacing [m]:"))
        self.spn_existing_branch_interval = QDoubleSpinBox()
        self.spn_existing_branch_interval.setRange(MIN_CONDUIT_LENGTH_M, 1000.0)
        self.spn_existing_branch_interval.setDecimals(1)
        self.spn_existing_branch_interval.setValue(50.0)
        existing_new_row.addWidget(self.spn_existing_branch_interval)
        existing_new_row.addWidget(QLabel("Snap tolerance [m]:"))
        self.spn_existing_branch_snap = QDoubleSpinBox()
        self.spn_existing_branch_snap.setRange(0.01, 100.0)
        self.spn_existing_branch_snap.setDecimals(2)
        self.spn_existing_branch_snap.setValue(2.0)
        existing_new_row.addWidget(self.spn_existing_branch_snap)
        existing_new_layout.addLayout(existing_new_row)
        self.btn_existing_draw_branch = QPushButton("Draw new branch connected to the existing network")
        self.btn_existing_draw_branch.setToolTip(
            "Draw a polyline ending on the existing network; right-click to finish. Green snap = within tolerance."
        )
        self.btn_existing_draw_branch.clicked.connect(self.start_draw_existing_network_branch)
        existing_new_layout.addWidget(self.btn_existing_draw_branch)
        existing_new_buttons = QHBoxLayout()
        self.btn_existing_branch_nodes = QPushButton("1) Create branch manholes (DTM)")
        self.btn_existing_branch_nodes.clicked.connect(self.create_existing_network_branch_nodes)
        existing_new_buttons.addWidget(self.btn_existing_branch_nodes)
        self.btn_existing_branch_profile = QPushButton("2) Open branch profile editor")
        self.btn_existing_branch_profile.clicked.connect(self.open_existing_network_branch_profile)
        existing_new_buttons.addWidget(self.btn_existing_branch_profile)
        self.btn_existing_branch_conduits = QPushButton("3) Create conduits and add to network")
        self.btn_existing_branch_conduits.clicked.connect(self.add_existing_network_branch_conduits)
        existing_new_buttons.addWidget(self.btn_existing_branch_conduits)
        existing_new_layout.addLayout(existing_new_buttons)
        self.lbl_existing_branch_state = QLabel("Import the existing network first (step 1 above).")
        self.lbl_existing_branch_state.setWordWrap(True)
        existing_new_layout.addWidget(self.lbl_existing_branch_state)
        l_existing.addWidget(box_existing_new)

        self.lbl_existing_network_status = QLabel("No existing network imported in this session.")
        self.lbl_existing_network_status.setWordWrap(True)
        l_existing.addWidget(self.lbl_existing_network_status)
        self.layout_verify_network.addWidget(box_existing)
        self.layout_create_network.addStretch(1)
        self.layout_verify_network.addStretch(1)

        tab_sewer.addWidget(box_sewer)
        tab_sewer.addStretch(1)

        box_basin = QGroupBox('Drainage catchment')
        l_basin = QVBoxLayout(box_basin)
        self.lbl_basin = QLabel('No polygon acquired.')
        l_basin.addWidget(self.lbl_basin)
        row_basin_layer = QHBoxLayout()
        row_basin_layer.addWidget(QLabel('Existing catchment polygon layer:'))
        self.cmb_basin_layer = QComboBox()
        self.cmb_basin_layer.addItem('Use polygon drawn on map', "")
        self.cmb_basin_layer.setToolTip(
            'Optional polygon layer used as the catchment boundary. If features are selected, '
            'only the selected polygons are used; otherwise all layer polygons are dissolved.'
        )
        self.cmb_basin_layer.currentIndexChanged.connect(self._update_basin_source_label)
        row_basin_layer.addWidget(self.cmb_basin_layer)
        self.btn_refresh_basin_layers = QPushButton('Refresh layers')
        self.btn_refresh_basin_layers.clicked.connect(self.refresh_layers)
        row_basin_layer.addWidget(self.btn_refresh_basin_layers)
        l_basin.addLayout(row_basin_layer)
        row_basin = QHBoxLayout()
        self.btn_draw = QPushButton('Draw catchment polygon on map')
        self.btn_draw.clicked.connect(self.start_draw_basin)
        row_basin.addWidget(self.btn_draw)
        self.btn_clear = QPushButton("Clear polygon")
        self.btn_clear.clicked.connect(self.clear_basin)
        row_basin.addWidget(self.btn_clear)
        l_basin.addLayout(row_basin)
        tab_swmm.addWidget(box_basin)

        box_params = QGroupBox("Hydrologic and rainfall parameters")
        l_params = QVBoxLayout(box_params)

        rain_split = QHBoxLayout()

        box_hydro = QGroupBox('Subcatchment hydrologic parameters')
        l_hydro = QVBoxLayout(box_hydro)
        row_imp_mode = QHBoxLayout()
        row_imp_mode.addWidget(QLabel("Imperviousness method:"))
        self.cmb_imperv_mode = QComboBox()
        self.cmb_imperv_mode.addItems(['Manual', 'Compute from roofs/roads'])
        self.cmb_imperv_mode.setToolTip(
            'Manual = use the percentage specified below. '
            'Compute from roofs/roads = intersect each subcatchment with the selected polygon layers '
            "and compute a weighted average using the runoff coefficients."
        )
        row_imp_mode.addWidget(self.cmb_imperv_mode)
        l_hydro.addLayout(row_imp_mode)

        row_imp = QHBoxLayout()
        row_imp.addWidget(QLabel('Manual imperviousness [%]:'))
        self.spn_imperv = QDoubleSpinBox()
        self.spn_imperv.setRange(0, 100)
        self.spn_imperv.setDecimals(1)
        self.spn_imperv.setValue(70.0)
        self.spn_imperv.setToolTip('Value used when the method is Manual or as fallback if the surface-based calculation does not produce valid data.')
        row_imp.addWidget(self.spn_imperv)
        l_hydro.addLayout(row_imp)

        box_pervious = QGroupBox("Pervious area runoff")
        l_pervious = QGridLayout(box_pervious)
        self.cmb_pervious_runoff = QComboBox()
        self.cmb_pervious_runoff.addItems([
            "Impervious areas only", "Manual Curve Number", "Curve Number from polygon layer"
        ])
        l_pervious.addWidget(self.cmb_pervious_runoff, 0, 0, 1, 2)

        self.spn_curve_number = QDoubleSpinBox()
        self.spn_curve_number.setRange(1, 100)
        self.spn_curve_number.setDecimals(1)
        self.spn_curve_number.setValue(75)
        self.spn_curve_number.setToolTip(
            "CN for the pervious fraction. In layer mode, it is used when there are no valid intersections."
        )
        l_pervious.addWidget(QLabel("Curve Number (pervious area)"), 1, 0)
        l_pervious.addWidget(self.spn_curve_number, 1, 1)

        self.spn_cn_drying_days = QDoubleSpinBox()
        self.spn_cn_drying_days.setRange(0.1, 365)
        self.spn_cn_drying_days.setDecimals(1)
        self.spn_cn_drying_days.setValue(7)
        l_pervious.addWidget(QLabel("Soil drying time [days]"), 2, 0)
        l_pervious.addWidget(self.spn_cn_drying_days, 2, 1)

        self.spn_curve_number.setEnabled(False)
        self.spn_cn_drying_days.setEnabled(False)
        self.cmb_pervious_runoff.currentIndexChanged.connect(self.spn_curve_number.setEnabled)
        self.cmb_pervious_runoff.currentIndexChanged.connect(self.spn_cn_drying_days.setEnabled)
        self.cmb_cn_layer = QgsMapLayerComboBox()
        self.cmb_cn_layer.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        self.cmb_cn_layer.setAllowEmptyLayer(True)
        self.cmb_cn_layer.setLayer(None)
        l_pervious.addWidget(QLabel("CN polygon layer"), 3, 0)
        l_pervious.addWidget(self.cmb_cn_layer, 3, 1)

        self.cmb_cn_field = QgsFieldComboBox()
        self.cmb_cn_field.setFilters(QgsFieldProxyModel.Numeric)
        self.cmb_cn_layer.layerChanged.connect(self.cmb_cn_field.setLayer)
        l_pervious.addWidget(QLabel("Numeric CN field"), 4, 0)
        l_pervious.addWidget(self.cmb_cn_field, 4, 1)
        for widget in (self.cmb_cn_layer, self.cmb_cn_field):
            widget.setEnabled(False)
            self.cmb_pervious_runoff.currentIndexChanged.connect(
                lambda index, widget=widget: widget.setEnabled(index == 2)
            )
        l_hydro.addWidget(box_pervious)

        box_imperv_layers = QGroupBox("Imperviousness calculation from surfaces")
        l_imp_layers = QGridLayout(box_imperv_layers)

        l_imp_layers.addWidget(QLabel('Roof layer:'), 0, 0)
        self.cmb_imperv_roofs = QComboBox()
        self.cmb_imperv_roofs.addItem('No roof layer', "")
        self.cmb_imperv_roofs.setToolTip('Polygon layer of roofs/building covers. It will be intersected with the subcatchments.')
        l_imp_layers.addWidget(self.cmb_imperv_roofs, 0, 1)
        l_imp_layers.addWidget(QLabel("Roof runoff coefficient:"), 0, 2)
        self.spn_coeff_roofs = QDoubleSpinBox()
        self.spn_coeff_roofs.setRange(0.0, 1.0)
        self.spn_coeff_roofs.setDecimals(3)
        self.spn_coeff_roofs.setSingleStep(0.05)
        self.spn_coeff_roofs.setValue(0.90)
        l_imp_layers.addWidget(self.spn_coeff_roofs, 0, 3)

        l_imp_layers.addWidget(QLabel('Road layer:'), 1, 0)
        self.cmb_imperv_roads = QComboBox()
        self.cmb_imperv_roads.addItem('No road layer', "")
        self.cmb_imperv_roads.setToolTip('Polygon layer of road/paved areas. It will be intersected with the subcatchments.')
        l_imp_layers.addWidget(self.cmb_imperv_roads, 1, 1)
        l_imp_layers.addWidget(QLabel("Road runoff coefficient:"), 1, 2)
        self.spn_coeff_roads = QDoubleSpinBox()
        self.spn_coeff_roads.setRange(0.0, 1.0)
        self.spn_coeff_roads.setDecimals(3)
        self.spn_coeff_roads.setSingleStep(0.05)
        self.spn_coeff_roads.setValue(0.85)
        l_imp_layers.addWidget(self.spn_coeff_roads, 1, 3)

        lbl_imp_note = QLabel(
            "%Impervious = ((Area tetti interna × coeff. tetti) + "
            "(internal road area × road coefficient)) / subcatchment area × 100. "
            'When this method is enabled, the manual value does not constrain the result: if there are no intersections, the computed value is 0%.'
        )
        lbl_imp_note.setWordWrap(True)
        l_imp_layers.addWidget(lbl_imp_note, 2, 0, 1, 4)
        l_hydro.addWidget(box_imperv_layers)

        row_sub_slope = QHBoxLayout()
        row_sub_slope.addWidget(QLabel('Subcatchment slope [m/m]:'))
        self.spn_slope = QDoubleSpinBox()
        self.spn_slope.setRange(0.0001, 1.0)
        self.spn_slope.setDecimals(4)
        self.spn_slope.setSingleStep(0.001)
        self.spn_slope.setValue(0.005)
        row_sub_slope.addWidget(self.spn_slope)
        l_hydro.addLayout(row_sub_slope)

        self.chk_slope_dtm = QCheckBox('Compute DEM slope for each subcatchment')
        self.chk_slope_dtm.setToolTip(
            'If enabled, each subcatchment slope is estimated by sampling the DEM '
            "at polygon vertices and at the centroid. The value above remains available as a fallback."
        )
        l_hydro.addWidget(self.chk_slope_dtm)

        lbl_slope_dtm_note = QLabel(
            "DEM slope: lightweight sampling at vertices and centroid; output is always in m/m, "
            "then converted to percent in the INP file."
        )
        lbl_slope_dtm_note.setWordWrap(True)
        l_hydro.addWidget(lbl_slope_dtm_note)

        box_ponding = QGroupBox("Surface ponding above manholes")
        l_ponding = QGridLayout(box_ponding)
        self.chk_ponding = QCheckBox("Store the water leaving a manhole and let it flow back (ALLOW_PONDING)")
        self.chk_ponding.setToolTip(
            "Off: the water rising above a rim is lost as flooding (SWMM default).\n"
            "On: it stays above the manhole over its ponded area and flows back into the network "
            "when there is room. Storage units and outfalls never pond.")
        l_ponding.addWidget(self.chk_ponding, 0, 0, 1, 4)
        l_ponding.addWidget(QLabel("Surface depth for the DEM area [m]:"), 1, 0)
        self.spn_pond_depth = QDoubleSpinBox()
        self.spn_pond_depth.setRange(0.01, 2.0)
        self.spn_pond_depth.setDecimals(2)
        self.spn_pond_depth.setSingleStep(0.05)
        self.spn_pond_depth.setValue(0.20)
        self.spn_pond_depth.setToolTip(
            "Ponded area from the DEM = part of the manhole's subcatchment whose ground is at most "
            "this much above the rim (about a kerb height).")
        l_ponding.addWidget(self.spn_pond_depth, 1, 1)
        l_ponding.addWidget(QLabel("Without DEM or roads [% of subcatchment]:"), 1, 2)
        self.spn_pond_fraction = QDoubleSpinBox()
        self.spn_pond_fraction.setRange(0.1, 100.0)
        self.spn_pond_fraction.setDecimals(1)
        self.spn_pond_fraction.setValue(10.0)
        l_ponding.addWidget(self.spn_pond_fraction, 1, 3)
        l_ponding.addWidget(QLabel("Minimum ponded area [m²]:"), 2, 0)
        self.spn_pond_min_area = QDoubleSpinBox()
        self.spn_pond_min_area.setRange(0.1, 100000.0)
        self.spn_pond_min_area.setDecimals(1)
        self.spn_pond_min_area.setValue(10.0)
        l_ponding.addWidget(self.spn_pond_min_area, 2, 1)
        lbl_ponding_note = QLabel(
            "Area of each manhole: node field a_ponded [m²] if filled in; otherwise from the DEM "
            "(selected in tab 1); otherwise the road area of its subcatchment; otherwise the % above. "
            "Sizing still aims at no flooding: ponding only keeps the water that leaves the manholes.")
        lbl_ponding_note.setWordWrap(True)
        l_ponding.addWidget(lbl_ponding_note, 3, 0, 1, 4)
        l_hydro.addWidget(box_ponding)
        rain_split.addWidget(box_hydro, 1)

        box_rain = QGroupBox('Design storm / hyetograph definition')
        l_rain_box = QVBoxLayout(box_rain)

        row_rain_type = QHBoxLayout()
        row_rain_type.addWidget(QLabel('Storm type:'))
        self.cmb_rain_type = QComboBox()
        self.cmb_rain_type.addItems(["Rectangular", "Chicago"])
        self.cmb_rain_type.setToolTip('Rectangular = constant average intensity computed from IDF h=a·t^n. Chicago = Keifer-Chu from IDF, with internal peak and before/after peak formulas.')
        row_rain_type.addWidget(self.cmb_rain_type)
        row_rain_type.addWidget(QLabel("Time interval [min]:"))
        self.spn_rain_step = QDoubleSpinBox()
        self.spn_rain_step.setRange(1, 60)
        self.spn_rain_step.setDecimals(0)
        self.spn_rain_step.setValue(5)
        self.spn_rain_step.setToolTip('Time interval used to discretize the rainfall in the SWMM TIMESERIES.')
        row_rain_type.addWidget(self.spn_rain_step)
        l_rain_box.addLayout(row_rain_type)

        row_rain = QHBoxLayout()
        row_rain.addWidget(QLabel("Rectangular: i=h/D from IDF/LSPP"))
        self.spn_rain = QDoubleSpinBox()
        self.spn_rain.setRange(0, 500)
        self.spn_rain.setDecimals(1)
        self.spn_rain.setValue(50.0)
        self.spn_rain.setEnabled(False)
        self.spn_rain.setToolTip('Value no longer entered manually: the rectangular rainfall is computed with h=a·t^n and i=h/D.')
        row_rain.addWidget(self.spn_rain)
        row_rain.addWidget(QLabel("Storm duration [min]:"))
        self.spn_duration = QDoubleSpinBox()
        self.spn_duration.setRange(5, 1440)
        self.spn_duration.setDecimals(0)
        self.spn_duration.setValue(60)
        row_rain.addWidget(self.spn_duration)
        l_rain_box.addLayout(row_rain)

        row_recession = QHBoxLayout()
        row_recession.addWidget(QLabel("Post-rainfall simulation time [h]:"))
        self.spn_post_rain_hours = QDoubleSpinBox()
        self.spn_post_rain_hours.setRange(0, 8760)
        self.spn_post_rain_hours.setDecimals(2)
        self.spn_post_rain_hours.setSingleStep(0.5)
        self.spn_post_rain_hours.setValue(1.0)
        self.spn_post_rain_hours.setToolTip(
            "Simulation hours added after the final zero-rainfall point in the hyetograph."
        )
        row_recession.addWidget(self.spn_post_rain_hours)
        row_recession.addStretch()
        l_rain_box.addLayout(row_recession)

        box_chicago = QGroupBox("Chicago from IDF/LSPP")
        l_chicago = QGridLayout(box_chicago)
        l_chicago.addWidget(QLabel("a LSPP [mm]"), 0, 0)
        self.spn_ch_a = QDoubleSpinBox()
        self.spn_ch_a.setRange(0.001, 10000.0)
        self.spn_ch_a.setDecimals(3)
        self.spn_ch_a.setValue(46.0)
        self.spn_ch_a.setToolTip('Parameter a of the IDF curve h = a · t^n. With t in hours, h is in mm. Used for both rectangular and Chicago storms.')
        l_chicago.addWidget(self.spn_ch_a, 0, 1)
        l_chicago.addWidget(QLabel("Return period [years]"), 0, 2)
        self.spn_ch_b = QDoubleSpinBox()
        self.spn_ch_b.setRange(1.0, 500.0)
        self.spn_ch_b.setDecimals(0)
        self.spn_ch_b.setValue(25.0)
        self.spn_ch_b.setToolTip('Descriptive return period; it is not used in the formula if a and n already refer to the selected return period.')
        l_chicago.addWidget(self.spn_ch_b, 0, 3)
        l_chicago.addWidget(QLabel("n LSPP [-]"), 1, 0)
        self.spn_ch_n = QDoubleSpinBox()
        self.spn_ch_n.setRange(0.001, 0.999)
        self.spn_ch_n.setDecimals(3)
        self.spn_ch_n.setSingleStep(0.01)
        self.spn_ch_n.setValue(0.487)
        l_chicago.addWidget(self.spn_ch_n, 1, 1)
        l_chicago.addWidget(QLabel("Peak position r [-]"), 1, 2)
        self.spn_ch_r = QDoubleSpinBox()
        self.spn_ch_r.setRange(0.05, 0.95)
        self.spn_ch_r.setDecimals(2)
        self.spn_ch_r.setSingleStep(0.05)
        self.spn_ch_r.setValue(0.40)
        self.spn_ch_r.setToolTip("r=0.40 means the peak occurs at 40% of the event duration.")
        l_chicago.addWidget(self.spn_ch_r, 1, 3)
        self.chk_lspp_two_segment = QCheckBox("Two-segment IDF curve: different a, n for durations below 1 h")
        self.chk_lspp_two_segment.setToolTip(
            "On: a and n above apply to storms of 1 h or longer, the values below to storms shorter than 1 h. "
            "Used by every storm of the plugin: rectangular storms of each duration and the Chicago "
            "hyetograph (whose central part follows the short-duration segment).")
        l_chicago.addWidget(self.chk_lspp_two_segment, 2, 0, 1, 4)
        self.lbl_ch_a_short = QLabel("a LSPP D < 1 h [mm]")
        l_chicago.addWidget(self.lbl_ch_a_short, 3, 0)
        self.spn_ch_a_short = QDoubleSpinBox()
        self.spn_ch_a_short.setRange(0.001, 10000.0)
        self.spn_ch_a_short.setDecimals(3)
        self.spn_ch_a_short.setValue(46.0)
        self.spn_ch_a_short.setToolTip("Parameter a of the IDF curve for storms shorter than 1 hour.")
        l_chicago.addWidget(self.spn_ch_a_short, 3, 1)
        self.lbl_ch_n_short = QLabel("n LSPP D < 1 h [-]")
        l_chicago.addWidget(self.lbl_ch_n_short, 3, 2)
        self.spn_ch_n_short = QDoubleSpinBox()
        self.spn_ch_n_short.setRange(0.001, 0.999)
        self.spn_ch_n_short.setDecimals(3)
        self.spn_ch_n_short.setSingleStep(0.01)
        self.spn_ch_n_short.setValue(0.487)
        self.spn_ch_n_short.setToolTip("Parameter n of the IDF curve for storms shorter than 1 hour.")
        l_chicago.addWidget(self.spn_ch_n_short, 3, 3)
        self.lbl_lspp_jump = QLabel()
        self.lbl_lspp_jump.setWordWrap(True)
        self.lbl_lspp_jump.setStyleSheet("color: #b52742;")
        l_chicago.addWidget(self.lbl_lspp_jump, 4, 0, 1, 4)
        for widget in (self.chk_lspp_two_segment, self.spn_ch_a, self.spn_ch_n, self.spn_ch_a_short,
                       self.spn_ch_n_short):
            (widget.toggled if widget is self.chk_lspp_two_segment else widget.valueChanged).connect(
                self._update_lspp_segments)
        lbl_ch_note = QLabel('Rectangular: h=a·D^n, i=h/D. Chicago Keifer-Chu: i_b=n·a·(θ_b/r)^(n-1), i_a=n·a·(θ_a/(1-r))^(n-1). '
                             'Two segments: a, n of the segment of each duration (short segment for D < 1 h). '
                             'The TIMESERIES always starts from t=0 with zero rainfall.')
        lbl_ch_note.setWordWrap(True)
        l_chicago.addWidget(lbl_ch_note, 5, 0, 1, 4)
        self._update_lspp_segments()
        l_rain_box.addWidget(box_chicago)

        row_rain_preview = QHBoxLayout()
        self.btn_rain_preview = QPushButton("Show hyetograph chart")
        self.btn_rain_preview.setToolTip("Show the rainfall hyetograph generated with the current parameters and selected time interval.")
        self.btn_rain_preview.clicked.connect(self.show_rain_graph)
        row_rain_preview.addWidget(self.btn_rain_preview)
        self.lbl_rain_preview_note = QLabel('The chart uses the same time interval that will be written in [TIMESERIES].')
        self.lbl_rain_preview_note.setWordWrap(True)
        row_rain_preview.addWidget(self.lbl_rain_preview_note)
        l_rain_box.addLayout(row_rain_preview)

        # Built here with the rain settings, shown in tab 4 - Run & Results.
        self.box_storage_check = box_storage_check = QGroupBox(
            "Storage verification: rectangular storms of several durations")
        l_storage_check = QVBoxLayout(box_storage_check)
        row_storage_check = QHBoxLayout()
        row_storage_check.addWidget(QLabel("Durations [h]:"))
        self.txt_storage_durations = QLineEdit(DEFAULT_STORAGE_DURATIONS)
        self.txt_storage_durations.setToolTip(
            "Storm durations in hours, separated by commas (e.g. 0.5, 1, 2, 6, 24), from 5 minutes "
            "to 48 hours. One SWMM simulation is run for each, with the rectangular storm "
            "h = a·D^n, i = h/D from the IDF/LSPP parameters of tab 3."
        )
        row_storage_check.addWidget(self.txt_storage_durations, 1)
        l_storage_check.addLayout(row_storage_check)
        self.chk_storage_autosize = QCheckBox(
            "Size the storage volume automatically (verify, resize, verify again until it is just sufficient)")
        self.chk_storage_autosize.setChecked(True)
        self.chk_storage_autosize.setToolTip(
            "The depth–area curve of every storage node is scaled (same maximum depth) and the whole "
            "verification is repeated, orifice included, until the storage never floods and is full at "
            "the critical duration. The result is the storage volume to guarantee; the sized storage and "
            "orifice are written into Manual SWMM additions as a new revision.")
        l_storage_check.addWidget(self.chk_storage_autosize)
        self.chk_storage_count_overflow = QCheckBox(
            "Count water spilled by weirs upstream of the storage as volume not held")
        self.chk_storage_count_overflow.setChecked(True)
        self.chk_storage_count_overflow.setToolTip(
            "Weirs that spill from the network upstream of a storage past it (to an outfall or "
            "downstream of the storage) let water bypass the outlet limit. When ticked, the spilled "
            "volume is added to the required volume, like flooding at the storage. Untick it for "
            "designed overflows, e.g. a first-flush tank with a bypass weir.")
        l_storage_check.addWidget(self.chk_storage_count_overflow)
        row_emptying = QHBoxLayout()
        row_emptying.addWidget(QLabel("Maximum emptying time after the rain [h]:"))
        self.spn_storage_emptying_h = QDoubleSpinBox()
        self.spn_storage_emptying_h.setRange(0.0, 720.0)
        self.spn_storage_emptying_h.setDecimals(1)
        self.spn_storage_emptying_h.setValue(48.0)
        self.spn_storage_emptying_h.setSpecialValueText("no check")
        self.spn_storage_emptying_h.setToolTip(
            "Every storage must be empty (back within 5 % of its stored volume) within this time from the "
            "end of the rain, for every duration. The runs go on after the rain for this time plus a margin "
            "(at least the post-rainfall time of tab 3), so that the emptying can be seen. 0 = no check.")
        row_emptying.addWidget(self.spn_storage_emptying_h)
        row_emptying.addStretch()
        l_storage_check.addLayout(row_emptying)
        lbl_storage_check = QLabel(
            "Storm type: rectangular, i.e. constant intensity. For each duration D [h] the depth "
            "comes from the IDF/LSPP curve of tab 3, h = a·D^n [mm] (a, n of the segment of D when the "
            "curve has two segments), and falls at the constant intensity i = h/D [mm/h] from the start to "
            "the end of the storm; after the storm the simulation continues without rain for the maximum "
            "emptying time plus a margin (at least the hours set in tab 3). The storm type "
            "selected in tab 3 (Chicago, etc.) is ignored here. The runs use the same network, "
            "storage nodes, orifices (flow limits) and pumps as Run SWMM, and each duration is "
            "archived as a simulation, so it can be opened in the temporal map."
        )
        lbl_storage_check.setWordWrap(True)
        l_storage_check.addWidget(lbl_storage_check)
        self.storage_check_actions = QHBoxLayout()
        l_storage_check.addLayout(self.storage_check_actions)
        rain_split.addWidget(box_rain, 2)

        l_params.addLayout(rain_split)

        row_rough = QHBoxLayout()
        row_rough.addWidget(QLabel('Roughness Manning n conduits:'))
        self.spn_roughness = QDoubleSpinBox()
        self.spn_roughness.setRange(0.001, 0.100)
        self.spn_roughness.setDecimals(5)
        self.spn_roughness.setSingleStep(0.001)
        self.spn_roughness.setValue(0.01300)
        row_rough.addWidget(self.spn_roughness)
        l_params.addLayout(row_rough)

        tab_swmm.addWidget(box_params)
        tab_swmm.addStretch(1)

        self.txt_outfall = QLineEdit()
        self.txt_outfall.setPlaceholderText("Automatic for a single terminal node")
        self.txt_outfall.setToolTip("Enter an ID to override automatic selection. Leave blank to use configured manual outfalls.")
        network_fields.addRow("Outfall node", self.txt_outfall)
        self.lbl_outfall_resolved = QLabel()
        self.lbl_outfall_resolved.hide()
        network_fields.addRow("", self.lbl_outfall_resolved)
        self.txt_outfall.textChanged.connect(self.lbl_outfall_resolved.hide)
        self.cmb_nodi.currentIndexChanged.connect(self.lbl_outfall_resolved.hide)
        self.cmb_condotte.currentIndexChanged.connect(self.lbl_outfall_resolved.hide)

        box_out = QGroupBox("② Check the network (one simulation)")
        l_out = QVBoxLayout(box_out)
        form_scenario = QFormLayout()
        stage_row = QHBoxLayout()
        self.cmb_main_outfall_mode = QComboBox()
        self.cmb_main_outfall_mode.addItems(["FREE", "FIXED"])
        stage_row.addWidget(self.cmb_main_outfall_mode)
        self.lbl_downstream_level = QLabel("Downstream level [m]")
        stage_row.addWidget(self.lbl_downstream_level)
        self.txt_outfall_fixed_stage = QLineEdit()
        self.txt_outfall_fixed_stage.setPlaceholderText("Downstream level [m]")
        self.txt_outfall_fixed_stage.setToolTip("Absolute downstream water elevation in metres.")
        self.txt_outfall_fixed_stage.hide()
        stage_row.addWidget(self.txt_outfall_fixed_stage, 1)
        form_scenario.addRow("Outfall condition", stage_row)
        self.txt_simulation_name = QLineEdit()
        form_scenario.addRow("Scenario name", self.txt_simulation_name)
        l_out.addLayout(form_scenario)
        self.lbl_simulation_summary = QLabel()
        self.lbl_simulation_summary.setWordWrap(True)
        self.lbl_simulation_summary.setStyleSheet(NOTE_STYLE)
        l_out.addWidget(self.lbl_simulation_summary)

        box_manual_swmm = QGroupBox('Final manual additions: nodes, outfalls and conduits')
        l_manual_swmm = QVBoxLayout(box_manual_swmm)
        note_manual_swmm = QLabel(
            'Optional: add new SWMM junctions, outfalls and conduits at the end of the model. '
            "Elements can be edited manually in the tables and are written to the INP as if they were already present in the Sewer Builder inputs. "
            "A coloured preview remains visible on the map until the final additional-element layers are generated."
        )
        note_manual_swmm.setWordWrap(True)
        l_manual_swmm.addWidget(note_manual_swmm)
        preview_legend = QLabel(
            'Preview colours: green = node, red = outfall, blue = conduit, '
            'yellow = storage, purple = pump, orange = orifice, cyan = weir.'
        )
        preview_legend.setWordWrap(True)
        l_manual_swmm.addWidget(preview_legend)

        box_extra_nodes = QGroupBox('Manual nodes / junctions')
        l_extra_nodes = QVBoxLayout(box_extra_nodes)

        self.tbl_extra_nodes = QTableWidget(0, 6)
        self.tbl_extra_nodes.setHorizontalHeaderLabels(["Node ID", "Ground elev.", "Invert elev.", "MaxDepth", "X", "Y"])
        self.tbl_extra_nodes.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_extra_nodes.setMinimumHeight(105)
        self.tbl_extra_nodes.cellChanged.connect(lambda _row, _col: self._refresh_additional_previews())
        l_extra_nodes.addWidget(QLabel('New nodes / junctions'))
        l_extra_nodes.addWidget(self.tbl_extra_nodes)
        row_extra_nodes = QHBoxLayout()
        self.btn_draw_extra_node = QPushButton('Draw new node')
        self.btn_draw_extra_node.clicked.connect(lambda: self.start_draw_extra_swmm_node("node"))
        row_extra_nodes.addWidget(self.btn_draw_extra_node)
        self.btn_add_extra_node_row = QPushButton('Add node from table')
        self.btn_add_extra_node_row.clicked.connect(lambda: self.add_extra_node_row(kind="node"))
        row_extra_nodes.addWidget(self.btn_add_extra_node_row)
        self.btn_remove_extra_node = QPushButton('Remove selected node')
        self.btn_remove_extra_node.clicked.connect(lambda: self.remove_selected_extra_row(self.tbl_extra_nodes))
        row_extra_nodes.addWidget(self.btn_remove_extra_node)
        l_extra_nodes.addLayout(row_extra_nodes)

        box_extra_outfalls = QGroupBox('Manual outfalls')
        l_extra_outfalls = QVBoxLayout(box_extra_outfalls)

        self.tbl_extra_outfalls = QTableWidget(0, 7)
        self.tbl_extra_outfalls.setHorizontalHeaderLabels(["Outfall ID", "Invert elev.", "Fixed stage", "Gated", "X", "Y", "Source"])
        self.tbl_extra_outfalls.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_extra_outfalls.setMinimumHeight(105)
        self.tbl_extra_outfalls.cellChanged.connect(lambda _row, _col: self._refresh_additional_previews())
        l_extra_outfalls.addWidget(QLabel("New outfalls"))
        l_extra_outfalls.addWidget(self.tbl_extra_outfalls)
        row_extra_outfalls = QHBoxLayout()
        self.btn_draw_extra_outfall = QPushButton('Draw new outfall')
        self.btn_draw_extra_outfall.clicked.connect(lambda: self.start_draw_extra_swmm_node("outfall"))
        row_extra_outfalls.addWidget(self.btn_draw_extra_outfall)
        self.btn_add_extra_outfall_row = QPushButton('Add outfall from table')
        self.btn_add_extra_outfall_row.clicked.connect(lambda: self.add_extra_node_row(kind="outfall"))
        row_extra_outfalls.addWidget(self.btn_add_extra_outfall_row)
        self.btn_remove_extra_outfall = QPushButton("Remove selected outfall")
        self.btn_remove_extra_outfall.clicked.connect(lambda: self.remove_selected_extra_row(self.tbl_extra_outfalls))
        row_extra_outfalls.addWidget(self.btn_remove_extra_outfall)
        l_extra_outfalls.addLayout(row_extra_outfalls)
        existing_outfall = QFormLayout()
        self.txt_existing_outfall_node = QLineEdit()
        self.txt_existing_outfall_node.setPlaceholderText("ID from the selected SWMM node layer")
        existing_outfall.addRow("Existing node ID", self.txt_existing_outfall_node)
        self.txt_existing_outfall_stage = QLineEdit()
        self.txt_existing_outfall_stage.setPlaceholderText("Leave blank for FREE")
        existing_outfall.addRow("Fixed stage [m]", self.txt_existing_outfall_stage)
        self.chk_existing_outfall_gated = QCheckBox("Prevent reverse flow")
        existing_outfall.addRow("", self.chk_existing_outfall_gated)
        self.btn_convert_outfall = QPushButton("Add / update outfall")
        self.btn_convert_outfall.clicked.connect(self.add_or_update_existing_outfall)
        existing_outfall.addRow("", self.btn_convert_outfall)
        l_extra_outfalls.addLayout(existing_outfall)


        box_extra_conduits = QGroupBox('Manual conduits')
        l_extra_conduits = QVBoxLayout(box_extra_conduits)

        self.tbl_extra_links = QTableWidget(0, 11)
        self.tbl_extra_links.setHorizontalHeaderLabels(["Link ID", "From", "To", "Shape", "Geom1 / H / D [m]", "Geom2 / W [m]", "Roughness", "InOffset", "OutOffset", "Length [m]", "Source"])
        self.tbl_extra_links.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_extra_links.setMinimumHeight(115)
        self.tbl_extra_links.cellChanged.connect(lambda _row, _col: self._refresh_additional_previews())
        l_extra_conduits.addWidget(QLabel('New conduits / links between two existing nodes'))
        row_extra_link_shape = QHBoxLayout()
        row_extra_link_shape.addWidget(QLabel('New conduit shape:'))
        self.cmb_extra_link_shape = QComboBox()
        self.cmb_extra_link_shape.addItems(["CIRCULAR", "RECT_CLOSED", "EGG", "ARCH"])
        row_extra_link_shape.addWidget(self.cmb_extra_link_shape)
        row_extra_link_shape.addWidget(QLabel('Geom1 / altezza-diameter [m]:'))
        self.spn_extra_link_geom1 = QDoubleSpinBox()
        self.spn_extra_link_geom1.setRange(0.001, 100.0)
        self.spn_extra_link_geom1.setDecimals(3)
        self.spn_extra_link_geom1.setValue(0.300)
        row_extra_link_shape.addWidget(self.spn_extra_link_geom1)
        row_extra_link_shape.addWidget(QLabel("Geom2 / width [m]:"))
        self.spn_extra_link_geom2 = QDoubleSpinBox()
        self.spn_extra_link_geom2.setRange(0.0, 100.0)
        self.spn_extra_link_geom2.setDecimals(3)
        self.spn_extra_link_geom2.setValue(0.000)
        row_extra_link_shape.addWidget(self.spn_extra_link_geom2)
        l_extra_conduits.addLayout(row_extra_link_shape)
        l_extra_conduits.addWidget(self.tbl_extra_links)
        row_extra_links = QHBoxLayout()
        self.btn_draw_extra_link = QPushButton('Draw new conduit between two nodes')
        self.btn_draw_extra_link.clicked.connect(self.start_draw_extra_conduit_link)
        row_extra_links.addWidget(self.btn_draw_extra_link)
        self.btn_add_extra_link_row = QPushButton('Add conduit from table')
        self.btn_add_extra_link_row.clicked.connect(self.add_extra_link_row)
        row_extra_links.addWidget(self.btn_add_extra_link_row)
        self.btn_remove_extra_link = QPushButton('Remove selected conduit')
        self.btn_remove_extra_link.clicked.connect(self.remove_selected_extra_link)
        row_extra_links.addWidget(self.btn_remove_extra_link)
        l_extra_conduits.addLayout(row_extra_links)
        note_extra_link = QLabel('For drawn conduits, you can click intermediate vertices before selecting the downstream node; vertices are written to [VERTICES]. For RECT_CLOSED use Geom1 = height and Geom2 = width; for CIRCULAR/EGG/ARCH mainly use Geom1.')
        note_extra_link.setWordWrap(True)
        l_extra_conduits.addWidget(note_extra_link)

        l_extra_conduits.addWidget(QLabel('Edit shape/dimensions of existing conduits'))
        self.tbl_conduit_shape_overrides = QTableWidget(0, 4)
        self.tbl_conduit_shape_overrides.setHorizontalHeaderLabels(['Conduit ID', "Shape", "Geom1 / H / D [m]", "Geom2 / W [m]"])
        self.tbl_conduit_shape_overrides.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_conduit_shape_overrides.setMinimumHeight(105)
        l_extra_conduits.addWidget(self.tbl_conduit_shape_overrides)
        row_shape_override = QHBoxLayout()
        self.btn_add_conduit_shape_override = QPushButton('Add shape edit')
        self.btn_add_conduit_shape_override.clicked.connect(self.add_conduit_shape_override_row)
        row_shape_override.addWidget(self.btn_add_conduit_shape_override)
        self.btn_add_selected_conduit_shape_override = QPushButton('Add selected conduits')
        self.btn_add_selected_conduit_shape_override.clicked.connect(self.add_selected_conduit_shape_overrides)
        row_shape_override.addWidget(self.btn_add_selected_conduit_shape_override)
        self.btn_remove_conduit_shape_override = QPushButton("Remove selected edit")
        self.btn_remove_conduit_shape_override.clicked.connect(lambda: self.remove_selected_extra_row(self.tbl_conduit_shape_overrides))
        row_shape_override.addWidget(self.btn_remove_conduit_shape_override)
        l_extra_conduits.addLayout(row_shape_override)
        note_shape_override = QLabel('The edit affects only the [XSECTIONS] section of the INP file: conduit geometry, upstream/downstream nodes, length, roughness and offsets remain unchanged.')
        note_shape_override.setWordWrap(True)
        l_extra_conduits.addWidget(note_shape_override)

        box_storage = QGroupBox("Storage nodes")
        l_storage = QVBoxLayout(box_storage)
        note_storage = QLabel(
            "Optional: configure one or more nodes to convert into storage nodes. "
            'Every saved node will be written to [STORAGE] instead of [JUNCTIONS].'
        )
        note_storage.setWordWrap(True)
        l_storage.addWidget(note_storage)

        row_storage_node = QHBoxLayout()
        row_storage_node.addWidget(QLabel('Storage node:'))
        self.txt_storage_node = QLineEdit("")
        self.txt_storage_node.setPlaceholderText('e.g. N45; leave blank = no storage')
        row_storage_node.addWidget(self.txt_storage_node)
        l_storage.addLayout(row_storage_node)

        self.tbl_storage_definitions = QTableWidget(0, 4)
        self.tbl_storage_definitions.setHorizontalHeaderLabels(
            ["Storage node", "Curve", "Points", "Maximum area [m²]"])
        self.tbl_storage_definitions.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_storage_definitions.setMinimumHeight(105)
        self.tbl_storage_definitions.doubleClicked.connect(self.load_selected_storage_definition)
        l_storage.addWidget(QLabel('Configured storage nodes'))
        l_storage.addWidget(self.tbl_storage_definitions)

        row_storage_manage = QHBoxLayout()
        self.btn_storage_save = QPushButton('Add / update storage')
        self.btn_storage_save.clicked.connect(self.save_storage_definition)
        row_storage_manage.addWidget(self.btn_storage_save)
        self.btn_storage_load = QPushButton('Edit selected storage')
        self.btn_storage_load.clicked.connect(self.load_selected_storage_definition)
        row_storage_manage.addWidget(self.btn_storage_load)
        self.btn_storage_remove = QPushButton('Remove selected storage')
        self.btn_storage_remove.clicked.connect(self.remove_selected_storage_definition)
        row_storage_manage.addWidget(self.btn_storage_remove)
        self.btn_storage_new = QPushButton('New storage')
        self.btn_storage_new.clicked.connect(self.clear_storage_editor)
        row_storage_manage.addWidget(self.btn_storage_new)
        l_storage.addLayout(row_storage_manage)

        self.tbl_storage_curve = QTableWidget(0, 2)
        self.tbl_storage_curve.setHorizontalHeaderLabels(["Depth [m]", "Area [m²]"])
        self.tbl_storage_curve.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_storage_curve.setMinimumHeight(130)
        l_storage.addWidget(self.tbl_storage_curve)

        row_storage_buttons = QHBoxLayout()
        self.btn_storage_add_row = QPushButton('Add curve point')
        self.btn_storage_add_row.clicked.connect(self.add_storage_curve_row)
        row_storage_buttons.addWidget(self.btn_storage_add_row)
        self.btn_storage_remove_row = QPushButton("Remove selected point")
        self.btn_storage_remove_row.clicked.connect(self.remove_storage_curve_row)
        row_storage_buttons.addWidget(self.btn_storage_remove_row)
        self.btn_storage_preview_curve = QPushButton('Preview storage chart')
        self.btn_storage_preview_curve.clicked.connect(self.show_storage_curve_preview)
        row_storage_buttons.addWidget(self.btn_storage_preview_curve)
        l_storage.addLayout(row_storage_buttons)

        note_storage_curve = QLabel(
            "Storage curve editor: enter depth and area pairs. "
            'The curve must contain at least two points; starting from depth = 0 is recommended.'
        )
        note_storage_curve.setWordWrap(True)
        l_storage.addWidget(note_storage_curve)

        box_orifice = QGroupBox("Orifice link")
        l_orifice = QVBoxLayout(box_orifice)
        note_orifice = QLabel(
            "Optional: enter the ID of a conduit to convert into an orifice. "
            'The selected conduit will be removed from [CONDUITS] and written to [ORIFICES].'
        )
        note_orifice.setWordWrap(True)
        l_orifice.addWidget(note_orifice)

        row_orifice_id = QHBoxLayout()
        row_orifice_id.addWidget(QLabel('Conduit to convert:'))
        self.txt_orifice_link = QLineEdit("")
        self.txt_orifice_link.setPlaceholderText('e.g. C_12; leave blank = no orifice')
        row_orifice_id.addWidget(self.txt_orifice_link)
        l_orifice.addLayout(row_orifice_id)

        row_orifice_type = QHBoxLayout()
        row_orifice_type.addWidget(QLabel("Type:"))
        self.cmb_orifice_type = QComboBox()
        self.cmb_orifice_type.addItems(["SIDE", "BOTTOM"])
        row_orifice_type.addWidget(self.cmb_orifice_type)
        row_orifice_type.addWidget(QLabel("Shape:"))
        self.cmb_orifice_shape = QComboBox()
        self.cmb_orifice_shape.addItems(["CIRCULAR", "RECT_CLOSED"])
        row_orifice_type.addWidget(self.cmb_orifice_shape)
        l_orifice.addLayout(row_orifice_type)

        row_orifice_geom = QHBoxLayout()
        row_orifice_geom.addWidget(QLabel("Height / diameter [m]:"))
        self.spn_orifice_height = QDoubleSpinBox()
        self.spn_orifice_height.setRange(0.001, 100.0)
        self.spn_orifice_height.setDecimals(3)
        self.spn_orifice_height.setValue(0.300)
        row_orifice_geom.addWidget(self.spn_orifice_height)
        row_orifice_geom.addWidget(QLabel("Width [m]:"))
        self.spn_orifice_width = QDoubleSpinBox()
        self.spn_orifice_width.setRange(0.001, 100.0)
        self.spn_orifice_width.setDecimals(3)
        self.spn_orifice_width.setValue(0.300)
        row_orifice_geom.addWidget(self.spn_orifice_width)
        l_orifice.addLayout(row_orifice_geom)

        row_orifice_offset = QHBoxLayout()
        row_orifice_offset.addWidget(QLabel("Inlet offset [m]:"))
        self.spn_orifice_offset = QDoubleSpinBox()
        self.spn_orifice_offset.setRange(0.0, 1000.0)
        self.spn_orifice_offset.setDecimals(3)
        self.spn_orifice_offset.setSingleStep(0.05)
        self.spn_orifice_offset.setValue(0.000)
        self.spn_orifice_offset.setToolTip('Height of the orifice centroid/crest above the invert of the upstream manhole/node.')
        row_orifice_offset.addWidget(self.spn_orifice_offset)
        row_orifice_offset.addStretch(1)
        l_orifice.addLayout(row_orifice_offset)

        row_orifice_coeff = QHBoxLayout()
        row_orifice_coeff.addWidget(QLabel("Discharge coeff.:"))
        self.spn_orifice_coeff = QDoubleSpinBox()
        self.spn_orifice_coeff.setRange(0.01, 5.0)
        self.spn_orifice_coeff.setDecimals(3)
        self.spn_orifice_coeff.setSingleStep(0.01)
        self.spn_orifice_coeff.setValue(0.650)
        row_orifice_coeff.addWidget(self.spn_orifice_coeff)
        l_orifice.addLayout(row_orifice_coeff)

        row_orifice_flow = QHBoxLayout()
        row_orifice_flow.addWidget(QLabel("Max outlet flow [l/s] (0 = manual diameter):"))
        self.spn_orifice_qmax = QDoubleSpinBox()
        self.spn_orifice_qmax.setRange(0.0, 1000000.0)
        self.spn_orifice_qmax.setDecimals(3)
        self.spn_orifice_qmax.setValue(0.0)
        row_orifice_flow.addWidget(self.spn_orifice_qmax)
        l_orifice.addLayout(row_orifice_flow)
        note_orifice_flow = QLabel(
            "For detention storage outlets, enter the maximum admissible flow. The entered diameter is used as the initial value; "
            "after each simulation the plugin reads the peak flow obtained with the timestep-varying head in the upstream storage, "
            "updates the circular diameter and reruns SWMM until the flow constraint converges. Cd remains fixed."
        )
        note_orifice_flow.setWordWrap(True)
        l_orifice.addWidget(note_orifice_flow)

        note_rules = QLabel(
            "Optional control rules: write complete SWMM rules, for example "
            "RULE R1 / IF NODE N1 DEPTH > 1.00 / THEN ORIFICE O1 SETTING = 0.50."
        )
        note_rules.setWordWrap(True)
        l_orifice.addWidget(note_rules)
        self.txt_control_rules = QTextEdit()
        self.txt_control_rules.setPlaceholderText(
            "RULE GATE_1\n"
            "IF NODE N1 DEPTH > 1.00\n"
            "THEN ORIFICE C_12 SETTING = 1.00\n"
            "ELSE ORIFICE C_12 SETTING = 0.25"
        )
        self.txt_control_rules.setMinimumHeight(110)
        l_orifice.addWidget(self.txt_control_rules)

        row_orifice_buttons = QHBoxLayout()
        self.btn_add_orifice_from_conduit = QPushButton('Add orifice from conduit')
        self.btn_add_orifice_from_conduit.clicked.connect(self.add_orifice_from_conduit)
        row_orifice_buttons.addWidget(self.btn_add_orifice_from_conduit)
        self.btn_draw_orifice = QPushButton('Draw orifice between two nodes')
        self.btn_draw_orifice.clicked.connect(self.start_draw_orifice_link)
        row_orifice_buttons.addWidget(self.btn_draw_orifice)
        self.btn_remove_orifice = QPushButton('Remove selected orifice')
        self.btn_remove_orifice.clicked.connect(self.remove_selected_orifice)
        row_orifice_buttons.addWidget(self.btn_remove_orifice)
        l_orifice.addLayout(row_orifice_buttons)

        self.tbl_orifices = QTableWidget(0, 11)
        self.tbl_orifices.setHorizontalHeaderLabels([
            "Orifice ID", "From", "To", "Type", "Shape", "Offset", "Height / diameter", "Width", "Source",
            "Qmax [l/s]", "Cd"
        ])
        self.tbl_orifices.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_orifices.setMinimumHeight(110)
        l_orifice.addWidget(self.tbl_orifices)

        box_weirs = QGroupBox("Weir links")
        l_weirs = QVBoxLayout(box_weirs)
        note_weirs = QLabel(
            "Optional: enter the ID of a conduit to convert into a weir, or draw a new weir between two existing nodes. "
            "The link will be written to [WEIRS]; the main dimensions are reported in [XSECTIONS]."
        )
        note_weirs.setWordWrap(True)
        l_weirs.addWidget(note_weirs)

        row_weir_source = QHBoxLayout()
        row_weir_source.addWidget(QLabel('Conduit to convert:'))
        self.txt_weir_link = QLineEdit("")
        self.txt_weir_link.setPlaceholderText("e.g. C_30; or use 'Draw weir'")
        row_weir_source.addWidget(self.txt_weir_link)
        l_weirs.addLayout(row_weir_source)

        row_weir_type = QHBoxLayout()
        row_weir_type.addWidget(QLabel("Type:"))
        self.cmb_weir_type = QComboBox()
        self.cmb_weir_type.addItems(["TRANSVERSE", "SIDEFLOW", "V-NOTCH", "TRAPEZOIDAL"])
        row_weir_type.addWidget(self.cmb_weir_type)
        row_weir_type.addWidget(QLabel("Shape:"))
        self.cmb_weir_shape = QComboBox()
        self.cmb_weir_shape.addItems(["RECT_OPEN", "TRAPEZOIDAL", "TRIANGULAR"])
        row_weir_type.addWidget(self.cmb_weir_shape)
        l_weirs.addLayout(row_weir_type)

        row_weir_geom = QHBoxLayout()
        row_weir_geom.addWidget(QLabel("Opening height [m]:"))
        self.spn_weir_height = QDoubleSpinBox()
        self.spn_weir_height.setRange(0.0, 1000.0)
        self.spn_weir_height.setDecimals(3)
        self.spn_weir_height.setValue(0.300)
        row_weir_geom.addWidget(self.spn_weir_height)
        row_weir_geom.addWidget(QLabel("Width / crest length [m]:"))
        self.spn_weir_width = QDoubleSpinBox()
        self.spn_weir_width.setRange(0.001, 1000.0)
        self.spn_weir_width.setDecimals(3)
        self.spn_weir_width.setValue(1.000)
        row_weir_geom.addWidget(self.spn_weir_width)
        l_weirs.addLayout(row_weir_geom)

        row_weir_offset = QHBoxLayout()
        row_weir_offset.addWidget(QLabel("Inlet offset / crest height [m]:"))
        self.spn_weir_offset = QDoubleSpinBox()
        self.spn_weir_offset.setRange(0.0, 1000.0)
        self.spn_weir_offset.setDecimals(3)
        self.spn_weir_offset.setSingleStep(0.05)
        self.spn_weir_offset.setValue(0.000)
        self.spn_weir_offset.setToolTip('Weir crest elevation relative to the upstream node/manhole invert. It is written as CrestHt in [WEIRS].')
        row_weir_offset.addWidget(self.spn_weir_offset)
        row_weir_offset.addStretch(1)
        l_weirs.addLayout(row_weir_offset)

        row_weir_coeff = QHBoxLayout()
        row_weir_coeff.addWidget(QLabel("Discharge coeff.:"))
        self.spn_weir_coeff = QDoubleSpinBox()
        self.spn_weir_coeff.setRange(0.01, 20.0)
        self.spn_weir_coeff.setDecimals(3)
        self.spn_weir_coeff.setValue(1.700)
        row_weir_coeff.addWidget(self.spn_weir_coeff)
        row_weir_coeff.addWidget(QLabel("End contractions:"))
        self.spn_weir_endcon = QDoubleSpinBox()
        self.spn_weir_endcon.setRange(0.0, 2.0)
        self.spn_weir_endcon.setDecimals(0)
        self.spn_weir_endcon.setValue(0.0)
        row_weir_coeff.addWidget(self.spn_weir_endcon)
        l_weirs.addLayout(row_weir_coeff)

        note_weir_rules = QLabel(
            "Optional weir control rules: write complete SWMM rules, for example "
            "IF NODE N1 DEPTH > 1.00 THEN WEIR W1 SETTING = 1.00."
        )
        note_weir_rules.setWordWrap(True)
        l_weirs.addWidget(note_weir_rules)
        self.txt_weir_control_rules = QTextEdit()
        self.txt_weir_control_rules.setPlaceholderText(
            "RULE WEIR_1\n"
            "IF NODE N1 DEPTH > 1.00\n"
            "THEN WEIR W1 SETTING = 1.00\n"
            "ELSE WEIR W1 SETTING = 0.25"
        )
        self.txt_weir_control_rules.setMinimumHeight(100)
        l_weirs.addWidget(self.txt_weir_control_rules)

        row_weir_buttons = QHBoxLayout()
        self.btn_add_weir_from_conduit = QPushButton('Add weir from conduit')
        self.btn_add_weir_from_conduit.clicked.connect(self.add_weir_from_conduit)
        row_weir_buttons.addWidget(self.btn_add_weir_from_conduit)
        self.btn_draw_weir = QPushButton('Draw weir between two nodes')
        self.btn_draw_weir.clicked.connect(self.start_draw_weir_link)
        row_weir_buttons.addWidget(self.btn_draw_weir)
        self.btn_remove_weir = QPushButton("Remove selected weir")
        self.btn_remove_weir.clicked.connect(self.remove_selected_weir)
        row_weir_buttons.addWidget(self.btn_remove_weir)
        l_weirs.addLayout(row_weir_buttons)

        self.tbl_weirs = QTableWidget(0, 9)
        self.tbl_weirs.setHorizontalHeaderLabels(["Weir ID", "From", "To", "Type", "Shape", "Offset/Crest", "Height", "Width", "Source"])
        self.tbl_weirs.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_weirs.setMinimumHeight(110)
        l_weirs.addWidget(self.tbl_weirs)

        box_pumps = QGroupBox("Pump links")
        l_pumps = QVBoxLayout(box_pumps)
        note_pumps = QLabel(
            'You can convert an existing conduit into a pump or draw a new pump between two existing nodes. '
            "Each pump stores its own independent curve and writes it to [CURVES]."
        )
        note_pumps.setWordWrap(True)
        l_pumps.addWidget(note_pumps)

        row_pump_source = QHBoxLayout()
        row_pump_source.addWidget(QLabel('Conduit to convert:'))
        self.txt_pump_link = QLineEdit("")
        self.txt_pump_link.setPlaceholderText("e.g. C_20; or use 'Draw pump'")
        row_pump_source.addWidget(self.txt_pump_link)
        self.btn_add_pump_from_conduit = QPushButton('Add pump from conduit')
        self.btn_add_pump_from_conduit.clicked.connect(self.add_pump_from_conduit)
        row_pump_source.addWidget(self.btn_add_pump_from_conduit)
        l_pumps.addLayout(row_pump_source)

        row_pump_params = QHBoxLayout()
        row_pump_params.addWidget(QLabel("Curve name:"))
        self.txt_pump_curve_name = QLineEdit("PUMP_CURVE")
        row_pump_params.addWidget(self.txt_pump_curve_name)
        row_pump_params.addWidget(QLabel("Curve type:"))
        self.cmb_pump_curve_type = QComboBox()
        self.cmb_pump_curve_type.addItems(["PUMP3", "PUMP1", "PUMP2", "PUMP4"])
        row_pump_params.addWidget(self.cmb_pump_curve_type)
        row_pump_params.addWidget(QLabel("Status:"))
        self.cmb_pump_status = QComboBox()
        self.cmb_pump_status.addItems(["ON", "OFF"])
        row_pump_params.addWidget(self.cmb_pump_status)
        l_pumps.addLayout(row_pump_params)

        row_pump_depths = QHBoxLayout()
        row_pump_depths.addWidget(QLabel("Startup depth [m]:"))
        self.spn_pump_startup = QDoubleSpinBox()
        self.spn_pump_startup.setRange(0.0, 1000.0)
        self.spn_pump_startup.setDecimals(3)
        self.spn_pump_startup.setValue(1.000)
        row_pump_depths.addWidget(self.spn_pump_startup)
        row_pump_depths.addWidget(QLabel("Shutoff depth [m]:"))
        self.spn_pump_shutoff = QDoubleSpinBox()
        self.spn_pump_shutoff.setRange(0.0, 1000.0)
        self.spn_pump_shutoff.setDecimals(3)
        self.spn_pump_shutoff.setValue(0.200)
        row_pump_depths.addWidget(self.spn_pump_shutoff)
        l_pumps.addLayout(row_pump_depths)

        row_pump_buttons = QHBoxLayout()
        self.btn_draw_pump = QPushButton('Draw pump between two nodes')
        self.btn_draw_pump.clicked.connect(self.start_draw_pump_link)
        row_pump_buttons.addWidget(self.btn_draw_pump)
        self.btn_remove_pump = QPushButton('Remove selected pump')
        self.btn_remove_pump.clicked.connect(self.remove_selected_pump)
        row_pump_buttons.addWidget(self.btn_remove_pump)
        l_pumps.addLayout(row_pump_buttons)

        self.tbl_pumps = QTableWidget(0, 10)
        self.tbl_pumps.setHorizontalHeaderLabels(["Pump ID", "From", "To", "Curve", "Type", "Points", "Startup", "Shutoff", "Status", "Source"])
        self.tbl_pumps.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.tbl_pumps.setMinimumHeight(120)
        self.tbl_pumps.doubleClicked.connect(self.load_selected_pump_definition)
        l_pumps.addWidget(self.tbl_pumps)

        row_pump_edit_buttons = QHBoxLayout()
        self.btn_load_pump = QPushButton('Edit selected pump and curve')
        self.btn_load_pump.clicked.connect(self.load_selected_pump_definition)
        row_pump_edit_buttons.addWidget(self.btn_load_pump)
        self.btn_update_pump = QPushButton('Update selected pump')
        self.btn_update_pump.clicked.connect(self.update_selected_pump_definition)
        row_pump_edit_buttons.addWidget(self.btn_update_pump)
        self.btn_new_pump_settings = QPushButton('New pump settings')
        self.btn_new_pump_settings.clicked.connect(self.clear_pump_editor)
        row_pump_edit_buttons.addWidget(self.btn_new_pump_settings)
        l_pumps.addLayout(row_pump_edit_buttons)

        self.lbl_pump_curve_note = QLabel(
            'Pump curve editor: choose the curve type. The plugin enables only the columns required by SWMM '
            "and disables non-applicable fields."
        )
        self.lbl_pump_curve_note.setWordWrap(True)
        l_pumps.addWidget(self.lbl_pump_curve_note)
        self.tbl_pump_curve = QTableWidget(0, 4)
        self.tbl_pump_curve.setHorizontalHeaderLabels(["Volume [m³]", "Depth [m]", "Head [m]", "Flow [L/s]"])
        self.tbl_pump_curve.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tbl_pump_curve.setMinimumHeight(120)
        l_pumps.addWidget(self.tbl_pump_curve)
        self.cmb_pump_curve_type.currentTextChanged.connect(self.update_pump_curve_editor)
        self.update_pump_curve_editor()

        row_pump_curve_buttons = QHBoxLayout()
        self.btn_add_pump_curve_row = QPushButton('Add pump curve point')
        self.btn_add_pump_curve_row.clicked.connect(self.add_pump_curve_row)
        row_pump_curve_buttons.addWidget(self.btn_add_pump_curve_row)
        self.btn_remove_pump_curve_row = QPushButton('Remove curve point')
        self.btn_remove_pump_curve_row.clicked.connect(self.remove_pump_curve_row)
        row_pump_curve_buttons.addWidget(self.btn_remove_pump_curve_row)
        self.btn_pump_preview_curve = QPushButton('Preview pump curve chart')
        self.btn_pump_preview_curve.clicked.connect(self.show_pump_curve_preview)
        row_pump_curve_buttons.addWidget(self.btn_pump_preview_curve)
        l_pumps.addLayout(row_pump_curve_buttons)

        note_pump_rules = QLabel(
            "Optional pump control rules: you can define ON/OFF logic based on water level changes, "
            "for example, IF NODE S1 DEPTH > 1.20 THEN PUMP P1 STATUS = ON."
        )
        note_pump_rules.setWordWrap(True)
        l_pumps.addWidget(note_pump_rules)
        self.txt_pump_control_rules = QTextEdit()
        self.txt_pump_control_rules.setPlaceholderText(
            "RULE PUMP_1_ON\n"
            "IF NODE S1 DEPTH > 1.20\n"
            "THEN PUMP P1 STATUS = ON\n"
            "ELSE PUMP P1 STATUS = OFF"
        )
        self.txt_pump_control_rules.setMinimumHeight(100)
        l_pumps.addWidget(self.txt_pump_control_rules)
        self.btn_manual_additions = QPushButton('Manual additions…')
        self.btn_manual_additions.setToolTip(
            'Open the editors for nodes, outfalls, conduits and special SWMM elements.'
        )
        self.btn_manual_additions.clicked.connect(self._open_manual_additions)

        self.manual_additions_dialog = QDialog(self)
        self.manual_additions_dialog.setWindowTitle('Manual SWMM additions')
        self.manual_additions_dialog.setModal(False)
        self.manual_additions_dialog.resize(950, 620)
        self.finished.connect(self.manual_additions_dialog.close)
        manual_dialog_layout = QVBoxLayout(self.manual_additions_dialog)
        manual_body = QHBoxLayout()
        manual_body.setSpacing(10)

        self.lst_manual_additions = QListWidget()
        self.lst_manual_additions.setFixedWidth(180)
        self.lst_manual_additions.setIconSize(QSize(28, 28))
        self.lst_manual_additions.setSpacing(3)
        self.lst_manual_additions.setStyleSheet(
            'QListWidget { border: 1px solid #b8c4d0; border-radius: 6px; padding: 4px; background: #f7f9fb; }'
            'QListWidget::item { min-height: 40px; padding: 4px; border-radius: 4px; }'
            'QListWidget::item:selected { background: #2f80c9; color: white; }'
        )
        self.stack_manual_additions = QStackedWidget()

        manual_pages = [
            ('Nodes', 'node.svg', box_extra_nodes),
            ('Outfalls', 'outfall.svg', box_extra_outfalls),
            ('Conduits', 'conduit.svg', box_extra_conduits),
            ('Storage', 'storage.svg', box_storage),
            ('Pumps', 'pump.svg', box_pumps),
            ('Orifices', 'orifice.svg', box_orifice),
            ('Weirs', 'weir.svg', box_weirs),
        ]
        for title, icon_file, page in manual_pages:
            icon_path = os.path.join(self.plugin_dir, 'icons', icon_file)
            item = QListWidgetItem(QIcon(icon_path), title)
            item.setToolTip(f'Open the {title.lower()} editor')
            self.lst_manual_additions.addItem(item)
            editor_scroll = QScrollArea()
            editor_scroll.setWidgetResizable(True)
            editor_scroll.setWidget(page)
            self.stack_manual_additions.addWidget(editor_scroll)
        self.lst_manual_additions.currentRowChanged.connect(self.stack_manual_additions.setCurrentIndex)
        self.lst_manual_additions.setCurrentRow(0)

        manual_body.addWidget(self.lst_manual_additions, 0)
        manual_body.addWidget(self.stack_manual_additions, 1)
        manual_dialog_layout.addLayout(manual_body, 1)
        apply_note = QLabel("Add or update the element in its editor, then use Apply to save a revision.")
        apply_note.setWordWrap(True)
        manual_dialog_layout.addWidget(apply_note)
        revision_row = QHBoxLayout()
        revision_row.addWidget(QLabel("Active revision"))
        self.lbl_active_revision = QLabel("Baseline")
        self.lbl_active_revision.setWordWrap(True)
        revision_row.addWidget(self.lbl_active_revision, 1)
        restore = QPushButton("Restore revision…")
        restore.clicked.connect(self._choose_revision)
        revision_row.addWidget(restore)
        manual_dialog_layout.addLayout(revision_row)
        manual_buttons = QDialogButtonBox(QDialogButtonBox.Apply | QDialogButtonBox.Cancel | QDialogButtonBox.Close)
        manual_buttons.button(QDialogButtonBox.Apply).clicked.connect(self._apply_revision)
        manual_buttons.button(QDialogButtonBox.Cancel).clicked.connect(self._discard_additions)
        manual_buttons.button(QDialogButtonBox.Close).clicked.connect(self.manual_additions_dialog.close)
        manual_dialog_layout.addWidget(manual_buttons)
        # Pending state is based on configured elements, including table edits.
        for name in self._addition_tables + self._definition_tables:
            model = getattr(self, name).model()
            for signal in (model.dataChanged, model.rowsInserted, model.rowsRemoved, model.modelReset):
                signal.connect(self._queue_revision_status)
        for name in self._rule_fields:
            getattr(self, name).textChanged.connect(self._queue_revision_status)

        network_actions = QHBoxLayout()
        self.btn_prepare_inputs = QPushButton("Prepare SWMM input…")
        self.btn_prepare_inputs.clicked.connect(self.prepare_swmm_inputs_dialog)
        network_actions.addWidget(self.btn_prepare_inputs)
        network_actions.addWidget(self.btn_manual_additions)
        refresh = QPushButton("Refresh layers")
        refresh.clicked.connect(self.refresh_layers)
        network_actions.addWidget(refresh)
        network_actions.addStretch()
        l_layers.addLayout(network_actions)
        self.lbl_network_revision = QLabel("Active revision: Baseline")
        self.lbl_network_revision.setWordWrap(True)
        l_layers.addWidget(self.lbl_network_revision)
        tab_output.addWidget(box_layers)

        simulation_actions = QHBoxLayout()
        self.btn_generate = QPushButton("Run SWMM")
        self.btn_generate.setDefault(True)
        self.btn_generate.setStyleSheet(PRIMARY_BUTTON_STYLE)
        self.btn_generate.clicked.connect(self.generate_model)
        simulation_actions.addWidget(self.btn_generate)
        self.btn_storage_check = QPushButton("Run storage verification")
        self.btn_storage_check.setToolTip(
            "Run one simulation per storm duration on the current network, size the flow-limited "
            "orifices (and the storage, if automatic sizing is ticked) and plot the maximum stored "
            "volume of every storage node against the storm duration."
        )
        self.btn_storage_check.clicked.connect(self._run_storage_verification_from_dialog)
        self.storage_check_actions.addWidget(self.btn_storage_check)
        btn_storage_results = QPushButton("Open verification results…")
        btn_storage_results.clicked.connect(lambda: self.show_storage_verification())
        self.storage_check_actions.addWidget(btn_storage_results)
        self.storage_check_actions.addStretch()
        btn_storage_close = QPushButton("Close")
        self.storage_check_actions.addWidget(btn_storage_close)
        # The storage verification has its own window, opened from step 3 of tab 4.
        self.storage_check_dialog = QDialog(self)
        self.storage_check_dialog.setWindowTitle("Storage verification")
        self.storage_check_dialog.resize(720, 400)
        QVBoxLayout(self.storage_check_dialog).addWidget(self.box_storage_check)
        btn_storage_close.clicked.connect(self.storage_check_dialog.close)
        scenario_more = QPushButton("⋯ Scenario")
        scenario_more.setToolTip("Duplicate the scenario or write its INP file without running SWMM.")
        self.run_more_menu = QMenu(scenario_more)
        duplicate = self.run_more_menu.addAction("Duplicate scenario…")
        duplicate.triggered.connect(self._duplicate_scenario)
        check_network = self.run_more_menu.addAction("Check network…")
        check_network.setToolTip("List outfalls at elevation 0, adverse slopes, isolated nodes, dead ends, "
                                 "conduits without a diameter and parts of the network that reach no outfall.")
        check_network.triggered.connect(lambda: self.generate_model(run_simulation=False, check_only=True))
        self.action_export_inp = self.run_more_menu.addAction("Export INP only…")
        self.action_export_inp.triggered.connect(lambda: self.generate_model(run_simulation=False))
        scenario_more.setMenu(self.run_more_menu)
        self.chk_load_results = QCheckBox("Load maximum results into QGIS")
        self.chk_load_results.setChecked(True)
        simulation_actions.addWidget(self.chk_load_results)
        simulation_actions.addStretch()
        simulation_actions.addWidget(scenario_more)
        l_out.addLayout(simulation_actions)
        tab_output.addWidget(box_out)

        # Step 3: sizing. The coordinated sizing is the main action; the
        # single-element tools stay available to size one structure at a time.
        box_sizing = QGroupBox("③ Size the structures")
        l_sizing = QVBoxLayout(box_sizing)
        coordinated_row = QHBoxLayout()
        self.btn_coordinated_sizing = QPushButton("Size all structures together…")
        self.btn_coordinated_sizing.setStyleSheet(PRIMARY_BUTTON_STYLE)
        self.btn_coordinated_sizing.setToolTip(
            "Size every weir, storage (with its outlet orifice), pump station and the conduit diameters "
            "on whole-network SWMM runs, from upstream to downstream, repeating until no size changes.")
        self.btn_coordinated_sizing.clicked.connect(self.open_coordinated_sizing_dialog)
        coordinated_row.addWidget(self.btn_coordinated_sizing)
        coordinated_note = QLabel(
            "Upstream → downstream until nothing changes.\n"
            "Chicago for conduits, weirs and pumps · rectangular durations for storages")
        coordinated_note.setStyleSheet(NOTE_STYLE)
        coordinated_row.addWidget(coordinated_note)
        coordinated_row.addStretch()
        l_sizing.addLayout(coordinated_row)
        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        line.setStyleSheet("color: #c8d0d8;")
        l_sizing.addWidget(line)
        l_sizing.addWidget(QLabel("<b>Or one element at a time</b>"))
        single = QGridLayout()
        single.setHorizontalSpacing(10)
        self.btn_size_conduits = QPushButton("Size conduits from results…")
        self.btn_size_conduits.setToolTip(
            "Enlarge the critical conduits of the selected simulation (Results) one catalogue size at a "
            "time, then reduce them again while the network still meets the limits. Run SWMM with the "
            "Chicago storm first.")
        self.btn_size_conduits.clicked.connect(lambda: self.optimize_existing_model("conduits"))
        self.btn_size_weir = QPushButton("Size weir from activation flow…")
        self.btn_size_weir.setToolTip(
            "Crest and length of one overflow weir from the activation flow Qatt, verified and corrected "
            "with SWMM. Uses the storm of tab 3: choose Chicago there.")
        self.btn_size_weir.clicked.connect(self.open_weir_sizing_dialog)
        self.btn_size_pumps = QPushButton("Size pump capacity…")
        self.btn_size_pumps.setToolTip(
            "Strengthen the pump stations of the selected simulation (Results), split them into duty "
            "pumps and check the start-ups per hour. Conduit diameters are not changed. Run SWMM with "
            "the Chicago storm first.")
        self.btn_size_pumps.clicked.connect(lambda: self.optimize_existing_model("pumps"))
        self.btn_size_storage = QPushButton("Size storage and outlet orifice…")
        self.btn_size_storage.setToolTip(
            "One SWMM run per rectangular storm duration: required storage volume and the diameter of "
            "the flow-limited orifice at its outlet.")
        self.btn_size_storage.clicked.connect(self.open_storage_verification_dialog)
        self.lbl_rain_conduits = QLabel()
        self.lbl_rain_weir = QLabel()
        self.lbl_rain_pumps = QLabel()
        self.lbl_rain_storage = QLabel()
        for row, (title, button, tag) in enumerate((
                ("Conduits", self.btn_size_conduits, self.lbl_rain_conduits),
                ("Overflow weirs", self.btn_size_weir, self.lbl_rain_weir),
                ("Pump stations", self.btn_size_pumps, self.lbl_rain_pumps),
                ("Storages", self.btn_size_storage, self.lbl_rain_storage))):
            single.addWidget(QLabel(title), row, 0)
            button.setMinimumWidth(260)
            single.addWidget(button, row, 1)
            single.addWidget(tag, row, 2, Qt.AlignLeft)
        single.setColumnStretch(3, 1)
        l_sizing.addLayout(single)
        tab_output.addWidget(box_sizing)

        box_results = QGroupBox("Results")
        results = QVBoxLayout(box_results)
        self.cmb_simulation_results = QComboBox()
        self.cmb_simulation_results.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_simulation_results.setMinimumContentsLength(24)
        self.cmb_simulation_results.currentIndexChanged.connect(self._update_result_actions)
        results.addWidget(self.cmb_simulation_results)

        result_actions = QHBoxLayout()
        self.btn_sizing_report = QPushButton("Open sizing report")
        self.btn_sizing_report.setToolTip("Summary of the sizing that produced the selected simulation.")
        self.btn_sizing_report.clicked.connect(self._open_sizing_report)
        result_actions.addWidget(self.btn_sizing_report)
        self.btn_export_report = QPushButton("Export report (PDF)…")
        self.btn_export_report.setToolTip(
            "Save the report of the sizing that produced the selected simulation as a PDF, in English or Italian.")
        self.btn_export_report.clicked.connect(self._export_selected_sizing_report)
        result_actions.addWidget(self.btn_export_report)
        self.btn_temporal_map = QPushButton("Open temporal map")
        self.btn_temporal_map.clicked.connect(self.open_temporal_swmm_map)
        result_actions.addWidget(self.btn_temporal_map)
        self.btn_result_folder = QPushButton("Open results folder")
        self.btn_result_folder.clicked.connect(self._open_results_folder)
        result_actions.addWidget(self.btn_result_folder)
        self.btn_show_run_log = QPushButton("Show log")
        self.btn_show_run_log.setCheckable(True)
        self.btn_show_run_log.toggled.connect(self._toggle_run_log)
        result_actions.addWidget(self.btn_show_run_log)
        result_actions.addStretch()
        results.addLayout(result_actions)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(150)
        self.log.hide()
        results.addWidget(self.log)
        tab_output.addWidget(box_results)
        tab_output.addStretch(1)

        self.cmb_main_outfall_mode.currentTextChanged.connect(self._update_simulation_summary)
        self.txt_outfall_fixed_stage.textChanged.connect(self._update_simulation_summary)
        self.cmb_rain_type.currentTextChanged.connect(self._update_simulation_summary)
        self.txt_storage_durations.textChanged.connect(self._update_rain_tags)
        self.cmb_pervious_runoff.currentTextChanged.connect(self._update_simulation_summary)
        self.spn_duration.valueChanged.connect(self._update_simulation_summary)
        self.spn_post_rain_hours.valueChanged.connect(self._update_simulation_summary)
        self.tabs.currentChanged.connect(lambda index: self._refresh_simulation_results() if index == 3 else None)
        self.txt_outdir.textChanged.connect(self._change_results_folder)
        self._update_simulation_summary()
        self._refresh_simulation_results()

    def _default_scenario_name(self):
        if self.cmb_main_outfall_mode.currentText() == "FREE":
            return "Outfall FREE"
        stage = _to_float(self.txt_outfall_fixed_stage.text(), None)
        return f"Outfall FIXED {stage:g} m" if stage is not None and math.isfinite(stage) else "Outfall FIXED"

    def _update_simulation_summary(self, *_args):
        fixed = self.cmb_main_outfall_mode.currentText() == "FIXED"
        self.lbl_downstream_level.setVisible(fixed)
        self.txt_outfall_fixed_stage.setVisible(fixed)
        self.txt_simulation_name.setPlaceholderText(self._default_scenario_name())
        self.lbl_simulation_summary.setText(
            f"Rain from tab 3: {self.cmb_rain_type.currentText()} · {self.spn_duration.value():g} min · "
            f"{self.cmb_pervious_runoff.currentText()} · +{self.spn_post_rain_hours.value():g} h after rainfall"
        )
        self._update_rain_tags()

    def _toggle_run_log(self, visible):
        self.log.setVisible(visible)
        self.btn_show_run_log.setText("Hide log" if visible else "Show log")

    def _show_run_error(self):
        self.btn_show_run_log.setChecked(True)
        if self.tabs.currentIndex() == 3:
            self.tabs.widget(3).ensureWidgetVisible(self.log)

    def _change_results_folder(self):
        self.optimized_result = None
        self._set_temporal_source()
        self._refresh_simulation_results()

    def _refresh_simulation_results(self, preferred=None):
        combo = self.cmb_simulation_results
        previous = combo.currentData()
        previous_path = previous[0] if previous else None
        root = self.txt_outdir.text().strip()
        records = saved_archives(root, "Simulations", "simulation.json") if root else []
        records.sort(key=lambda pair: pair[1].get("completed_at") or pair[0].name[:17], reverse=True)
        if self.optimized_result is not None:
            records.insert(0, self.optimized_result)
        combo.blockSignals(True)
        combo.clear()
        selected = 0
        for folder, record in records:
            if not all((folder / record.get(kind, "")).is_file() for kind in ("inp", "out")):
                continue
            label = record["name"]
            if re.match(r"^\d{4}-\d{2}-\d{2}_\d{6}__", folder.name):
                stamp = datetime.datetime.strptime(folder.name[:17], "%Y-%m-%d_%H%M%S")
                label += f" · {stamp:%Y-%m-%d %H:%M:%S}"
            combo.addItem(label, (folder, record))
            if folder == (preferred or previous_path):
                selected = combo.count() - 1
        if combo.count() == 0:
            combo.addItem("No completed simulations", None)
        combo.setCurrentIndex(selected)
        combo.blockSignals(False)
        self._update_result_actions()

    def _update_result_actions(self, *_args):
        selected = self.cmb_simulation_results.currentData()
        available = selected is not None or self.temporal_source is not None
        self.btn_temporal_map.setEnabled(available)
        self.btn_result_folder.setEnabled(available)
        self.btn_sizing_report.setEnabled(self._sizing_link(selected) is not None)
        self.btn_export_report.setEnabled(self._sizing_link(selected) is not None)
        self._update_rain_tags()

    @staticmethod
    def _sizing_link(selected):
        """(sizing folder, viewer name) of the sizing that produced a simulation."""
        if not selected:
            return None
        record = selected[1]
        for key, viewer in SIZING_LINKS:
            if record.get(key) and Path(record[key]).is_dir():
                return Path(record[key]), viewer
        return None

    def _open_sizing_report(self):
        link = self._sizing_link(self.cmb_simulation_results.currentData())
        if link is None:
            QMessageBox.information(
                self, "Sizing report",
                "The selected simulation was not produced by a sizing. Select a run of a coordinated "
                "sizing, a weir sizing, a storage verification or a conduit/pump sizing in Results.")
            return
        folder, viewer = link
        getattr(self, viewer)(folder)

    def _export_selected_sizing_report(self):
        link = self._sizing_link(self.cmb_simulation_results.currentData())
        if link is None:
            QMessageBox.information(
                self, "Sizing report",
                "The selected simulation was not produced by a sizing. Select a run of a coordinated "
                "sizing, a weir sizing, a storage verification or a conduit/pump sizing in Results.")
            return
        self.export_sizing_report(link[0])

    def _report_button(self, folder, parent=None):
        button = QPushButton("Export report (PDF)…")
        button.setToolTip("Save this sizing as a PDF report (method, data, results, iterations and charts), "
                          "in English or Italian.")
        button.clicked.connect(lambda: self.export_sizing_report(folder, parent))
        return button

    def export_sizing_report(self, folder, parent=None):
        """Ask for language and file, then write the PDF report of the sizing in folder."""
        from qgis.PyQt.QtCore import QSettings
        from . import sizing_report as sr

        parent = parent or self
        try:
            kind, record = sr.load_record(folder)
        except (OSError, ValueError) as error:
            QMessageBox.warning(parent, "Sizing report", str(error))
            return None
        store = QSettings()
        lang = store.value("SWMMSewerBuilder/report_language", "en")
        dialog = QDialog(parent)
        dialog.setWindowTitle("Export sizing report")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        language = QComboBox()
        for code, label in sr.LANGUAGES:
            language.addItem(label, code)
        language.setCurrentIndex(max(0, language.findData(lang)))
        form.addRow("Report language:", language)
        path_row = QHBoxLayout()
        path_edit = QLineEdit(str(Path(folder) / sr.default_file_name(kind, record, lang)))
        path_edit.setMinimumWidth(460)
        path_row.addWidget(path_edit, 1)
        browse = QPushButton("Browse…")
        path_row.addWidget(browse)
        form.addRow("PDF file:", path_row)
        open_after = QCheckBox("Open the PDF when it is ready")
        open_after.setChecked(store.value("SWMMSewerBuilder/report_open", True, type=bool))
        form.addRow(open_after)
        layout.addLayout(form)

        def language_changed():
            current = Path(path_edit.text().strip() or str(Path(folder) / "report.pdf"))
            defaults = {sr.default_file_name(kind, record, code) for code, _l in sr.LANGUAGES}
            if current.name in defaults:
                path_edit.setText(str(current.with_name(sr.default_file_name(kind, record, language.currentData()))))

        def choose():
            path, _filter = QFileDialog.getSaveFileName(dialog, "Save sizing report", path_edit.text(), "PDF (*.pdf)")
            if path:
                path_edit.setText(path if path.lower().endswith(".pdf") else path + ".pdf")

        language.currentIndexChanged.connect(language_changed)
        browse.clicked.connect(choose)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec_() != QDialog.Accepted:
            return None
        path = path_edit.text().strip()
        if not path:
            return None
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        store.setValue("SWMMSewerBuilder/report_language", language.currentData())
        store.setValue("SWMMSewerBuilder/report_open", open_after.isChecked())
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            sr.export_report(folder, path, language.currentData(), kind)
        except Exception as error:
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(parent, "Sizing report", "The report could not be written:\n{}".format(error))
            return None
        QApplication.restoreOverrideCursor()
        self.log_msg("Sizing report saved: {}".format(path))
        if open_after.isChecked():
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        return path

    def _rain_of_selected_result(self):
        selected = self.cmb_simulation_results.currentData() if hasattr(self, "cmb_simulation_results") else None
        if selected:
            index = (selected[1].get("settings") or {}).get("cmb_rain_type")
            if isinstance(index, int) and 0 <= index < self.cmb_rain_type.count():
                return self.cmb_rain_type.itemText(index), "selected run"
        return self.cmb_rain_type.currentText(), "tab 3"

    def _update_rain_tags(self, *_args):
        """Show next to each sizing tool the storm it will use, flagged when it is
        not the storm of the design rule (Chicago; rectangular for storages)."""
        if not hasattr(self, "lbl_rain_storage"):
            return

        def tag(label, rain, source):
            chicago = rain.lower().startswith("chicago")
            label.setText(rain + ("" if chicago else " · Chicago recommended"))
            label.setStyleSheet(RAIN_TAG_STYLE if chicago else RAIN_WARN_STYLE)
            label.setToolTip(f"Storm of the {source}. Networks, weirs and pumps are sized with the Chicago storm.")

        rain, source = self._rain_of_selected_result()
        tag(self.lbl_rain_conduits, rain, source)
        tag(self.lbl_rain_pumps, rain, source)
        tag(self.lbl_rain_weir, self.cmb_rain_type.currentText(), "tab 3")
        try:
            count = len(parse_durations(self.txt_storage_durations.text()))
        except Exception:
            count = 0
        self.lbl_rain_storage.setText(f"Rectangular, {count} durations" if count else "Rectangular, several durations")
        self.lbl_rain_storage.setStyleSheet(RAIN_TAG_STYLE)
        self.lbl_rain_storage.setToolTip("Durations [h] set in the storage window: " + self.txt_storage_durations.text())

    def log_msg(self, msg):
        self.log.append(str(msg))

    _addition_tables = ("tbl_extra_nodes", "tbl_extra_outfalls", "tbl_extra_links", "tbl_conduit_shape_overrides")
    _rule_fields = ("txt_control_rules", "txt_weir_control_rules", "txt_pump_control_rules")
    _definition_tables = ("tbl_storage_definitions", "tbl_orifices", "tbl_weirs", "tbl_pumps")
    _addition_lists = ("storage_definitions", "orifice_definitions", "weir_definitions",
                       "pump_definitions", "manual_link_definitions")
    _scenario_numbers = ("spn_duration", "spn_rain_step", "spn_post_rain_hours", "spn_ch_a",
                         "spn_ch_b", "spn_ch_n", "spn_ch_r", "spn_ch_a_short", "spn_ch_n_short",
                         "spn_imperv", "spn_slope",
                         "spn_coeff_roofs", "spn_coeff_roads", "spn_curve_number",
                         "spn_cn_drying_days", "spn_roughness",
                         "spn_pond_depth", "spn_pond_fraction", "spn_pond_min_area")
    _scenario_modes = ("cmb_rain_type", "cmb_pervious_runoff", "cmb_imperv_mode")
    _scenario_layers = ("cmb_condotte", "cmb_nodi", "cmb_dtm", "cmb_basin_layer",
                        "cmb_imperv_roofs", "cmb_imperv_roads")

    def _capture_additions(self):
        tables = {}
        for name in self._addition_tables + ("tbl_orifices",):
            widget = getattr(self, name)
            tables[name] = [[widget.item(row, col).text() if widget.item(row, col) else None
                             for col in range(widget.columnCount())] for row in range(widget.rowCount())]
            if name == "tbl_extra_outfalls":
                for row in tables[name]:
                    if row[-1] is None:
                        row.pop()
        # Normalize tuples and detach the saved state from mutable editor lists.
        definitions = json.loads(json.dumps({name: getattr(self, name) for name in self._addition_lists}))
        return {"tables": tables, "definitions": definitions,
                "rules": {name: getattr(self, name).toPlainText() for name in self._rule_fields}}

    def _restore_additions(self, state):
        for name in self._addition_lists:
            setattr(self, name, json.loads(json.dumps(state["definitions"][name])))
        for name in self._addition_tables:
            widget = getattr(self, name)
            widget.blockSignals(True)
            try:
                rows = state["tables"][name]
                widget.setRowCount(0)
                widget.setRowCount(len(rows))
                for row, values in enumerate(rows):
                    for col, value in enumerate(values):
                        if value is not None:
                            widget.setItem(row, col, QTableWidgetItem(value))
            finally:
                widget.blockSignals(False)
        for name in self._rule_fields:
            getattr(self, name).setPlainText(state["rules"][name])
        for row in range(self.tbl_extra_outfalls.rowCount()):
            self._lock_outfall_source(row)
        self.txt_orifice_link.clear()
        self.txt_weir_link.clear()
        self.clear_storage_editor()
        self.clear_pump_editor()
        self._refresh_storage_definitions_table()
        self._refresh_orifice_table()
        self._refresh_weir_table()
        self._refresh_pump_table()
        self._refresh_additional_previews()
        self._update_revision_status()

    def _queue_revision_status(self, *_args):
        QTimer.singleShot(0, self._update_revision_status)

    def _update_revision_status(self):
        if hasattr(self, "applied_additions"):
            label = self.active_revision.name if self.active_revision else "Baseline"
            if self._capture_additions() != self.applied_additions:
                label += " · Unapplied changes"
            self.lbl_active_revision.setText(label)
            self.lbl_network_revision.setText("Active revision: " + label)

    def _save_revision(self):
        state = self._capture_additions()
        if state == self.applied_additions and self.active_revision:
            return
        root = self.txt_outdir.text().strip()
        if not root:
            raise ValueError("Select an output folder first.")
        changes = []
        for section in ("tables", "definitions"):
            for key, value in state[section].items():
                if value != self.applied_additions[section][key]:
                    changes.append(key.removeprefix("tbl_").replace("_", " "))
        if state["rules"] != self.applied_additions["rules"]:
            changes.append("control rules")
        if not changes:
            return
        # Existing element editors validate their parameters when adding or updating.
        for rows in state["tables"].values():
            ids = [str(row[0] or "").strip().casefold() for row in rows]
            if any(not key for key in ids) or len(ids) != len(set(ids)):
                raise ValueError("Each manual table must have unique, non-empty element IDs.")
        if state["tables"]["tbl_orifices"] != self.applied_additions["tables"]["tbl_orifices"]:
            original = self.orifice_definitions
            self.orifice_definitions = json.loads(json.dumps(original))
            try:
                self._sync_orifice_table_into_definitions()
                state = self._capture_additions()
            except Exception as error:
                self.orifice_definitions = original
                raise ValueError(str(error)) from error
        parent = str(self.active_revision.resolve()) if self.active_revision else None
        folder = new_archive(root, "Revisions", changes[0])
        write_manifest(folder, "revision.json", {"schema": 1, "name": ", ".join(changes),
                       "parent": parent, "changes": changes, "additions": state, "settings": self._scenario_settings()})
        self.active_revision = folder
        self.applied_additions = state
        self._restore_additions(state)
        self.log_msg(f"Revision saved: {folder}")

    def _apply_revision(self):
        try:
            self._save_revision()
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "Apply revision", str(error))

    def _discard_additions(self):
        self._restore_additions(self.applied_additions)
        self.manual_additions_dialog.close()

    def _confirm_additions(self):
        if self._capture_additions() == self.applied_additions:
            return True
        dialog = QMessageBox(QMessageBox.Question, "Unapplied changes",
                             "Choose how to handle the changes to manual additions.", parent=self)
        apply_button = dialog.addButton("Apply and run", QMessageBox.AcceptRole)
        discard = dialog.addButton("Discard changes and run", QMessageBox.DestructiveRole)
        dialog.addButton(QMessageBox.Cancel)
        dialog.exec_()
        if dialog.clickedButton() is apply_button:
            self._save_revision()
            return True
        if dialog.clickedButton() is discard:
            self._discard_additions()
            return True
        return False

    def _choose_saved_archive(self, collection, manifest, title):
        root = self.txt_outdir.text().strip()
        records = saved_archives(root, collection, manifest) if root else []
        if not records:
            QMessageBox.information(self, title, f"No saved {collection.lower()} in the output folder.")
            return None
        options = [f"{record['name']} · {folder.name}" for folder, record in records]
        choice, accepted = QInputDialog.getItem(self, title, "Saved configuration", options, 0, False)
        return records[options.index(choice)] if accepted else None

    def _choose_revision(self):
        choice = self._choose_saved_archive("Revisions", "revision.json", "Restore revision")
        if choice is None:
            return
        if self._capture_additions() != self.applied_additions:
            if QMessageBox.question(self, "Restore revision", "Discard unapplied changes?",
                                    QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
                return
        folder, record = choice
        self.active_revision = folder
        self.applied_additions = record["additions"]
        self._restore_additions(self.applied_additions)

    def _scenario_settings(self):
        settings = {key: getattr(self, key).value() for key in self._scenario_numbers}
        settings.update({key: getattr(self, key).currentIndex() for key in self._scenario_modes})
        settings.update({key: getattr(self, key).currentData() for key in self._scenario_layers})
        cn_layer = self.cmb_cn_layer.currentLayer()
        settings.update(lspp_two_segment=self.chk_lspp_two_segment.isChecked(),
                        ponding=self.chk_ponding.isChecked())
        settings.update(outfall=self.txt_outfall.text(), stage_mode=self.cmb_main_outfall_mode.currentText(),
                        stage=self.txt_outfall_fixed_stage.text(), slope_dtm=self.chk_slope_dtm.isChecked(),
                        cn_layer=cn_layer.id() if cn_layer else None, cn_field=self.cmb_cn_field.currentField(),
                        basin_wkt=self.basin_geom.asWkt() if self.basin_geom else None,
                        basin_crs=self.basin_crs.toWkt() if self.basin_crs else None)
        return settings

    def _duplicate_scenario(self):
        choice = self._choose_saved_archive("Simulations", "simulation.json", "Duplicate scenario")
        if choice is None:
            return
        _folder, record = choice
        if self._capture_additions() != self.applied_additions:
            if QMessageBox.question(self, "Duplicate scenario", "Discard unapplied changes?",
                                    QMessageBox.Yes | QMessageBox.Cancel) != QMessageBox.Yes:
                return
        settings = record["settings"]
        missing = []
        for key in self._scenario_layers:
            layer_id = settings.get(key)
            combo = getattr(self, key)
            index = combo.findData(layer_id)
            combo.setCurrentIndex(index)
            if layer_id and index < 0:
                missing.append(key.removeprefix("cmb_"))
        for key in self._scenario_numbers:
            if key in settings:  # older scenarios have no short-duration IDF segment
                getattr(self, key).setValue(settings[key])
        self.chk_lspp_two_segment.setChecked(bool(settings.get("lspp_two_segment", False)))
        self.chk_ponding.setChecked(bool(settings.get("ponding", False)))
        for key in self._scenario_modes:
            getattr(self, key).setCurrentIndex(settings[key])
        self.txt_simulation_name.clear()
        self.txt_outfall.setText(settings["outfall"])
        self.cmb_main_outfall_mode.setCurrentText(settings["stage_mode"])
        self.txt_outfall_fixed_stage.setText(settings["stage"])
        self.chk_slope_dtm.setChecked(settings["slope_dtm"])
        project = QgsProject.instance()
        cn_layer = project.mapLayer(settings["cn_layer"]) if settings["cn_layer"] else None
        self.cmb_cn_layer.setLayer(cn_layer)
        self.cmb_cn_field.setField(settings["cn_field"])
        if settings["cn_layer"] and not cn_layer:
            missing.append("CN layer")
        self.basin_geom = QgsGeometry.fromWkt(settings["basin_wkt"]) if settings["basin_wkt"] else None
        self.basin_crs = None
        if settings["basin_crs"]:
            self.basin_crs = QgsCoordinateReferenceSystem()
            self.basin_crs.createFromWkt(settings["basin_crs"])
        self._update_basin_source_label()
        self.active_revision = Path(record["revision"]) if record["revision"] else None
        self.applied_additions = record["additions"]
        self._restore_additions(self.applied_additions)
        if missing:
            QMessageBox.warning(self, "Duplicate scenario", "Reselect missing layers: " + ", ".join(missing))

    def _open_results_folder(self):
        selected = self.cmb_simulation_results.currentData()
        folder = selected[0] if selected else Path(self.temporal_source[1]).parent if self.temporal_source else None
        if folder is None or not folder.is_dir():
            self._refresh_simulation_results()
            QMessageBox.warning(self, "Open results folder", "The selected results folder no longer exists.")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve())))

    def _open_manual_additions(self):
        self.manual_additions_dialog.showNormal()
        self.manual_additions_dialog.raise_()
        self.manual_additions_dialog.activateWindow()

    def _set_layout_visible(self, layout, visible):
        if layout is None:
            return
        for i in range(layout.count()):
            item = layout.itemAt(i)
            w = item.widget()
            child_layout = item.layout()
            if w is not None:
                w.setVisible(bool(visible))
            if child_layout is not None:
                self._set_layout_visible(child_layout, visible)

    def make_group_collapsible(self, group, checked=False):
        group.setCheckable(True)
        group.setChecked(bool(checked))

        def _toggle(visible, g=group):
            self._set_layout_visible(g.layout(), visible)

        group.toggled.connect(_toggle)
        _toggle(bool(checked))

    def _node_input_crs(self):
        layer = None
        try:
            layer = self.get_layer(self.cmb_nodi)
        except Exception:
            layer = None
        if layer is not None:
            return layer.crs()
        return self.canvas.mapSettings().destinationCrs()

    def _next_id_from_table(self, table, prefix):
        used = set()
        if table is not None:
            for r in range(table.rowCount()):
                item = table.item(r, 0)
                if item and item.text().strip():
                    used.add(item.text().strip())
        i = 1
        val = f"{prefix}{i}"
        while val in used:
            i += 1
            val = f"{prefix}{i}"
        return val

    def _set_table_row_values(self, table, values):
        row = table.rowCount()
        table.insertRow(row)
        for col, val in enumerate(values):
            table.setItem(row, col, QTableWidgetItem(str(val)))
        return row

    def _is_existing_outfall(self, row):
        return self._table_text(self.tbl_extra_outfalls, row, 6) == "Existing node"

    def _lock_outfall_source(self, row):
        table = self.tbl_extra_outfalls
        columns = (0, 1, 4, 5, 6) if self._is_existing_outfall(row) else (6,)
        for col in columns:
            item = table.item(row, col)
            if item is not None:
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)

    def add_or_update_existing_outfall(self):
        try:
            layer = self.get_layer(self.cmb_nodi)
            requested = self.txt_existing_outfall_node.text().strip()
            if layer is None or not requested:
                raise ValueError("Select the SWMM node layer and enter an existing node ID.")
            matches = []
            for feature in layer.getFeatures():
                node_id = str(self.attr(feature, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"], f"N{feature.id()}"))
                if node_id.casefold() == requested.casefold():
                    matches.append((node_id, feature))
            if len(matches) != 1:
                raise ValueError(f"Node ID '{requested}' must identify exactly one node in the selected layer.")
            node_id, feature = matches[0]
            geom = feature.geometry()
            if geom.isEmpty() or geom.isMultipart():
                raise ValueError(f"Node '{node_id}' must have a single point geometry.")
            point = geom.asPoint()
            ground = self.attr_float(feature, ["elevaz", "quota_terr", "Quota_T", "ground_elevation", "ELEVATION", "q_terr"], 0.0)
            invert = self.attr_float(feature, ["q_scorr", "quota_fondo", "invert", "invert_elevation", "q_fondo"], ground - 2)
            stage_text = self.txt_existing_outfall_stage.text().strip()
            if stage_text:
                stage = _to_float(stage_text, None)
                if stage is None or not math.isfinite(stage):
                    raise ValueError("Enter a finite fixed stage or leave the field blank for FREE.")
            table = self.tbl_extra_outfalls
            row = next((i for i in range(table.rowCount())
                        if self._table_text(table, i, 0).casefold() == node_id.casefold()), None)
            if row is not None and not self._is_existing_outfall(row):
                raise ValueError(f"A manually created outfall already uses ID '{node_id}'.")
            values = [node_id, f"{invert:.6f}", stage_text, "YES" if self.chk_existing_outfall_gated.isChecked() else "NO",
                      f"{point.x():.6f}", f"{point.y():.6f}", "Existing node"]
            if row is None:
                row = self._set_table_row_values(table, values)
            else:
                for col, value in enumerate(values):
                    table.setItem(row, col, QTableWidgetItem(value))
            self._lock_outfall_source(row)
            table.selectRow(row)
            self._refresh_additional_previews()
        except (ValueError, TypeError) as error:
            QMessageBox.warning(self.manual_additions_dialog, "Add / update outfall", str(error))

    MANUAL_NODE_DEFAULT_DEPTH_M = 2.0

    def _manual_additions_dtm(self):
        """DTM used for the ground level of manually drawn nodes and outfalls."""
        names = ["cmb_dtm", "cmb_existing_dtm"]
        if hasattr(self, "sewer_workflow_stack") and self.sewer_workflow_stack.currentIndex() == 1:
            names.reverse()
        for name in names:
            combo = getattr(self, name, None)
            if combo is None or not combo.currentData():
                continue
            layer = QgsProject.instance().mapLayer(combo.currentData())
            if isinstance(layer, QgsRasterLayer) and layer.isValid():
                return layer
        return None

    def add_extra_node_row(self, kind="node", point=None):
        # A node drawn on the map takes its ground level from the DTM; the
        # invert is set MANUAL_NODE_DEFAULT_DEPTH_M below it and stays editable.
        depth = float(self.MANUAL_NODE_DEFAULT_DEPTH_M)
        ground = None
        if point is not None:
            ground = self.sample_dtm_value(self._manual_additions_dtm(), QgsPointXY(point), self._node_input_crs())
        x = point.x() if point else 0.0
        y = point.y() if point else 0.0
        if kind == "outfall":
            table = self.tbl_extra_outfalls
            node_id = self._next_id_from_table(table, "OUT_")
            invert = ground - depth if ground is not None else 0.0
            row = self._set_table_row_values(table, [node_id, f"{invert:.3f}", "", "NO", f"{x:.3f}", f"{y:.3f}", "New node"])
            self._lock_outfall_source(row)
        else:
            table = self.tbl_extra_nodes
            node_id = self._next_id_from_table(table, "J_")
            g = ground if ground is not None else 0.0
            self._set_table_row_values(table, [node_id, f"{g:.3f}", f"{g - depth:.3f}", f"{depth:.3f}", f"{x:.3f}", f"{y:.3f}"])
        if point is not None:
            if ground is not None:
                self.log_msg(
                    f"{node_id}: ground level {ground:.3f} m from the DTM, invert {ground - depth:.3f} m "
                    f"({depth:.2f} m below ground). Edit the invert in the table if needed."
                )
            else:
                self.log_msg(f"{node_id}: no DTM value at this point (select a DTM in tab 2): enter the elevations in the table.")
        self._refresh_additional_previews()

    def remove_selected_extra_row(self, table):
        if table is None:
            return
        rows = sorted({idx.row() for idx in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            table.removeRow(row)
        self._refresh_additional_previews()

    def start_draw_extra_swmm_node(self, kind="node"):
        try:
            target_crs = self._node_input_crs()
            if self.extra_node_draw_tool:
                try:
                    self.extra_node_draw_tool.clear_drawing()
                except Exception:
                    pass
            label = "outfall" if kind == "outfall" else 'node'
            self.extra_node_draw_tool = ManualSWMMNodeDrawTool(
                self.canvas,
                target_crs,
                lambda point, crs: self.on_extra_swmm_node_drawn(kind, point, crs),
                self.log_msg,
                label,
            )
            self.canvas.setMapTool(self.extra_node_draw_tool)
            self.log_msg(f"Manual {label} tool active: click the map to add the point.")
        except Exception as e:
            QMessageBox.critical(self, "Manual additions", str(e))

    def on_extra_swmm_node_drawn(self, kind, point, crs):
        self.add_extra_node_row(kind=kind, point=point)
        try:
            self.canvas.unsetMapTool(self.extra_node_draw_tool)
        except Exception:
            pass
        self.extra_node_draw_tool = None

    def _extra_node_snap_items(self):
        crs = self._node_input_crs()
        items = []
        for table in (getattr(self, "tbl_extra_nodes", None), getattr(self, "tbl_extra_outfalls", None)):
            if table is None:
                continue
            for r in range(table.rowCount()):
                if table is self.tbl_extra_outfalls and self._is_existing_outfall(r):
                    continue
                try:
                    node_id = table.item(r, 0).text().strip() if table.item(r, 0) else ""
                    if not node_id:
                        continue
                    x_col = 4
                    y_col = 5
                    x = _to_float(table.item(r, x_col).text().replace(",", ".") if table.item(r, x_col) else "", None)
                    y = _to_float(table.item(r, y_col).text().replace(",", ".") if table.item(r, y_col) else "", None)
                    if x is None or y is None:
                        continue
                    items.append({"node_id": node_id, "x": float(x), "y": float(y), "crs": crs})
                except Exception:
                    pass
        return items

    def _clear_additional_previews(self):
        """Remove temporary map previews for the final manual additions."""
        for item in list(getattr(self, "additional_preview_items", []) or []):
            try:
                self.canvas.scene().removeItem(item)
            except Exception:
                try:
                    item.hide()
                except Exception:
                    pass
        self.additional_preview_items = []
        try:
            self.canvas.refresh()
        except Exception:
            pass

    def _preview_canvas_point(self, x, y, source_crs):
        point = QgsPointXY(float(x), float(y))
        canvas_crs = self.canvas.mapSettings().destinationCrs()
        if source_crs and source_crs.isValid() and canvas_crs.isValid() and source_crs != canvas_crs:
            point = QgsCoordinateTransform(source_crs, canvas_crs, QgsProject.instance()).transform(point)
        return QgsPointXY(point)

    def _preview_node_lookup(self):
        """Return input and manual node coordinates in the input-node CRS."""
        result = {}
        node_layer = self.get_layer(self.cmb_nodi) if hasattr(self, "cmb_nodi") else None
        source_crs = node_layer.crs() if node_layer is not None else self._node_input_crs()
        if node_layer is not None:
            for feature in node_layer.getFeatures():
                try:
                    node_id = self.attr(feature, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"])
                    geom = feature.geometry()
                    if node_id is None or geom is None or geom.isEmpty():
                        continue
                    point = geom.asMultiPoint()[0] if geom.isMultipart() else geom.asPoint()
                    result[str(node_id)] = (float(point.x()), float(point.y()))
                except Exception:
                    continue
        for item in self._extra_node_snap_items():
            result[str(item["node_id"])] = (float(item["x"]), float(item["y"]))
        return result, source_crs

    def _add_point_preview(self, x, y, source_crs, color, icon_type, size=18):
        try:
            marker = QgsVertexMarker(self.canvas)
            marker.setIconType(icon_type)
            marker.setIconSize(size)
            marker.setPenWidth(4)
            marker.setColor(color)
            marker.setCenter(self._preview_canvas_point(x, y, source_crs))
            marker.show()
            self.additional_preview_items.append(marker)
        except Exception:
            pass

    def _add_line_preview(self, vertices, source_crs, color, width=4):
        if not vertices or len(vertices) < 2:
            return
        try:
            rubber = QgsRubberBand(self.canvas, QgsWkbTypes.LineGeometry)
            rubber.setColor(color)
            rubber.setWidth(width)
            for x, y in vertices:
                rubber.addPoint(self._preview_canvas_point(x, y, source_crs), False)
            rubber.show()
            self.additional_preview_items.append(rubber)
        except Exception:
            pass

    def _refresh_additional_previews(self):
        """Rebuild persistent previews from the current window-4 definitions."""
        if not hasattr(self, "canvas"):
            return
        self._clear_additional_previews()
        try:
            node_lookup, node_crs = self._preview_node_lookup()
        except Exception:
            return

        outfall_ids = {
            self._table_text(self.tbl_extra_outfalls, row, 0, "")
            for row in range(self.tbl_extra_outfalls.rowCount())
        }
        for item in self._extra_node_snap_items():
            is_outfall = str(item.get("node_id", "")) in outfall_ids
            color = QColor(220, 45, 45, 230) if is_outfall else QColor(0, 155, 90, 230)
            icon = QgsVertexMarker.ICON_BOX if is_outfall else QgsVertexMarker.ICON_CIRCLE
            self._add_point_preview(item["x"], item["y"], item.get("crs") or node_crs, color, icon, 20)

        for definition in getattr(self, "storage_definitions", ()):
            point = node_lookup.get(str(definition.get("node_id", "")))
            if point:
                self._add_point_preview(
                    point[0], point[1], node_crs, QColor(235, 185, 0, 235),
                    QgsVertexMarker.ICON_BOX, 24)

        table = getattr(self, "tbl_extra_links", None)
        if table is not None:
            for row in range(table.rowCount()):
                vertices = []
                if row < len(self.manual_link_definitions):
                    vertices = list(self.manual_link_definitions[row].get("vertices") or [])
                if len(vertices) < 2:
                    start = node_lookup.get(self._table_text(table, row, 1, ""))
                    end = node_lookup.get(self._table_text(table, row, 2, ""))
                    if start and end:
                        vertices = [start, end]
                self._add_line_preview(vertices, node_crs, QColor(0, 105, 210, 210), 4)

        special_sets = (
            (self.pump_definitions, QColor(170, 0, 190, 220)),
            (self.orifice_definitions, QColor(245, 125, 0, 230)),
            (self.weir_definitions, QColor(0, 170, 190, 230)),
        )
        conduit_layer = self.get_layer(self.cmb_condotte) if hasattr(self, "cmb_condotte") else None
        for definitions, color in special_sets:
            for definition in definitions:
                vertices = list(definition.get("vertices") or [])
                if len(vertices) < 2:
                    start = node_lookup.get(str(definition.get("from_node", "")))
                    end = node_lookup.get(str(definition.get("to_node", "")))
                    if start and end:
                        vertices = [start, end]
                source_crs = (conduit_layer.crs() if
                              definition.get("source") == "conduit" and conduit_layer is not None
                              else node_crs)
                self._add_line_preview(vertices, source_crs, color, 5)
        self.canvas.refresh()

    def _current_extra_link_shape_values(self):
        shape = self.cmb_extra_link_shape.currentText().strip() if hasattr(self, "cmb_extra_link_shape") else "CIRCULAR"
        geom1 = float(self.spn_extra_link_geom1.value()) if hasattr(self, "spn_extra_link_geom1") else 0.300
        geom2 = float(self.spn_extra_link_geom2.value()) if hasattr(self, "spn_extra_link_geom2") else 0.000
        return self._normalize_xsection_values(shape, geom1, geom2)

    def add_extra_link_row(self):
        table = self.tbl_extra_links
        link_id = self._next_id_from_table(table, "C_MAN_")
        shape, geom1, geom2 = self._current_extra_link_shape_values()
        self.manual_link_definitions.append({"vertices": []})
        self._set_table_row_values(table, [link_id, "", "", shape, f"{geom1:.3f}", f"{geom2:.3f}", f"{self.spn_roughness.value():.5f}", "0.000", "0.000", "1.000", "manual"])
        self._refresh_additional_previews()

    def start_draw_extra_conduit_link(self):
        try:
            node_layer = self.get_layer(self.cmb_nodi)
            if node_layer is None:
                raise Exception('Select the SWMM input node layer before drawing a new conduit.')
            if self.manual_link_draw_tool:
                try:
                    self.manual_link_draw_tool.clear_drawing()
                except Exception:
                    pass
            snap_tol = float(self.spn_snap_tolerance.value()) if hasattr(self, "spn_snap_tolerance") else 2.0
            self.manual_link_draw_tool = PumpLinkDrawTool(
                self.canvas,
                node_layer,
                self.on_extra_conduit_link_drawn,
                self.log_msg,
                snap_tol,
                "condotta",
                self._extra_node_snap_items,
            )
            self.canvas.setMapTool(self.manual_link_draw_tool)
            self.log_msg('Manual conduit tool active: click the upstream node, any intermediate vertices, and finally the downstream node.')
        except Exception as e:
            QMessageBox.critical(self, 'Manual conduit', str(e))

    def on_extra_conduit_link_drawn(self, nodes, vertices_layer=None):
        try:
            if len(nodes) != 2:
                return
            vertices_layer = vertices_layer or [nodes[0]["point_layer"], nodes[1]["point_layer"]]
            verts = [(pt.x(), pt.y()) for pt in vertices_layer]
            length = 0.0
            for i in range(1, len(verts)):
                dx = verts[i][0] - verts[i-1][0]
                dy = verts[i][1] - verts[i-1][1]
                length += math.sqrt(dx*dx + dy*dy)
            table = self.tbl_extra_links
            link_id = self._next_id_from_table(table, "C_MAN_")
            self.manual_link_definitions.append({"vertices": verts})
            shape, geom1, geom2 = self._current_extra_link_shape_values()
            self._set_table_row_values(table, [
                link_id,
                nodes[0]["node_id"],
                nodes[1]["node_id"],
                shape,
                f"{geom1:.3f}",
                f"{geom2:.3f}",
                f"{self.spn_roughness.value():.5f}",
                "0.000",
                "0.000",
                f"{max(length, 0.1):.3f}",
                "drawn",
            ])
            self._refresh_additional_previews()
            try:
                self.canvas.unsetMapTool(self.manual_link_draw_tool)
            except Exception:
                pass
            self.manual_link_draw_tool = None
        except Exception as e:
            QMessageBox.critical(self, 'Manual conduit', str(e))

    def remove_selected_extra_link(self):
        table = getattr(self, "tbl_extra_links", None)
        if table is None:
            return
        rows = sorted({idx.row() for idx in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            table.removeRow(row)
            if 0 <= row < len(self.manual_link_definitions):
                self.manual_link_definitions.pop(row)
        self._refresh_additional_previews()

    def _table_text(self, table, row, col, default=""):
        if table is None:
            return default
        try:
            w = table.cellWidget(row, col)
            if isinstance(w, QComboBox):
                txt = w.currentText().strip()
                return txt if txt else default
        except Exception:
            pass
        item = table.item(row, col) if table is not None else None
        txt = item.text().strip() if item else ""
        return txt if txt else default

    def apply_manual_network_additions(self, nodi, nodi_features, nodi_layer):
        """Add manually defined nodes, outfalls and conduits to the model loaded from layers."""
        crs = nodi_layer.crs()
        outfall_defs = []
        used_ids = set(nodi.keys())

        def add_node_to_model(node_id, x, y, quota_terr, quota_fondo, max_depth):
            if not node_id:
                raise Exception('A manual node/outfall has no ID value.')
            if node_id in used_ids:
                raise Exception(f"Duplicate manual node or outfall ID, or ID already used in the model: {node_id}.")
            used_ids.add(node_id)
            f = QgsFeature(nodi_layer.fields())
            f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(float(x), float(y))))
            for fname, value in [
                ("node_id", node_id), ("id", node_id), ("ID", node_id),
                ("elevaz", quota_terr), ("quota_terr", quota_terr), ("ground_elevation", quota_terr),
                ("q_scorr", quota_fondo), ("quota_fondo", quota_fondo), ("invert", quota_fondo), ("invert_elevation", quota_fondo),
                ("prof_scav", max_depth), ("max_depth", max_depth), ("excavation_depth", max_depth),
            ]:
                try:
                    idx = f.fields().indexFromName(fname)
                    if idx >= 0:
                        f.setAttribute(idx, value)
                except Exception:
                    pass
            nodi[node_id] = {
                "node_id": node_id,
                "fid": -100000 - len(used_ids),
                "x": float(x),
                "y": float(y),
                "quota_terr": float(quota_terr),
                "quota_fondo": float(quota_fondo),
                "max_depth": float(max_depth),
                "feature": f,
                "manual": True,
            }
            nodi_features.append(f)

        table = getattr(self, "tbl_extra_nodes", None)
        if table is not None:
            for r in range(table.rowCount()):
                node_id = self._table_text(table, r, 0)
                if not node_id:
                    continue
                qterr = _to_float(self._table_text(table, r, 1, "0").replace(",", "."), None)
                qfond = _to_float(self._table_text(table, r, 2, "0").replace(",", "."), None)
                depth = _to_float(self._table_text(table, r, 3, "1").replace(",", "."), None)
                x = _to_float(self._table_text(table, r, 4, "").replace(",", "."), None)
                y = _to_float(self._table_text(table, r, 5, "").replace(",", "."), None)
                if None in (qterr, qfond, depth, x, y):
                    raise Exception(f"Manual node riga {r+1}: compila valori numerici validi.")
                add_node_to_model(str(node_id), x, y, qterr, qfond, max(float(depth), 0.0))

        table = getattr(self, "tbl_extra_outfalls", None)
        if table is not None:
            for r in range(table.rowCount()):
                node_id = self._table_text(table, r, 0)
                if not node_id:
                    continue
                invert = _to_float(self._table_text(table, r, 1, "0").replace(",", "."), None)
                stage_raw = self._table_text(table, r, 2, "").replace(",", ".")
                stage = _to_float(stage_raw, None) if stage_raw else None
                gated = (self._table_text(table, r, 3, "NO") or "NO").upper()
                if stage_raw and (stage is None or not math.isfinite(stage)):
                    raise ValueError(f"Outfall '{node_id}': enter a finite fixed stage or leave it blank for FREE.")
                if gated not in ("YES", "NO"):
                    gated = "NO"
                if self._is_existing_outfall(r):
                    if str(node_id) not in nodi or nodi[str(node_id)].get("manual"):
                        raise ValueError(f"Existing outfall '{node_id}' is missing from the SWMM model. Check the node layer and catchment.")
                    outfall_defs.append({"node_id": str(node_id), "stage": stage, "gated": gated, "existing": True})
                    continue
                x = _to_float(self._table_text(table, r, 4, "").replace(",", "."), None)
                y = _to_float(self._table_text(table, r, 5, "").replace(",", "."), None)
                if None in (invert, x, y):
                    raise Exception(f"Manual outfall row {r+1}: enter valid numeric values.")
                add_node_to_model(str(node_id), x, y, invert, invert, 0.0)
                outfall_defs.append({"node_id": str(node_id), "stage": stage, "gated": gated})

        return outfall_defs

    def export_manual_nodes_outfalls_to_gpkg(self, outdir, crs, nodi=None, simulation=None):
        """Save manually defined nodes and outfalls to a GeoPackage and load them into QGIS."""
        try:
            if not outdir:
                return None
            has_nodes = hasattr(self, "tbl_extra_nodes") and self.tbl_extra_nodes is not None and self.tbl_extra_nodes.rowCount() > 0
            has_outfalls = hasattr(self, "tbl_extra_outfalls") and self.tbl_extra_outfalls is not None and self.tbl_extra_outfalls.rowCount() > 0
            if not has_nodes and not has_outfalls:
                return None

            uri = "Point?crs={}".format(crs.authid() if crs and crs.isValid() else "EPSG:4326")
            mem = QgsVectorLayer(uri, "nodi_outfall_manuali_swmm", "memory")
            pr = mem.dataProvider()
            pr.addAttributes([
                QgsField("tipo", QVariant.String),
                QgsField("node_id", QVariant.String),
                QgsField("quota_terr", QVariant.Double),
                QgsField("q_scorr", QVariant.Double),
                QgsField("max_depth", QVariant.Double),
                QgsField("fixed_stage", QVariant.Double),
                QgsField("gated", QVariant.String),
                QgsField("x", QVariant.Double),
                QgsField("y", QVariant.Double),
            ])
            mem.updateFields()

            def add_feat(tipo, node_id, qterr, qfond, depth, stage, gated, x, y):
                f = QgsFeature(mem.fields())
                f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(float(x), float(y))))
                f.setAttributes([
                    str(tipo), str(node_id),
                    float(qterr) if qterr is not None else None,
                    float(qfond) if qfond is not None else None,
                    float(depth) if depth is not None else None,
                    float(stage) if stage is not None else None,
                    str(gated or ""), float(x), float(y),
                ])
                pr.addFeature(f)

            table = getattr(self, "tbl_extra_nodes", None)
            if table is not None:
                for r in range(table.rowCount()):
                    node_id = self._table_text(table, r, 0)
                    if not node_id:
                        continue
                    qterr = _to_float(self._table_text(table, r, 1, "0").replace(",", "."), None)
                    qfond = _to_float(self._table_text(table, r, 2, "0").replace(",", "."), None)
                    depth = _to_float(self._table_text(table, r, 3, "1").replace(",", "."), None)
                    x = _to_float(self._table_text(table, r, 4, "").replace(",", "."), None)
                    y = _to_float(self._table_text(table, r, 5, "").replace(",", "."), None)
                    if None in (qterr, qfond, depth, x, y):
                        continue
                    add_feat("JUNCTION", node_id, qterr, qfond, depth, None, "", x, y)

            table = getattr(self, "tbl_extra_outfalls", None)
            if table is not None:
                for r in range(table.rowCount()):
                    node_id = self._table_text(table, r, 0)
                    if not node_id:
                        continue
                    invert = _to_float(self._table_text(table, r, 1, "0").replace(",", "."), None)
                    stage_raw = self._table_text(table, r, 2, "").replace(",", ".")
                    stage = _to_float(stage_raw, None) if stage_raw else None
                    gated = (self._table_text(table, r, 3, "NO") or "NO").upper()
                    x = _to_float(self._table_text(table, r, 4, "").replace(",", "."), None)
                    y = _to_float(self._table_text(table, r, 5, "").replace(",", "."), None)
                    if self._is_existing_outfall(r) and nodi and node_id in nodi:
                        n = nodi[node_id]
                        invert, x, y = n["quota_fondo"], n["x"], n["y"]
                    if None in (invert, x, y):
                        continue
                    add_feat("OUTFALL", node_id, invert, invert, 0.0, stage, gated, x, y)

            mem.updateExtents()
            if mem.featureCount() == 0:
                return None

            gpkg_path = os.path.join(outdir, "nodi_outfall_manuali_swmm.gpkg")
            try:
                if os.path.exists(gpkg_path):
                    os.remove(gpkg_path)
            except Exception:
                pass

            err = QgsVectorFileWriter.writeAsVectorFormat(mem, gpkg_path, "UTF-8", crs, "GPKG")
            # QGIS compatibility: in some versions err is a tuple, in others it is a code.
            if isinstance(err, tuple):
                err_code = err[0]
            else:
                err_code = err
            if err_code not in (0, QgsVectorFileWriter.NoError):
                self.log_msg(f"Warning: could not save the manual node and outfall layer. Code: {err_code}")
                return None

            # Remove any previous copies of the same layer from the legend, then load the updated one.
            try:
                for lyr in list(QgsProject.instance().mapLayers().values()):
                    try:
                        if lyr.name() == "nodi_outfall_manuali_swmm":
                            QgsProject.instance().removeMapLayer(lyr.id())
                    except Exception:
                        pass
            except Exception:
                pass

            out_layer = QgsVectorLayer(gpkg_path, "nodi_outfall_manuali_swmm", "ogr")
            if out_layer.isValid():
                self._add_result_layer(out_layer, "model:manual_nodes", *(simulation or (None,)))
                self.log_msg(f"Manual node and outfall layer saved and added to the map: {gpkg_path}")
                return out_layer
            else:
                self.log_msg(f"Manual node and outfall layer saved, but could not be added to the map: {gpkg_path}")
                return None
        except Exception as e:
            self.log_msg(f"Warning: could not save the manual node and outfall layer: {e}")
            return None


    def _write_layer_to_gpkg(self, layer, gpkg_path, layer_name, overwrite_file=False):
        """Write a layer to a GeoPackage while preserving compatibility across QGIS versions."""
        try:
            if hasattr(QgsVectorFileWriter, "SaveVectorOptions") and hasattr(QgsVectorFileWriter, "writeAsVectorFormatV2"):
                opts = QgsVectorFileWriter.SaveVectorOptions()
                opts.driverName = "GPKG"
                opts.layerName = layer_name
                if overwrite_file:
                    opts.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteFile
                else:
                    opts.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteLayer
                res = QgsVectorFileWriter.writeAsVectorFormatV2(layer, gpkg_path, QgsProject.instance().transformContext(), opts)
                err_code = res[0] if isinstance(res, tuple) else res
                return err_code in (0, QgsVectorFileWriter.NoError)
        except Exception:
            pass

        # Fallback for older QGIS versions: save the layer using the memory layer name.
        try:
            if overwrite_file and os.path.exists(gpkg_path):
                os.remove(gpkg_path)
            err = QgsVectorFileWriter.writeAsVectorFormat(layer, gpkg_path, "UTF-8", layer.crs(), "GPKG")
            err_code = err[0] if isinstance(err, tuple) else err
            return err_code in (0, QgsVectorFileWriter.NoError)
        except Exception:
            return False

    def _line_geometry_from_vertices(self, vertices):
        pts = []
        for v in vertices or []:
            try:
                if isinstance(v, QgsPointXY):
                    pts.append(QgsPointXY(v))
                elif hasattr(v, "x") and hasattr(v, "y"):
                    pts.append(QgsPointXY(float(v.x()), float(v.y())))
                elif isinstance(v, (list, tuple)) and len(v) >= 2:
                    pts.append(QgsPointXY(float(v[0]), float(v[1])))
            except Exception:
                pass
        if len(pts) < 2:
            return None
        return QgsGeometry.fromPolylineXY(pts)

    def _link_geometry_for_export(self, item, nodi):
        """Return the geometry of the added or converted link for the summary GeoPackage."""
        geom = self._line_geometry_from_vertices(item.get("vertices") or [])
        if geom is not None:
            return geom
        conduit = item.get("conduit") if isinstance(item.get("conduit"), dict) else None
        if conduit:
            geom = self._line_geometry_from_vertices(conduit.get("vertices") or [])
            if geom is not None:
                return geom
        fn = str(item.get("from_node", "") or "")
        tn = str(item.get("to_node", "") or "")
        if fn in nodi and tn in nodi:
            try:
                return QgsGeometry.fromPolylineXY([
                    QgsPointXY(float(nodi[fn]["x"]), float(nodi[fn]["y"])),
                    QgsPointXY(float(nodi[tn]["x"]), float(nodi[tn]["y"])),
                ])
            except Exception:
                return None
        return None

    def export_added_elements_to_gpkg(self, outdir, crs, nodi, storage_defs=None, orifice_defs=None, weir_defs=None, pump_defs=None, manual_conduits=None, simulation=None):
        """Create a summary GeoPackage with all elements added or converted downstream of the model generation step."""
        try:
            if not outdir:
                return None
            crs_auth = crs.authid() if crs and crs.isValid() else "EPSG:4326"
            point_layer = QgsVectorLayer(f"Point?crs={crs_auth}", "swmm_elementi_aggiunti_punti", "memory")
            line_layer = QgsVectorLayer(f"LineString?crs={crs_auth}", "swmm_elementi_aggiunti_links", "memory")
            ppr = point_layer.dataProvider()
            lpr = line_layer.dataProvider()
            common_point_fields = [
                QgsField("tipo", QVariant.String),
                QgsField("element_id", QVariant.String),
                QgsField("source", QVariant.String),
                QgsField("quota_terr", QVariant.Double),
                QgsField("q_scorr", QVariant.Double),
                QgsField("max_depth", QVariant.Double),
                QgsField("fixed_stage", QVariant.Double),
                QgsField("gated", QVariant.String),
                QgsField("curve", QVariant.String),
                QgsField("params", QVariant.String),
            ]
            common_line_fields = [
                QgsField("tipo", QVariant.String),
                QgsField("link_id", QVariant.String),
                QgsField("from_node", QVariant.String),
                QgsField("to_node", QVariant.String),
                QgsField("source", QVariant.String),
                QgsField("replace_id", QVariant.String),
                QgsField("shape", QVariant.String),
                QgsField("geom1", QVariant.Double),
                QgsField("geom2", QVariant.Double),
                QgsField("length_m", QVariant.Double),
                QgsField("offset", QVariant.Double),
                QgsField("coeff", QVariant.Double),
                QgsField("curve", QVariant.String),
                QgsField("params", QVariant.String),
            ]
            ppr.addAttributes(common_point_fields)
            lpr.addAttributes(common_line_fields)
            point_layer.updateFields()
            line_layer.updateFields()

            def _json_params(d):
                try:
                    slim = {}
                    for k, v in (d or {}).items():
                        if k in ("conduit", "vertices", "rules", "curve_points"):
                            continue
                        if isinstance(v, (str, int, float, bool)) or v is None:
                            slim[k] = v
                    return json.dumps(slim, ensure_ascii=False)[:254]
                except Exception:
                    return ""

            def add_point(tipo, element_id, x, y, source="manual", qterr=None, qscorr=None, depth=None, stage=None, gated="", curve="", params=""):
                try:
                    f = QgsFeature(point_layer.fields())
                    f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(float(x), float(y))))
                    f.setAttributes([
                        str(tipo), str(element_id), str(source or ""),
                        float(qterr) if qterr is not None else None,
                        float(qscorr) if qscorr is not None else None,
                        float(depth) if depth is not None else None,
                        float(stage) if stage is not None else None,
                        str(gated or ""), str(curve or ""), str(params or "")[:254],
                    ])
                    ppr.addFeature(f)
                except Exception:
                    pass

            def add_line(tipo, item, link_id=None, source=None, shape="", geom1=None, geom2=None, length=None, offset=None, coeff=None, curve=""):
                try:
                    link_id = str(link_id or item.get("cond_id") or item.get("link_id") or item.get("pump_id") or "")
                    if not link_id:
                        return
                    geom = self._link_geometry_for_export(item, nodi)
                    if geom is None or geom.isEmpty():
                        return
                    f = QgsFeature(line_layer.fields())
                    f.setGeometry(geom)
                    f.setAttributes([
                        str(tipo),
                        link_id,
                        str(item.get("from_node", "") or ""),
                        str(item.get("to_node", "") or ""),
                        str(source if source is not None else item.get("source", "") or ""),
                        str(item.get("replace_link", "") or ""),
                        str(shape or item.get("shape", "") or ""),
                        float(geom1 if geom1 is not None else item.get("geom1", item.get("height", 0.0)) or 0.0),
                        float(geom2 if geom2 is not None else item.get("geom2", item.get("width", 0.0)) or 0.0),
                        float(length if length is not None else item.get("length", geom.length()) or 0.0),
                        float(offset if offset is not None else item.get("offset", item.get("in_offset", 0.0)) or 0.0),
                        float(coeff if coeff is not None else item.get("coeff", 0.0) or 0.0),
                        str(curve or item.get("curve", "") or ""),
                        _json_params(item),
                    ])
                    lpr.addFeature(f)
                except Exception:
                    pass

            # Points added from the UI panels.
            table = getattr(self, "tbl_extra_nodes", None)
            if table is not None:
                for r in range(table.rowCount()):
                    node_id = self._table_text(table, r, 0)
                    if not node_id:
                        continue
                    qterr = _to_float(self._table_text(table, r, 1, "0").replace(",", "."), None)
                    qfond = _to_float(self._table_text(table, r, 2, "0").replace(",", "."), None)
                    depth = _to_float(self._table_text(table, r, 3, "1").replace(",", "."), None)
                    x = _to_float(self._table_text(table, r, 4, "").replace(",", "."), None)
                    y = _to_float(self._table_text(table, r, 5, "").replace(",", "."), None)
                    if None not in (x, y):
                        add_point("JUNCTION", node_id, x, y, "manual_panel", qterr, qfond, depth)

            table = getattr(self, "tbl_extra_outfalls", None)
            if table is not None:
                for r in range(table.rowCount()):
                    node_id = self._table_text(table, r, 0)
                    if not node_id:
                        continue
                    invert = _to_float(self._table_text(table, r, 1, "0").replace(",", "."), None)
                    stage_raw = self._table_text(table, r, 2, "").replace(",", ".")
                    stage = _to_float(stage_raw, None) if stage_raw else None
                    gated = (self._table_text(table, r, 3, "NO") or "NO").upper()
                    x = _to_float(self._table_text(table, r, 4, "").replace(",", "."), None)
                    y = _to_float(self._table_text(table, r, 5, "").replace(",", "."), None)
                    if self._is_existing_outfall(r) and nodi and node_id in nodi:
                        n = nodi[node_id]
                        invert, x, y = n["quota_fondo"], n["x"], n["y"]
                    if None not in (x, y):
                        add_point("OUTFALL", node_id, x, y, "transformed_node" if self._is_existing_outfall(r) else "manual_panel", invert, invert, 0.0, stage, gated)

            # Storage units: existing nodes converted.
            if isinstance(storage_defs, dict):
                storage_defs = [storage_defs]
            for storage_def in (storage_defs or []):
                sid = str(storage_def.get("node_id", ""))
                if sid in nodi:
                    n = nodi[sid]
                    add_point("STORAGE", sid, n.get("x"), n.get("y"), "transformed_node", n.get("quota_terr"), n.get("quota_fondo"), n.get("max_depth"), None, "", storage_def.get("curve_name", ""), _json_params(storage_def))

            # Link aggiunti o trasformati.
            for c in (manual_conduits or []):
                if c.get("manual"):
                    add_line("CONDUIT", c, link_id=c.get("cond_id"), source="manual_panel")
            for o in (orifice_defs or []):
                add_line("ORIFICE", o, link_id=o.get("link_id"), source=o.get("source", ""), shape=o.get("shape", ""), geom1=o.get("height"), geom2=o.get("width"), offset=o.get("offset"), coeff=o.get("coeff"))
            for w in (weir_defs or []):
                add_line("WEIR", w, link_id=w.get("link_id"), source=w.get("source", ""), shape=w.get("shape", ""), geom1=w.get("height"), geom2=w.get("width"), offset=w.get("offset"), coeff=w.get("coeff"))
            for pmp in (pump_defs or []):
                add_line("PUMP", pmp, link_id=pmp.get("pump_id"), source=pmp.get("source", ""), curve=pmp.get("curve"))

            point_layer.updateExtents()
            line_layer.updateExtents()
            if point_layer.featureCount() == 0 and line_layer.featureCount() == 0:
                return None

            gpkg_path = os.path.join(outdir, "elementi_aggiunti_swmm.gpkg")
            try:
                if os.path.exists(gpkg_path):
                    os.remove(gpkg_path)
            except Exception:
                pass

            ok_any = False
            if point_layer.featureCount() > 0:
                ok_any = self._write_layer_to_gpkg(point_layer, gpkg_path, "swmm_elementi_aggiunti_punti", overwrite_file=True) or ok_any
            if line_layer.featureCount() > 0:
                ok_any = self._write_layer_to_gpkg(line_layer, gpkg_path, "swmm_elementi_aggiunti_links", overwrite_file=not os.path.exists(gpkg_path)) or ok_any
            if not ok_any:
                self.log_msg('WARNING: failed to save the added elements GeoPackage.')
                return None

            # Reload the summary layers, if available.
            try:
                for lyr in list(QgsProject.instance().mapLayers().values()):
                    if lyr.name() in ("swmm_elementi_aggiunti_punti", "swmm_elementi_aggiunti_links"):
                        QgsProject.instance().removeMapLayer(lyr.id())
            except Exception:
                pass
            for layer_name in ("swmm_elementi_aggiunti_punti", "swmm_elementi_aggiunti_links"):
                try:
                    lyr = QgsVectorLayer(f"{gpkg_path}|layername={layer_name}", layer_name, "ogr")
                    if lyr.isValid():
                        self._add_result_layer(lyr, "model:" + layer_name, *(simulation or (None,)))
                except Exception:
                    pass
            self.log_msg(f"GeoPackage of added elements saved: {gpkg_path}")
            return gpkg_path
        except Exception as e:
            self.log_msg(f"Warning: could not save the GeoPackage of added elements: {e}")
            return None

    def get_manual_conduit_definitions(self, nodi):
        table = getattr(self, "tbl_extra_links", None)
        if table is None or table.rowCount() == 0:
            return []
        node_ids = set(nodi.keys())
        conduits = []
        seen = set()
        for r in range(table.rowCount()):
            link_id = self._table_text(table, r, 0)
            if not link_id:
                continue
            if link_id in seen:
                raise Exception(f"Duplicate manual conduit: {link_id}.")
            seen.add(link_id)
            from_node = self._table_text(table, r, 1)
            to_node = self._table_text(table, r, 2)
            if from_node not in node_ids or to_node not in node_ids:
                raise Exception(f"Manual conduit '{link_id}': upstream or downstream node is missing from the model.")
            shape = self._table_text(table, r, 3, "CIRCULAR").upper()
            geom1 = _to_float(self._table_text(table, r, 4, "0.300").replace(",", "."), None)
            geom2 = _to_float(self._table_text(table, r, 5, "0").replace(",", "."), None)
            rough = _to_float(self._table_text(table, r, 6, f"{self.spn_roughness.value():.5f}").replace(",", "."), None)
            inoff = _to_float(self._table_text(table, r, 7, "0").replace(",", "."), None)
            outoff = _to_float(self._table_text(table, r, 8, "0").replace(",", "."), None)
            length = _to_float(self._table_text(table, r, 9, "1").replace(",", "."), None)
            try:
                shape, geom1, geom2 = self._normalize_xsection_values(shape, geom1, geom2)
            except Exception as e:
                raise Exception(f"Manual conduit '{link_id}': {e}")
            if None in (rough, inoff, outoff, length) or rough <= 0 or length <= 0:
                raise Exception(f"Manual conduit '{link_id}': roughness and length must be positive numbers.")
            verts = []
            if r < len(self.manual_link_definitions):
                verts = list(self.manual_link_definitions[r].get("vertices") or [])
            if not verts:
                verts = [(nodi[from_node]["x"], nodi[from_node]["y"]), (nodi[to_node]["x"], nodi[to_node]["y"])]
            conduits.append({
                "cond_id": str(link_id),
                "from_node": str(from_node),
                "to_node": str(to_node),
                "length": max(float(length), 0.1),
                "diam_m": max(float(geom1), 0.05),
                "shape": shape,
                "geom1": float(geom1),
                "geom2": float(geom2),
                "geom3": 0.0,
                "geom4": 0.0,
                "roughness": float(rough),
                "z_monte": None,
                "z_valle": None,
                "in_offset": max(float(inoff), 0.0),
                "out_offset": max(float(outoff), 0.0),
                "slope": None,
                "vertices": verts,
                "manual": True,
            })
        return conduits


    def _normalize_xsection_values(self, shape, geom1, geom2=0.0, geom3=0.0, geom4=0.0):
        shape = (shape or "CIRCULAR").strip().upper()
        aliases = {
            "RECT": "RECT_CLOSED",
            "RECTANGULAR": "RECT_CLOSED",
            "RETTANGOLARE": "RECT_CLOSED",
            "OVOIDALE": "EGG",
            "OVOID": "EGG",
            "ARCO": "ARCH",
        }
        shape = aliases.get(shape, shape)
        allowed = {"CIRCULAR", "RECT_CLOSED", "EGG", "ARCH"}
        if shape not in allowed:
            raise Exception(f"Unsupported shape '{shape}'. Use CIRCULAR, RECT_CLOSED, EGG or ARCH.")
        geom1 = _to_float(str(geom1).replace(",", "."), None)
        geom2 = _to_float(str(geom2).replace(",", "."), 0.0)
        geom3 = _to_float(str(geom3).replace(",", "."), 0.0)
        geom4 = _to_float(str(geom4).replace(",", "."), 0.0)
        if geom1 is None or geom1 <= 0:
            raise Exception("Geom1 must be numeric and greater than zero.")
        if shape == "RECT_CLOSED":
            if geom2 is None or geom2 <= 0:
                raise Exception("For RECT_CLOSED, Geom2/width must also be greater than zero.")
        else:
            geom2 = 0.0
        return shape, float(geom1), float(geom2 or 0.0)

    def add_conduit_shape_override_row(self, cond_id="", shape=None, geom1=None, geom2=None):
        table = getattr(self, "tbl_conduit_shape_overrides", None)
        if table is None:
            return
        row = table.rowCount()
        table.insertRow(row)
        if shape is None or geom1 is None:
            shape, geom1, geom2 = self._current_extra_link_shape_values()
        table.setItem(row, 0, QTableWidgetItem(str(cond_id or "")))
        cmb = QComboBox()
        cmb.addItems(["CIRCULAR", "RECT_CLOSED", "EGG", "ARCH"])
        idx = cmb.findText(str(shape).upper())
        if idx >= 0:
            cmb.setCurrentIndex(idx)
        table.setCellWidget(row, 1, cmb)
        table.setItem(row, 2, QTableWidgetItem(f"{float(geom1):.3f}"))
        table.setItem(row, 3, QTableWidgetItem(f"{float(geom2 or 0.0):.3f}"))

    def _conduit_id_from_feature(self, f):
        try:
            cid = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
            return str(cid) if cid not in (None, "") else f"COND_{f.id()}"
        except Exception:
            return f"COND_{f.id()}"

    def add_selected_conduit_shape_overrides(self):
        try:
            cond_layer = self.get_layer(self.cmb_condotte) if hasattr(self, "cmb_condotte") else None
            if cond_layer is None:
                raise Exception('Select the SWMM input conduit layer.')
            selected = list(cond_layer.selectedFeatures())
            if not selected:
                raise Exception('Select one or more conduits in the QGIS conduit layer.')
            shape, geom1, geom2 = self._current_extra_link_shape_values()
            existing = set()
            table = getattr(self, "tbl_conduit_shape_overrides", None)
            for r in range(table.rowCount()):
                existing.add(self._table_text(table, r, 0))
            added = 0
            for f in selected:
                cid = self._conduit_id_from_feature(f)
                if cid in existing:
                    continue
                self.add_conduit_shape_override_row(cid, shape, geom1, geom2)
                added += 1
            self.log_msg(f"Conduit shape edits added from selection: {added}.")
        except Exception as e:
            QMessageBox.warning(self, 'Conduit shape edit', str(e))

    def get_conduit_shape_overrides(self, conduits):
        table = getattr(self, "tbl_conduit_shape_overrides", None)
        if table is None or table.rowCount() == 0:
            return {}
        conduit_ids = {str(c.get("cond_id")) for c in conduits}
        overrides = {}
        for r in range(table.rowCount()):
            cid = self._table_text(table, r, 0)
            if not cid:
                continue
            if cid not in conduit_ids:
                raise Exception(f"Conduit shape override row {r+1}: conduit '{cid}' is missing from the model.")
            if cid in overrides:
                raise Exception(f"Duplicate conduit shape override for '{cid}'.")
            shape = self._table_text(table, r, 1, "CIRCULAR").upper()
            geom1 = _to_float(self._table_text(table, r, 2, "0.300").replace(",", "."), None)
            geom2 = _to_float(self._table_text(table, r, 3, "0").replace(",", "."), None)
            try:
                shape, geom1, geom2 = self._normalize_xsection_values(shape, geom1, geom2)
            except Exception as e:
                raise Exception(f"Conduit shape override for '{cid}': {e}")
            overrides[cid] = {"shape": shape, "geom1": geom1, "geom2": geom2, "geom3": 0.0, "geom4": 0.0}
        return overrides

    def apply_conduit_shape_overrides(self, conduits):
        overrides = self.get_conduit_shape_overrides(conduits)
        if not overrides:
            return 0
        for c in conduits:
            cid = str(c.get("cond_id"))
            if cid in overrides:
                c.update(overrides[cid])
                c["diam_m"] = float(overrides[cid]["geom1"])
        return len(overrides)

    def add_storage_curve_row(self, depth=None, area=None):
        table = getattr(self, "tbl_storage_curve", None)
        if table is None:
            return
        row = table.rowCount()
        table.insertRow(row)
        table.setItem(row, 0, QTableWidgetItem("" if depth is None else f"{float(depth):.3f}"))
        table.setItem(row, 1, QTableWidgetItem("" if area is None else f"{float(area):.3f}"))

    def remove_storage_curve_row(self):
        table = getattr(self, "tbl_storage_curve", None)
        if table is None:
            return
        rows = sorted({idx.row() for idx in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            table.removeRow(row)

    def _read_storage_curve_points(self, require_complete=True):
        curve = []
        table = getattr(self, "tbl_storage_curve", None)
        if table is None:
            return curve
        for row in range(table.rowCount()):
            depth_item = table.item(row, 0)
            area_item = table.item(row, 1)
            depth_raw = depth_item.text().strip().replace(",", ".") if depth_item else ""
            area_raw = area_item.text().strip().replace(",", ".") if area_item else ""
            if not depth_raw and not area_raw:
                continue
            depth = _to_float(depth_raw, None)
            area = _to_float(area_raw, None)
            if depth is None or area is None:
                if require_complete:
                    raise Exception(f"Invalid storage curve at row {row + 1}: enter numeric Depth and Area values.")
                continue
            if depth < 0:
                raise Exception(f"Invalid storage curve at row {row + 1}: Depth must be non-negative.")
            if area < 0:
                raise Exception(f"Invalid storage curve at row {row + 1}: Area must be non-negative.")
            curve.append((float(depth), float(area)))
        curve.sort(key=lambda p: p[0])
        return curve

    def show_storage_curve_preview(self):
        try:
            curve = self._read_storage_curve_points(require_complete=True)
            if len(curve) < 2:
                QMessageBox.warning(self, 'Storage chart', 'Enter at least two Depth/Area points to preview the curve.')
                return
            # For display only, swap the axes: the table and INP file remain
            # in the correct SWMM Depth/Area format, while the chart displays
            # Area on the x-axis and Depth on the y-axis for a more natural
            # storage section/volume interpretation.
            plot_curve = [(area, depth) for depth, area in curve]
            dlg = CurvePreviewDialog(self, "Storage curve - Area / Depth", "Area [m²]", "Depth [m]", plot_curve)
            dlg.exec_()
        except Exception as e:
            QMessageBox.warning(self, 'Storage chart', str(e))

    def _validated_storage_draft(self):
        storage_node = self.txt_storage_node.text().strip() if hasattr(self, "txt_storage_node") else ""
        if not storage_node:
            raise Exception('Enter the node ID for the storage.')
        curve = self._read_storage_curve_points(require_complete=True)
        if len(curve) < 2:
            raise Exception('The storage curve must contain at least two Depth/Area points.')
        curve.sort(key=lambda p: p[0])
        for i in range(1, len(curve)):
            if curve[i][0] <= curve[i - 1][0]:
                raise Exception('The storage curve must have increasing, non-duplicated Depth values.')
        if max(area for _depth, area in curve) <= 0:
            raise Exception('The storage curve must contain at least one Area value greater than zero.')
        return {
            "node_id": storage_node,
            "curve_name": f"STOR_{re.sub(r'[^A-Za-z0-9_]', '_', storage_node)}",
            "curve": curve,
        }

    def _refresh_storage_definitions_table(self):
        table = getattr(self, "tbl_storage_definitions", None)
        if table is None:
            return
        table.setRowCount(len(self.storage_definitions))
        for row, definition in enumerate(self.storage_definitions):
            curve = list(definition.get("curve") or [])
            values = [
                definition.get("node_id", ""),
                definition.get("curve_name", ""),
                len(curve),
                max((area for _depth, area in curve), default=0.0),
            ]
            for col, value in enumerate(values):
                text = f"{float(value):.3f}" if col == 3 else str(value)
                table.setItem(row, col, QTableWidgetItem(text))

    def clear_storage_editor(self):
        self.storage_edit_index = None
        if hasattr(self, "txt_storage_node"):
            self.txt_storage_node.clear()
        table = getattr(self, "tbl_storage_curve", None)
        if table is not None:
            table.setRowCount(0)

    def save_storage_definition(self):
        try:
            definition = self._validated_storage_draft()
            duplicate = next((i for i, item in enumerate(self.storage_definitions)
                              if str(item.get("node_id")) == definition["node_id"]), None)
            index = self.storage_edit_index if self.storage_edit_index is not None else duplicate
            if index is not None and 0 <= index < len(self.storage_definitions):
                self.storage_definitions[index] = definition
            else:
                self.storage_definitions.append(definition)
            self.storage_edit_index = None
            self._refresh_storage_definitions_table()
            self._refresh_additional_previews()
            self.log_msg(
                "Storage {} saved with {} curve points.".format(
                    definition["node_id"], len(definition["curve"])))
            self.clear_storage_editor()
        except Exception as error:
            QMessageBox.critical(self, 'Storage', str(error))

    def load_selected_storage_definition(self):
        table = getattr(self, "tbl_storage_definitions", None)
        row = table.currentRow() if table is not None else -1
        if row < 0 or row >= len(self.storage_definitions):
            QMessageBox.warning(self, 'Storage', 'Select a storage node to edit.')
            return
        definition = self.storage_definitions[row]
        self.storage_edit_index = row
        self.txt_storage_node.setText(str(definition.get("node_id", "")))
        self.tbl_storage_curve.setRowCount(0)
        for depth, area in definition.get("curve", ()):
            self.add_storage_curve_row(depth, area)

    def remove_selected_storage_definition(self):
        table = getattr(self, "tbl_storage_definitions", None)
        if table is None:
            return
        rows = sorted({index.row() for index in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            if 0 <= row < len(self.storage_definitions):
                self.storage_definitions.pop(row)
        self.storage_edit_index = None
        self._refresh_storage_definitions_table()
        self._refresh_additional_previews()

    def get_storage_definitions(self, nodi, outfall_node):
        definitions = [dict(item) for item in self.storage_definitions]
        # Backward compatibility: an unsaved editor value is accepted exactly
        # like the single-storage field used by previous plugin versions.
        draft_node = self.txt_storage_node.text().strip() if hasattr(self, "txt_storage_node") else ""
        if draft_node:
            draft = self._validated_storage_draft()
            match = next((i for i, item in enumerate(definitions)
                          if str(item.get("node_id")) == draft_node), None)
            if match is None:
                definitions.append(draft)
            else:
                definitions[match] = draft
        outfall_set = set(outfall_node) if isinstance(outfall_node, (set, list, tuple)) else {str(outfall_node)}
        seen = set()
        curve_names = set()
        for definition in definitions:
            storage_node = str(definition["node_id"])
            if storage_node in seen:
                raise Exception(f"Storage node duplicated: '{storage_node}'.")
            seen.add(storage_node)
            curve_name = str(definition["curve_name"])
            if curve_name in curve_names:
                raise Exception(
                    f"Storage curve name duplicated: '{curve_name}'. "
                    "Use storage node IDs that remain distinct after replacing special characters."
                )
            curve_names.add(curve_name)
            if storage_node in outfall_set:
                raise Exception(f"Storage node '{storage_node}' cannot also be an outfall.")
            if storage_node not in nodi:
                raise Exception(
                    f"Storage node '{storage_node}' is missing from the internal nodes read from the node layer. "
                    "Check the node ID or the catchment boundary."
                )
        return definitions

    def get_storage_definition(self, nodi, outfall_node):
        """Compatibility wrapper retained for callers expecting one storage."""
        definitions = self.get_storage_definitions(nodi, outfall_node)
        return definitions[0] if definitions else None

    def get_orifice_definition(self, conduits):
        orifice_id = ""
        if hasattr(self, "txt_orifice_link"):
            orifice_id = self.txt_orifice_link.text().strip()

        rules_text = ""
        if hasattr(self, "txt_control_rules"):
            rules_text = self.txt_control_rules.toPlainText().strip()

        if not orifice_id:
            if rules_text:
                raise Exception('You entered control rules, but did not specify the conduit to convert into an orifice.')
            return None

        conduit_by_id = {str(c.get("cond_id")): c for c in conduits}
        if orifice_id not in conduit_by_id:
            raise Exception(
                f"Conduit or orifice '{orifice_id}' is missing from the conduits read from the model. "
                "Check the conduit ID."
            )

        shape = self.cmb_orifice_shape.currentText().strip() if hasattr(self, "cmb_orifice_shape") else "CIRCULAR"
        orifice_type = self.cmb_orifice_type.currentText().strip() if hasattr(self, "cmb_orifice_type") else "SIDE"
        height = float(self.spn_orifice_height.value()) if hasattr(self, "spn_orifice_height") else 0.3
        width = float(self.spn_orifice_width.value()) if hasattr(self, "spn_orifice_width") else height
        coeff = float(self.spn_orifice_coeff.value()) if hasattr(self, "spn_orifice_coeff") else 0.65

        if shape == "CIRCULAR":
            width = 0.0
        if height <= 0 or (shape != "CIRCULAR" and width <= 0):
            raise Exception('Orifice dimensions must be greater than zero.')
        if coeff <= 0:
            raise Exception('The orifice discharge coefficient must be greater than zero.')

        rules_lines = []
        if rules_text:
            rules_lines = [line.rstrip() for line in rules_text.splitlines()]
            if not any(line.strip().upper().startswith("RULE ") for line in rules_lines):
                raise Exception("Control rules must contain at least one 'RULE rule_name' line.")

        return {
            "link_id": orifice_id,
            "conduit": conduit_by_id[orifice_id],
            "type": orifice_type,
            "shape": shape,
            "height": height,
            "width": width,
            "coeff": coeff,
            "rules": rules_lines,
        }


    def _line_vertices_from_feature(self, f):
        try:
            geom = f.geometry()
            line = self.first_polyline(geom) if geom and not geom.isEmpty() else []
            return [(QgsPointXY(p).x(), QgsPointXY(p).y()) for p in line] if line else []
        except Exception:
            return []

    def _current_orifice_template(self):
        shape = self.cmb_orifice_shape.currentText().strip() if hasattr(self, "cmb_orifice_shape") else "CIRCULAR"
        orifice_type = self.cmb_orifice_type.currentText().strip() if hasattr(self, "cmb_orifice_type") else "SIDE"
        height = float(self.spn_orifice_height.value()) if hasattr(self, "spn_orifice_height") else 0.3
        width = float(self.spn_orifice_width.value()) if hasattr(self, "spn_orifice_width") else height
        coeff = float(self.spn_orifice_coeff.value()) if hasattr(self, "spn_orifice_coeff") else 0.65
        offset = float(self.spn_orifice_offset.value()) if hasattr(self, "spn_orifice_offset") else 0.0
        qmax_lps = float(self.spn_orifice_qmax.value()) if hasattr(self, "spn_orifice_qmax") else 0.0
        if qmax_lps > 0:
            shape = "CIRCULAR"
            width = 0.0
        if shape == "CIRCULAR":
            width = 0.0
        if height <= 0 or (shape != "CIRCULAR" and width <= 0):
            raise Exception('Orifice dimensions must be greater than zero.')
        if coeff <= 0:
            raise Exception('The orifice discharge coefficient must be greater than zero.')
        if offset < 0:
            raise Exception('The orifice inlet offset cannot be negative.')
        return {
            "type": orifice_type, "shape": shape, "height": height, "width": width,
            "coeff": coeff, "offset": offset, "qmax_lps": qmax_lps,
        }

    def _refresh_orifice_table(self):
        table = getattr(self, "tbl_orifices", None)
        if table is None:
            return
        table.setRowCount(len(self.orifice_definitions))
        cols = [
            "link_id", "from_node", "to_node", "type", "shape", "offset", "height", "width", "source",
            "qmax_lps", "coeff"
        ]
        for r, item in enumerate(self.orifice_definitions):
            for c, key in enumerate(cols):
                v = item.get(key, "")
                if key in ("offset", "height", "width", "qmax_lps", "coeff"):
                    v = f"{float(v):.3f}"
                table.setItem(r, c, QTableWidgetItem(str(v)))

    def _add_orifice_definition(self, item):
        link_id = str(item["link_id"])
        if any(str(o.get("link_id")) == link_id for o in self.orifice_definitions):
            raise Exception(f"An orifice already uses ID '{link_id}'.")
        if any(str(p.get("pump_id")) == link_id for p in self.pump_definitions):
            raise Exception(f"A pump already uses ID '{link_id}'.")
        if any(str(w.get("link_id")) == link_id for w in self.weir_definitions):
            raise Exception(f"A weir already uses ID '{link_id}'.")
        self.orifice_definitions.append(item)
        self._refresh_orifice_table()
        self._refresh_additional_previews()
        self.log_msg(f"Orifice added: {link_id} ({item['from_node']} -> {item['to_node']}).")

    def add_orifice_from_conduit(self):
        try:
            link_id = self.txt_orifice_link.text().strip() if hasattr(self, "txt_orifice_link") else ""
            if not link_id:
                raise Exception('Enter the ID of the conduit to convert into an orifice.')
            cond_layer = self.get_layer(self.cmb_condotte)
            if cond_layer is None:
                raise Exception('Select the SWMM input conduit layer.')
            template = self._current_orifice_template()
            for f in cond_layer.getFeatures():
                cond_id = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
                if cond_id is None:
                    cond_id = f"COND_{f.id()}"
                if str(cond_id) != link_id:
                    continue
                from_node = self.attr(f, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"])
                to_node = self.attr(f, ["id_valle", "ID_VALLE", "to_node", "TO_NODE", "A", "nodo_valle", "to"])
                if from_node is None or to_node is None:
                    raise Exception('The selected conduit does not contain recognizable upstream/downstream node fields.')
                d = dict(template)
                d.update({"link_id": link_id, "from_node": str(from_node), "to_node": str(to_node), "source": "conduit", "replace_link": link_id, "vertices": self._line_vertices_from_feature(f)})
                self._add_orifice_definition(d)
                return
            raise Exception(f"Conduit '{link_id}' was not found in the conduit layer.")
        except Exception as e:
            QMessageBox.critical(self, 'Orifice', str(e))

    def start_draw_orifice_link(self):
        try:
            node_layer = self.get_layer(self.cmb_nodi)
            if node_layer is None:
                raise Exception('Select the SWMM input node layer before drawing the orifice.')
            if getattr(self, "regulator_draw_tool", None):
                try:
                    self.regulator_draw_tool.clear_drawing()
                except Exception:
                    pass
            snap_tol = float(self.spn_snap_tolerance.value()) if hasattr(self, "spn_snap_tolerance") else 2.0
            self.regulator_draw_tool = PumpLinkDrawTool(self.canvas, node_layer, self.on_orifice_link_drawn, self.log_msg, snap_tol, 'orifice', self._extra_node_snap_items)
            self.canvas.setMapTool(self.regulator_draw_tool)
            self.log_msg('Orifice tool active: click the upstream node, any intermediate vertices, and finally the downstream node.')
        except Exception as e:
            QMessageBox.critical(self, 'Orifice', str(e))

    def on_orifice_link_drawn(self, nodes, vertices_layer=None):
        try:
            if len(nodes) != 2:
                return
            vertices_layer = vertices_layer or [nodes[0]["point_layer"], nodes[1]["point_layer"]]
            template = self._current_orifice_template()
            idx = len(self.orifice_definitions) + 1
            existing = {str(o.get("link_id")) for o in self.orifice_definitions}
            link_id = f"ORIFICE_{idx}"
            while link_id in existing:
                idx += 1
                link_id = f"ORIFICE_{idx}"
            d = dict(template)
            d.update({"link_id": link_id, "from_node": nodes[0]["node_id"], "to_node": nodes[1]["node_id"], "source": "drawn", "replace_link": "", "vertices": [(pt.x(), pt.y()) for pt in vertices_layer]})
            self._add_orifice_definition(d)
            try:
                self.canvas.unsetMapTool(self.regulator_draw_tool)
            except Exception:
                pass
            self.regulator_draw_tool = None
        except Exception as e:
            QMessageBox.critical(self, 'Orifice', str(e))

    def remove_selected_orifice(self):
        table = getattr(self, "tbl_orifices", None)
        if table is None:
            return
        rows = sorted({idx.row() for idx in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            if 0 <= row < len(self.orifice_definitions):
                self.orifice_definitions.pop(row)
        self._refresh_orifice_table()
        self._refresh_additional_previews()

    def _current_weir_template(self):
        weir_type = self.cmb_weir_type.currentText().strip() if hasattr(self, "cmb_weir_type") else "TRANSVERSE"
        shape = self.cmb_weir_shape.currentText().strip() if hasattr(self, "cmb_weir_shape") else "RECT_OPEN"
        height = float(self.spn_weir_height.value()) if hasattr(self, "spn_weir_height") else 0.3
        width = float(self.spn_weir_width.value()) if hasattr(self, "spn_weir_width") else 1.0
        coeff = float(self.spn_weir_coeff.value()) if hasattr(self, "spn_weir_coeff") else 1.7
        endcon = float(self.spn_weir_endcon.value()) if hasattr(self, "spn_weir_endcon") else 0.0
        offset = float(self.spn_weir_offset.value()) if hasattr(self, "spn_weir_offset") else 0.0
        if height < 0 or width <= 0 or coeff <= 0:
            raise Exception("The weir dimensions and discharge coefficient must be valid.")
        if offset < 0:
            raise Exception('The weir inlet offset / crest height cannot be negative.')
        return {"type": weir_type, "shape": shape, "height": height, "width": width, "coeff": coeff, "endcon": endcon, "offset": offset}

    def _refresh_weir_table(self):
        table = getattr(self, "tbl_weirs", None)
        if table is None:
            return
        table.setRowCount(len(self.weir_definitions))
        # Must match the 9 headers of tbl_weirs. Weirs have no QMAX_LPS
        # calibration (that is an orifice feature), so the orifice column
        # list must not be reused here: float("") raised for every weir.
        cols = ["link_id", "from_node", "to_node", "type", "shape", "offset", "height", "width", "source"]
        for r, item in enumerate(self.weir_definitions):
            for c, key in enumerate(cols):
                v = item.get(key, "")
                if key in ("offset", "height", "width"):
                    try:
                        v = f"{float(v):.3f}"
                    except (TypeError, ValueError):
                        v = ""
                table.setItem(r, c, QTableWidgetItem(str(v)))

    def _add_weir_definition(self, item):
        link_id = str(item["link_id"])
        if any(str(w.get("link_id")) == link_id for w in self.weir_definitions):
            raise Exception(f"A weir already uses ID '{link_id}'.")
        if any(str(o.get("link_id")) == link_id for o in self.orifice_definitions):
            raise Exception(f"An orifice already uses ID '{link_id}'.")
        if any(str(p.get("pump_id")) == link_id for p in self.pump_definitions):
            raise Exception(f"A pump already uses ID '{link_id}'.")
        self.weir_definitions.append(item)
        self._refresh_weir_table()
        self._refresh_additional_previews()
        self.log_msg(f"Weir added: {link_id} ({item['from_node']} -> {item['to_node']}).")

    def add_weir_from_conduit(self):
        try:
            link_id = self.txt_weir_link.text().strip() if hasattr(self, "txt_weir_link") else ""
            if not link_id:
                raise Exception('Enter the ID of the conduit to convert into a weir.')
            cond_layer = self.get_layer(self.cmb_condotte)
            if cond_layer is None:
                raise Exception('Select the SWMM input conduit layer.')
            template = self._current_weir_template()
            for f in cond_layer.getFeatures():
                cond_id = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
                if cond_id is None:
                    cond_id = f"COND_{f.id()}"
                if str(cond_id) != link_id:
                    continue
                from_node = self.attr(f, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"])
                to_node = self.attr(f, ["id_valle", "ID_VALLE", "to_node", "TO_NODE", "A", "nodo_valle", "to"])
                if from_node is None or to_node is None:
                    raise Exception('The selected conduit does not contain recognizable upstream/downstream node fields.')
                d = dict(template)
                d.update({"link_id": link_id, "from_node": str(from_node), "to_node": str(to_node), "source": "conduit", "replace_link": link_id, "vertices": self._line_vertices_from_feature(f)})
                self._add_weir_definition(d)
                return
            raise Exception(f"Conduit '{link_id}' was not found in the conduit layer.")
        except Exception as e:
            QMessageBox.critical(self, "Weir", str(e))

    def start_draw_weir_link(self):
        try:
            node_layer = self.get_layer(self.cmb_nodi)
            if node_layer is None:
                raise Exception('Select the SWMM input node layer before drawing the weir.')
            if getattr(self, "regulator_draw_tool", None):
                try:
                    self.regulator_draw_tool.clear_drawing()
                except Exception:
                    pass
            snap_tol = float(self.spn_snap_tolerance.value()) if hasattr(self, "spn_snap_tolerance") else 2.0
            self.regulator_draw_tool = PumpLinkDrawTool(self.canvas, node_layer, self.on_weir_link_drawn, self.log_msg, snap_tol, "weir", self._extra_node_snap_items)
            self.canvas.setMapTool(self.regulator_draw_tool)
            self.log_msg('Weir tool active: click the upstream node, any intermediate vertices, and finally the downstream node.')
        except Exception as e:
            QMessageBox.critical(self, "Weir", str(e))

    def on_weir_link_drawn(self, nodes, vertices_layer=None):
        try:
            if len(nodes) != 2:
                return
            vertices_layer = vertices_layer or [nodes[0]["point_layer"], nodes[1]["point_layer"]]
            template = self._current_weir_template()
            idx = len(self.weir_definitions) + 1
            existing = {str(w.get("link_id")) for w in self.weir_definitions}
            link_id = f"WEIR_{idx}"
            while link_id in existing:
                idx += 1
                link_id = f"WEIR_{idx}"
            d = dict(template)
            d.update({"link_id": link_id, "from_node": nodes[0]["node_id"], "to_node": nodes[1]["node_id"], "source": "drawn", "replace_link": "", "vertices": [(pt.x(), pt.y()) for pt in vertices_layer]})
            self._add_weir_definition(d)
            try:
                self.canvas.unsetMapTool(self.regulator_draw_tool)
            except Exception:
                pass
            self.regulator_draw_tool = None
        except Exception as e:
            QMessageBox.critical(self, "Weir", str(e))

    def remove_selected_weir(self):
        table = getattr(self, "tbl_weirs", None)
        if table is None:
            return
        rows = sorted({idx.row() for idx in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            if 0 <= row < len(self.weir_definitions):
                self.weir_definitions.pop(row)
        self._refresh_weir_table()
        self._refresh_additional_previews()

    def _sync_orifice_table_into_definitions(self):
        """Synchronize edits made directly in the orifice table.

        This ensures that Inlet offset, as well as type, shape and dimensions,
        are not only valid when the "Add orifice" button is pressed. If the user
        edits the table row before generating the model, the current value is
        actually written to [ORIFICES].
        """
        table = getattr(self, "tbl_orifices", None)
        if table is None:
            return
        cols = ["link_id", "from_node", "to_node", "type", "shape", "offset", "height", "width", "source"]
        n = min(table.rowCount(), len(self.orifice_definitions))
        for r in range(n):
            item = self.orifice_definitions[r]
            for c, key in enumerate(cols):
                cell = table.item(r, c)
                if cell is None:
                    continue
                txt = cell.text().strip()
                if key in ("offset", "height", "width"):
                    if txt != "":
                        try:
                            item[key] = float(txt.replace(",", "."))
                        except Exception:
                            raise Exception(f"Non-numeric value in the orifice table, row {r + 1}, column {key}.")
                elif key in ("type", "shape") and txt:
                    item[key] = txt.upper()
                elif key in ("link_id", "from_node", "to_node", "source") and txt:
                    item[key] = txt

    def _update_existing_orifice_from_current_fields(self):
        """Update an existing orifice when the user changes the fields above.

        Typical case: the user inserts conduit C_12 and then changes the Inlet
        offset without pressing "Add orifice" again. Before generation, the
        plugin must use the current value.
        """
        link_id = self.txt_orifice_link.text().strip() if hasattr(self, "txt_orifice_link") else ""
        if not link_id:
            return
        try:
            template = self._current_orifice_template()
        except Exception:
            return
        for item in self.orifice_definitions:
            if str(item.get("link_id")) == link_id or str(item.get("replace_link")) == link_id:
                item.update(template)

    def get_orifice_definitions(self, conduits, nodi):
        self._sync_orifice_table_into_definitions()
        for item in self.orifice_definitions:
            qmax_lps = float(item.get("qmax_lps", 0.0) or 0.0)
            if qmax_lps > 0:
                item["shape"] = "CIRCULAR"
                item["width"] = 0.0
        self._refresh_orifice_table()
        rules_text = self.txt_control_rules.toPlainText().strip() if hasattr(self, "txt_control_rules") else ""
        node_ids = set(nodi.keys())
        conduit_ids = {str(c.get("cond_id")) for c in conduits}
        validated = []
        for o in self.orifice_definitions:
            if o.get("replace_link") and str(o["replace_link"]) not in conduit_ids:
                raise Exception(f"Conduit '{o['replace_link']}' to be replaced by an orifice is missing from the model.")
            if str(o.get("from_node")) not in node_ids or str(o.get("to_node")) not in node_ids:
                raise Exception(f"Orifice '{o.get('link_id')}' connects nodes that are missing from the model.")
            item = dict(o)
            item["rules"] = []
            validated.append(item)
        if rules_text:
            if not validated:
                raise Exception('You entered control rules, but did not add any orifice.')
            rules_lines = [line.rstrip() for line in rules_text.splitlines()]
            if not any(line.strip().upper().startswith("RULE ") for line in rules_lines):
                raise Exception("Orifice control rules must contain at least one 'RULE rule_name' line.")
            for item in validated:
                item["rules"] = rules_lines
        return validated

    def get_weir_definitions(self, conduits, nodi):
        rules_text = self.txt_weir_control_rules.toPlainText().strip() if hasattr(self, "txt_weir_control_rules") else ""
        node_ids = set(nodi.keys())
        conduit_ids = {str(c.get("cond_id")) for c in conduits}
        validated = []
        for w in self.weir_definitions:
            if w.get("replace_link") and str(w["replace_link"]) not in conduit_ids:
                raise Exception(f"Conduit '{w['replace_link']}' to be replaced by a weir is missing from the model.")
            if str(w.get("from_node")) not in node_ids or str(w.get("to_node")) not in node_ids:
                raise Exception(f"Weir '{w.get('link_id')}' connects nodes that are missing from the model.")
            item = dict(w)
            item["rules"] = []
            validated.append(item)
        if rules_text:
            if not validated:
                raise Exception('You entered weir control rules, but did not add any weir.')
            rules_lines = [line.rstrip() for line in rules_text.splitlines()]
            if not any(line.strip().upper().startswith("RULE ") for line in rules_lines):
                raise Exception("Weir control rules must contain at least one 'RULE rule_name' line.")
            for item in validated:
                item["rules"] = rules_lines
        return validated

    def _current_pump_template(self):
        curve_name = self.txt_pump_curve_name.text().strip() if hasattr(self, "txt_pump_curve_name") else "PUMP_CURVE"
        curve_name = curve_name or "PUMP_CURVE"
        curve_type = self.cmb_pump_curve_type.currentText().strip() if hasattr(self, "cmb_pump_curve_type") else "PUMP3"
        if curve_type not in ("PUMP1", "PUMP2", "PUMP3", "PUMP4"):
            curve_type = "PUMP3"
        startup = float(self.spn_pump_startup.value()) if hasattr(self, "spn_pump_startup") else 1.0
        shutoff = float(self.spn_pump_shutoff.value()) if hasattr(self, "spn_pump_shutoff") else 0.2
        if startup < shutoff:
            raise Exception("For pumps, the startup depth must be greater than or equal to the shutoff depth.")
        status = self.cmb_pump_status.currentText().strip() if hasattr(self, "cmb_pump_status") else "ON"
        curve, x_label, y_label = self._read_pump_curve_points(require_complete=True)
        if len(curve) < 2:
            raise Exception(f"The pump curve must contain at least two {x_label}/{y_label} points.")
        for i in range(1, len(curve)):
            if curve[i][0] <= curve[i - 1][0]:
                raise Exception(f"Pump curve {x_label} values must be strictly increasing.")
        return {
            "curve": curve_name,
            "curve_type": curve_type,
            "curve_points": list(curve),
            "startup": startup,
            "shutoff": shutoff,
            "status": status,
        }

    def _refresh_pump_table(self):
        table = getattr(self, "tbl_pumps", None)
        if table is None:
            return
        table.setRowCount(len(self.pump_definitions))
        cols = ["pump_id", "from_node", "to_node", "curve", "curve_type", "curve_points", "startup", "shutoff", "status", "source"]
        for r, p in enumerate(self.pump_definitions):
            for c, key in enumerate(cols):
                v = p.get(key, "")
                if key in ("startup", "shutoff"):
                    v = f"{float(v):.3f}"
                elif key == "curve_points":
                    v = len(v or [])
                table.setItem(r, c, QTableWidgetItem(str(v)))

    def _add_pump_definition(self, pump_def):
        pump_id = str(pump_def["pump_id"])
        if any(str(p.get("pump_id")) == pump_id for p in self.pump_definitions):
            raise Exception(f"A pump already uses ID '{pump_id}'.")
        self.pump_definitions.append(pump_def)
        self._refresh_pump_table()
        self._refresh_additional_previews()
        self.log_msg(f"Pump added: {pump_id} ({pump_def['from_node']} -> {pump_def['to_node']}).")

    def clear_pump_editor(self):
        self.pump_edit_index = None
        if hasattr(self, "txt_pump_link"):
            self.txt_pump_link.clear()
        if hasattr(self, "txt_pump_curve_name"):
            self.txt_pump_curve_name.setText(f"PUMP_CURVE_{len(self.pump_definitions) + 1}")
        if hasattr(self, "cmb_pump_curve_type"):
            self.cmb_pump_curve_type.setCurrentText("PUMP3")
        if hasattr(self, "cmb_pump_status"):
            self.cmb_pump_status.setCurrentText("ON")
        if hasattr(self, "spn_pump_startup"):
            self.spn_pump_startup.setValue(1.0)
        if hasattr(self, "spn_pump_shutoff"):
            self.spn_pump_shutoff.setValue(0.2)
        if hasattr(self, "tbl_pump_curve"):
            self.tbl_pump_curve.setRowCount(0)
        self.update_pump_curve_editor()

    def load_selected_pump_definition(self, *_args):
        table = getattr(self, "tbl_pumps", None)
        row = table.currentRow() if table is not None else -1
        if row < 0 or row >= len(self.pump_definitions):
            QMessageBox.warning(self, 'Pump', 'Select a pump to edit.')
            return
        pump = self.pump_definitions[row]
        self.pump_edit_index = row
        self.txt_pump_link.setText(str(pump.get("replace_link") or pump.get("pump_id") or ""))
        self.txt_pump_curve_name.setText(str(pump.get("curve") or "PUMP_CURVE"))
        self.cmb_pump_curve_type.setCurrentText(str(pump.get("curve_type") or "PUMP3"))
        self.cmb_pump_status.setCurrentText(str(pump.get("status") or "ON"))
        self.spn_pump_startup.setValue(float(pump.get("startup", 1.0)))
        self.spn_pump_shutoff.setValue(float(pump.get("shutoff", 0.2)))
        self.tbl_pump_curve.setRowCount(0)
        for x, y in pump.get("curve_points", ()):
            self.add_pump_curve_row(x, y)
        self.update_pump_curve_editor()

    def update_selected_pump_definition(self):
        try:
            index = self.pump_edit_index
            if index is None or index < 0 or index >= len(self.pump_definitions):
                raise Exception('Select and load a pump before updating it.')
            template = self._current_pump_template()
            pump = dict(self.pump_definitions[index])
            pump.update(template)
            self.pump_definitions[index] = pump
            self._refresh_pump_table()
            self.log_msg(
                f"Pump {pump['pump_id']} updated: curve {pump['curve']} "
                f"({len(pump['curve_points'])} points)."
            )
            self.clear_pump_editor()
        except Exception as error:
            QMessageBox.critical(self, 'Pump', str(error))

    def add_pump_from_conduit(self):
        try:
            pump_link = self.txt_pump_link.text().strip() if hasattr(self, "txt_pump_link") else ""
            if not pump_link:
                raise Exception('Enter the ID of the conduit to convert into a pump.')
            cond_layer = self.get_layer(self.cmb_condotte)
            if cond_layer is None:
                raise Exception('Select the SWMM input conduit layer.')
            template = self._current_pump_template()
            for f in cond_layer.getFeatures():
                cond_id = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
                if cond_id is None:
                    cond_id = f"COND_{f.id()}"
                if str(cond_id) != pump_link:
                    continue
                from_node = self.attr(f, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"])
                to_node = self.attr(f, ["id_valle", "ID_VALLE", "to_node", "TO_NODE", "A", "nodo_valle", "to"])
                if from_node is None or to_node is None:
                    raise Exception('The selected conduit does not contain recognizable upstream/downstream node fields.')
                geom = f.geometry()
                line = self.first_polyline(geom) if geom and not geom.isEmpty() else []
                vertices = [(QgsPointXY(p).x(), QgsPointXY(p).y()) for p in line] if line else []
                self._add_pump_definition({
                    "pump_id": pump_link,
                    "from_node": str(from_node),
                    "to_node": str(to_node),
                    "curve": template["curve"],
                    "curve_type": template["curve_type"],
                    "curve_points": list(template["curve_points"]),
                    "startup": template["startup"],
                    "shutoff": template["shutoff"],
                    "status": template["status"],
                    "source": "conduit",
                    "replace_link": pump_link,
                    "vertices": vertices,
                })
                return
            raise Exception(f"Conduit '{pump_link}' was not found in the conduit layer.")
        except Exception as e:
            QMessageBox.critical(self, 'Pump', str(e))

    def start_draw_pump_link(self):
        try:
            node_layer = self.get_layer(self.cmb_nodi)
            if node_layer is None:
                raise Exception('Select the SWMM input node layer before drawing the pump.')
            if self.pump_draw_tool:
                try:
                    self.pump_draw_tool.clear_drawing()
                except Exception:
                    pass
            snap_tol = float(self.spn_snap_tolerance.value()) if hasattr(self, "spn_snap_tolerance") else 2.0
            self.pump_draw_tool = PumpLinkDrawTool(
                self.canvas,
                node_layer,
                self.on_pump_link_drawn,
                self.log_msg,
                snap_tol,
                'pump',
                self._extra_node_snap_items,
            )
            self.canvas.setMapTool(self.pump_draw_tool)
            self.log_msg('Pump tool active: click the upstream node, any intermediate vertices, and finally the downstream node.')
        except Exception as e:
            QMessageBox.critical(self, 'Pump', str(e))

    def on_pump_link_drawn(self, nodes, vertices_layer=None):
        try:
            if len(nodes) != 2:
                return
            vertices_layer = vertices_layer or [nodes[0]["point_layer"], nodes[1]["point_layer"]]
            template = self._current_pump_template()
            idx = len(self.pump_definitions) + 1
            existing = {str(p.get("pump_id")) for p in self.pump_definitions}
            pump_id = f"PUMP_{idx}"
            while pump_id in existing:
                idx += 1
                pump_id = f"PUMP_{idx}"
            self._add_pump_definition({
                "pump_id": pump_id,
                "from_node": nodes[0]["node_id"],
                "to_node": nodes[1]["node_id"],
                "curve": template["curve"],
                "curve_type": template["curve_type"],
                "curve_points": list(template["curve_points"]),
                "startup": template["startup"],
                "shutoff": template["shutoff"],
                "status": template["status"],
                "source": "drawn",
                "replace_link": "",
                "vertices": [(pt.x(), pt.y()) for pt in vertices_layer],
            })
            try:
                self.canvas.unsetMapTool(self.pump_draw_tool)
            except Exception:
                pass
            self.pump_draw_tool = None
        except Exception as e:
            QMessageBox.critical(self, 'Pump', str(e))

    def remove_selected_pump(self):
        table = getattr(self, "tbl_pumps", None)
        if table is None:
            return
        rows = sorted({idx.row() for idx in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            if 0 <= row < len(self.pump_definitions):
                self.pump_definitions.pop(row)
        self.pump_edit_index = None
        self._refresh_pump_table()
        self._refresh_additional_previews()

    def pump_curve_active_columns(self):
        curve_type = self.cmb_pump_curve_type.currentText().strip() if hasattr(self, "cmb_pump_curve_type") else "PUMP3"
        if curve_type == "PUMP1":
            return 0, "Volume [m³]", "Flow [L/s]"
        if curve_type in ("PUMP2", "PUMP4"):
            return 1, "Depth [m]", "Flow [L/s]"
        return 2, "Head [m]", "Flow [L/s]"

    def update_pump_curve_editor(self):
        table = getattr(self, "tbl_pump_curve", None)
        if table is None:
            return
        x_col, x_label, y_label = self.pump_curve_active_columns()
        table.setHorizontalHeaderLabels(["Volume [m³]", "Depth [m]", "Head [m]", "Flow [L/s]"])
        curve_type = self.cmb_pump_curve_type.currentText().strip() if hasattr(self, "cmb_pump_curve_type") else "PUMP3"
        if hasattr(self, "lbl_pump_curve_note"):
            descriptions = {
                "PUMP1": "PUMP1: X = Volume, Y = Flow. Only Volume and Flow are editable.",
                "PUMP2": "PUMP2: X = Depth, Y = Flow. Only Depth and Flow are editable.",
                "PUMP3": "PUMP3: X = Head, Y = Flow. Only Head and Flow are editable.",
                "PUMP4": "PUMP4: X = Depth, Y = Flow. Only Depth and Flow are editable.",
            }
            self.lbl_pump_curve_note.setText(descriptions.get(curve_type, descriptions["PUMP3"]))
        for row in range(table.rowCount()):
            # If the user changes curve type, move the old X value into the new active X column if empty.
            active_item = table.item(row, x_col)
            if active_item is None or not active_item.text().strip():
                for old_col in (0, 1, 2):
                    old_item = table.item(row, old_col)
                    if old_col != x_col and old_item is not None and old_item.text().strip():
                        table.setItem(row, x_col, QTableWidgetItem(old_item.text().strip()))
                        break
            for col in range(4):
                item = table.item(row, col)
                if item is None:
                    item = QTableWidgetItem("")
                    table.setItem(row, col, item)
                if col in (x_col, 3):
                    item.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled | Qt.ItemIsEditable)
                else:
                    item.setText("")
                    item.setFlags(Qt.ItemIsSelectable)

    def add_pump_curve_row(self, x=None, y=None):
        table = getattr(self, "tbl_pump_curve", None)
        if table is None:
            return
        row = table.rowCount()
        table.insertRow(row)
        x_col, _x_label, _y_label = self.pump_curve_active_columns()
        for col in range(4):
            item = QTableWidgetItem("")
            table.setItem(row, col, item)
        table.item(row, x_col).setText("" if x is None else f"{float(x):.3f}")
        table.item(row, 3).setText("" if y is None else f"{float(y):.3f}")
        self.update_pump_curve_editor()

    def remove_pump_curve_row(self):
        table = getattr(self, "tbl_pump_curve", None)
        if table is None:
            return
        rows = sorted({idx.row() for idx in table.selectedIndexes()}, reverse=True)
        if not rows and table.currentRow() >= 0:
            rows = [table.currentRow()]
        for row in rows:
            table.removeRow(row)

    def _read_pump_curve_points(self, require_complete=True):
        curve = []
        table = getattr(self, "tbl_pump_curve", None)
        x_col, x_label, y_label = self.pump_curve_active_columns()
        if table is None:
            return curve, x_label, y_label
        for row in range(table.rowCount()):
            x_item = table.item(row, x_col)
            y_item = table.item(row, 3)
            x_raw = x_item.text().strip().replace(",", ".") if x_item else ""
            y_raw = y_item.text().strip().replace(",", ".") if y_item else ""
            if not x_raw and not y_raw:
                continue
            x = _to_float(x_raw, None)
            y = _to_float(y_raw, None)
            if x is None or y is None:
                if require_complete:
                    raise Exception(f"Invalid pump curve at row {row + 1}: enter numeric values only in {x_label} and {y_label}.")
                continue
            if x < 0:
                raise Exception(f"Invalid pump curve at row {row + 1}: {x_label} must be non-negative.")
            if y < 0:
                raise Exception(f"Invalid pump curve at row {row + 1}: {y_label} must be non-negative.")
            curve.append((float(x), float(y)))
        curve.sort(key=lambda p: p[0])
        return curve, x_label, y_label

    def show_pump_curve_preview(self):
        try:
            curve_type = self.cmb_pump_curve_type.currentText().strip() if hasattr(self, "cmb_pump_curve_type") else "PUMP3"
            curve, x_label, y_label = self._read_pump_curve_points(require_complete=True)
            if len(curve) < 2:
                QMessageBox.warning(self, 'Pump curve chart', f"Enter at least two {x_label}/{y_label} points to preview the curve.")
                return
            dlg = CurvePreviewDialog(self, f"Pump curve {curve_type} - {x_label} / {y_label}", x_label, y_label, curve)
            dlg.exec_()
        except Exception as e:
            QMessageBox.warning(self, 'Pump curve chart', str(e))

    def get_pump_definitions(self, conduits, nodi):
        if not self.pump_definitions:
            rules_text = self.txt_pump_control_rules.toPlainText().strip() if hasattr(self, "txt_pump_control_rules") else ""
            if rules_text:
                raise Exception('You entered pump control rules, but did not add any pump.')
            return []

        conduit_ids = {str(c.get("cond_id")) for c in conduits}
        node_ids = set(nodi.keys())
        pump_ids = set()
        curve_registry = {}
        validated = []
        for p in self.pump_definitions:
            pump_id = str(p.get("pump_id", "")).strip()
            if not pump_id:
                raise Exception('A pump does not have a valid Pump ID.')
            if pump_id in pump_ids:
                raise Exception(f"Pump ID duplicato: {pump_id}.")
            pump_ids.add(pump_id)
            if p.get("replace_link") and str(p["replace_link"]) not in conduit_ids:
                raise Exception(f"Conduit '{p['replace_link']}' to be replaced by a pump is missing from the model.")
            if str(p.get("from_node")) not in node_ids or str(p.get("to_node")) not in node_ids:
                raise Exception(f"Pump '{pump_id}' connects nodes that are missing from the model.")
            if float(p.get("startup", 0.0)) < float(p.get("shutoff", 0.0)):
                raise Exception(f"Pump '{pump_id}': startup depth is lower than shutoff depth.")
            if str(p.get("curve_type", "PUMP3")) not in ("PUMP1", "PUMP2", "PUMP3", "PUMP4"):
                p["curve_type"] = "PUMP3"
            item = dict(p)
            curve_type = str(item.get("curve_type", "PUMP3"))
            x_label = {
                "PUMP1": "Volume [m³]",
                "PUMP2": "Depth [m]",
                "PUMP3": "Head [m]",
                "PUMP4": "Depth [m]",
            }[curve_type]
            curve = list(item.get("curve_points") or [])
            # Compatibility with pump rows created by older plugin versions in
            # the same QGIS session: use the editor only when no local curve
            # has yet been stored on that pump.
            if not curve:
                curve, _editor_x_label, _y_label = self._read_pump_curve_points(require_complete=True)
            curve = sorted((float(x), float(y)) for x, y in curve)
            if len(curve) < 2:
                raise Exception(
                    f"Pump '{pump_id}': the curve must contain at least two {x_label}/Flow [L/s] points."
                )
            for x, y in curve:
                if x < 0 or y < 0:
                    raise Exception(f"Pump '{pump_id}': curve values must be non-negative.")
            for i in range(1, len(curve)):
                if curve[i][0] <= curve[i - 1][0]:
                    raise Exception(
                        f"Pump '{pump_id}': curve {x_label} values must be strictly increasing."
                    )
            item["curve_points"] = curve
            curve_name = str(item.get("curve") or "").strip()
            if not curve_name:
                raise Exception(f"Pump '{pump_id}': enter a curve name.")
            signature = (curve_type, tuple(curve))
            if curve_name in curve_registry and curve_registry[curve_name] != signature:
                raise Exception(
                    f"Pumps use the curve name '{curve_name}' with different types or points. "
                    "Give each distinct curve a unique name."
                )
            curve_registry[curve_name] = signature
            validated.append(item)

        rules_lines = []
        rules_text = self.txt_pump_control_rules.toPlainText().strip() if hasattr(self, "txt_pump_control_rules") else ""
        if rules_text:
            rules_lines = [line.rstrip() for line in rules_text.splitlines()]
            if not any(line.strip().upper().startswith("RULE ") for line in rules_lines):
                raise Exception("Pump control rules must contain at least one 'RULE rule_name' line.")

        for p in validated:
            p["rules"] = rules_lines
        return validated

    def set_collector_workflow_locked(self, locked=True, manual=False):
        """Lock or unlock pipe workflow buttons to prevent accidental reprocessing.

        Steps 1→2→3 remain available in the pipe section, where the active
        alignment is set automatically after drawing a new pipe.
        """
        self.collector_workflow_locked = bool(locked)
        for name in ["btn_nodes_from_trace", "btn_calc_profile", "btn_segments_from_profile"]:
            w = getattr(self, name, None)
            if w is not None:
                w.setEnabled(not self.collector_workflow_locked)
        if hasattr(self, "btn_unlock_collector"):
            self.btn_unlock_collector.setVisible(self.collector_workflow_locked)
        if hasattr(self, "lbl_collector_state"):
            if self.collector_workflow_locked:
                self.lbl_collector_state.setText(
                    "<b>Status:</b> main pipe completed and locked to avoid accidental changes.<br>"
                    "You can still correct the profile from the 'Corrections after creating the pipe' section. "
                    "Use section B to add additional pipes."
                )
                self.lbl_collector_state.setStyleSheet("color: #1b5e20;")
            else:
                self.lbl_collector_state.setText(
                    "<b>Status:</b> main pipe can be edited.<br>"
                    "Select the main alignment in the 'Active alignment' field and follow steps 1 → 2 → 3 in section A."
                )
                self.lbl_collector_state.setStyleSheet("")
        if manual:
            self.log_msg("Main pipe manually unlocked for corrections.")

    def _switch_sewer_builder_mode(self, index):
        """Show only the selected tab-2 workflow without resetting its state."""
        index = 1 if int(index) == 1 else 0
        if not hasattr(self, "sewer_workflow_stack"):
            return
        self.sewer_workflow_stack.setCurrentIndex(index)
        for button, checked in (
            (self.btn_mode_create_network, index == 0),
            (self.btn_mode_verify_network, index == 1),
        ):
            button.blockSignals(True)
            button.setChecked(checked)
            button.blockSignals(False)
        if index == 0:
            self._clear_existing_branch_highlight()
            self.btn_mode_create_network.setText('✓ Create a new network')
            self.btn_mode_verify_network.setText('Verify existing shapefiles / GeoPackages')
        else:
            self.btn_mode_create_network.setText('Create a new network')
            self.btn_mode_verify_network.setText('✓ Verify existing shapefiles / GeoPackages')
            self._update_existing_branch_profile_mode()

    def refresh_layers(self):
        """Refresh layer lists without changing the user selections.

        Previously, each workflow step rebuilt the combo boxes and QGIS
        automatically selected the first available layer in the list. This could
        change the "Active alignment to process" or the snap layers depending
        on alphabetical/project order. The selected layer ID is now stored before
        refresh and restored if the layer still exists in the project.
        """
        combos_to_preserve = [
            "cmb_condotte",
            "cmb_nodi",
            "cmb_main_edit_pozzetti",
            "cmb_branch_edit_pozzetti",
            "cmb_tracciato",
            "cmb_snap_tratte",
            "cmb_snap_nodi",
            "cmb_dtm",
            "cmb_basin_layer",
            "cmb_imperv_roofs",
            "cmb_imperv_roads",
            "cmb_existing_nodes",
            "cmb_existing_conduits",
            "cmb_existing_dtm",
        ]
        previous = {}
        for name in combos_to_preserve:
            combo = getattr(self, name, None)
            if combo is not None:
                previous[name] = combo.currentData()

        def _clear_combo(name):
            combo = getattr(self, name, None)
            if combo is not None:
                combo.blockSignals(True)
                combo.clear()
            return combo

        self.cmb_condotte.clear()
        self.cmb_nodi.clear()
        _clear_combo("cmb_main_edit_pozzetti")
        _clear_combo("cmb_branch_edit_pozzetti")
        _clear_combo("cmb_tracciato")
        _clear_combo("cmb_snap_tratte")
        snap_nodes_combo = _clear_combo("cmb_snap_nodi")
        if snap_nodes_combo is not None:
            snap_nodes_combo.addItem('No node snapping', "")
        _clear_combo("cmb_dtm")
        basin_layer_combo = _clear_combo("cmb_basin_layer")
        if basin_layer_combo is not None:
            basin_layer_combo.addItem('Use polygon drawn on map', "")
        imperv_roofs_combo = _clear_combo("cmb_imperv_roofs")
        if imperv_roofs_combo is not None:
            imperv_roofs_combo.addItem('No roof layer', "")
        imperv_roads_combo = _clear_combo("cmb_imperv_roads")
        if imperv_roads_combo is not None:
            imperv_roads_combo.addItem('No road layer', "")
        _clear_combo("cmb_existing_nodes")
        _clear_combo("cmb_existing_conduits")
        existing_dtm_combo = _clear_combo("cmb_existing_dtm")
        if existing_dtm_combo is not None:
            existing_dtm_combo.addItem("No DTM", "")

        layers = list(QgsProject.instance().mapLayers().values())
        for lyr in layers:
            if isinstance(lyr, QgsVectorLayer):
                if QgsWkbTypes.geometryType(lyr.wkbType()) == QgsWkbTypes.LineGeometry:
                    self.cmb_condotte.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_existing_conduits"):
                        self.cmb_existing_conduits.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_tracciato"):
                        self.cmb_tracciato.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_snap_tratte"):
                        self.cmb_snap_tratte.addItem(lyr.name(), lyr.id())
                elif QgsWkbTypes.geometryType(lyr.wkbType()) == QgsWkbTypes.PointGeometry:
                    self.cmb_nodi.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_existing_nodes"):
                        self.cmb_existing_nodes.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_snap_nodi"):
                        self.cmb_snap_nodi.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_main_edit_pozzetti"):
                        self.cmb_main_edit_pozzetti.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_branch_edit_pozzetti"):
                        self.cmb_branch_edit_pozzetti.addItem(lyr.name(), lyr.id())
                elif QgsWkbTypes.geometryType(lyr.wkbType()) == QgsWkbTypes.PolygonGeometry:
                    if hasattr(self, "cmb_basin_layer"):
                        self.cmb_basin_layer.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_imperv_roofs"):
                        self.cmb_imperv_roofs.addItem(lyr.name(), lyr.id())
                    if hasattr(self, "cmb_imperv_roads"):
                        self.cmb_imperv_roads.addItem(lyr.name(), lyr.id())
            elif isinstance(lyr, QgsRasterLayer):
                if hasattr(self, "cmb_dtm"):
                    self.cmb_dtm.addItem(lyr.name(), lyr.id())
                if hasattr(self, "cmb_existing_dtm"):
                    self.cmb_existing_dtm.addItem(lyr.name(), lyr.id())

        # Restore the layers selected by the user. If a layer no longer exists,
        # the combo box remains on the first available item, avoiding errors
        # without changing the other valid selections.
        for name in combos_to_preserve:
            combo = getattr(self, name, None)
            if combo is None:
                continue
            wanted = previous.get(name)
            if wanted not in [None, ""]:
                idx = combo.findData(wanted)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            elif name in ("cmb_snap_nodi", "cmb_basin_layer", "cmb_imperv_roofs", "cmb_imperv_roads", "cmb_existing_dtm") and combo.count() > 0:
                combo.setCurrentIndex(0)
            combo.blockSignals(False)
        self._update_basin_source_label()

    def get_layer(self, combo):
        layer_id = combo.currentData()
        return QgsProject.instance().mapLayer(layer_id)

    def _select_layer_in_combo(self, combo, layer):
        """Select a layer in a combo box robustly, first by ID and then by name."""
        if combo is None or layer is None:
            return False
        idx = combo.findData(layer.id())
        if idx < 0:
            idx = combo.findText(layer.name())
        if idx >= 0:
            combo.setCurrentIndex(idx)
            return True
        return False

    def choose_outdir(self):
        d = QFileDialog.getExistingDirectory(self, 'Select output folder', self.txt_outdir.text())
        if d:
            self.txt_outdir.setText(d)

    def output_dir_path(self):
        outdir = self.txt_outdir.text().strip() or os.path.expanduser("~")
        os.makedirs(outdir, exist_ok=True)
        return outdir

    def auto_output_path(self, filename):
        """Return the path in the output folder and overwrite existing files when needed."""
        return os.path.join(self.output_dir_path(), filename)

    def choose_python(self):
        f, _ = QFileDialog.getOpenFileName(self, 'Select python.exe', "", 'Python executable (python.exe);;All files (*)')
        if f:
            self.txt_python.setText(f)

    def start_draw_basin(self):
        if self.draw_tool:
            try:
                self.draw_tool.clear_drawing()
            except Exception:
                pass
        self.draw_tool = BasinDrawTool(self.canvas, self.on_basin_finished, self.log_msg)
        self.canvas.setMapTool(self.draw_tool)
        self.log_msg('Draw the catchment with left clicks. Close with right click or Enter.')

    def on_basin_finished(self, geom, crs):
        self.basin_geom = geom
        self.basin_crs = crs
        if hasattr(self, "cmb_basin_layer"):
            self.cmb_basin_layer.setCurrentIndex(0)
        self.lbl_basin.setText(f"Polygon acquired - map area: {geom.area():.2f}")
        self.canvas.unsetMapTool(self.draw_tool)

    def _update_basin_source_label(self, *_args):
        """Describe the active catchment source without modifying its geometry."""
        if not hasattr(self, "lbl_basin"):
            return
        layer_id = self.cmb_basin_layer.currentData() if hasattr(self, "cmb_basin_layer") else ""
        if layer_id:
            layer = QgsProject.instance().mapLayer(layer_id)
            if layer is not None:
                selected = layer.selectedFeatureCount()
                scope = f"{selected} selected polygon(s)" if selected else "all polygons"
                self.lbl_basin.setText(f"Existing layer: {layer.name()} - {scope}.")
                return
        if self.basin_geom is not None and not self.basin_geom.isEmpty():
            self.lbl_basin.setText(f"Polygon acquired - map area: {self.basin_geom.area():.2f}")
        else:
            self.lbl_basin.setText('No polygon acquired.')

    def _resolve_basin_geometry(self, target_crs):
        """Return the active catchment geometry transformed to the node CRS.

        An existing polygon layer has priority when selected in the second
        panel. Selected features are dissolved; when there is no selection,
        the complete layer is dissolved. The manually drawn polygon remains
        available as the fallback source.
        """
        layer_id = self.cmb_basin_layer.currentData() if hasattr(self, "cmb_basin_layer") else ""
        if layer_id:
            layer = QgsProject.instance().mapLayer(layer_id)
            if layer is None or not isinstance(layer, QgsVectorLayer):
                raise Exception('The selected catchment polygon layer is no longer available.')
            if QgsWkbTypes.geometryType(layer.wkbType()) != QgsWkbTypes.PolygonGeometry:
                raise Exception('The selected catchment boundary layer must be polygonal.')
            features = layer.selectedFeatures() if layer.selectedFeatureCount() else list(layer.getFeatures())
            if not features:
                raise Exception('The selected catchment polygon layer contains no features.')
            transform = None
            if layer.crs().isValid() and target_crs.isValid() and layer.crs() != target_crs:
                transform = QgsCoordinateTransform(layer.crs(), target_crs, QgsProject.instance())
            geometries = []
            for feature in features:
                geom = self._make_valid_polygon_geometry(feature.geometry(), "catchment layer polygon")
                if geom is None or geom.isEmpty():
                    continue
                geom = QgsGeometry(geom)
                if transform is not None:
                    geom.transform(transform)
                geom = self._make_valid_polygon_geometry(geom, "transformed catchment polygon")
                if geom is not None and not geom.isEmpty() and geom.area() > 0:
                    geometries.append(geom)
            if not geometries:
                raise Exception('No valid polygon geometry was found in the selected catchment layer.')
            try:
                basin_geom = QgsGeometry.unaryUnion(geometries)
            except Exception:
                basin_geom = QgsGeometry(geometries[0])
                for geom in geometries[1:]:
                    basin_geom = basin_geom.combine(geom)
            basin_geom = self._make_valid_polygon_geometry(basin_geom, "dissolved catchment layer")
            if basin_geom is None or basin_geom.isEmpty() or basin_geom.area() <= 0:
                raise Exception('The dissolved catchment polygon is invalid or has zero area.')
            return basin_geom, "layer '{}' ({})".format(
                layer.name(), "selected features" if layer.selectedFeatureCount() else "all features")

        if self.basin_geom is None:
            raise Exception('Draw the catchment polygon or select an existing polygon layer.')
        basin_geom = QgsGeometry(self.basin_geom)
        if self.basin_crs and self.basin_crs != target_crs:
            basin_geom.transform(QgsCoordinateTransform(
                self.basin_crs, target_crs, QgsProject.instance()))
        basin_geom = self._make_valid_polygon_geometry(basin_geom, "drawn catchment")
        if basin_geom is None or basin_geom.isEmpty() or basin_geom.area() <= 0:
            raise Exception('The drawn catchment polygon is invalid or has zero area.')
        return basin_geom, "polygon drawn on map"

    def clear_basin(self):
        self.basin_geom = None
        self.basin_crs = None
        self.lbl_basin.setText('No polygon acquired.')
        if hasattr(self, "cmb_basin_layer"):
            self.cmb_basin_layer.setCurrentIndex(0)
        if self.draw_tool:
            try:
                self.draw_tool.clear_drawing()
            except Exception:
                self.draw_tool.reset()
        self.log_msg('Catchment polygon cleared.')

    def closeEvent(self, event):
        self._clear_additional_previews()
        self._clear_existing_branch_highlight()
        if self.draw_tool:
            try:
                self.draw_tool.clear_drawing()
            except Exception:
                pass
        if self.trace_draw_tool:
            try:
                self.trace_draw_tool.clear_drawing()
            except Exception:
                pass
        super().closeEvent(event)


    def get_layer_by_combo(self, combo):
        return self.get_layer(combo)

    def first_selected_or_single_line(self, line_layer):
        selected = line_layer.selectedFeatures()
        if len(selected) == 1:
            return selected[0]
        feats = list(line_layer.getFeatures())
        if len(feats) == 1:
            return feats[0]
        raise Exception('Select exactly one alignment polyline, or use a layer with a single geometry.')


    def start_draw_connected_trace(self, finished_callback=None):
        """Start sketching a proposed sewer connected to the existing computed conduits."""
        if not callable(finished_callback):  # QPushButton.clicked passes a bool
            finished_callback = self.on_connected_trace_finished
        try:
            tratte_layer = self.get_layer(self.cmb_snap_tratte)
            if not tratte_layer or QgsWkbTypes.geometryType(tratte_layer.wkbType()) != QgsWkbTypes.LineGeometry:
                raise Exception("In tab 2, select the 'Existing conduits to connect to' layer to connect the new alignment.")
            if self.trace_draw_tool:
                try:
                    self.trace_draw_tool.clear_drawing()
                except Exception:
                    pass
            snap_tol = float(self.spn_snap_tolerance.value())
            node_snap_layer = self.get_layer(self.cmb_snap_nodi) if hasattr(self, "cmb_snap_nodi") else None
            self.trace_draw_tool = ProjectTraceDrawTool(
                self.canvas,
                finished_callback,
                self.log_msg,
                snap_layer=tratte_layer,
                snap_tolerance=snap_tol,
                snap_node_layer=node_snap_layer
            )
            self.canvas.setMapTool(self.trace_draw_tool)
            self.log_msg(
                'Draw the new sewer: while moving the mouse, the tool displays '
                'the nearest snap point on the existing conduits. Green = within tolerance; '
                'red = outside tolerance. Right-click to finish.'
            )
        except Exception as e:
            self.log_msg(f"Error starting a new connected alignment: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def _next_branch_prefix(self):
        """Return A, B, C... based on the pipe layers already present in the project."""
        used = set()
        rx = re.compile(r"tracciato_aggiunto_([A-Z])", re.IGNORECASE)
        for lyr in QgsProject.instance().mapLayers().values():
            m = rx.search(lyr.name())
            if m:
                used.add(m.group(1).upper())
            if isinstance(lyr, QgsVectorLayer):
                names = lyr.fields().names()
                if "branch" in names or "branch_prefix" in names:
                    fld = "branch" if "branch" in names else "branch_prefix"
                    for f in lyr.getFeatures():
                        v = str(f[fld]).strip().upper() if f[fld] not in [None, ""] else ""
                        if len(v) == 1 and v.isalpha():
                            used.add(v)
        for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            if c not in used:
                return c
        return "Z"

    def _line_vertices_xy(self, geom):
        if geom.isMultipart():
            pts = []
            for part in geom.asMultiPolyline() or []:
                pts.extend([QgsPointXY(p) for p in part])
            return pts
        return [QgsPointXY(p) for p in (geom.asPolyline() or [])]

    def _nearest_connection_on_tratte(self, endpoint, tratte_layer):
        """Find the nearest point on the conduits and compute the invert elevation at the connection point."""
        best = None
        pt_geom = QgsGeometry.fromPointXY(endpoint)
        for f in tratte_layer.getFeatures():
            g = f.geometry()
            if not g or g.isEmpty():
                continue
            try:
                near_g = g.nearestPoint(pt_geom)
                if not near_g or near_g.isEmpty():
                    continue
                near_pt = QgsPointXY(near_g.asPoint())
                d = near_g.distance(pt_geom)
                measure = g.lineLocatePoint(near_g)
            except Exception:
                continue

            z_m = self.attr_float(f, ["z_monte", "Z_MONTE"], None)
            z_v = self.attr_float(f, ["z_valle", "Z_VALLE"], None)
            L = self.attr_float(f, ["Lenght", "length", "LENGTH"], None)
            slope = self.attr_float(f, ["Slope", "pendenza", "PENDENZA"], None)
            if L is None or L <= 0:
                L = float(g.length())
            if slope is None and z_m is not None and z_v is not None and L > 0:
                slope = (float(z_m) - float(z_v)) / float(L)
            if slope is None:
                slope = 0.0
            # Compatibility with older layers where slope was stored as a percentage.
            if abs(float(slope)) > 0.5:
                slope = float(slope) / 100.0
            if z_m is None:
                if z_v is not None:
                    z_m = float(z_v) + float(slope) * float(L)
                else:
                    z_m = 0.0
            q_conn = float(z_m) - float(slope) * float(measure)
            candidate = {
                "type": "line",
                "feature": f,
                "point": near_pt,
                "distance": float(d),
                "measure": float(measure),
                "q_scorr": float(q_conn),
                "z_monte": float(z_m),
                "slope": float(slope),
                "length": float(L),
                "cond_id": str(self.attr(f, ["cond_id", "id", "ID", "fid"], f.id())),
            }
            if best is None or candidate["distance"] < best["distance"]:
                best = candidate
        return best

    def _nearest_connection_on_nodes(self, endpoint, nodi_layer):
        """Find the nearest existing node to the sketched endpoint and read its ID and invert elevation."""
        if nodi_layer is None:
            return None
        best = None
        pt_geom = QgsGeometry.fromPointXY(endpoint)
        for f in nodi_layer.getFeatures():
            g = f.geometry()
            if not g or g.isEmpty():
                continue
            try:
                if g.isMultipart():
                    pts = g.asMultiPoint()
                    p = QgsPointXY(pts[0]) if pts else None
                else:
                    p = QgsPointXY(g.asPoint())
            except Exception:
                p = None
            if p is None:
                continue
            d = QgsGeometry.fromPointXY(p).distance(pt_geom)
            node_id = self.attr(f, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"], f.id())
            q_scorr = self.attr_float(f, ["q_scorr", "Q_SCORR", "quota_fondo", "invert", "invert_elevation"], None)
            elev = self.attr_float(f, ["elevaz", "ground_elevation", "quota_terr", "Quota_T"], None)
            if q_scorr is None and elev is not None:
                prof = self.attr_float(f, ["prof_scav", "excavation_depth", "max_depth", "prof"], None)
                if prof is not None:
                    q_scorr = float(elev) - float(prof)
            if q_scorr is None:
                q_scorr = 0.0
            cand = {
                "type": "node",
                "feature": f,
                "point": p,
                "distance": float(d),
                "measure": 0.0,
                "q_scorr": float(q_scorr),
                "node_id": str(node_id),
                "cond_id": str(node_id),
            }
            if best is None or cand["distance"] < best["distance"]:
                best = cand
        return best

    def on_connected_trace_finished(self, geom_canvas, canvas_crs):
        """Save a new alignment and snap it to the nearest existing conduit."""
        try:
            tratte_layer = self.get_layer(self.cmb_snap_tratte)
            if not tratte_layer or QgsWkbTypes.geometryType(tratte_layer.wkbType()) != QgsWkbTypes.LineGeometry:
                raise Exception('In tab 2, select the existing computed conduit layer to connect the new pipe.')
            node_snap_layer = self.get_layer(self.cmb_snap_nodi) if hasattr(self, "cmb_snap_nodi") else None

            # Save the new alignment in the CRS of the existing conduits.
            # Transform any snap nodes to the same CRS before comparing geometries.
            geom = QgsGeometry(geom_canvas)
            if canvas_crs != tratte_layer.crs():
                tr = QgsCoordinateTransform(canvas_crs, tratte_layer.crs(), QgsProject.instance())
                geom.transform(tr)

            pts = self._line_vertices_xy(geom)
            if len(pts) < 2:
                raise Exception('The new alignment must have at least two vertices.')

            start_info = self._nearest_connection_on_tratte(pts[0], tratte_layer)
            end_info = self._nearest_connection_on_tratte(pts[-1], tratte_layer)

            # If a node layer is provided, also check direct snapping to existing manholes.
            # The new alignment points use the conduit CRS; transform nodes when required.
            start_node_info = None
            end_node_info = None
            if node_snap_layer is not None and QgsWkbTypes.geometryType(node_snap_layer.wkbType()) == QgsWkbTypes.PointGeometry:
                if node_snap_layer.crs() != tratte_layer.crs():
                    pts_for_node = [QgsPointXY(pts[0]), QgsPointXY(pts[-1])]
                    tr_to_nodes = QgsCoordinateTransform(tratte_layer.crs(), node_snap_layer.crs(), QgsProject.instance())
                    p0_node = QgsPointXY(tr_to_nodes.transform(pts_for_node[0]))
                    p1_node = QgsPointXY(tr_to_nodes.transform(pts_for_node[1]))
                    start_node_info = self._nearest_connection_on_nodes(p0_node, node_snap_layer)
                    end_node_info = self._nearest_connection_on_nodes(p1_node, node_snap_layer)
                    tr_to_tratte = QgsCoordinateTransform(node_snap_layer.crs(), tratte_layer.crs(), QgsProject.instance())
                    for ni in (start_node_info, end_node_info):
                        if ni is not None:
                            ni["point"] = QgsPointXY(tr_to_tratte.transform(ni["point"]))
                else:
                    start_node_info = self._nearest_connection_on_nodes(pts[0], node_snap_layer)
                    end_node_info = self._nearest_connection_on_nodes(pts[-1], node_snap_layer)

            candidates = []
            for is_start, info in [(True, start_info), (False, end_info), (True, start_node_info), (False, end_node_info)]:
                if info is not None:
                    info["is_start"] = is_start
                    candidates.append(info)
            if not candidates:
                raise Exception('No existing conduit or node was found to connect the new alignment to.')

            snap_tol = float(self.spn_snap_tolerance.value())
            # Give priority to snapping to an existing node when any node is within
            # tolerance. Intermediate nodes often lie on the same conduit line;
            # without this priority, the conduit would win because the distance
            # to the line can be 0 even when targeting an intermediate manhole.
            node_candidates = [c for c in candidates if c.get("type") == "node" and c.get("distance", 1e99) <= snap_tol]
            if node_candidates:
                conn = min(node_candidates, key=lambda c: c["distance"])
            else:
                conn = min(candidates, key=lambda c: c["distance"])
            use_start = bool(conn.get("is_start"))
            if conn.get("type") == "line" and conn["distance"] <= snap_tol:
                # Splitting the conduit this close to one of its ends would
                # create a conduit shorter than the minimum length.
                total = float(conn["feature"].geometry().length())
                to_end = min(float(conn["measure"]), total - float(conn["measure"]))
                if to_end < MIN_CONDUIT_LENGTH_M:
                    raise Exception(
                        f"The connection point is {to_end:.2f} m from the end of the existing conduit: "
                        f"splitting it would create a conduit shorter than {MIN_CONDUIT_LENGTH_M:g} m. "
                        "Connect the new pipe directly to that manhole, or move the connection point."
                    )
            if conn["distance"] > snap_tol:
                raise Exception(
                    f"The nearest endpoint is {conn['distance']:.2f} m from the existing conduit or node, "
                    f"beyond the configured snapping tolerance ({snap_tol:.2f} m)."
                )

            # Profile computation runs downstream -> upstream, with the downstream node as the last node.
            # For this reason, the connection point is always moved to the last vertex.
            if use_start:
                pts[0] = conn["point"]
                pts = list(reversed(pts))
            else:
                pts[-1] = conn["point"]
            new_geom = QgsGeometry.fromPolylineXY(pts)
            if new_geom.length() <= 0:
                raise Exception("The new alignment has zero length after snapping.")

            prefix = self.txt_branch_prefix.text().strip().upper()
            if not prefix:
                prefix = self._next_branch_prefix()
            prefix = re.sub(r"[^A-Z0-9]", "", prefix)
            if not prefix:
                prefix = self._next_branch_prefix()
            if len(prefix) > 3:
                prefix = prefix[:3]

            # Shared node between the proposed sewer and the existing network.
            # - when snapping to a conduit, create a new pipe node and split the conduit;
            # - when snapping to an existing node, reuse its ID directly without splitting.
            branch_node_count = self._branch_node_count(new_geom)
            if conn.get("type") == "node" and conn.get("node_id"):
                conn_node_id = str(conn.get("node_id"))
            else:
                conn_node_id = f"{prefix}{branch_node_count}"

            out_path = self.auto_output_path(f"tracciato_aggiunto_{prefix}.gpkg")

            fields = QgsFields()
            for name, typ in [
                ("trace_id", QVariant.String), ("branch", QVariant.String), ("conn_type", QVariant.String), ("conn_cond", QVariant.String),
                ("conn_q", QVariant.Double), ("conn_dist", QVariant.Double), ("conn_meas", QVariant.Double),
                ("conn_x", QVariant.Double), ("conn_y", QVariant.Double), ("snap_tol", QVariant.Double),
                ("conn_node", QVariant.String), ("note", QVariant.String)
            ]:
                fields.append(QgsField(name, typ))
            mem = QgsVectorLayer(f"LineString?crs={tratte_layer.crs().authid()}", f"tracciato_aggiunto_{prefix}", "memory")
            pr = mem.dataProvider(); pr.addAttributes(fields); mem.updateFields()
            of = QgsFeature(mem.fields())
            of.setGeometry(new_geom)
            of["trace_id"] = f"TR_{prefix}"
            of["branch"] = prefix
            of["conn_type"] = conn.get("type", "line")
            of["conn_cond"] = conn["cond_id"]
            of["conn_q"] = round(conn["q_scorr"], 3)
            of["conn_dist"] = round(conn["distance"], 3)
            of["conn_meas"] = round(conn["measure"], 3)
            of["conn_x"] = round(conn["point"].x(), 3)
            of["conn_y"] = round(conn["point"].y(), 3)
            of["snap_tol"] = snap_tol
            of["conn_node"] = conn_node_id
            of["note"] = 'Alignment added; last vertex snapped to an existing node' if conn.get("type") == "node" else 'Alignment added; last vertex snapped to an existing conduit'
            pr.addFeature(of); mem.updateExtents()

            driver = "GPKG" if out_path.lower().endswith(".gpkg") else "ESRI Shapefile"
            QgsVectorFileWriter.writeAsVectorFormat(mem, out_path, "UTF-8", mem.crs(), driver)
            lyr = QgsVectorLayer(out_path, f"tracciato_aggiunto_{prefix}", "ogr")
            if not lyr.isValid():
                raise Exception('Error loading the saved new alignment.')
            QgsProject.instance().addMapLayer(lyr)

            # Immediately set the new alignment as the active working alignment.
            # This is required for the 1 -> 2 -> 3 pipe workflow:
            # after sketching, the user must be able to click
            # "1) Create manholes from alignment + DTM" without accidentally processing
            # the main pipe or another pipe again.
            self.refresh_layers()
            self._select_layer_in_combo(self.cmb_tracciato, lyr)
            self.txt_branch_prefix.setText(prefix)
            self.txt_hi.setText(f"{conn['q_scorr']:.3f}")

            # Update the existing network by splitting the snapped conduit and creating
            # the shared connection node in the manhole layer, if available.
            if conn.get("type") == "node":
                self.log_msg(f"New pipe connected to existing node {conn_node_id}: no existing conduit split.")
            else:
                self._split_connected_tratta_and_create_node(tratte_layer, conn, conn_node_id, prefix)

            # Some later operations may refresh the layer list:
            # for safety, reselect the newly created alignment after the split.
            self.refresh_layers()
            self._select_layer_in_combo(self.cmb_tracciato, lyr)
            self.txt_branch_prefix.setText(prefix)

            self.log_msg(
                f"New alignment {prefix} saved: {out_path}. "
                + f"The 'Design alignment' field has automatically been set to 'tracciato_aggiunto_{prefix}'. "
                + (f"Snapped to node {conn_node_id}; " if conn.get("type") == "node" else f"Snapped to {conn['cond_id']} at chainage {conn['measure']:.2f} m; ")
                + f"connection invert elevation = {conn['q_scorr']:.3f} m."
            )
            QMessageBox.information(
                self,
                'New alignment connected',
                'New alignment created successfully.\n\n'
                + f"Node prefix: {prefix}\n"
                + f"Connection type: {'existing node' if conn.get('type') == 'node' else 'existing conduit'}\n"
                + f"Shared connection node: {conn_node_id}\n"
                + f"Connection node invert elevation: {conn['q_scorr']:.3f} m\n\n"
                + (('Connection snapped to an existing node: no conduit split is performed. '
                  "The last node of the new alignment will use the same ID as the existing node. ")
                 if conn.get("type") == "node" else
                 ("The existing conduit has been split at the connection point. "
                  'The new connection node is NOT added to the main pipe manhole layer: '
                  "it will instead be the last node of the new pipe alignment. "))
                + "The 'Design alignment' field has automatically been set to the new pipe. "
                + 'Now use the following sequence: 1) Create manholes from alignment + DEM, '
                + '2) Open the manhole profile editor, and 3) Create conduits from manholes.'
            )
        except Exception as e:
            self.log_msg(f"ERROR creating connected alignment: {e}")
            QMessageBox.critical(self, "Error", str(e))
        finally:
            try:
                self.canvas.unsetMapTool(self.trace_draw_tool)
            except Exception:
                pass


    def _branch_node_count(self, geom):
        """Return the number of nodes that will be generated on the new alignment using the current spacing."""
        line_len = float(geom.length()) if geom and not geom.isEmpty() else 0.0
        interval = float(self.spn_node_interval.value()) if hasattr(self, "spn_node_interval") else 50.0
        if line_len <= 0 or interval <= 0:
            return 1
        eps = 1e-7
        distances = []
        d = 0.0
        while d <= line_len + eps:
            distances.append(min(d, line_len))
            d += interval
        if not distances or abs(distances[-1] - line_len) > eps:
            distances.append(line_len)
        return len(sorted(set(round(x, 8) for x in distances)))

    def _ensure_layer_fields(self, layer, field_defs):
        """Add missing fields to a vector layer."""
        existing = set(layer.fields().names())
        missing = [QgsField(n, t) for n, t in field_defs if n not in existing]
        if missing:
            layer.dataProvider().addAttributes(missing)
            layer.updateFields()

    def _copy_attrs_to_feature(self, target_feat, source_feat):
        """Copy compatible attributes by field name."""
        src_names = source_feat.fields().names()
        for fld in target_feat.fields():
            n = fld.name()
            if n in src_names:
                try:
                    target_feat[n] = source_feat[n]
                except Exception:
                    pass

    def _set_if_field(self, feat, name, value):
        if name in feat.fields().names():
            feat[name] = value

    def _clear_provider_primary_key_attrs(self, layer, feat):
        """
        Avoid GeoPackage errors such as UNIQUE constraint failures on fid/ogc_fid.
        When duplicating a feature to split a conduit, the physical record
        identifier must not be copied because it must be reassigned by the provider.
        """
        try:
            feat.setId(-1)
        except Exception:
            pass
        pk_indexes = []
        try:
            pk_indexes = list(layer.dataProvider().pkAttributeIndexes())
        except Exception:
            pk_indexes = []
        names = feat.fields().names()
        fallback_pk_names = {"fid", "ogc_fid", "objectid", "object_id", "gid"}
        for i, name in enumerate(names):
            try:
                if i in pk_indexes or str(name).lower() in fallback_pk_names:
                    feat[name] = None
            except Exception:
                pass

    def _unique_field_value(self, layer, field_name, wanted_value):
        """Return a value that is not already present in the specified field."""
        try:
            names = layer.fields().names()
            if field_name not in names:
                return wanted_value
            existing = set()
            for ft in layer.getFeatures():
                try:
                    v = ft[field_name]
                    if v is not None and str(v) != "":
                        existing.add(str(v))
                except Exception:
                    pass
            base = str(wanted_value)
            if base not in existing:
                return base
            n = 1
            while f"{base}_{n}" in existing:
                n += 1
            return f"{base}_{n}"
        except Exception:
            return wanted_value

    def _split_connected_tratta_and_create_node(self, tratte_layer, conn, conn_node_id, prefix):
        """
        Split the existing conduit intersected by the proposed sewer in place.
        Create two replacement conduits with the intermediate connection node
        conn_node_id and, when available, add the node to the selected manhole
        layer.
        """
        try:
            src_feat = conn.get("feature")
            if src_feat is None:
                self.log_msg('Conduit split: connection feature is not available.')
                return

            g = src_feat.geometry()
            measure = float(conn.get("measure", 0.0))
            total_len = float(g.length()) if g and not g.isEmpty() else 0.0
            if total_len <= 0:
                self.log_msg("Conduit split: existing conduit length is zero.")
                return
            if measure <= 0.01 or measure >= total_len - 0.01:
                self.log_msg('Conduit split: the connection is too close to an endpoint; the conduit will not be split. The new node will still be created in the manhole layer of the new pipe alignment, not in the main pipe.')
                return

            self._ensure_layer_fields(tratte_layer, [
                ("cond_id", QVariant.String), ("id_monte", QVariant.String), ("id_valle", QVariant.String),
                ("pk_monte", QVariant.Double), ("pk_valle", QVariant.Double),
                ("z_monte", QVariant.Double), ("z_valle", QVariant.Double),
                ("length", QVariant.Double), ("Lenght", QVariant.Double),
                ("pendenza", QVariant.Double), ("Slope", QVariant.Double),
                ("materiale", QVariant.String), ("diam_m", QVariant.Double),
                ("split_da", QVariant.String), ("split_node", QVariant.String)
            ])

            old_cond = str(self.attr(src_feat, ["cond_id", "id", "ID", "fid"], src_feat.id()))
            old_from = str(self.attr(src_feat, ["id_monte", "from_node", "FROM_NODE"], ""))
            old_to = str(self.attr(src_feat, ["id_valle", "to_node", "TO_NODE"], ""))
            z_m = self.attr_float(src_feat, ["z_monte", "Z_MONTE"], conn.get("z_monte"))
            L_attr = self.attr_float(src_feat, ["Lenght", "length", "LENGTH"], total_len)
            slope_old = self.attr_float(src_feat, ["Slope", "pendenza", "PENDENZA"], conn.get("slope", 0.0))
            if slope_old is None:
                slope_old = 0.0
            if abs(float(slope_old)) > 0.5:
                slope_old = float(slope_old) / 100.0
            z_v = self.attr_float(src_feat, ["z_valle", "Z_VALLE"], None)
            if z_m is None and z_v is not None:
                z_m = float(z_v) + float(slope_old) * float(L_attr or total_len)
            if z_m is None:
                z_m = float(conn.get("q_scorr", 0.0)) + float(slope_old) * measure

            # Invert elevation of the new connection node computed from the original conduit,
            # using the original upstream invert elevation and original slope:
            # q_conn = original_upstream_invert - original_slope * upstream_length.
            q_conn = float(z_m) - float(slope_old) * float(measure)

            geom1 = self.extract_subline(g, 0.0, measure)
            geom2 = self.extract_subline(g, measure, total_len)
            if geom1 is None or geom1.isEmpty() or geom2 is None or geom2.isEmpty():
                self.log_msg('Conduit split: unable to create one of the two sub-conduits.')
                return
            len1 = float(geom1.length())
            len2 = float(geom2.length())

            # The two replacement conduits preserve the slope of the original conduit;
            # z_monte/z_valle are recomputed using the new geometric lengths.
            slope1 = float(slope_old)
            slope2 = float(slope_old)
            z_v1 = float(z_m) - slope1 * len1
            z_m2 = z_v1
            z_v2 = z_m2 - slope2 * len2
            q_conn = z_v1

            f1 = QgsFeature(tratte_layer.fields())
            f2 = QgsFeature(tratte_layer.fields())
            self._copy_attrs_to_feature(f1, src_feat)
            self._copy_attrs_to_feature(f2, src_feat)
            self._clear_provider_primary_key_attrs(tratte_layer, f1)
            self._clear_provider_primary_key_attrs(tratte_layer, f2)
            f1.setGeometry(geom1)
            f2.setGeometry(geom2)

            cond1 = self._unique_field_value(tratte_layer, "cond_id", f"{old_cond}_1")
            cond2 = self._unique_field_value(tratte_layer, "cond_id", f"{old_cond}_2")
            if cond2 == cond1:
                cond2 = self._unique_field_value(tratte_layer, "cond_id", f"{old_cond}_2b")

            for feat, cond_new, from_id, to_id, pk_m, pk_v, zz_m, zz_v, ll, ss in [
                (f1, cond1, old_from, conn_node_id, self.attr_float(src_feat, ["pk_monte"], 0.0), self.attr_float(src_feat, ["pk_monte"], 0.0) + len1, z_m, z_v1, len1, slope1),
                (f2, cond2, conn_node_id, old_to, self.attr_float(src_feat, ["pk_monte"], 0.0) + len1, self.attr_float(src_feat, ["pk_monte"], 0.0) + len1 + len2, z_m2, z_v2, len2, slope2),
            ]:
                self._set_if_field(feat, "cond_id", cond_new)
                self._set_if_field(feat, "id_monte", str(from_id))
                self._set_if_field(feat, "id_valle", str(to_id))
                # Verified existing-network layers also carry from_node/to_node.
                self._set_if_field(feat, "from_node", str(from_id))
                self._set_if_field(feat, "to_node", str(to_id))
                self._set_if_field(feat, "pk_monte", round(float(pk_m or 0.0), 3))
                self._set_if_field(feat, "pk_valle", round(float(pk_v or 0.0), 3))
                self._set_if_field(feat, "z_monte", round(float(zz_m), 3))
                self._set_if_field(feat, "z_valle", round(float(zz_v), 3))
                self._set_if_field(feat, "length", round(float(ll), 3))
                self._set_if_field(feat, "Lenght", round(float(ll), 3))
                self._set_if_field(feat, "pendenza", round(float(ss), 5))
                self._set_if_field(feat, "Slope", round(float(ss), 5))
                self._set_if_field(feat, "split_da", old_cond)
                self._set_if_field(feat, "split_node", conn_node_id)

            was_edit = tratte_layer.isEditable()
            if not was_edit:
                tratte_layer.startEditing()
            if not tratte_layer.deleteFeature(src_feat.id()):
                raise Exception("Failed to delete the original conduit.")
            ok1 = tratte_layer.addFeature(f1)
            ok2 = tratte_layer.addFeature(f2)
            if not ok1 or not ok2:
                try:
                    errs = tratte_layer.dataProvider().errors()
                except Exception:
                    errs = []
                raise Exception('Failed to create the split conduits. ' + ("; ".join([str(e) for e in errs]) if errs else ""))
            if not was_edit:
                if not tratte_layer.commitChanges():
                    errs = []
                    try:
                        errs = tratte_layer.commitErrors()
                    except Exception:
                        pass
                    raise Exception('Failed to commit the conduit split to the conduit layer. ' + ("; ".join([str(e) for e in errs]) if errs else ""))
            tratte_layer.triggerRepaint()
            self.log_msg(f"Conduit {old_cond} split at node {conn_node_id}: created {cond1} and {cond2}. Node {conn_node_id} will be part of the new pipe alignment.")
        except Exception as e:
            self.log_msg(f"Error splitting the connected conduit: {e}")
            QMessageBox.warning(self, "Warning", f"The new alignment was created, but the existing conduit could not be split:\n{e}")

    def _add_connection_node_to_node_layer(self, conn, conn_node_id, prefix):
        """Add the connection node to the selected node layer, when available."""
        try:
            node_layer = self.get_layer(self.cmb_nodi)
            if not node_layer or QgsWkbTypes.geometryType(node_layer.wkbType()) != QgsWkbTypes.PointGeometry:
                self.log_msg('Connection node: no valid manhole layer selected; node creation in the node layer will be skipped.')
                return
            self._ensure_layer_fields(node_layer, [
                ("node_id", QVariant.String), ("q_scorr", QVariant.Double), ("invert_elevation", QVariant.Double),
                ("ground_elevation", QVariant.Double), ("elevaz", QVariant.Double),
                ("prof_scav", QVariant.Double), ("excavation_depth", QVariant.Double),
                ("branch", QVariant.String), ("is_conn", QVariant.Int)
            ])
            # Avoid duplicates if the node already exists.
            names = node_layer.fields().names()
            if "node_id" in names:
                for f in node_layer.getFeatures():
                    if str(f["node_id"]).strip() == str(conn_node_id):
                        self.log_msg(f"Connection node {conn_node_id} is already in the node layer.")
                        return
            f = QgsFeature(node_layer.fields())
            f.setGeometry(QgsGeometry.fromPointXY(conn["point"]))
            self._set_if_field(f, "node_id", conn_node_id)
            self._set_if_field(f, "q_scorr", round(float(conn["q_scorr"]), 3))
            self._set_if_field(f, "invert_elevation", round(float(conn["q_scorr"]), 3))
            self._set_if_field(f, "branch", prefix)
            self._set_if_field(f, "is_conn", 1)
            was_edit = node_layer.isEditable()
            if not was_edit:
                node_layer.startEditing()
            node_layer.addFeature(f)
            if not was_edit:
                if not node_layer.commitChanges():
                    raise Exception('Failed to commit the connection node.')
            node_layer.triggerRepaint()
            self.log_msg(f"Connection node {conn_node_id} added to the manhole layer with invert {conn['q_scorr']:.3f} m.")
        except Exception as e:
            self.log_msg(f"Error creating the connection node: {e}")
    def create_nodes_from_trace_dtm(self):
        """Create manholes along the alignment at a fixed spacing and sample ground elevations from the DTM."""
        try:
            trace_layer = self.get_layer(self.cmb_tracciato)
            dtm_layer = QgsProject.instance().mapLayer(self.cmb_dtm.currentData()) if hasattr(self, "cmb_dtm") else None
            if not trace_layer or QgsWkbTypes.geometryType(trace_layer.wkbType()) != QgsWkbTypes.LineGeometry:
                raise Exception('Select a valid line layer as the design alignment.')
            if not dtm_layer or not isinstance(dtm_layer, QgsRasterLayer):
                raise Exception('Select a valid DEM/raster layer.')

            line_feat = self.first_selected_or_single_line(trace_layer)
            line_geom = line_feat.geometry()
            if not line_geom or line_geom.isEmpty() or line_geom.length() <= 0:
                raise Exception("The selected polyline has zero or invalid length.")

            interval = float(self.spn_node_interval.value())
            line_len = float(line_geom.length())
            trace_fields = line_feat.fields().names()
            branch_prefix = None
            conn_q = None
            if "branch" in trace_fields and line_feat["branch"] not in [None, ""]:
                branch_prefix = str(line_feat["branch"]).strip().upper()
            elif "branch_prefix" in trace_fields and line_feat["branch_prefix"] not in [None, ""]:
                branch_prefix = str(line_feat["branch_prefix"]).strip().upper()
            conn_node_override = None
            if "conn_q" in trace_fields and line_feat["conn_q"] not in [None, ""]:
                conn_q = float(line_feat["conn_q"])
            elif "conn_q_sc" in trace_fields and line_feat["conn_q_sc"] not in [None, ""]:
                conn_q = float(line_feat["conn_q_sc"])
            if "conn_node" in trace_fields and line_feat["conn_node"] not in [None, ""]:
                conn_node_override = str(line_feat["conn_node"]).strip()
            conn_type = ""
            if "conn_type" in trace_fields and line_feat["conn_type"] not in [None, ""]:
                conn_type = str(line_feat["conn_type"]).strip().lower()
            conn_to_existing_node = bool(conn_type == "node" and conn_node_override)

            default_name = f"pozzetti_da_tracciato_{branch_prefix}.gpkg" if branch_prefix else "pozzetti_da_tracciato.gpkg"
            out_path = self.auto_output_path(default_name)

            # Manhole creation distances along the alignment.
            # Logica richiesta:
            # - first manhole always on the first vertex / pk = 0;
            # - manholes at each spacing interval defined by the user;
            # - the last manhole is ALWAYS placed on the actual end point of the alignment,
            #   even when the alignment length is not a multiple of the interval.
            # A final stretch shorter than MIN_CONDUIT_LENGTH_M is merged into
            # the previous one: a 0.1 m conduit made SWMM unstable (-445 %
            # routing continuity error).
            eps = 1e-7
            if interval < MIN_CONDUIT_LENGTH_M:
                raise Exception(f"The manhole spacing must be at least {MIN_CONDUIT_LENGTH_M:g} m.")
            if line_len < MIN_CONDUIT_LENGTH_M:
                raise Exception(
                    f"The alignment is {line_len:.2f} m long: conduits shorter than "
                    f"{MIN_CONDUIT_LENGTH_M:g} m make the SWMM model unstable."
                )
            distances = manhole_chainages(line_len, interval)
            if len(distances) > 1 and line_len > interval and (line_len - distances[-2]) > interval + eps:
                self.log_msg(
                    f"The last stretch would have been shorter than {MIN_CONDUIT_LENGTH_M:g} m: "
                    f"it was merged into the previous one ({line_len - distances[-2]:.2f} m)."
                )

            # Always append the actual final point of the geometry.
            # Even when the pipe is snapped to an existing node, the terminal node
            # must be present in the pipe manhole layer to allow profile editing and
            # allow the profile editor to reach the connection node and display
            # the related invert elevation/depth definition.
            # Duplication in the SWMM model is avoided during input preparation by
            # aggregating manholes with the same node_id.
            # (manhole_chainages() already ends exactly at line_len.)

            fields = QgsFields()
            fields.append(QgsField("Id", QVariant.Int))
            fields.append(QgsField("node_id", QVariant.String))
            fields.append(QgsField("ground_elevation", QVariant.Double))
            fields.append(QgsField("elevaz", QVariant.Double))
            fields.append(QgsField("Distance", QVariant.Double))
            fields.append(QgsField("pk", QVariant.Double))
            fields.append(QgsField("q_scorr", QVariant.Double))
            fields.append(QgsField("invert_elevation", QVariant.Double))
            fields.append(QgsField("prof_scav", QVariant.Double))
            fields.append(QgsField("is_conn", QVariant.Int))
            fields.append(QgsField("branch", QVariant.String))

            mem_name = f"pozzetti_da_tracciato_{branch_prefix}" if branch_prefix else "pozzetti_da_tracciato"
            mem = QgsVectorLayer(f"Point?crs={trace_layer.crs().authid()}", mem_name, "memory")
            pr = mem.dataProvider()
            pr.addAttributes(fields)
            mem.updateFields()

            raster_provider = dtm_layer.dataProvider()
            prev = None
            count = 0
            for i, dist in enumerate(distances, start=1):
                pt_geom = line_geom.interpolate(dist)
                if not pt_geom or pt_geom.isEmpty():
                    continue
                pt = pt_geom.asPoint()
                # If the DTM and alignment use different CRS, transform the point to the raster CRS.
                sample_pt = QgsPointXY(pt)
                if trace_layer.crs() != dtm_layer.crs():
                    tr = QgsCoordinateTransform(trace_layer.crs(), dtm_layer.crs(), QgsProject.instance())
                    sample_pt = tr.transform(sample_pt)
                ident = raster_provider.identify(sample_pt, QgsRaster.IdentifyFormatValue)
                elev_val = None
                if ident.isValid() and ident.results():
                    try:
                        elev_val = float(list(ident.results().values())[0])
                    except Exception:
                        elev_val = None

                dist_parz = 0.0 if prev is None else max(float(dist) - float(prev), 0.0)
                f = QgsFeature(mem.fields())
                f.setGeometry(pt_geom)
                f["Id"] = 1
                is_connection = 1 if (conn_q is not None and abs(float(dist) - float(line_len)) <= max(eps, 1e-6)) else 0
                if is_connection and conn_node_override:
                    node_name = conn_node_override
                else:
                    node_name = f"{branch_prefix}{i}" if branch_prefix else str(i)
                f["node_id"] = node_name
                f["ground_elevation"] = elev_val
                f["elevaz"] = elev_val
                f["Distance"] = dist_parz
                f["pk"] = float(dist)
                f["is_conn"] = is_connection
                f["branch"] = branch_prefix or ""
                if is_connection:
                    f["q_scorr"] = float(conn_q)
                    f["invert_elevation"] = float(conn_q)
                    if elev_val is not None:
                        f["prof_scav"] = float(elev_val) - float(conn_q)
                pr.addFeature(f)
                prev = dist
                count += 1

            mem.updateExtents()
            driver = "GPKG" if out_path.lower().endswith(".gpkg") else "ESRI Shapefile"
            QgsVectorFileWriter.writeAsVectorFormat(mem, out_path, "UTF-8", mem.crs(), driver)
            lyr_name = f"pozzetti_da_tracciato_{branch_prefix}" if branch_prefix else "pozzetti_da_tracciato"
            lyr = QgsVectorLayer(out_path, lyr_name, "ogr")
            if lyr.isValid():
                QgsProject.instance().addMapLayer(lyr)
                self.refresh_layers()
                idx = self.cmb_nodi.findData(lyr.id())
                if idx >= 0:
                    self.cmb_nodi.setCurrentIndex(idx)
            if conn_to_existing_node:
                self.log_msg(f"Snapped to existing node {conn_node_override}: the terminal manhole has been added to the pipe profile with the same node_id, without splitting the existing conduit.")
            self.log_msg(f"Created {count} manholes from the alignment and DEM: {out_path}")
            msg_extra = (f"\n\nSnapped to existing node {conn_node_override}: the pipe profile reaches the existing node. In SWMM, nodes with the same ID are handled as a single node." if conn_to_existing_node else "")
            QMessageBox.information(self, "Sewer Builder", f"Manholes created:\n{out_path}" + msg_extra)
        except Exception as e:
            self.log_msg(f"Error creating manholes from the alignment: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def edit_existing_profile_from_combo(self, combo):
        """Open the profile editor using the computed manhole layer selected in the correction section."""
        try:
            lyr = self.get_layer(combo)
            if not lyr or QgsWkbTypes.geometryType(lyr.wkbType()) != QgsWkbTypes.PointGeometry:
                raise Exception('Select a valid manhole_calculated point layer in the correction section.')
            if not self._select_layer_in_combo(self.cmb_nodi, lyr):
                self.refresh_layers()
                self._select_layer_in_combo(self.cmb_nodi, lyr)
            self.log_msg(f"Opening the existing profile editor: {lyr.name()}")
            self.calculate_profile_from_nodes(allow_manual_nodes=True)
        except Exception as e:
            self.log_msg(f"Error opening the existing profile: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def _mapped_value(self, feature, mapping, key, default=None):
        field_name = mapping.get(key, "")
        if not field_name:
            return default
        try:
            value = feature[field_name]
            return default if value in (None, "") else value
        except Exception:
            return default

    def _write_verified_network_layer(self, layer, gpkg_path, layer_name, overwrite_file=False):
        if hasattr(QgsVectorFileWriter, "SaveVectorOptions") and hasattr(QgsVectorFileWriter, "writeAsVectorFormatV2"):
            options = QgsVectorFileWriter.SaveVectorOptions()
            options.driverName = "GPKG"
            options.layerName = layer_name
            options.fileEncoding = "UTF-8"
            options.actionOnExistingFile = (
                QgsVectorFileWriter.CreateOrOverwriteFile if overwrite_file
                else QgsVectorFileWriter.CreateOrOverwriteLayer
            )
            result = QgsVectorFileWriter.writeAsVectorFormatV2(
                layer, gpkg_path, QgsProject.instance().transformContext(), options
            )
            error_code = result[0] if isinstance(result, tuple) else result
        else:
            error = QgsVectorFileWriter.writeAsVectorFormat(layer, gpkg_path, "UTF-8", layer.crs(), "GPKG")
            error_code = error[0] if isinstance(error, tuple) else error
        if error_code not in (0, QgsVectorFileWriter.NoError):
            raise Exception(f"Unable to write GeoPackage layer '{layer_name}' (error {error_code}).")

    def _build_existing_network_branches(self, nodes, conduits):
        """Split a directed network into maximal paths between topology break nodes."""
        incoming = {node_id: [] for node_id in nodes}
        outgoing = {node_id: [] for node_id in nodes}
        for index, conduit in enumerate(conduits):
            incoming.setdefault(conduit["to_node"], []).append(index)
            outgoing.setdefault(conduit["from_node"], []).append(index)

        visited = set()
        paths = []

        def walk(start_edge):
            edge_indices = []
            node_ids = []
            current_edge = start_edge
            while current_edge is not None and current_edge not in visited:
                visited.add(current_edge)
                edge = conduits[current_edge]
                if not node_ids:
                    node_ids.append(edge["from_node"])
                node_ids.append(edge["to_node"])
                edge_indices.append(current_edge)
                end_node = edge["to_node"]
                next_edges = outgoing.get(end_node, [])
                if len(incoming.get(end_node, [])) == 1 and len(next_edges) == 1 and next_edges[0] not in visited:
                    current_edge = next_edges[0]
                else:
                    current_edge = None
            if edge_indices:
                paths.append((node_ids, edge_indices))

        # A branch begins after every source, merge or split node.
        for node_id in sorted(nodes):
            in_degree = len(incoming.get(node_id, []))
            out_edges = outgoing.get(node_id, [])
            if in_degree != 1 or len(out_edges) != 1:
                for edge_index in out_edges:
                    if edge_index not in visited:
                        walk(edge_index)

        # Preserve closed loops or disconnected components that have no break node.
        for edge_index in range(len(conduits)):
            if edge_index not in visited:
                walk(edge_index)

        branches = []
        for number, (node_ids, edge_indices) in enumerate(paths, start=1):
            edges = [conduits[index] for index in edge_indices]
            length = sum(float(edge.get("length", 0.0) or 0.0) for edge in edges)
            branch_id = f"B{number:02d}"
            branches.append({
                "branch_id": branch_id,
                "node_ids": node_ids,
                "edge_ids": [edge.get("link_id", "") for edge in edges],
                "edge_lengths": [float(edge.get("length", 0.0) or 0.0) for edge in edges],
                "length": length,
                "label": f"{branch_id}: {node_ids[0]} → {node_ids[-1]}  |  {len(edges)} conduits, {length:.1f} m",
            })
        return branches

    def _make_existing_branch_profile_layer(self, branch):
        master = QgsProject.instance().mapLayer(self.imported_existing_node_layer_id)
        if master is None or not master.isValid():
            raise Exception("The verified master node layer is no longer available.")
        fields = QgsFields(master.fields())
        if "branch" not in fields.names():
            fields.append(QgsField("branch", QVariant.String))
        if "profile_src" not in fields.names():
            fields.append(QgsField("profile_src", QVariant.String))
        if "manual_fields" not in fields.names():
            fields.append(QgsField("manual_fields", QVariant.String))
        layer_name = f"existing_profile_{branch['branch_id']}"
        memory = QgsVectorLayer(f"Point?crs={master.crs().authid()}", layer_name, "memory")
        provider = memory.dataProvider(); provider.addAttributes(fields); memory.updateFields()
        source_features = {}
        for feature in master.getFeatures():
            node_id = self.attr(feature, ["node_id", "NODE_ID", "id", "ID"])
            if node_id is not None:
                source_features[str(node_id)] = feature
        manual_edges_by_id = {}
        manual_edges_by_pair = {}
        manual_node_inverts = {}
        manual_node_fields = set()
        conduit_layer = QgsProject.instance().mapLayer(self.imported_existing_conduit_layer_id)
        if conduit_layer is not None and conduit_layer.isValid():
            for conduit in conduit_layer.getFeatures():
                conduit_id = self.attr(conduit, ["cond_id", "COND_ID", "link_id", "id", "ID"])
                edit_source = self.attr(conduit, ["edit_source"], "")
                if str(edit_source or "").strip().lower() != "manual":
                    continue
                from_node = self.attr(conduit, ["id_monte", "from_node"])
                to_node = self.attr(conduit, ["id_valle", "to_node"])
                changed = {
                    value.strip() for value in str(self.attr(conduit, ["manual_fields"], "") or "").split(",")
                    if value.strip()
                }
                # Compatibility with conduits edited in v1.5.6/v1.5.7, when
                # only the row-level manual flag was stored.
                if not changed:
                    changed = {"z_monte", "z_valle", "length", "pendenza", "diam_m", "roughness", "materiale"}
                data = {"feature": conduit, "changed": changed}
                if conduit_id is not None:
                    manual_edges_by_id[str(conduit_id)] = data
                if from_node is not None and to_node is not None:
                    manual_edges_by_pair[(str(from_node), str(to_node))] = data
                    if "z_monte" in changed:
                        manual_node_inverts[str(from_node)] = self.attr_float(conduit, ["z_monte"], None)
                        manual_node_fields.add(str(from_node))
                    if "z_valle" in changed:
                        manual_node_inverts[str(to_node)] = self.attr_float(conduit, ["z_valle"], None)
                        manual_node_fields.add(str(to_node))
        chainage = 0.0
        for position, node_id in enumerate(branch["node_ids"]):
            source = source_features.get(str(node_id))
            if source is None:
                raise Exception(f"Node '{node_id}' is missing from the verified master layer.")
            output = QgsFeature(memory.fields())
            output.setGeometry(QgsGeometry(source.geometry()))
            for field_name in master.fields().names():
                output[field_name] = source[field_name]
            distance = 0.0 if position == 0 else float(branch["edge_lengths"][position - 1])
            chainage += distance
            output["pk"] = chainage
            output["Distance"] = distance
            output["branch"] = branch["branch_id"]
            profile_fields = {"invert_elevation"} if str(node_id) in manual_node_fields else set()
            if str(node_id) in manual_node_inverts and manual_node_inverts[str(node_id)] is not None:
                output["q_scorr"] = manual_node_inverts[str(node_id)]
                output["invert_elevation"] = manual_node_inverts[str(node_id)]
            manual_data = None
            if position > 0:
                pair = (str(branch["node_ids"][position - 1]), str(node_id))
                manual_data = manual_edges_by_pair.get(pair)
                if manual_data is None and position - 1 < len(branch.get("edge_ids", [])):
                    manual_data = manual_edges_by_id.get(str(branch["edge_ids"][position - 1]))
            if manual_data is not None:
                conduit = manual_data["feature"]
                changed = manual_data["changed"]
                if "length" in changed:
                    output["Distance"] = self.attr_float(conduit, ["length", "Lenght"], distance)
                    profile_fields.add("Distance")
                if "pendenza" in changed:
                    output["pendenza"] = self.attr_float(conduit, ["pendenza", "Slope"], None)
                    profile_fields.add("pendenza")
                if "diam_m" in changed:
                    output["diam_m"] = self.attr_float(conduit, ["diam_m", "D"], None)
                    profile_fields.add("D")
                if "z_valle" in changed:
                    profile_fields.add("invert_elevation")
                output["manual_fields"] = ",".join(sorted(profile_fields))
                output["profile_src"] = "manual"
            else:
                # A segment belongs to the downstream row in the profile. It
                # must be highlighted when either endpoint invert was rebuilt,
                # not only when the downstream endpoint was rebuilt.
                endpoint_sources = []
                for endpoint_id in branch["node_ids"][max(0, position - 1):position + 1]:
                    endpoint_feature = source_features.get(str(endpoint_id))
                    endpoint_source = (
                        str(endpoint_feature["source_invert"] or "").lower()
                        if endpoint_feature is not None and "source_invert" in endpoint_feature.fields().names()
                        else ""
                    )
                    endpoint_sources.append(endpoint_source)
                if position > 0 and any("manual" in value for value in endpoint_sources):
                    output["profile_src"] = "manual"
                elif position > 0 and any(
                    any(token in value for token in ("interpol", "default", "conduit", "calculated", "automatic"))
                    for value in endpoint_sources
                ):
                    output["profile_src"] = "automatic"
                if profile_fields:
                    output["manual_fields"] = ",".join(sorted(profile_fields))
                    output["profile_src"] = "manual"
            provider.addFeature(output)
        memory.updateExtents()
        memory.setCustomProperty("sewerbuilder/existing_branch", branch["branch_id"])
        return memory

    def apply_imported_branch_profile(self, rows, branch_id):
        """Write corrected branch values back to the verified nodes and conduits."""
        master = QgsProject.instance().mapLayer(self.imported_existing_node_layer_id)
        if master is None or not master.isValid():
            raise Exception("Cannot update the verified network: the master node layer is unavailable.")
        feature_by_node = {}
        for feature in master.getFeatures():
            node_id = self.attr(feature, ["node_id", "NODE_ID", "id", "ID"])
            if node_id is not None:
                feature_by_node[str(node_id)] = feature.id()
        # Store both profile elevations explicitly. The verified master node
        # layer normally has one feature per node, so duplicate rows used to
        # draw an invert drop cannot otherwise survive the profile save.
        missing_drop_fields = []
        if "invert_top" not in master.fields().names():
            missing_drop_fields.append(QgsField("invert_top", QVariant.Double))
        if "invert_bottom" not in master.fields().names():
            missing_drop_fields.append(QgsField("invert_bottom", QVariant.Double))
        if "has_drop" not in master.fields().names():
            missing_drop_fields.append(QgsField("has_drop", QVariant.Int))
        if missing_drop_fields:
            master.startEditing()
            for field in missing_drop_fields:
                if not master.addAttribute(field):
                    master.rollBack()
                    raise Exception("Unable to add invert-drop fields to the verified node layer.")
            if not master.commitChanges():
                master.rollBack()
                raise Exception("Unable to update the verified node schema for invert drops.")

        profile_levels = {}
        for row in rows:
            row_node_id = str(row.get("node_id"))
            z_value = _to_float(row.get("invert_elevation"), None)
            if z_value is None:
                continue
            levels = profile_levels.setdefault(row_node_id, [])
            levels.append(float(z_value))
        field_names = master.fields().names()
        field_indexes = {name: master.fields().indexFromName(name) for name in field_names}
        updates = {
            "elevaz": "ground_elevation", "ground_elevation": "ground_elevation",
            "q_scorr": "invert_elevation", "invert_elevation": "invert_elevation",
            "prof_scav": "excavation_depth", "diam_m": "D", "materiale": "materiale",
            "pendenza": "pendenza",
        }
        master.startEditing()
        changed = 0
        for row in rows:
            row_node_id = str(row.get("node_id"))
            feature_id = feature_by_node.get(row_node_id)
            if feature_id is None:
                geometry = row.get("geometry")
                if geometry is None or geometry.isEmpty():
                    continue
                added = QgsFeature(master.fields())
                added.setGeometry(QgsGeometry(geometry))
                values = {
                    "node_id": row_node_id,
                    "elevaz": row.get("ground_elevation"),
                    "ground_elevation": row.get("ground_elevation"),
                    "q_scorr": row.get("invert_elevation"),
                    "invert_elevation": row.get("invert_elevation"),
                    "prof_scav": row.get("excavation_depth"),
                    "pk": row.get("pk"), "Distance": row.get("Distance"),
                    "pendenza": row.get("pendenza"), "diam_m": row.get("D"),
                    "materiale": row.get("materiale"),
                    "source_ground": "profile_editor",
                    "source_invert": "profile_editor_" + str(row.get("profile_change_source") or "automatic"),
                    "qa_status": f"ADDED_PROFILE_{branch_id}",
                }
                for field_name, value in values.items():
                    if field_name in field_names:
                        added[field_name] = value
                if not master.addFeature(added):
                    raise Exception(f"The new node '{row_node_id}' could not be added to the verified network.")
                feature_by_node[row_node_id] = added.id()
                feature_id = added.id()
            for target_field, row_key in updates.items():
                field_index = field_indexes.get(target_field, -1)
                value = row.get(row_key)
                if row_key == "invert_elevation" and profile_levels.get(row_node_id):
                    value = min(profile_levels[row_node_id])
                if field_index >= 0 and value is not None:
                    master.changeAttributeValue(feature_id, field_index, value)
            levels = profile_levels.get(row_node_id, [])
            if levels:
                z_top = max(levels)
                z_bottom = min(levels)
                master.changeAttributeValue(feature_id, field_indexes["invert_top"], z_top)
                master.changeAttributeValue(feature_id, field_indexes["invert_bottom"], z_bottom)
                master.changeAttributeValue(
                    feature_id, field_indexes["has_drop"],
                    1 if abs(z_top - z_bottom) > 1e-9 else 0,
                )
            qa_index = field_indexes.get("qa_status", -1)
            if qa_index >= 0:
                master.changeAttributeValue(feature_id, qa_index, f"EDITED_PROFILE_{branch_id}")
            source_ground_index = field_indexes.get("source_ground", -1)
            if source_ground_index >= 0:
                master.changeAttributeValue(feature_id, source_ground_index, "profile_editor")
            source_invert_index = field_indexes.get("source_invert", -1)
            if source_invert_index >= 0:
                change_source = str(row.get("profile_change_source") or "automatic").lower()
                master.changeAttributeValue(feature_id, source_invert_index, f"profile_editor_{change_source}")
            changed += 1
        if not master.commitChanges():
            master.rollBack()
            raise Exception("The corrected branch could not be written back to the verified network layer.")
        master.triggerRepaint()
        self._select_layer_in_combo(self.cmb_nodi, master)
        conduit_layer = QgsProject.instance().mapLayer(self.imported_existing_conduit_layer_id)
        changed_conduits = 0
        branch = next(
            (item for item in self.imported_existing_branches if str(item.get("branch_id")) == str(branch_id)),
            None,
        )
        if conduit_layer is not None and conduit_layer.isValid() and branch is not None:
            # Aggregate duplicate profile rows created by an invert drop.
            # The downstream conduit leaves from the node bottom, while the
            # upstream conduit reaches the higher, pre-drop elevation.
            profile_by_node = {}
            for row in rows:
                node_id = str(row.get("node_id"))
                item = profile_by_node.setdefault(node_id, {
                    "row": row, "rows": [], "z_top": None, "z_bottom": None,
                })
                item["rows"].append(row)
                z_value = _to_float(row.get("invert_elevation"), None)
                if z_value is not None:
                    item["z_top"] = z_value if item["z_top"] is None else max(item["z_top"], z_value)
                    item["z_bottom"] = z_value if item["z_bottom"] is None else min(item["z_bottom"], z_value)
                # Prefer the downstream/bottom row as representative for node
                # and segment properties when a drop duplicates the node.
                if _to_float(row.get("salto_fondo"), 0.0):
                    item["row"] = row
            row_by_node = {node_id: item["row"] for node_id, item in profile_by_node.items()}
            conduit_by_id = {}
            for feature in conduit_layer.getFeatures():
                conduit_id = self.attr(feature, ["cond_id", "COND_ID", "link_id", "id", "ID"])
                if conduit_id is not None:
                    conduit_by_id[str(conduit_id)] = QgsFeature(feature)
            conduit_fields = conduit_layer.fields()
            conduit_indexes = {
                name: conduit_fields.indexFromName(name) for name in conduit_fields.names()
            }
            # GeoPackage exposes its OGR primary key (normally ``fid``) as a
            # layer field. It must never be copied to a newly split conduit:
            # OGR assigns a fresh value when the feature is inserted.
            conduit_pk_fields = {"fid", "ogc_fid"}
            try:
                for pk_index in conduit_layer.dataProvider().pkAttributeIndexes():
                    if 0 <= int(pk_index) < conduit_fields.count():
                        conduit_pk_fields.add(str(conduit_fields.at(int(pk_index)).name()).lower())
            except Exception:
                pass
            conduit_layer.startEditing()
            node_ids = list(branch.get("node_ids", []))
            edge_ids = list(branch.get("edge_ids", []))
            edge_lengths = list(branch.get("edge_lengths", []))
            new_branch_nodes = [str(node_ids[0])] if node_ids else []
            new_branch_edges = []
            new_branch_lengths = []
            for edge_position, edge_id in enumerate(edge_ids):
                if edge_position + 1 >= len(node_ids):
                    continue
                source_feature = conduit_by_id.get(str(edge_id))
                upstream = row_by_node.get(str(node_ids[edge_position]), {})
                downstream = row_by_node.get(str(node_ids[edge_position + 1]), {})
                if source_feature is None or not upstream or not downstream:
                    continue
                pk_from = float(_to_float(upstream.get("pk"), 0.0) or 0.0)
                pk_to = float(_to_float(downstream.get("pk"), pk_from) or pk_from)
                low_pk, high_pk = sorted((pk_from, pk_to))
                inserted_rows = sorted([
                    item["row"] for inserted_id, item in profile_by_node.items()
                    if bool(item["row"].get("nodo_manuale"))
                    and inserted_id not in (str(node_ids[edge_position]), str(node_ids[edge_position + 1]))
                    and low_pk < float(_to_float(item["row"].get("pk"), low_pk) or low_pk) < high_pk
                ], key=lambda item: float(_to_float(item.get("pk"), 0.0) or 0.0))
                segment_rows = [upstream] + inserted_rows + [downstream]
                source_geom = source_feature.geometry()
                source_length = float(source_geom.length())
                if inserted_rows:
                    conduit_layer.deleteFeature(source_feature.id())

                for segment_index in range(len(segment_rows) - 1):
                    row_from = segment_rows[segment_index]
                    row_to = segment_rows[segment_index + 1]
                    if abs(pk_to - pk_from) < 1e-12:
                        frac_from, frac_to = 0.0, 1.0
                    else:
                        frac_from = (float(row_from.get("pk")) - pk_from) / (pk_to - pk_from)
                        frac_to = (float(row_to.get("pk")) - pk_from) / (pk_to - pk_from)
                    segment_geom = self.extract_subline(
                        source_geom,
                        max(0.0, min(1.0, frac_from)) * source_length,
                        max(0.0, min(1.0, frac_to)) * source_length,
                    ) if inserted_rows else QgsGeometry(source_geom)
                    if segment_geom is None or segment_geom.isEmpty():
                        raise Exception(f"Unable to split conduit '{edge_id}' at the new node.")
                    segment_length = float(segment_geom.length())
                    from_profile = profile_by_node.get(str(row_from.get("node_id")), {})
                    to_profile = profile_by_node.get(str(row_to.get("node_id")), {})
                    # Same convention already used by Create a new network:
                    # outgoing pipe = z_bottom; incoming pipe = z_top.
                    z_from = from_profile.get("z_bottom")
                    z_to = to_profile.get("z_top")
                    diameter = _to_float(row_to.get("D"), None)
                    if diameter is None:
                        diameter = _to_float(row_from.get("D"), None)
                    slope = ((z_from - z_to) / segment_length) if z_from is not None and z_to is not None and segment_length > 0 else None
                    segment_id = str(edge_id) if not inserted_rows else f"{edge_id}_{segment_index + 1}"
                    conduit_updates = {
                        "cond_id": segment_id,
                        "id_monte": str(row_from.get("node_id")), "from_node": str(row_from.get("node_id")),
                        "id_valle": str(row_to.get("node_id")), "to_node": str(row_to.get("node_id")),
                        "z_monte": z_from, "z_valle": z_to,
                        "length": segment_length, "Lenght": segment_length,
                        "pendenza": slope, "Slope": slope, "diam_m": diameter,
                        "diameter_src": "profile_editor" if diameter is not None else "to_complete_in_profile",
                        "edit_source": "profile_editor",
                        "qa_status": f"EDITED_PROFILE_{branch_id}" if diameter is not None else "MISSING_DIAMETER",
                    }
                    if inserted_rows:
                        segment = QgsFeature(conduit_fields)
                        segment.setId(-1)
                        segment.setGeometry(segment_geom)
                        for field_name in conduit_fields.names():
                            if str(field_name).lower() in conduit_pk_fields:
                                continue
                            segment[field_name] = source_feature[field_name]
                        for field_name, value in conduit_updates.items():
                            if field_name in conduit_fields.names():
                                segment[field_name] = value
                        if not conduit_layer.addFeature(segment):
                            raise Exception(f"Unable to create segment '{segment_id}'.")
                    else:
                        for field_name, value in conduit_updates.items():
                            field_index = conduit_indexes.get(field_name, -1)
                            if field_index >= 0:
                                conduit_layer.changeAttributeValue(source_feature.id(), field_index, value)
                    new_branch_edges.append(segment_id)
                    new_branch_lengths.append(segment_length)
                    new_branch_nodes.append(str(row_to.get("node_id")))
                    changed_conduits += 1
            if not conduit_layer.commitChanges():
                conduit_layer.rollBack()
                raise Exception("The corrected branch could not be written back to the verified conduit layer.")
            conduit_layer.triggerRepaint()
            branch["node_ids"] = new_branch_nodes
            branch["edge_ids"] = new_branch_edges
            branch["edge_lengths"] = new_branch_lengths
            branch["length"] = sum(new_branch_lengths)
            if new_branch_nodes:
                branch["label"] = (
                    f"{branch_id}: {new_branch_nodes[0]} → {new_branch_nodes[-1]}  |  "
                    f"{len(new_branch_edges)} conduits, {sum(new_branch_lengths):.1f} m"
                )
        if conduit_layer is not None:
            self._select_layer_in_combo(self.cmb_condotte, conduit_layer)
        self.lbl_existing_network_status.setText(
            f"Branch {branch_id} saved: {changed} nodes and {changed_conduits} conduits updated in the complete verified network. "
            "The full network remains selected for catchment creation and SWMM simulation."
        )
        self.log_msg(self.lbl_existing_network_status.text())

    # ------------------------------------------------------------------
    # D) New branches drawn on an imported existing network
    # ------------------------------------------------------------------
    def _verified_network_layers(self):
        """Return the verified node/conduit layers of the imported network."""
        project = QgsProject.instance()
        node_layer = project.mapLayer(self.imported_existing_node_layer_id) if self.imported_existing_node_layer_id else None
        conduit_layer = project.mapLayer(self.imported_existing_conduit_layer_id) if self.imported_existing_conduit_layer_id else None
        if node_layer is None or not node_layer.isValid() or conduit_layer is None or not conduit_layer.isValid():
            # The plugin window may have been reopened: find the layers by name.
            for layer in project.mapLayers().values():
                if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
                    continue
                if layer.name() == "existing_nodes_verified" and (node_layer is None or not node_layer.isValid()):
                    node_layer = layer
                elif layer.name() == "existing_conduits_verified" and (conduit_layer is None or not conduit_layer.isValid()):
                    conduit_layer = layer
            if node_layer is not None and conduit_layer is not None:
                self.imported_existing_node_layer_id = node_layer.id()
                self.imported_existing_conduit_layer_id = conduit_layer.id()
        if node_layer is None or conduit_layer is None or not node_layer.isValid() or not conduit_layer.isValid():
            raise Exception("Import and verify the existing network first (section C, step 1).")
        return node_layer, conduit_layer

    def _existing_branch_dtm(self):
        layer = self.get_layer(self.cmb_existing_dtm) if self.cmb_existing_dtm.currentData() else None
        if not isinstance(layer, QgsRasterLayer):
            raise Exception(
                "Select the DTM in section C: the new branch manholes take their ground level from it."
            )
        return layer

    def _sync_existing_branch_inputs(self):
        """Point the Sewer Builder branch tools at the verified network.

        The branch workflow of 'Create a new network' is reused unchanged:
        its snap layers, DTM, spacing, tolerance and prefix are taken from
        section D, so the hidden widgets of the other page are set here.
        """
        node_layer, conduit_layer = self._verified_network_layers()
        dtm = self._existing_branch_dtm()
        self.refresh_layers()
        self._select_layer_in_combo(self.cmb_snap_tratte, conduit_layer)
        self._select_layer_in_combo(self.cmb_snap_nodi, node_layer)
        self._select_layer_in_combo(self.cmb_dtm, dtm)
        self.spn_node_interval.setValue(self.spn_existing_branch_interval.value())
        self.spn_snap_tolerance.setValue(self.spn_existing_branch_snap.value())
        self.txt_branch_prefix.setText(self.txt_existing_branch_prefix.text())
        return node_layer, conduit_layer, dtm

    def _existing_branch_trace(self):
        trace = QgsProject.instance().mapLayer(self.existing_branch_trace_id) if self.existing_branch_trace_id else None
        if trace is None or not trace.isValid():
            raise Exception("Draw the new branch first.")
        feature = next(trace.getFeatures(), None)
        if feature is None:
            raise Exception("The new branch alignment is empty: draw it again.")
        prefix = str(self.attr(feature, ["branch", "branch_prefix"], "") or "").strip().upper()
        return trace, feature, prefix

    def _set_existing_branch_state(self, text):
        if hasattr(self, "lbl_existing_branch_state"):
            self.lbl_existing_branch_state.setText(text)

    def start_draw_existing_network_branch(self):
        try:
            self._sync_existing_branch_inputs()
        except Exception as error:
            QMessageBox.critical(self, "New branch", str(error))
            return
        self.start_draw_connected_trace(finished_callback=self._on_existing_branch_trace_finished)

    def _on_existing_branch_trace_finished(self, geom_canvas, canvas_crs):
        before = self.cmb_tracciato.currentData()
        self.on_connected_trace_finished(geom_canvas, canvas_crs)
        trace = self.get_layer(self.cmb_tracciato)
        if trace is None or trace.id() == before or "conn_type" not in trace.fields().names():
            return  # drawing failed; the error was already shown
        self.existing_branch_trace_id = trace.id()
        self.existing_branch_nodes_id = ""
        try:
            trace, feature, prefix = self._existing_branch_trace()
            self.txt_existing_branch_prefix.setText(prefix)
            node_layer, _conduit_layer = self._verified_network_layers()
            conn_type = str(self.attr(feature, ["conn_type"], "") or "").lower()
            conn_node = str(self.attr(feature, ["conn_node"], "") or "")
            conn_q = self.attr_float(feature, ["conn_q"], None)
            if conn_type != "node" and conn_node and conn_q is not None:
                # The verified conduit was split at a new node: add the node to
                # the verified layer now so the network stays complete even
                # before step 3, which replaces it with the profile values.
                point = QgsPointXY(self.attr_float(feature, ["conn_x"], 0.0), self.attr_float(feature, ["conn_y"], 0.0))
                if trace.crs() != node_layer.crs():
                    point = QgsCoordinateTransform(trace.crs(), node_layer.crs(), QgsProject.instance()).transform(point)
                ground = self.sample_dtm_value(self._existing_branch_dtm(), point, node_layer.crs())
                self._add_verified_branch_nodes(node_layer, prefix, [{
                    "node_id": conn_node, "point": point, "ground": ground,
                    "invert_top": conn_q, "invert_bottom": conn_q, "pk": 0.0,
                }], replace=False)
            target = f"verified node {conn_node}" if conn_type == "node" else f"new node {conn_node} on the split verified conduit"
            self._set_existing_branch_state(
                f"Branch {prefix} drawn, connected to {target} (invert {conn_q:.3f} m). Next: 1) Create branch manholes."
                if conn_q is not None else f"Branch {prefix} drawn. Next: 1) Create branch manholes."
            )
        except Exception as error:
            self.log_msg(f"ERROR preparing the new branch: {error}")
            QMessageBox.critical(self, "New branch", str(error))

    def create_existing_network_branch_nodes(self):
        try:
            self._sync_existing_branch_inputs()
            trace, _feature, prefix = self._existing_branch_trace()
            self._select_layer_in_combo(self.cmb_tracciato, trace)
        except Exception as error:
            QMessageBox.critical(self, "New branch", str(error))
            return
        before = self.cmb_nodi.currentData()
        self.create_nodes_from_trace_dtm()
        layer = self.get_layer(self.cmb_nodi)
        if layer is not None and layer.id() != before and layer.name().startswith("pozzetti_da_tracciato"):
            self.existing_branch_nodes_id = layer.id()
            self._set_existing_branch_state(
                f"Branch {prefix}: manholes created with ground level from the DTM. Next: 2) Open branch profile editor."
            )

    def _existing_branch_profile_layer(self, prefix):
        wanted = f"manhole_calculated_{prefix}"
        layer = self.profile_nodes_layer
        try:
            if layer is not None and layer.isValid() and layer.name() == wanted:
                return layer
        except RuntimeError:
            pass
        matches = [lyr for lyr in QgsProject.instance().mapLayers().values()
                   if isinstance(lyr, QgsVectorLayer) and lyr.isValid() and lyr.name() == wanted]
        return matches[-1] if matches else None

    def open_existing_network_branch_profile(self):
        try:
            self._sync_existing_branch_inputs()
            _trace, _feature, prefix = self._existing_branch_trace()
            layer = self._existing_branch_profile_layer(prefix)
            if layer is None:
                layer = QgsProject.instance().mapLayer(self.existing_branch_nodes_id) if self.existing_branch_nodes_id else None
            if layer is None or not layer.isValid():
                raise Exception("Create the branch manholes first (step 1).")
            self._select_layer_in_combo(self.cmb_nodi, layer)
        except Exception as error:
            QMessageBox.critical(self, "New branch", str(error))
            return
        self.calculate_profile_from_nodes()

    def add_existing_network_branch_conduits(self):
        try:
            node_layer, conduit_layer, _dtm = self._sync_existing_branch_inputs()
            trace, _feature, prefix = self._existing_branch_trace()
            profile = self._existing_branch_profile_layer(prefix)
            if profile is None:
                raise Exception("Open the branch profile editor and save the profile first (step 2).")
            self._select_layer_in_combo(self.cmb_tracciato, trace)
            self._select_layer_in_combo(self.cmb_nodi, profile)
        except Exception as error:
            QMessageBox.critical(self, "New branch", str(error))
            return
        before = self.cmb_condotte.currentData()
        self.create_segments_from_profile_nodes(notify=False)
        pipes = self.get_layer(self.cmb_condotte)
        if pipes is None or pipes.id() == before or pipes.name() != f"pipe_calculated_{prefix}":
            return  # conduit creation failed; the error was already shown
        try:
            added_nodes, added_conduits, connected = self._merge_branch_into_verified_network(
                prefix, profile, pipes, node_layer, conduit_layer
            )
            self._reload_existing_branches_from_layers(node_layer, conduit_layer)
            self.refresh_layers()
            self._select_layer_in_combo(self.cmb_nodi, node_layer)
            self._select_layer_in_combo(self.cmb_condotte, conduit_layer)
            self._select_layer_in_combo(self.cmb_main_edit_pozzetti, node_layer)
            status = (
                f"Branch {prefix} added to the verified network: {added_nodes} manholes and {added_conduits} conduits"
                + (f", connected to existing node {', '.join(connected)}" if connected else "")
                + ". The verified layers are selected again as SWMM input."
            )
            self._set_existing_branch_state(status + " Redo steps 2 and 3 to correct it.")
            self.log_msg(status)
            QMessageBox.information(self, "New branch", status)
        except Exception as error:
            self.log_msg(f"ERROR adding the new branch to the verified network: {error}")
            QMessageBox.critical(self, "New branch", str(error))

    def _add_verified_branch_nodes(self, node_layer, prefix, rows, replace=True):
        """Write branch manholes into the verified node layer.

        rows: dicts with node_id, point, ground, invert_top, invert_bottom and
        optionally pk, Distance, pendenza, diam_m, materiale. With replace,
        the nodes added earlier for the same branch are removed first.
        """
        self._ensure_layer_fields(node_layer, [("branch", QVariant.String)])
        own = []
        taken = set()
        for feature in node_layer.getFeatures():
            node_id = str(self.attr(feature, ["node_id", "NODE_ID", "id", "ID"], ""))
            if str(feature["branch"] or "").strip().upper() == prefix:
                own.append(feature.id())
            else:
                taken.add(node_id)
        if not replace:
            own_ids = {str(self.attr(f, ["node_id"], "")) for f in node_layer.getFeatures() if f.id() in own}
            rows = [row for row in rows if str(row["node_id"]) not in own_ids]
        new_features = []
        skipped = []
        for row in rows:
            node_id = str(row["node_id"])
            if node_id in taken:
                skipped.append(node_id)  # an existing node the branch is connected to
                continue
            top = float(row["invert_top"])
            bottom = float(row["invert_bottom"])
            ground = row.get("ground")
            if ground is None:
                ground = bottom + 2.0
                self.log_msg(f"Node {node_id}: DTM value not available, ground set 2.00 m above the invert.")
            feature = QgsFeature(node_layer.fields())
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(row["point"])))
            diameter = row.get("diam_m")
            values = {
                "node_id": node_id, "elevaz": ground, "ground_elevation": ground,
                "q_scorr": bottom, "invert_elevation": bottom, "prof_scav": max(float(ground) - bottom, 0.0),
                "invert_top": top, "invert_bottom": bottom, "has_drop": 1 if abs(top - bottom) > 1e-9 else 0,
                "pk": row.get("pk"), "Distance": row.get("Distance"), "pendenza": row.get("pendenza"),
                "diam_m": diameter, "materiale": row.get("materiale") or "",
                "estradosso": bottom + float(diameter) if diameter not in (None, "") else None,
                "source_ground": "DTM" if row.get("ground") is not None else "invert+default_depth",
                "source_invert": "new_branch", "qa_status": "NEW_BRANCH", "branch": prefix,
            }
            for name, value in values.items():
                self._set_if_field(feature, name, value)
            self._clear_provider_primary_key_attrs(node_layer, feature)
            new_features.append(feature)
        was_editing = node_layer.isEditable()
        if not was_editing:
            node_layer.startEditing()
        if replace and own:
            node_layer.deleteFeatures(own)
        if new_features and not node_layer.addFeatures(new_features):
            node_layer.rollBack()
            raise Exception("The new manholes could not be added to the verified node layer.")
        if not was_editing and not node_layer.commitChanges():
            errors = "; ".join(node_layer.commitErrors())
            node_layer.rollBack()
            raise Exception(f"The verified node layer could not be updated: {errors}")
        node_layer.triggerRepaint()
        return len(new_features), skipped

    def _merge_branch_into_verified_network(self, prefix, profile_layer, pipe_layer, node_layer, conduit_layer):
        """Add (or replace) a Sewer Builder branch in the verified network layers."""
        prefix = str(prefix).strip().upper()
        to_nodes = None
        if profile_layer.crs() != node_layer.crs():
            to_nodes = QgsCoordinateTransform(profile_layer.crs(), node_layer.crs(), QgsProject.instance())
        aggregated = {}
        for feature in profile_layer.getFeatures():
            node_id = self.attr(feature, ["node_id", "NODE_ID", "Id", "ID", "id"])
            invert = self.attr_float(feature, ["q_scorr", "invert_elevation", "quota_fondo"], None)
            geometry = feature.geometry()
            if node_id in (None, "") or invert is None or geometry is None or geometry.isEmpty():
                continue
            point = QgsPointXY(geometry.asPoint())
            if to_nodes is not None:
                point = QgsPointXY(to_nodes.transform(point))
            node_id = str(node_id)
            row = aggregated.get(node_id)
            if row is None:
                aggregated[node_id] = {
                    "node_id": node_id, "point": point,
                    "ground": self.attr_float(feature, ["elevaz", "ground_elevation"], None),
                    "invert_top": invert, "invert_bottom": invert,
                    "pk": self.attr_float(feature, ["pk"], 0.0),
                    "Distance": self.attr_float(feature, ["Distance"], None),
                    "pendenza": self.attr_float(feature, ["pendenza"], None),
                    "diam_m": self.attr_float(feature, ["diam_m", "D"], None),
                    "materiale": self.attr(feature, ["materiale"], ""),
                }
            else:
                row["invert_top"] = max(row["invert_top"], invert)
                row["invert_bottom"] = min(row["invert_bottom"], invert)
                if row["diam_m"] is None:
                    row["diam_m"] = self.attr_float(feature, ["diam_m", "D"], None)
        if len(aggregated) < 2:
            raise Exception("The saved branch profile has fewer than two manholes with an invert elevation.")
        rows = sorted(aggregated.values(), key=lambda row: float(row["pk"] or 0.0))
        # The connection node keeps the invert of the existing network: a drop
        # there belongs to the new conduit only (its own z_valle), otherwise
        # the split existing conduit would be raised to the branch level.
        rows[-1]["invert_top"] = rows[-1]["invert_bottom"]
        # Its diameter/material are those of the existing pipe, not of the
        # branch: leave them empty so they are not propagated to it.
        rows[-1]["diam_m"] = None
        rows[-1]["materiale"] = ""
        for row in rows:  # same precision as the conduit inverts (no -0.000 m offsets)
            for key in ("invert_top", "invert_bottom", "ground"):
                if row.get(key) is not None:
                    row[key] = round(float(row[key]), 3)
        added_nodes, connected = self._add_verified_branch_nodes(node_layer, prefix, rows, replace=True)

        self._ensure_layer_fields(conduit_layer, [("branch", QVariant.String)])
        own = []
        taken = set()
        for feature in conduit_layer.getFeatures():
            if str(feature["branch"] or "").strip().upper() == prefix:
                own.append(feature.id())
            else:
                taken.add(str(self.attr(feature, ["cond_id", "link_id", "id", "ID"], "")))
        to_conduits = None
        if pipe_layer.crs() != conduit_layer.crs():
            to_conduits = QgsCoordinateTransform(pipe_layer.crs(), conduit_layer.crs(), QgsProject.instance())
        roughness = float(self.spn_roughness.value()) if hasattr(self, "spn_roughness") else 0.013
        new_features = []
        for pipe in pipe_layer.getFeatures():
            geometry = QgsGeometry(pipe.geometry())
            if to_conduits is not None:
                geometry.transform(to_conduits)
            cond_id = str(self.attr(pipe, ["cond_id"], f"COND_{prefix}_{pipe.id()}"))
            base_id, n = cond_id, 2
            while cond_id in taken:
                cond_id = f"{base_id}_{n}"
                n += 1
            taken.add(cond_id)
            from_node = str(self.attr(pipe, ["id_monte"], ""))
            to_node = str(self.attr(pipe, ["id_valle"], ""))
            diameter = self.attr_float(pipe, ["diam_m"], None)
            length = self.attr_float(pipe, ["length", "Lenght"], float(geometry.length()))
            slope = self.attr_float(pipe, ["pendenza", "Slope"], None)
            feature = QgsFeature(conduit_layer.fields())
            feature.setGeometry(geometry)
            values = {
                "cond_id": cond_id, "id_monte": from_node, "id_valle": to_node,
                "from_node": from_node, "to_node": to_node,
                "z_monte": self.attr_float(pipe, ["z_monte"], None), "z_valle": self.attr_float(pipe, ["z_valle"], None),
                "length": length, "Lenght": length, "pendenza": slope, "Slope": slope,
                "diam_m": diameter, "roughness": roughness, "materiale": self.attr(pipe, ["materiale"], "") or "",
                "topology_src": "sewer_builder", "diameter_src": "profile_editor" if diameter else "to_complete_in_profile",
                "edit_source": "new_branch", "manual_fields": "",
                "qa_status": "NEW_BRANCH" if diameter else "MISSING_DIAMETER", "branch": prefix,
            }
            for name, value in values.items():
                self._set_if_field(feature, name, value)
            self._clear_provider_primary_key_attrs(conduit_layer, feature)
            new_features.append(feature)
        was_editing = conduit_layer.isEditable()
        if not was_editing:
            conduit_layer.startEditing()
        if own:
            conduit_layer.deleteFeatures(own)
        if new_features and not conduit_layer.addFeatures(new_features):
            conduit_layer.rollBack()
            raise Exception("The new conduits could not be added to the verified conduit layer.")
        if not was_editing and not conduit_layer.commitChanges():
            errors = "; ".join(conduit_layer.commitErrors())
            conduit_layer.rollBack()
            raise Exception(f"The verified conduit layer could not be updated: {errors}")
        conduit_layer.triggerRepaint()
        return added_nodes, len(new_features), connected

    def _reload_existing_branches_from_layers(self, node_layer, conduit_layer):
        """Rebuild the profile branches of section C after the network changed."""
        nodes = {}
        for feature in node_layer.getFeatures():
            node_id = self.attr(feature, ["node_id", "NODE_ID", "id", "ID"])
            if node_id not in (None, ""):
                nodes[str(node_id)] = {}
        conduits = []
        degree_in, degree_out = {}, {}
        for feature in conduit_layer.getFeatures():
            from_node = str(self.attr(feature, ["id_monte", "from_node"], ""))
            to_node = str(self.attr(feature, ["id_valle", "to_node"], ""))
            if from_node not in nodes or to_node not in nodes:
                continue
            geometry = feature.geometry()
            length = self.attr_float(feature, ["length", "Lenght"], None)
            if length is None and geometry is not None and not geometry.isEmpty():
                length = float(geometry.length())
            conduits.append({
                "link_id": str(self.attr(feature, ["cond_id", "link_id", "id", "ID"], feature.id())),
                "from_node": from_node, "to_node": to_node, "length": float(length or 0.0),
            })
            degree_out[from_node] = degree_out.get(from_node, 0) + 1
            degree_in[to_node] = degree_in.get(to_node, 0) + 1
        self.imported_existing_branches = self._build_existing_network_branches(nodes, conduits)
        self.imported_existing_is_branched = any(v > 1 for v in list(degree_in.values()) + list(degree_out.values()))
        if hasattr(self, "cmb_existing_branch"):
            self.cmb_existing_branch.blockSignals(True)
            self.cmb_existing_branch.clear()
            for branch_index, branch in enumerate(self.imported_existing_branches):
                self.cmb_existing_branch.addItem(branch["label"], branch_index)
            self.cmb_existing_branch.setEnabled(bool(self.imported_existing_branches))
            self.cmb_existing_branch.blockSignals(False)
            self._update_existing_branch_profile_mode()
        return self.imported_existing_branches

    def import_existing_network(self):
        """Normalize sparse existing node/conduit layers for profile editing and SWMM."""
        self._clear_existing_branch_highlight()
        try:
            node_layer = self.get_layer(self.cmb_existing_nodes)
            conduit_layer = self.get_layer(self.cmb_existing_conduits)
            if not node_layer or QgsWkbTypes.geometryType(node_layer.wkbType()) != QgsWkbTypes.PointGeometry:
                raise Exception("Select a valid existing point node layer.")
            if not conduit_layer or QgsWkbTypes.geometryType(conduit_layer.wkbType()) != QgsWkbTypes.LineGeometry:
                raise Exception("Select a valid existing line conduit layer.")
            dtm_layer = self.get_layer(self.cmb_existing_dtm) if self.cmb_existing_dtm.currentData() else None
            if dtm_layer is not None and not isinstance(dtm_layer, QgsRasterLayer):
                dtm_layer = None

            mapping_dialog = ExistingNetworkFieldMappingDialog(self, node_layer, conduit_layer)
            if mapping_dialog.exec_() != QDialog.Accepted:
                return
            mapping_all = mapping_dialog.mapping()
            node_mapping = {key.split(".", 1)[1]: value for key, value in mapping_all.items() if key.startswith("node.")}
            conduit_mapping = {key.split(".", 1)[1]: value for key, value in mapping_all.items() if key.startswith("conduit.")}

            snap_tolerance = float(self.spn_existing_snap.value())
            default_depth = float(self.spn_existing_depth.value())
            outdir = self.txt_outdir.text().strip() or os.path.expanduser("~")
            os.makedirs(outdir, exist_ok=True)
            gpkg_path = os.path.join(outdir, "rete_esistente_verificata.gpkg")

            nodes = {}
            node_index = QgsSpatialIndex()
            fid_to_node = {}
            duplicate_ids = 0
            for feature in node_layer.getFeatures():
                geom = feature.geometry()
                if not geom or geom.isEmpty():
                    continue
                point = geom.asPoint() if not geom.isMultipart() else geom.asMultiPoint()[0]
                raw_id = self._mapped_value(feature, node_mapping, "node_id", None)
                node_id = str(raw_id).strip() if raw_id not in (None, "") else f"N_{feature.id()}"
                if node_id in nodes:
                    duplicate_ids += 1
                    node_id = f"{node_id}_{feature.id()}"
                ground = _to_float(self._mapped_value(feature, node_mapping, "ground", None), None)
                invert = _to_float(self._mapped_value(feature, node_mapping, "invert", None), None)
                depth = _to_float(self._mapped_value(feature, node_mapping, "depth", None), None)
                ground_source = "attribute" if ground is not None else "missing"
                invert_source = "attribute" if invert is not None else "missing"
                if ground is None and dtm_layer is not None:
                    ground = self.sample_dtm_value(dtm_layer, QgsPointXY(point), node_layer.crs())
                    if ground is not None:
                        ground_source = "DTM"
                if ground is None and invert is not None and depth is not None:
                    ground = float(invert) + float(depth)
                    ground_source = "invert+depth"
                nodes[node_id] = {
                    "feature": feature,
                    "geometry": QgsGeometry(geom),
                    "point": QgsPointXY(point),
                    "ground": ground,
                    "invert": invert,
                    "depth": depth,
                    "ground_source": ground_source,
                    "invert_source": invert_source,
                    "invert_candidates": [],
                    "incoming": 0,
                    "outgoing": 0,
                    "pk": None,
                    "diameter": None,
                    "material": "",
                    "ref_length": 0.0,
                    "ref_slope": None,
                    "qa": [],
                }
                node_index.addFeature(feature)
                fid_to_node[feature.id()] = node_id

            if len(nodes) < 2:
                raise Exception("The existing node layer must contain at least two valid points.")

            conduit_to_node_transform = None
            if conduit_layer.crs() != node_layer.crs():
                conduit_to_node_transform = QgsCoordinateTransform(
                    conduit_layer.crs(), node_layer.crs(), QgsProject.instance()
                )

            def nearest_node(point):
                query = QgsPointXY(point)
                if conduit_to_node_transform is not None:
                    query = QgsPointXY(conduit_to_node_transform.transform(query))
                nearest_ids = node_index.nearestNeighbor(query, 1)
                if not nearest_ids:
                    return None, None
                fid = nearest_ids[0]
                node_id = fid_to_node.get(fid)
                if not node_id:
                    return None, None
                distance = nodes[node_id]["point"].distance(query)
                return (node_id, distance) if distance <= snap_tolerance else (None, distance)

            conduits = []
            conduit_ids = set()
            unresolved_links = 0
            for feature in conduit_layer.getFeatures():
                geom = feature.geometry()
                line = self.first_polyline(geom) if geom and not geom.isEmpty() else None
                if not line or len(line) < 2:
                    continue
                link_id_raw = self._mapped_value(feature, conduit_mapping, "link_id", None)
                link_id = str(link_id_raw).strip() if link_id_raw not in (None, "") else f"C_{feature.id()}"
                if link_id in conduit_ids:
                    link_id = f"{link_id}_{feature.id()}"
                conduit_ids.add(link_id)
                from_raw = self._mapped_value(feature, conduit_mapping, "from_node", None)
                to_raw = self._mapped_value(feature, conduit_mapping, "to_node", None)
                from_node = str(from_raw).strip() if from_raw not in (None, "") else ""
                to_node = str(to_raw).strip() if to_raw not in (None, "") else ""
                topology_source = "fields"
                if from_node not in nodes:
                    from_node, _distance = nearest_node(line[0])
                    topology_source = "geometry_snap"
                if to_node not in nodes:
                    to_node, _distance = nearest_node(line[-1])
                    topology_source = "geometry_snap"
                if not from_node or not to_node or from_node == to_node:
                    unresolved_links += 1
                    continue

                z_from = _to_float(self._mapped_value(feature, conduit_mapping, "z_from", None), None)
                z_to = _to_float(self._mapped_value(feature, conduit_mapping, "z_to", None), None)
                if z_from is not None:
                    nodes[from_node]["invert_candidates"].append(float(z_from))
                if z_to is not None:
                    nodes[to_node]["invert_candidates"].append(float(z_to))
                length_geom = float(geom.length())
                length = _to_float(self._mapped_value(feature, conduit_mapping, "length", None), None)
                if length is None or length <= 0:
                    length = length_geom
                diameter = _to_float(self._mapped_value(feature, conduit_mapping, "diameter", None), None)
                if diameter is None or diameter <= 0:
                    diameter = None
                    diameter_source = "missing"
                    diameter_inferred = True
                else:
                    diameter = float(diameter)
                    diameter_source = "attribute"
                    diameter_inferred = False
                roughness = _to_float(self._mapped_value(feature, conduit_mapping, "roughness", None), 0.013)
                slope = _to_float(self._mapped_value(feature, conduit_mapping, "slope", None), None)
                material = self._mapped_value(feature, conduit_mapping, "material", "")
                conduits.append({
                    "feature": feature,
                    "geometry": QgsGeometry(geom),
                    "link_id": link_id,
                    "from_node": from_node,
                    "to_node": to_node,
                    "z_from": z_from,
                    "z_to": z_to,
                    "length": max(float(length), 0.001),
                    "diameter": diameter,
                    "diameter_source": diameter_source,
                    "diameter_inferred": diameter_inferred,
                    "roughness": float(roughness or 0.013),
                    "slope": slope,
                    "material": str(material or ""),
                    "topology_source": topology_source,
                    "qa": [],
                })
                nodes[from_node]["outgoing"] += 1
                nodes[to_node]["incoming"] += 1
                for related_node in (nodes[from_node], nodes[to_node]):
                    if not related_node["material"]:
                        related_node["material"] = str(material or "")
                    if related_node["ref_length"] <= 0:
                        related_node["ref_length"] = max(float(length), 0.001)
                    if related_node["ref_slope"] is None and slope is not None:
                        related_node["ref_slope"] = float(slope)

            if not conduits:
                raise Exception("No valid conduit could be connected to the selected nodes within the snap tolerance.")

            # Resolve every missing diameter from the immediately adjacent
            # upstream/downstream conduits. The larger known diameter is used.
            # Repeating the pass allows the rule to propagate through short
            # incomplete sequences without ever introducing a default value.
            incoming_conduits = {}
            outgoing_conduits = {}
            for conduit in conduits:
                incoming_conduits.setdefault(conduit["to_node"], []).append(conduit)
                outgoing_conduits.setdefault(conduit["from_node"], []).append(conduit)
            changed = True
            while changed:
                changed = False
                for conduit in conduits:
                    if not conduit["diameter_inferred"]:
                        continue
                    upstream_values = [
                        other["diameter"] for other in incoming_conduits.get(conduit["from_node"], [])
                        if other is not conduit and other["diameter"] is not None
                    ]
                    downstream_values = [
                        other["diameter"] for other in outgoing_conduits.get(conduit["to_node"], [])
                        if other is not conduit and other["diameter"] is not None
                    ]
                    adjacent_values = upstream_values + downstream_values
                    if adjacent_values:
                        candidate = max(float(value) for value in adjacent_values)
                        if conduit["diameter"] is None or candidate > float(conduit["diameter"]) + 1e-12:
                            conduit["diameter"] = candidate
                            conduit["diameter_source"] = "max_adjacent"
                            if "DIAMETER_FROM_ADJACENT" not in conduit["qa"]:
                                conduit["qa"].append("DIAMETER_FROM_ADJACENT")
                            changed = True

            unresolved_diameters = []
            for conduit in conduits:
                if conduit["diameter"] is None:
                    unresolved_diameters.append(conduit["link_id"])
                    conduit["diameter_source"] = "to_complete_in_profile"
                    if "MISSING_DIAMETER" not in conduit["qa"]:
                        conduit["qa"].append("MISSING_DIAMETER")

            for conduit in conduits:
                for related_node in (nodes[conduit["from_node"]], nodes[conduit["to_node"]]):
                    if related_node["diameter"] is None and conduit["diameter"] is not None:
                        related_node["diameter"] = float(conduit["diameter"])

            for node_id, node in nodes.items():
                if node["invert"] is None and node["invert_candidates"]:
                    node["invert"] = sum(node["invert_candidates"]) / len(node["invert_candidates"])
                    node["invert_source"] = "conduit"
                if node["ground"] is None and node["invert"] is not None:
                    node["ground"] = float(node["invert"]) + (float(node["depth"]) if node["depth"] is not None else default_depth)
                    node["ground_source"] = "invert+default_depth"
                if node["invert"] is None and node["ground"] is not None:
                    node["invert"] = float(node["ground"]) - (float(node["depth"]) if node["depth"] is not None else default_depth)
                    node["invert_source"] = "ground-default_depth"
                if node["ground"] is None and node["invert"] is None:
                    node["ground"] = 0.0
                    node["invert"] = -default_depth
                    node["ground_source"] = "unresolved_default"
                    node["invert_source"] = "unresolved_default"
                    node["qa"].append("CHECK_ELEVATIONS")
                node["depth"] = max(float(node["ground"]) - float(node["invert"]), 0.0)
                if node["incoming"] == 0:
                    node["qa"].append("UPSTREAM_ROOT")
                if node["outgoing"] == 0:
                    node["qa"].append("TERMINAL_NODE")

            # Fill conduit end elevations and calculate a topological distance from upstream roots.
            adjacency = {}
            indegree = {node_id: 0 for node_id in nodes}
            for conduit in conduits:
                conduit["z_from"] = float(conduit["z_from"]) if conduit["z_from"] is not None else float(nodes[conduit["from_node"]]["invert"])
                conduit["z_to"] = float(conduit["z_to"]) if conduit["z_to"] is not None else float(nodes[conduit["to_node"]]["invert"])
                calculated_slope = (conduit["z_from"] - conduit["z_to"]) / conduit["length"]
                conduit["slope"] = float(conduit["slope"]) if conduit["slope"] is not None else calculated_slope
                if calculated_slope < 0:
                    conduit["qa"].append("ADVERSE_SLOPE")
                adjacency.setdefault(conduit["from_node"], []).append((conduit["to_node"], conduit["length"]))
                indegree[conduit["to_node"]] = indegree.get(conduit["to_node"], 0) + 1
            queue = [node_id for node_id, degree in indegree.items() if degree == 0]
            for node_id in queue:
                nodes[node_id]["pk"] = 0.0
            pos = 0
            while pos < len(queue):
                current = queue[pos]
                pos += 1
                for downstream, length in adjacency.get(current, []):
                    candidate = float(nodes[current]["pk"] or 0.0) + float(length)
                    if nodes[downstream]["pk"] is None or candidate > nodes[downstream]["pk"]:
                        nodes[downstream]["pk"] = candidate
                    indegree[downstream] -= 1
                    if indegree[downstream] == 0:
                        queue.append(downstream)
            for node in nodes.values():
                if node["pk"] is None:
                    node["pk"] = 0.0
                    node["qa"].append("CYCLE_OR_DISCONNECTED")

            node_fields = QgsFields()
            for name, field_type in [
                ("node_id", QVariant.String), ("elevaz", QVariant.Double), ("ground_elevation", QVariant.Double),
                ("q_scorr", QVariant.Double), ("invert_elevation", QVariant.Double), ("prof_scav", QVariant.Double),
                ("invert_top", QVariant.Double), ("invert_bottom", QVariant.Double), ("has_drop", QVariant.Int),
                ("pk", QVariant.Double), ("Distance", QVariant.Double), ("pendenza", QVariant.Double),
                ("diam_m", QVariant.Double), ("materiale", QVariant.String), ("estradosso", QVariant.Double),
                ("source_ground", QVariant.String),
                ("source_invert", QVariant.String), ("qa_status", QVariant.String), ("original_fid", QVariant.Int),
            ]:
                node_fields.append(QgsField(name, field_type))
            node_mem = QgsVectorLayer(f"Point?crs={node_layer.crs().authid()}", "existing_nodes_verified", "memory")
            node_provider = node_mem.dataProvider(); node_provider.addAttributes(node_fields); node_mem.updateFields()
            for node_id, node in nodes.items():
                output = QgsFeature(node_mem.fields())
                output.setGeometry(node["geometry"])
                output.setAttributes([
                    node_id, node["ground"], node["ground"], node["invert"], node["invert"], node["depth"],
                    node["invert"], node["invert"], 0,
                    node["pk"], node["ref_length"], node["ref_slope"], node["diameter"], node["material"],
                    float(node["invert"]) + float(node["diameter"]) if node["diameter"] is not None else None,
                    node["ground_source"], node["invert_source"],
                    ";".join(node["qa"]) or "OK", int(node["feature"].id()),
                ])
                node_provider.addFeature(output)
            node_mem.updateExtents()

            conduit_fields = QgsFields()
            for name, field_type in [
                ("cond_id", QVariant.String), ("id_monte", QVariant.String), ("id_valle", QVariant.String),
                ("from_node", QVariant.String), ("to_node", QVariant.String), ("z_monte", QVariant.Double),
                ("z_valle", QVariant.Double), ("length", QVariant.Double), ("Lenght", QVariant.Double),
                ("pendenza", QVariant.Double), ("Slope", QVariant.Double), ("diam_m", QVariant.Double),
                ("roughness", QVariant.Double), ("materiale", QVariant.String), ("topology_src", QVariant.String),
                ("diameter_src", QVariant.String), ("edit_source", QVariant.String), ("manual_fields", QVariant.String),
                ("qa_status", QVariant.String), ("original_fid", QVariant.Int),
            ]:
                conduit_fields.append(QgsField(name, field_type))
            conduit_mem = QgsVectorLayer(f"LineString?crs={conduit_layer.crs().authid()}", "existing_conduits_verified", "memory")
            conduit_provider = conduit_mem.dataProvider(); conduit_provider.addAttributes(conduit_fields); conduit_mem.updateFields()
            for conduit in conduits:
                output = QgsFeature(conduit_mem.fields())
                output.setGeometry(conduit["geometry"])
                output.setAttributes([
                    conduit["link_id"], conduit["from_node"], conduit["to_node"], conduit["from_node"], conduit["to_node"],
                    conduit["z_from"], conduit["z_to"], conduit["length"], conduit["length"], conduit["slope"],
                    conduit["slope"], conduit["diameter"], conduit["roughness"], conduit["material"],
                    conduit["topology_source"], conduit["diameter_source"], "automatic", "", ";".join(conduit["qa"]) or "OK",
                    int(conduit["feature"].id()),
                ])
                conduit_provider.addFeature(output)
            conduit_mem.updateExtents()

            self._write_verified_network_layer(node_mem, gpkg_path, "existing_nodes_verified", overwrite_file=True)
            self._write_verified_network_layer(conduit_mem, gpkg_path, "existing_conduits_verified", overwrite_file=False)
            loaded_nodes = QgsVectorLayer(f"{gpkg_path}|layername=existing_nodes_verified", "existing_nodes_verified", "ogr")
            loaded_conduits = QgsVectorLayer(f"{gpkg_path}|layername=existing_conduits_verified", "existing_conduits_verified", "ogr")
            if not loaded_nodes.isValid() or not loaded_conduits.isValid():
                raise Exception("The normalized layers were written but could not be reloaded in QGIS.")
            QgsProject.instance().addMapLayer(loaded_nodes)
            QgsProject.instance().addMapLayer(loaded_conduits)
            self.imported_existing_node_layer_id = loaded_nodes.id()
            self.imported_existing_conduit_layer_id = loaded_conduits.id()
            self.imported_existing_is_branched = any(
                node["incoming"] > 1 or node["outgoing"] > 1 for node in nodes.values()
            )
            self.imported_existing_branches = self._build_existing_network_branches(nodes, conduits)
            self.refresh_layers()
            self._select_layer_in_combo(self.cmb_nodi, loaded_nodes)
            self._select_layer_in_combo(self.cmb_condotte, loaded_conduits)
            self._select_layer_in_combo(self.cmb_main_edit_pozzetti, loaded_nodes)
            terminal_nodes = [node_id for node_id, node in nodes.items() if node["outgoing"] == 0]
            if len(terminal_nodes) == 1:
                self.txt_outfall.setText(terminal_nodes[0])
                self.log_msg(f"Unique terminal node recognized as outfall: {terminal_nodes[0]}.")
            elif len(terminal_nodes) > 1:
                self.log_msg(
                    "Multiple terminal nodes found: " + ", ".join(terminal_nodes) +
                    ". Select the required final outfall(s) in window 4 before simulation."
                )
            self.btn_edit_imported_profile.setEnabled(True)
            self.btn_build_existing_conduits.setEnabled(True)
            self.btn_edit_existing_conduit_fields.setEnabled(True)
            self.cmb_existing_branch.clear()
            for branch_index, branch in enumerate(self.imported_existing_branches):
                self.cmb_existing_branch.addItem(branch["label"], branch_index)
            self.cmb_existing_branch.setEnabled(bool(self.imported_existing_branches))
            self._update_existing_branch_profile_mode()
            status = (
                f"Imported {len(nodes)} nodes and {len(conduits)} conduits; "
                f"identified {len(self.imported_existing_branches)} editable profile branches. "
                f"Diameters to complete in the profile editor: {len(unresolved_diameters)}. "
                f"Unresolved conduits excluded: {unresolved_links}; duplicate node IDs renamed: {duplicate_ids}. "
                f"Output: {gpkg_path}"
            )
            self.lbl_existing_network_status.setText(status)
            self.log_msg(status)
            self.log_msg("The verified layers are now selected as SWMM inputs. Continue in tab 3 to create the catchment, then generate and run the model in tab 4.")
            QMessageBox.information(
                self, "Existing network imported",
                status + "\n\nThe verified layers are already selected as SWMM inputs. You can edit the profile or continue with catchment creation and simulation."
            )
        except Exception as error:
            self.log_msg(f"ERROR importing existing network: {error}")
            QMessageBox.critical(self, "Existing network", str(error))

    def open_imported_conduit_editor(self):
        """Open the manual attribute editor for the complete verified conduit layer."""
        try:
            node_layer = QgsProject.instance().mapLayer(self.imported_existing_node_layer_id)
            conduit_layer = QgsProject.instance().mapLayer(self.imported_existing_conduit_layer_id)
            if node_layer is None or not node_layer.isValid() or conduit_layer is None or not conduit_layer.isValid():
                raise Exception("Import and verify the existing network first.")
            missing_tracking_fields = [
                QgsField(name, QVariant.String)
                for name in ("edit_source", "manual_fields")
                if name not in conduit_layer.fields().names()
            ]
            if missing_tracking_fields:
                conduit_layer.startEditing()
                for field in missing_tracking_fields:
                    if not conduit_layer.addAttribute(field):
                        conduit_layer.rollBack()
                        raise Exception("The manual-edit tracking fields could not be added to the conduit layer.")
                if not conduit_layer.commitChanges():
                    conduit_layer.rollBack()
                    raise Exception("The conduit layer schema could not be updated for manual editing.")
            dialog = ExistingConduitEditorDialog(self, conduit_layer, node_layer)
            if dialog.exec_() == QDialog.Accepted:
                self._select_layer_in_combo(self.cmb_nodi, node_layer)
                self._select_layer_in_combo(self.cmb_condotte, conduit_layer)
                status = (
                    "Manual conduit fields saved. Run 'Create/update verified conduits' "
                    "to validate the complete network before the SWMM simulation."
                )
                self.lbl_existing_network_status.setText(status)
                self.log_msg(status)
        except Exception as error:
            QMessageBox.critical(self, "Conduit field editor", str(error))

    def create_or_update_imported_network_conduits(self):
        """Complete the verified conduit layer from the corrected master nodes."""
        self._clear_existing_branch_highlight()
        try:
            node_layer = QgsProject.instance().mapLayer(self.imported_existing_node_layer_id)
            conduit_layer = QgsProject.instance().mapLayer(self.imported_existing_conduit_layer_id)
            if node_layer is None or not node_layer.isValid():
                raise Exception("Import and verify the existing node layer first.")
            if conduit_layer is None or not conduit_layer.isValid():
                raise Exception("Import and verify the existing conduit layer first.")

            nodes = {}
            unresolved_nodes = []
            for feature in node_layer.getFeatures():
                node_id = self.attr(feature, ["node_id", "NODE_ID", "id", "ID"])
                if node_id is None:
                    continue
                ground = self.attr_float(feature, ["ground_elevation", "elevaz", "quota_terr"], None)
                invert = self.attr_float(feature, ["invert_elevation", "q_scorr", "quota_fondo"], None)
                invert_top = self.attr_float(feature, ["invert_top"], invert)
                invert_bottom = self.attr_float(feature, ["invert_bottom"], invert)
                diameter = self.attr_float(feature, ["diam_m", "D", "diametro"], None)
                if ground is None or invert is None:
                    unresolved_nodes.append(str(node_id))
                nodes[str(node_id)] = {
                    "ground": ground,
                    "invert": invert,
                    "invert_top": invert_top if invert_top is not None else invert,
                    "invert_bottom": invert_bottom if invert_bottom is not None else invert,
                    # ``has_drop`` is persisted by the profile editor.  The
                    # elevation comparison also keeps projects saved with an
                    # earlier build compatible, where the flag may be absent
                    # but the two profile levels are already available.
                    "has_drop": (
                        bool(_to_float(self.attr(feature, ["has_drop"], 0), 0.0))
                        or (
                            invert_top is not None and invert_bottom is not None
                            and abs(float(invert_top) - float(invert_bottom)) > 1e-9
                        )
                    ),
                    "profile_levels": (
                        "invert_top" in feature.fields().names()
                        and "invert_bottom" in feature.fields().names()
                        and invert_top is not None and invert_bottom is not None
                    ),
                    "diameter": diameter,
                    "material": self.attr(feature, ["materiale", "MATERIALE"], ""),
                }
            if unresolved_nodes:
                raise Exception(
                    "The following nodes still have incomplete elevations: "
                    + ", ".join(unresolved_nodes[:20])
                    + ("..." if len(unresolved_nodes) > 20 else "")
                    + ". Open and save the corresponding profile branches first."
                )

            field_names = conduit_layer.fields().names()
            indexes = {name: conduit_layer.fields().indexFromName(name) for name in field_names}
            unresolved_conduits = []
            updated = 0
            conduit_layer.startEditing()
            for feature in conduit_layer.getFeatures():
                conduit_id = str(self.attr(feature, ["cond_id", "COND_ID", "link_id", "id", "ID"], feature.id()))
                from_node = self.attr(feature, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE"])
                to_node = self.attr(feature, ["id_valle", "ID_VALLE", "to_node", "TO_NODE"])
                upstream = nodes.get(str(from_node)) if from_node is not None else None
                downstream = nodes.get(str(to_node)) if to_node is not None else None
                geometry = feature.geometry()
                if upstream is None or downstream is None or geometry is None or geometry.isEmpty():
                    unresolved_conduits.append(conduit_id)
                    continue
                edit_source = (
                    str(feature["edit_source"] or "").strip().lower()
                    if "edit_source" in field_names else ""
                )
                # Conduits of a branch added with section D keep the inverts,
                # slope, diameter and material computed by their own profile
                # (e.g. a branch entering the existing manhole above its bottom).
                new_branch = edit_source == "new_branch"
                manual_edit = edit_source == "manual" or new_branch
                qa_status = (
                    str(feature["qa_status"] or "").strip().upper()
                    if "qa_status" in field_names else ""
                )
                profile_edit = (
                    edit_source == "profile_editor"
                    or qa_status.startswith("EDITED_PROFILE_")
                )
                length = self.attr_float(feature, ["length", "Lenght"], None) if manual_edit else None
                if length is None:
                    length = float(geometry.length())
                if length <= 0:
                    unresolved_conduits.append(conduit_id)
                    continue
                # Same aggregation used by Create a new network:
                # - outgoing conduit upstream elevation = lower node row;
                # - incoming conduit downstream elevation = higher node row.
                #
                # A saved profile drop must override stale endpoint values on
                # conduits previously marked as manual.  Manual values remain
                # authoritative only at endpoints which are not affected by a
                # drop.  This is deliberately resolved per endpoint because a
                # conduit can enter a drop node, leave a drop node, or do both.
                if manual_edit:
                    z_from = self.attr_float(feature, ["z_monte"], None)
                    z_to = self.attr_float(feature, ["z_valle"], None)
                elif upstream["profile_levels"] or downstream["profile_levels"]:
                    z_from = upstream["invert_bottom"]
                    z_to = downstream["invert_top"]
                elif profile_edit:
                    z_from = self.attr_float(feature, ["z_monte"], None)
                    z_to = self.attr_float(feature, ["z_valle"], None)
                else:
                    z_from = None
                    z_to = None
                if upstream["has_drop"]:
                    z_from = upstream["invert_bottom"]
                if downstream["has_drop"]:
                    z_to = downstream["invert_top"]
                if z_from is None:
                    z_from = upstream["invert_bottom"]
                if z_to is None:
                    z_to = downstream["invert_top"]
                diameter = self.attr_float(feature, ["diam_m", "D", "diametro"], None)
                if diameter is None:
                    adjacent = [value for value in (upstream["diameter"], downstream["diameter"]) if value is not None]
                    diameter = max(adjacent) if adjacent else None
                if diameter is None or diameter <= 0:
                    unresolved_conduits.append(conduit_id)
                endpoint_drop = upstream["has_drop"] or downstream["has_drop"]
                slope = (
                    self.attr_float(feature, ["pendenza", "Slope"], None)
                    if manual_edit and not endpoint_drop else None
                )
                if slope is None:
                    slope = (float(z_from) - float(z_to)) / length
                values = {
                    "z_monte": z_from, "z_valle": z_to,
                    "length": length, "Lenght": length,
                    "pendenza": slope, "Slope": slope,
                    "diam_m": diameter,
                    "materiale": self.attr(feature, ["materiale"], "") if manual_edit else (upstream["material"] or downstream["material"]),
                    "diameter_src": ("profile_editor" if new_branch else "manual") if manual_edit and diameter is not None else ("profile_editor" if diameter is not None else "to_complete_in_profile"),
                    "edit_source": edit_source if manual_edit else ("profile_editor" if profile_edit else "automatic"),
                    "qa_status": "READY_FOR_SWMM" if diameter is not None else "MISSING_DIAMETER",
                }
                for field_name, value in values.items():
                    field_index = indexes.get(field_name, -1)
                    if field_index >= 0:
                        conduit_layer.changeAttributeValue(feature.id(), field_index, value)
                updated += 1

            if not conduit_layer.commitChanges():
                conduit_layer.rollBack()
                raise Exception("The verified conduit layer could not be updated.")
            conduit_layer.triggerRepaint()
            node_layer.triggerRepaint()
            self.refresh_layers()
            self._select_layer_in_combo(self.cmb_nodi, node_layer)
            self._select_layer_in_combo(self.cmb_condotte, conduit_layer)

            if unresolved_conduits:
                unique_unresolved = list(dict.fromkeys(unresolved_conduits))
                raise Exception(
                    f"Updated {updated} conduits, but the network is not ready for simulation. "
                    "Complete topology or diameter for: "
                    + ", ".join(unique_unresolved[:20])
                    + ("..." if len(unique_unresolved) > 20 else "")
                )

            status = (
                f"Verified network ready for SWMM: {len(nodes)} nodes and {updated} conduits. "
                "The complete node and conduit layers are selected as simulation inputs."
            )
            self.lbl_existing_network_status.setText(status)
            self.log_msg(status)
            QMessageBox.information(self, "Verified conduits", status)
        except Exception as error:
            self.log_msg(f"ERROR creating verified conduits: {error}")
            QMessageBox.critical(self, "Verified conduits", str(error))

    def _existing_branch_data_status(self, branch):
        """Classify the selected branch from its actual invert data provenance."""
        master = QgsProject.instance().mapLayer(self.imported_existing_node_layer_id) if self.imported_existing_node_layer_id else None
        if master is None or not master.isValid() or branch is None:
            return {"mode": "rebuild", "known": 0, "total": 0, "missing": []}
        by_node = {}
        for feature in master.getFeatures():
            node_id = self.attr(feature, ["node_id", "NODE_ID", "id", "ID"])
            if node_id is not None:
                by_node[str(node_id)] = feature
        known = 0
        missing = []
        for node_id in branch.get("node_ids", []):
            feature = by_node.get(str(node_id))
            invert = self.attr_float(feature, ["invert_elevation", "q_scorr", "quota_fondo"], None) if feature is not None else None
            source = str(self.attr(feature, ["source_invert"], "") or "").strip().lower() if feature is not None else ""
            reliable = invert is not None and (
                source in ("attribute", "conduit", "new_branch") or source.startswith("profile_editor")
            )
            if reliable:
                known += 1
            else:
                missing.append(str(node_id))
        total = len(branch.get("node_ids", []))
        mode = "rebuild" if known == 0 else ("review" if known == total and total > 0 else "assisted")
        return {"mode": mode, "known": known, "total": total, "missing": missing}

    def _selected_existing_profile_mode(self, branch):
        selected = self.cmb_existing_profile_mode.currentData() if hasattr(self, "cmb_existing_profile_mode") else "auto"
        return self._existing_branch_data_status(branch)["mode"] if selected in (None, "", "auto") else str(selected)

    def _clear_existing_branch_highlight(self):
        """Remove the temporary map highlight of the selected verified branch."""
        for item in list(getattr(self, "existing_branch_highlight_items", []) or []):
            try:
                self.canvas.scene().removeItem(item)
            except Exception:
                try:
                    item.hide()
                except Exception:
                    pass
        self.existing_branch_highlight_items = []
        try:
            self.canvas.refresh()
        except Exception:
            pass

    def _highlight_selected_existing_branch(self, branch):
        """Highlight one topological branch without changing layer selections."""
        self._clear_existing_branch_highlight()
        if not branch:
            return 0
        conduit_layer = (
            QgsProject.instance().mapLayer(self.imported_existing_conduit_layer_id)
            if self.imported_existing_conduit_layer_id else None
        )
        node_layer = (
            QgsProject.instance().mapLayer(self.imported_existing_node_layer_id)
            if self.imported_existing_node_layer_id else None
        )
        if conduit_layer is None or not conduit_layer.isValid():
            return 0

        edge_ids = {str(value) for value in branch.get("edge_ids", [])}
        branch_nodes = [str(value) for value in branch.get("node_ids", [])]
        edge_pairs = set(zip(branch_nodes[:-1], branch_nodes[1:]))
        matched = []
        for feature in conduit_layer.getFeatures():
            conduit_id = self.attr(feature, ["cond_id", "COND_ID", "link_id", "id", "ID"])
            from_node = self.attr(feature, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE"])
            to_node = self.attr(feature, ["id_valle", "ID_VALLE", "to_node", "TO_NODE"])
            if (
                (conduit_id is not None and str(conduit_id) in edge_ids)
                or (
                    from_node is not None and to_node is not None
                    and (str(from_node), str(to_node)) in edge_pairs
                )
            ):
                geometry = feature.geometry()
                if geometry is not None and not geometry.isEmpty():
                    matched.append(QgsGeometry(geometry))
        if not matched:
            return 0

        rubber = QgsRubberBand(self.canvas, QgsWkbTypes.LineGeometry)
        rubber.setColor(QColor(255, 120, 0, 225))
        rubber.setWidth(6)
        for geometry in matched:
            rubber.addGeometry(geometry, conduit_layer)
        rubber.show()
        self.existing_branch_highlight_items.append(rubber)

        if node_layer is not None and node_layer.isValid():
            node_features = {}
            for feature in node_layer.getFeatures():
                node_id = self.attr(feature, ["node_id", "NODE_ID", "id", "ID"])
                if node_id is not None and str(node_id) in branch_nodes:
                    node_features[str(node_id)] = feature
            for position, node_id in enumerate(branch_nodes):
                feature = node_features.get(node_id)
                geometry = feature.geometry() if feature is not None else None
                if geometry is None or geometry.isEmpty():
                    continue
                point = geometry.asMultiPoint()[0] if geometry.isMultipart() else geometry.asPoint()
                marker = QgsVertexMarker(self.canvas)
                endpoint = position in (0, len(branch_nodes) - 1)
                marker.setIconType(QgsVertexMarker.ICON_BOX if endpoint else QgsVertexMarker.ICON_CIRCLE)
                marker.setIconSize(18 if endpoint else 13)
                marker.setPenWidth(4 if endpoint else 3)
                marker.setColor(QColor(255, 190, 0, 245))
                marker.setCenter(self._preview_canvas_point(point.x(), point.y(), node_layer.crs()))
                marker.show()
                self.existing_branch_highlight_items.append(marker)

        self.canvas.refresh()
        return len(matched)

    def _update_existing_branch_profile_mode(self, *_args):
        if not hasattr(self, "lbl_existing_profile_mode") or not hasattr(self, "cmb_existing_branch"):
            return
        branch_index = self.cmb_existing_branch.currentData()
        if branch_index is None or int(branch_index) < 0 or int(branch_index) >= len(self.imported_existing_branches):
            self._clear_existing_branch_highlight()
            self.lbl_existing_profile_mode.setText(
                "Import the network and select a branch: Sewer Builder will analyse only that branch."
            )
            return
        branch = self.imported_existing_branches[int(branch_index)]
        highlighted_conduits = self._highlight_selected_existing_branch(branch)
        status = self._existing_branch_data_status(branch)
        selected_mode = self._selected_existing_profile_mode(branch)
        titles = {
            "rebuild": "Complete reconstruction",
            "assisted": "Assisted completion",
            "review": "Verify/edit complete profile",
        }
        recommendation = titles.get(status["mode"], status["mode"])
        active = titles.get(selected_mode, selected_mode)
        missing_text = ", ".join(status["missing"][:8])
        if len(status["missing"]) > 8:
            missing_text += ", ..."
        detail = (
            f"Selected branch: {status['known']} reliable invert elevations out of {status['total']}. "
            f"Recommended mode: {recommendation}. Active mode: {active}."
        )
        if missing_text:
            detail += f" Nodes to reconstruct: {missing_text}."
        if highlighted_conduits:
            detail += f" The selected branch is highlighted on the map ({highlighted_conduits} conduits)."
        self.lbl_existing_profile_mode.setText(detail)

    def open_imported_network_profile(self):
        try:
            master = QgsProject.instance().mapLayer(self.imported_existing_node_layer_id) if self.imported_existing_node_layer_id else None
            if master is None or not master.isValid():
                raise Exception("Import an existing network first.")
            branch_index = self.cmb_existing_branch.currentData()
            if branch_index is None or int(branch_index) < 0 or int(branch_index) >= len(self.imported_existing_branches):
                raise Exception("Select a valid profile branch.")
            branch = self.imported_existing_branches[int(branch_index)]
            profile_mode = self._selected_existing_profile_mode(branch)
            layer = self._make_existing_branch_profile_layer(branch)
            layer.setCustomProperty("sewerbuilder/profile_mode", profile_mode)
            QgsProject.instance().addMapLayer(layer)
            self.refresh_layers()
            self._select_layer_in_combo(self.cmb_nodi, layer)
            self.log_msg(f"Opening profile {branch['label']} in mode '{profile_mode}' without the other network branches.")
            self.calculate_profile_from_nodes(allow_manual_nodes=True, profile_mode=profile_mode)
        except Exception as error:
            QMessageBox.critical(self, "Existing network profile", str(error))

    def regen_segments_from_profile_combo(self, combo):
        """Regenerate conduits using the computed manhole layer selected in the correction section."""
        try:
            lyr = self.get_layer(combo)
            if not lyr or QgsWkbTypes.geometryType(lyr.wkbType()) != QgsWkbTypes.PointGeometry:
                raise Exception('Select a valid manhole_calculated point layer in the correction section.')
            if not self._select_layer_in_combo(self.cmb_nodi, lyr):
                self.refresh_layers()
                self._select_layer_in_combo(self.cmb_nodi, lyr)
            self.log_msg(f"Regenerating conduits from the existing profile: {lyr.name()}")
            self.create_segments_from_profile_nodes()
        except Exception as e:
            self.log_msg(f"Error regenerating conduits from the existing profile: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def calculate_profile_from_nodes(self, allow_manual_nodes=True, profile_mode="standard"):
        """Open the full longitudinal profile editor integrated in QGIS.

        The editor preserves the workflow of the desktop Sewer Builder application:
        downstream-to-upstream computation, slope editing, invert drops, diameter
        upgrades, undo operations, checks and output generation.
        """
        try:
            nodi_layer = self.get_layer(self.cmb_nodi)
            if not nodi_layer or QgsWkbTypes.geometryType(nodi_layer.wkbType()) != QgsWkbTypes.PointGeometry:
                raise Exception('Select the manhole point layer to compute/edit.')
            outdir = self.txt_outdir.text().strip() or os.path.expanduser("~")
            dlg = ProfileEditorDialog(
                self, nodi_layer, outdir, self,
                allow_manual_nodes=allow_manual_nodes,
                profile_mode=profile_mode,
            )
            # The editor must be non-modal: this allows the "Add node on map"
            # button to activate an actual map tool on the QGIS canvas. With
            # exec_(), the dialog remains modal and the canvas does not receive
            # mouse clicks.
            dlg.setModal(False)
            dlg.setWindowModality(Qt.NonModal)
            dlg.setAttribute(Qt.WA_DeleteOnClose, True)
            self._profile_editor_dialog = dlg
            dlg.show()
            dlg.raise_()
        except Exception as e:
            self.log_msg(f"Error opening the profile editor: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def extract_subline(self, geom_line, start_m, end_m):
        if start_m == end_m:
            return None
        reverse = False
        if start_m > end_m:
            start_m, end_m = end_m, start_m
            reverse = True
        pts = []
        if geom_line.isMultipart():
            for part in geom_line.asMultiPolyline() or []:
                pts.extend([QgsPointXY(p) for p in part])
        else:
            pts = [QgsPointXY(p) for p in (geom_line.asPolyline() or [])]
        if len(pts) < 2:
            return None
        total_len = geom_line.length()
        start_m = max(0.0, min(float(start_m), total_len))
        end_m = max(0.0, min(float(end_m), total_len))
        out_pts = []
        cur_m = 0.0
        for i in range(len(pts) - 1):
            p1, p2 = pts[i], pts[i + 1]
            dx, dy = p2.x() - p1.x(), p2.y() - p1.y()
            seg_len = math.hypot(dx, dy)
            if seg_len <= 0:
                continue
            next_m = cur_m + seg_len
            if next_m < start_m:
                cur_m = next_m
                continue
            if cur_m > end_m:
                break
            local_start = max(start_m, cur_m)
            local_end = min(end_m, next_m)
            t0 = (local_start - cur_m) / seg_len
            t1 = (local_end - cur_m) / seg_len
            sp = QgsPointXY(p1.x() + dx * t0, p1.y() + dy * t0)
            ep = QgsPointXY(p1.x() + dx * t1, p1.y() + dy * t1)
            if not out_pts or out_pts[-1] != sp:
                out_pts.append(sp)
            out_pts.append(ep)
            cur_m = next_m
            if next_m >= end_m:
                break
        if len(out_pts) < 2:
            return None
        if reverse:
            out_pts.reverse()
        return QgsGeometry.fromPolylineXY(out_pts)

    def _branch_prefix_from_trace(self, trace_layer, line_feat=None):
        """Extract the sewer prefix from the alignment layer or feature, when available.

        The prefix is used to generate readable filenames for the outputs created
        by command 3) Create conduits from manholes, for example
        pipe_calculated_A.gpkg, pipe_calculated_B.gpkg, and so on.
        """
        try:
            if line_feat is not None:
                names = line_feat.fields().names()
                for fld in ["branch", "branch_prefix", "prefisso"]:
                    if fld in names and line_feat[fld] not in [None, ""]:
                        v = re.sub(r"[^A-Za-z0-9]", "", str(line_feat[fld]).strip().upper())
                        if v:
                            return v[:10]
        except Exception:
            pass
        try:
            nm = str(trace_layer.name())
            for pat in [r"tracciato_aggiunto_([A-Za-z0-9]+)", r"pozzetti_.*_([A-Za-z0-9]+)$", r"ramo_([A-Za-z0-9]+)"]:
                m = re.search(pat, nm, re.IGNORECASE)
                if m:
                    v = re.sub(r"[^A-Za-z0-9]", "", m.group(1).strip().upper())
                    if v:
                        return v[:10]
        except Exception:
            pass
        return ""

    def create_segments_from_profile_nodes(self, notify=True):
        """Create linear conduits from the alignment and computed manholes, including upstream/downstream node IDs, invert elevations and slope fields."""
        try:
            trace_layer = self.get_layer(self.cmb_tracciato)
            node_layer = self.get_layer(self.cmb_nodi)
            if not trace_layer or QgsWkbTypes.geometryType(trace_layer.wkbType()) != QgsWkbTypes.LineGeometry:
                raise Exception('Select the design line alignment.')
            if not node_layer or QgsWkbTypes.geometryType(node_layer.wkbType()) != QgsWkbTypes.PointGeometry:
                raise Exception('Select the manhole_calculated layer.')
            line_feat = self.first_selected_or_single_line(trace_layer)
            line_geom = line_feat.geometry()

            branch_prefix = self._branch_prefix_from_trace(trace_layer, line_feat)
            if branch_prefix:
                out_name = f"pipe_calculated_{branch_prefix}.gpkg"
                layer_result_name = f"pipe_calculated_{branch_prefix}"
            else:
                out_name = "pipe_calculated.gpkg"
                layer_result_name = "pipe_calculated"
            out_path = self.auto_output_path(out_name)

            # Aggregate manholes by node_id.
            # This is required to handle invert drops, which are represented in the profile as
            # represented by two rows/points with the same node_id and pk:
            # - z_top    = higher conduit inlet/outlet invert elevation before the drop;
            # - z_bottom = manhole bottom invert elevation after the drop.
            #
            # When creating conduits:
            # - at the upstream node, the conduit starts from z_bottom;
            # - at the downstream node, the conduit reaches z_top.
            # This allows a pipe to enter the receiving pipe above the connection
            # manhole bottom, resulting in a positive SWMM offset.
            node_map = {}
            for f in node_layer.getFeatures():
                pk = self.attr_float(f, ["pk", "PK"], None)
                if pk is None:
                    continue
                nid = self.attr(f, ["node_id", "NODE_ID", "Id", "ID", "id"])
                z = self.attr_float(f, ["q_scorr", "invert_elevation", "quota_fondo"], None)
                if nid is None or z is None:
                    continue
                nid = str(nid)
                z = float(z)
                if nid not in node_map:
                    node_map[nid] = {
                        "node_id": nid,
                        "pk": float(pk),
                        "z_top": z,
                        "z_bottom": z,
                        "materiale": self.attr(f, ["materiale", "MATERIALE"]),
                        "diam_m": self.attr_float(f, ["diam_m", "D", "diametro"], None)
                    }
                else:
                    node_map[nid]["pk"] = min(float(node_map[nid]["pk"]), float(pk))
                    node_map[nid]["z_top"] = max(float(node_map[nid]["z_top"]), z)
                    node_map[nid]["z_bottom"] = min(float(node_map[nid]["z_bottom"]), z)
                    if node_map[nid].get("materiale") in [None, ""]:
                        node_map[nid]["materiale"] = self.attr(f, ["materiale", "MATERIALE"])
                    if node_map[nid].get("diam_m") in [None, ""]:
                        node_map[nid]["diam_m"] = self.attr_float(f, ["diam_m", "D", "diametro"], None)
            nodes = list(node_map.values())
            nodes.sort(key=lambda d: d["pk"])

            # If the pipe alignment snaps to an existing node, that node is NOT
            # created in the pipe manhole layer. However, it is still required as a
            # virtual terminal node to create the last pipe conduit toward the existing node.
            trace_fields = line_feat.fields().names()
            conn_type = str(line_feat["conn_type"]).strip().lower() if "conn_type" in trace_fields and line_feat["conn_type"] not in [None, ""] else ""
            conn_node = str(line_feat["conn_node"]).strip() if "conn_node" in trace_fields and line_feat["conn_node"] not in [None, ""] else ""
            conn_q = None
            if "conn_q" in trace_fields and line_feat["conn_q"] not in [None, ""]:
                try:
                    conn_q = float(line_feat["conn_q"])
                except Exception:
                    conn_q = None
            if conn_type == "node" and conn_node and conn_q is not None:
                line_len = float(line_geom.length())
                if not any(str(n.get("node_id")) == conn_node for n in nodes):
                    mat = nodes[-1].get("materiale") if nodes else ""
                    diam = nodes[-1].get("diam_m") if nodes else None
                    nodes.append({
                        "node_id": conn_node,
                        "pk": line_len,
                        "z_top": float(conn_q),
                        "z_bottom": float(conn_q),
                        "materiale": mat,
                        "diam_m": diam,
                        "virtual_existing_node": True,
                    })
                    nodes.sort(key=lambda d: d["pk"])
                    self.log_msg(f"Snapped to existing node {conn_node}: added only as a virtual node to create the terminal conduit, without duplicating it in the pipe manhole layer.")

            if len(nodes) < 2:
                raise Exception('At least 2 nodes with pk and q_scorr are required to create conduits.')

            fields = QgsFields()
            for name, typ in [
                ("cond_id", QVariant.String), ("line_id", QVariant.Int), ("id_monte", QVariant.String), ("id_valle", QVariant.String),
                ("pk_monte", QVariant.Double), ("pk_valle", QVariant.Double), ("z_monte", QVariant.Double), ("z_valle", QVariant.Double),
                ("length", QVariant.Double), ("Lenght", QVariant.Double), ("pendenza", QVariant.Double), ("Slope", QVariant.Double),
                ("materiale", QVariant.String), ("diam_m", QVariant.Double)
            ]:
                fields.append(QgsField(name, typ))
            mem = QgsVectorLayer(f"LineString?crs={trace_layer.crs().authid()}", layer_result_name, "memory")
            pr = mem.dataProvider(); pr.addAttributes(fields); mem.updateFields()

            count = 0
            for i in range(len(nodes) - 1):
                n1, n2 = nodes[i], nodes[i + 1]
                geom = self.extract_subline(line_geom, n1["pk"], n2["pk"])
                if geom is None or geom.isEmpty():
                    continue
                seg_len = geom.length()
                if seg_len <= 0:
                    continue
                z_monte = float(n1.get("z_bottom", n1.get("z_top")))
                z_valle = float(n2.get("z_top", n2.get("z_bottom")))
                slope = (z_monte - z_valle) / seg_len  # m/m
                of = QgsFeature(mem.fields())
                of.setGeometry(geom)
                of["cond_id"] = f"COND_{n1['node_id']}_{n2['node_id']}"
                of["line_id"] = int(line_feat.id())
                of["id_monte"] = n1["node_id"]
                of["id_valle"] = n2["node_id"]
                of["pk_monte"] = round(n1["pk"], 3)
                of["pk_valle"] = round(n2["pk"], 3)
                of["z_monte"] = round(z_monte, 3)
                of["z_valle"] = round(z_valle, 3)
                of["length"] = round(float(seg_len), 3)
                of["Lenght"] = round(float(seg_len), 3)
                of["pendenza"] = round(float(slope), 5)
                of["Slope"] = round(float(slope), 5)
                # The profile editor stores the diameter and material of the
                # segment (i-1) -> i on its downstream row i (as it does for
                # the slope), and verifies it there.  Take them from the
                # downstream node, falling back to the upstream one.
                seg_src = n2 if n2.get("diam_m") not in [None, ""] else n1
                of["materiale"] = str(n2.get("materiale") or n1.get("materiale") or "")
                of["diam_m"] = float(seg_src["diam_m"]) if seg_src.get("diam_m") not in [None, ""] else None
                pr.addFeature(of)
                count += 1
            mem.updateExtents()
            driver = "GPKG" if out_path.lower().endswith(".gpkg") else "ESRI Shapefile"
            # When correcting the profile and regenerating conduits, the file must be
            # replaced rather than appended to or left with old segments.
            # If Windows/QGIS keeps the file in use, writing may fail; in that case,
            # a clear error is shown so the user can remove the old layer.
            if os.path.exists(out_path):
                try:
                    os.remove(out_path)
                except Exception:
                    self.log_msg(f"Warning: could not remove the previous conduit file {out_path}. Remove the layer from the project if the file was not updated.")
            QgsVectorFileWriter.writeAsVectorFormat(mem, out_path, "UTF-8", mem.crs(), driver)
            lyr = QgsVectorLayer(out_path, layer_result_name, "ogr")
            if lyr.isValid():
                QgsProject.instance().addMapLayer(lyr)
                self.refresh_layers()
                idx = self.cmb_condotte.findData(lyr.id())
                if idx >= 0:
                    self.cmb_condotte.setCurrentIndex(idx)
            self.log_msg(f"Created {count} computed conduits ({layer_result_name}): {out_path}")
            if not branch_prefix:
                self.set_collector_workflow_locked(True)
                self.log_msg('Main pipe completed: section A has been locked. Use section B for additional pipes.')
            if notify:
                QMessageBox.information(self, "Sewer Builder", f"Conduits created successfully:\n{out_path}")
        except Exception as e:
            self.log_msg(f"ERROR creating conduits: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def create_pozzetti_file(self):
        'Create a computed manhole layer compatible with the Sewer Builder workflow.\n\n        The function uses:\n        - node layer: point geometry and, when available, elevaz / q_scorr / prof_scav;\n        - conduit layer: id_monte, id_valle, z_monte, z_valle, Slope, Lenght,\n          material and diameter.\n\n        For each node, the main fields used by the SWMM model are created or\n        updated: node_id, elevaz, q_scorr and prof_scav. Additional Sewer Builder\n        profile fields are also added: pk, Distanza, slope, materiale, diam_m\n        and estradosso.\n        '
        try:
            cond_layer = self.get_layer(self.cmb_condotte)
            nodi_layer = self.get_layer(self.cmb_nodi)
            if not cond_layer or not nodi_layer:
                raise Exception('Select a conduit layer and a node/manhole layer first.')

            out_path = self.auto_output_path("manhole_calculated_swmm.gpkg")

            self.log.clear()
            self.log_msg('Creating node/manhole file according to Sewer Builder logic...')

            conduits_info = self.collect_conduit_info_for_pozzetti(cond_layer)
            pk_map = self.compute_pk_map(conduits_info)

            out_fields = QgsFields()
            for name, typ in [
                ("node_id", QVariant.String),
                ("elevaz", QVariant.Double),
                ("q_scorr", QVariant.Double),
                ("prof_scav", QVariant.Double),
                ("pk", QVariant.Double),
                ("Distance", QVariant.Double),
                ("pendenza", QVariant.Double),
                ("materiale", QVariant.String),
                ("diam_m", QVariant.Double),
                ("estradosso", QVariant.Double),
                ("id_monte", QVariant.String),
                ("id_valle", QVariant.String),
                ("note", QVariant.String),
            ]:
                out_fields.append(QgsField(name, typ))

            mem = QgsVectorLayer(f"Point?crs={nodi_layer.crs().authid()}", "manhole_calculated_swmm", "memory")
            pr = mem.dataProvider()
            pr.addAttributes(out_fields)
            mem.updateFields()

            count = 0
            warnings = 0

            for nf in nodi_layer.getFeatures():
                geom = nf.geometry()
                if not geom or geom.isEmpty():
                    continue

                node_id = self.attr(nf, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"])
                if node_id is None:
                    node_id = f"N{nf.id()}"
                node_id = str(node_id)

                out_c = conduits_info["outgoing"].get(node_id, [])
                in_c = conduits_info["incoming"].get(node_id, [])
                ref_c = out_c[0] if out_c else (in_c[0] if in_c else None)

                # Prefer elevations from the node layer; if missing, derive them from conduit elevations.
                q_scorr = self.attr_float(nf, ["q_scorr", "Q_SCORR", "quota_fondo", "invert", "Invert", "invert_elevation", "q_fondo"], None)
                if q_scorr is None:
                    vals = []
                    for c in out_c:
                        if c.get("z_monte") is not None:
                            vals.append(c["z_monte"])
                    for c in in_c:
                        if c.get("z_valle") is not None:
                            vals.append(c["z_valle"])
                    if vals:
                        q_scorr = sum(vals) / len(vals)
                    else:
                        q_scorr = 0.0
                        warnings += 1

                elevaz = self.attr_float(nf, ["elevaz", "ELEVaz", "ELEVAZ", "quota_terr", "Quota_T", "ground_elevation", "ELEVATION", "q_terr"], None)
                prof_scav = self.attr_float(nf, ["prof_scav", "PROF_SCAV", "max_depth", "prof", "excavation_depth", "depth"], None)

                if prof_scav is None and elevaz is not None:
                    prof_scav = max(elevaz - q_scorr, 0.0)
                elif prof_scav is None:
                    prof_scav = 2.0

                if elevaz is None:
                    elevaz = q_scorr + prof_scav

                distanza = ref_c.get("length") if ref_c else 0.0
                pendenza = ref_c.get("slope") if ref_c else None
                materiale = ref_c.get("materiale") if ref_c else ""
                diam_m = ref_c.get("diam_m") if ref_c else None
                estradosso = q_scorr + diam_m if diam_m is not None else None
                id_monte = ref_c.get("from_node") if ref_c else ""
                id_valle = ref_c.get("to_node") if ref_c else ""
                pk = pk_map.get(node_id)
                note = ""
                if len(out_c) > 1:
                    note = f"This node has {len(out_c)} outgoing conduits. The first conduit supplied the conduit attributes."

                of = QgsFeature(mem.fields())
                of.setGeometry(QgsGeometry(geom))
                of["node_id"] = node_id
                of["elevaz"] = float(elevaz)
                of["q_scorr"] = float(q_scorr)
                of["prof_scav"] = float(prof_scav)
                of["pk"] = float(pk) if pk is not None else None
                of["Distance"] = float(distanza) if distanza is not None else 0.0
                of["pendenza"] = float(pendenza) if pendenza is not None else None
                of["materiale"] = str(materiale) if materiale is not None else ""
                of["diam_m"] = float(diam_m) if diam_m is not None else None
                of["estradosso"] = float(estradosso) if estradosso is not None else None
                of["id_monte"] = str(id_monte) if id_monte is not None else ""
                of["id_valle"] = str(id_valle) if id_valle is not None else ""
                of["note"] = note
                pr.addFeature(of)
                count += 1

            mem.updateExtents()

            driver = "GPKG" if out_path.lower().endswith(".gpkg") else "ESRI Shapefile"
            QgsVectorFileWriter.writeAsVectorFormat(mem, out_path, "UTF-8", mem.crs(), driver)

            # Reload the saved layer so the user can immediately use it as the SWMM node layer.
            loaded = QgsVectorLayer(out_path, "manhole_calculated_swmm", "ogr")
            if loaded.isValid():
                QgsProject.instance().addMapLayer(loaded)
                self.refresh_layers()

            self.log_msg(f"Manhole file created: {out_path}")
            self.log_msg(f"Manholes exported: {count}")
            if warnings:
                self.log_msg(f"Warning: the invert could not be reconstructed for {warnings} nodes. Their invert was set to 0.0.")

            QMessageBox.information(self, "SWMM Sewer Builder", f"Manhole file created:\n{out_path}")

        except Exception as e:
            self.log_msg(f"Error creating manholes: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def collect_conduit_info_for_pozzetti(self, cond_layer):
        outgoing = {}
        incoming = {}
        all_conduits = []

        for f in cond_layer.getFeatures():
            geom = f.geometry()
            if not geom or geom.isEmpty():
                continue

            from_node = self.attr(f, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"])
            to_node = self.attr(f, ["id_valle", "ID_VALLE", "to_node", "TO_NODE", "A", "nodo_valle", "to"])
            if from_node is None or to_node is None:
                continue
            from_node = str(from_node)
            to_node = str(to_node)

            cond_id = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
            if cond_id is None:
                cond_id = f"COND_{f.id()}"

            length_field = self.attr_float(f, ["Lenght", "LENGHT", "length", "Length", "LENGTH", "lunghezza"], None)
            length = length_field if length_field and length_field > 0 else geom.length()

            diam_mm = self.attr_float(f, ["diam_mm", "DN", "diametro", "D_mm"], None)
            diam_m = self.attr_float(f, ["D", "diam_m"], None)
            if diam_m is None and diam_mm:
                diam_m = diam_mm / 1000.0

            materiale = self.attr(f, ["materiale", 'Material', "MATERIALE", "mat", "MAT"])
            slope = self.attr_float(f, ["Slope", "SLOPE", "pendenza", "Pendenza"], None)
            z_monte = self.attr_float(f, ["z_monte", "Z_MONTE", "scorr_monte", "q_monte"], None)
            z_valle = self.attr_float(f, ["z_valle", "Z_VALLE", "scorr_valle", "q_valle"], None)

            c = {
                "cond_id": str(cond_id),
                "from_node": from_node,
                "to_node": to_node,
                "length": max(float(length), 0.0),
                "diam_m": diam_m,
                "materiale": materiale or "",
                "slope": slope,
                "z_monte": z_monte,
                "z_valle": z_valle,
            }
            outgoing.setdefault(from_node, []).append(c)
            incoming.setdefault(to_node, []).append(c)
            all_conduits.append(c)

        # Sort by ID to keep results stable when multiple pipes are present.
        for d in (outgoing, incoming):
            for k in d:
                d[k].sort(key=lambda x: x.get("cond_id", ""))

        return {"outgoing": outgoing, "incoming": incoming, "all": all_conduits}

    def compute_pk_map(self, conduits_info):
        """Estimate chainage along the network using id_monte/id_valle and Lenght.

        For networks with multiple pipes, chainage is assigned along the shortest path found
        from source nodes. If the network is closed, the first available node is
        used as the starting point with pk = 0.
        """
        outgoing = conduits_info["outgoing"]
        all_c = conduits_info["all"]
        if not all_c:
            return {}

        froms = {c["from_node"] for c in all_c}
        tos = {c["to_node"] for c in all_c}
        starts = sorted(froms - tos)
        if not starts:
            starts = sorted(froms)[:1]

        pk = {}
        queue = []
        for s in starts:
            pk[s] = 0.0
            queue.append(s)

        while queue:
            node = queue.pop(0)
            base = pk.get(node, 0.0)
            for c in outgoing.get(node, []):
                nxt = c["to_node"]
                cand = base + (c.get("length") or 0.0)
                if nxt not in pk or cand < pk[nxt]:
                    pk[nxt] = cand
                    queue.append(nxt)
        return pk


    def prepare_swmm_inputs_dialog(self):
        """Open the layer merge dialog and create the two consolidated SWMM input layers."""
        try:
            point_layers = []
            line_layers = []
            for lyr in QgsProject.instance().mapLayers().values():
                if not isinstance(lyr, QgsVectorLayer):
                    continue
                gt = QgsWkbTypes.geometryType(lyr.wkbType())
                if gt == QgsWkbTypes.PointGeometry:
                    point_layers.append(lyr)
                elif gt == QgsWkbTypes.LineGeometry:
                    line_layers.append(lyr)
            dlg = MergeSwmmInputsDialog(self, point_layers, line_layers, self.txt_outdir.text().strip() or os.path.expanduser("~"))
            if dlg.exec_() != QDialog.Accepted:
                return
            outdir = dlg.output_dir()
            os.makedirs(outdir, exist_ok=True)
            line_ids = dlg.selected_line_ids()
            point_ids = dlg.selected_point_ids()
            if not line_ids:
                raise Exception('Select at least one conduit/link layer to merge.')
            if not point_ids:
                raise Exception('Select at least one manhole/node layer to merge.')
            line_layers_sel = [QgsProject.instance().mapLayer(i) for i in line_ids if QgsProject.instance().mapLayer(i)]
            point_layers_sel = [QgsProject.instance().mapLayer(i) for i in point_ids if QgsProject.instance().mapLayer(i)]
            lines_path = os.path.join(outdir, dlg.output_lines_name())
            points_path = os.path.join(outdir, dlg.output_points_name())
            if not lines_path.lower().endswith(".gpkg"):
                lines_path += ".gpkg"
            if not points_path.lower().endswith(".gpkg"):
                points_path += ".gpkg"
            merged_lines = self._merge_line_layers_for_swmm(line_layers_sel, lines_path)
            merged_points = self._merge_point_layers_for_swmm(point_layers_sel, points_path)
            self.refresh_layers()
            if merged_lines and merged_lines.isValid():
                idx = self.cmb_condotte.findData(merged_lines.id())
                if idx >= 0:
                    self.cmb_condotte.setCurrentIndex(idx)
            if merged_points and merged_points.isValid():
                idx = self.cmb_nodi.findData(merged_points.id())
                if idx >= 0:
                    self.cmb_nodi.setCurrentIndex(idx)
            self.log_msg(f"SWMM inputs prepared: {lines_path} | {points_path}")
            QMessageBox.information(self, "Input SWMM", "Consolidated files created and set as SWMM model inputs:\n\n" + lines_path + "\n" + points_path)
        except Exception as e:
            self.log_msg(f"SWMM input preparation error: {e}")
            QMessageBox.critical(self, "Error", str(e))

    def _merge_line_layers_for_swmm(self, layers, out_path):
        if not layers:
            return None
        crs = layers[0].crs()
        fields = QgsFields()
        for name, typ in [
            ("cond_id", QVariant.String), ("id_monte", QVariant.String), ("id_valle", QVariant.String),
            ("pk_monte", QVariant.Double), ("pk_valle", QVariant.Double),
            ("z_monte", QVariant.Double), ("z_valle", QVariant.Double),
            ("length", QVariant.Double), ("Lenght", QVariant.Double),
            ("pendenza", QVariant.Double), ("Slope", QVariant.Double),
            ("materiale", QVariant.String), ("diam_m", QVariant.Double), ("source", QVariant.String)
        ]:
            fields.append(QgsField(name, typ))
        mem = QgsVectorLayer(f"LineString?crs={crs.authid()}", "input_swmm_tratte", "memory")
        pr = mem.dataProvider(); pr.addAttributes(fields); mem.updateFields()
        count = 0
        for lyr in layers:
            tr = None
            if lyr.crs() != crs:
                tr = QgsCoordinateTransform(lyr.crs(), crs, QgsProject.instance())
            for f in lyr.getFeatures():
                g = QgsGeometry(f.geometry())
                if not g or g.isEmpty():
                    continue
                if tr:
                    g.transform(tr)
                of = QgsFeature(mem.fields())
                of.setGeometry(g)
                cond = self.attr(f, ["cond_id", "id", "ID"], f"{lyr.name()}_{f.id()}")
                of["cond_id"] = str(cond)
                of["id_monte"] = str(self.attr(f, ["id_monte", "from_node", "FROM_NODE"], ""))
                of["id_valle"] = str(self.attr(f, ["id_valle", "to_node", "TO_NODE"], ""))
                of["pk_monte"] = self.attr_float(f, ["pk_monte"], None)
                of["pk_valle"] = self.attr_float(f, ["pk_valle"], None)
                of["z_monte"] = self.attr_float(f, ["z_monte", "Z_MONTE"], None)
                of["z_valle"] = self.attr_float(f, ["z_valle", "Z_VALLE"], None)
                L = self.attr_float(f, ["Lenght", "length", "LENGTH"], None)
                if L is None:
                    L = float(g.length())
                of["length"] = round(float(L), 3)
                of["Lenght"] = round(float(L), 3)
                sl = self.attr_float(f, ["Slope", "pendenza", "PENDENZA"], None)
                if sl is not None and abs(float(sl)) > 0.5:
                    sl = float(sl) / 100.0
                if sl is None:
                    z_m, z_v = of["z_monte"], of["z_valle"]
                    sl = (float(z_m) - float(z_v)) / float(L) if z_m not in [None, ""] and z_v not in [None, ""] and L else None
                of["pendenza"] = round(float(sl), 5) if sl is not None else None
                of["Slope"] = round(float(sl), 5) if sl is not None else None
                of["materiale"] = str(self.attr(f, ["materiale", "MATERIALE"], ""))
                of["diam_m"] = self.attr_float(f, ["diam_m", "D", "diametro", "diam_mm", "DN"], None)
                dm = of["diam_m"]
                if dm not in [None, ""] and float(dm) > 10:
                    of["diam_m"] = float(dm) / 1000.0
                of["source"] = lyr.name()
                pr.addFeature(of); count += 1
        mem.updateExtents()
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except Exception:
            pass
        QgsVectorFileWriter.writeAsVectorFormat(mem, out_path, "UTF-8", crs, "GPKG")
        out = QgsVectorLayer(out_path, "input_swmm_tratte", "ogr")
        if out.isValid():
            QgsProject.instance().addMapLayer(out)
        self.log_msg(f"Merged {count} conduits into {out_path}")
        return out

    def _merge_point_layers_for_swmm(self, layers, out_path):
        if not layers:
            return None
        crs = layers[0].crs()
        fields = QgsFields()
        for name, typ in [
            ("node_id", QVariant.String), ("ground_elevation", QVariant.Double), ("elevaz", QVariant.Double),
            ("q_scorr", QVariant.Double), ("invert_elevation", QVariant.Double),
            ("prof_scav", QVariant.Double), ("excavation_depth", QVariant.Double),
            ("pk", QVariant.Double), ("Distance", QVariant.Double),
            ("pendenza", QVariant.Double), ("materiale", QVariant.String), ("diam_m", QVariant.Double),
            ("branch", QVariant.String), ("is_conn", QVariant.Int), ("source", QVariant.String)
        ]:
            fields.append(QgsField(name, typ))
        mem = QgsVectorLayer(f"Point?crs={crs.authid()}", "input_swmm_pozzetti", "memory")
        pr = mem.dataProvider(); pr.addAttributes(fields); mem.updateFields()
        by_id = {}
        order = []
        for lyr in layers:
            tr = None
            if lyr.crs() != crs:
                tr = QgsCoordinateTransform(lyr.crs(), crs, QgsProject.instance())
            for f in lyr.getFeatures():
                nid = self.attr(f, ["node_id", "Id", "ID", "id"], None)
                if nid is None or str(nid).strip() == "":
                    nid = f"{lyr.name()}_{f.id()}"
                nid = str(nid).strip()
                g = QgsGeometry(f.geometry())
                if not g or g.isEmpty():
                    continue
                if tr:
                    g.transform(tr)
                of = QgsFeature(mem.fields())
                of.setGeometry(g)
                of["node_id"] = nid
                elev = self.attr_float(f, ["elevaz", "ground_elevation", "quota_terr"], None)
                q = self.attr_float(f, ["q_scorr", "invert_elevation", "quota_fondo", "invert"], None)
                prof = self.attr_float(f, ["prof_scav", "excavation_depth"], None)
                if prof is None and elev is not None and q is not None:
                    prof = float(elev) - float(q)
                of["ground_elevation"] = elev
                of["elevaz"] = elev
                of["q_scorr"] = q
                of["invert_elevation"] = q
                of["prof_scav"] = prof
                of["excavation_depth"] = prof
                of["pk"] = self.attr_float(f, ["pk", "PK"], None)
                of["Distance"] = self.attr_float(f, ["Distance", "distanza"], None)
                sl = self.attr_float(f, ["pendenza", "Slope"], None)
                if sl is not None and abs(float(sl)) > 0.5:
                    sl = float(sl) / 100.0
                of["pendenza"] = sl
                of["materiale"] = str(self.attr(f, ["materiale", "MATERIALE"], ""))
                dm = self.attr_float(f, ["diam_m", "D", "diametro", "diam_mm", "DN"], None)
                if dm is not None and float(dm) > 10:
                    dm = float(dm) / 1000.0
                of["diam_m"] = dm
                of["branch"] = str(self.attr(f, ["branch", "branch_prefix"], ""))
                of["is_conn"] = int(self.attr_float(f, ["is_conn"], 0) or 0)
                of["source"] = lyr.name()
                # Deduplicate by node_id.
                # When an invert drop exists at the same manhole, there may be
                # two rows with the same node_id: a higher conduit inlet elevation
                # and a lower manhole bottom elevation. In SWMM, the node must use
                # the lower value as invert elevation, while the higher value remains
                # on the conduits as z_monte/z_valle and becomes a positive offset.
                if nid not in by_id:
                    by_id[nid] = of; order.append(nid)
                else:
                    old = by_id[nid]
                    old_q = _to_float(old["q_scorr"], None)
                    new_q = _to_float(of["q_scorr"], None)
                    if old_q is None and new_q is not None:
                        by_id[nid] = of
                    elif old_q is not None and new_q is not None and new_q < old_q:
                        by_id[nid] = of
        for nid in order:
            pr.addFeature(by_id[nid])
        mem.updateExtents()
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except Exception:
            pass
        QgsVectorFileWriter.writeAsVectorFormat(mem, out_path, "UTF-8", crs, "GPKG")
        out = QgsVectorLayer(out_path, "input_swmm_pozzetti", "ogr")
        if out.isValid():
            QgsProject.instance().addMapLayer(out)
        self.log_msg(f"Merged {len(order)} manholes or nodes into {out_path}")
        return out

    def _close_temporal_dock(self):
        dock = self.temporal_dock
        self.temporal_dock = None
        if dock is not None and not sip.isdeleted(dock):
            dock.close()

    def _set_temporal_source(self, inp_path=None, out_path=None, node_layer=None):
        self._close_temporal_dock()
        self.temporal_source = None
        if inp_path and out_path and node_layer is not None and os.path.isfile(out_path):
            self.temporal_source = (inp_path, out_path, node_layer.crs())
        self._update_result_actions()

    def open_temporal_swmm_map(self):
        if self.temporal_dock is not None and sip.isdeleted(self.temporal_dock):
            self.temporal_dock = None
        selected = self.cmb_simulation_results.currentData()
        if selected:
            folder, record = selected
            source_out = str(folder / record["out"])
            if self.temporal_source is None or Path(self.temporal_source[1]).resolve() != Path(source_out).resolve():
                crs = QgsCoordinateReferenceSystem()
                crs.createFromWkt(record["crs"])
                self._close_temporal_dock()
                self.temporal_source = (str(folder / record["inp"]), source_out, crs)
        if self.temporal_dock is not None:
            self.temporal_dock.show()
            self.temporal_dock.raise_()
            self.hide()
            return
        if self.temporal_source is None:
            choice = self._choose_saved_archive("Simulations", "simulation.json", "Open simulation")
            if choice is None:
                return
            folder, record = choice
            crs = QgsCoordinateReferenceSystem()
            crs.createFromWkt(record["crs"])
            self.temporal_source = (str(folder / record["inp"]), str(folder / record["out"]), crs)
        try:
            from .temporal_map import TemporalMapDock
            dock = TemporalMapDock(self.iface, *self.temporal_source)
            self.temporal_dock = dock
            dock.closed.connect(lambda: self._temporal_dock_closed(dock))
            dock.destroyed.connect(lambda *_: self._temporal_dock_closed(dock))
            dock.add_layers()
            self.iface.addDockWidget(Qt.RightDockWidgetArea, dock)
            dock.show()
            self.hide()
        except Exception as error:
            self._close_temporal_dock()
            QMessageBox.warning(self, "SWMM temporal map", str(error))

    def _temporal_dock_closed(self, dock):
        if self.temporal_dock is dock:
            self.temporal_dock = None

    def optimize_existing_model(self, mode="conduits"):
        """Run the bounded hydraulic optimiser on an existing INP/RPT pair
        (mode "pumps": pump stations only, diameters unchanged)."""
        dialog = SWMMOptimizationDialog(self.output_dir_path(), self, mode)
        default_rpt = os.path.join(self.output_dir_path(), "modello_swmm.rpt")
        default_inp = os.path.join(self.output_dir_path(), "modello_swmm.inp")
        selected = self.cmb_simulation_results.currentData()
        if selected:
            folder, record = selected
            default_inp = str(folder / record["inp"])
            default_rpt = str(Path(default_inp).with_suffix(".rpt"))
        if os.path.exists(default_rpt):
            dialog.txt_rpt.setText(default_rpt)
        if os.path.exists(default_inp):
            dialog.txt_inp.setText(default_inp)
        if dialog.exec_() != QDialog.Accepted:
            return
        try:
            inp_path = dialog.txt_inp.text().strip()
            rpt_path = dialog.txt_rpt.text().strip()
            output_dir = dialog.txt_output.text().strip()
            if not os.path.isfile(inp_path):
                raise Exception("Select an existing INP file.")
            if not os.path.isfile(rpt_path):
                raise Exception("Select an existing RPT file.")
            if not output_dir:
                raise Exception("Select the trial output folder.")
            settings = dialog.settings()
            from . import optimizer as engine
            conduit_ids = {tokens[0] for _i, tokens, _c in engine.InpDocument.read(inp_path).rows("CONDUITS") if tokens}
            initial = engine.hydraulic_metrics(rpt_path, settings, conduit_ids)
            if not initial.get("reliable", True):
                raise Exception(
                    "The selected report has a flow routing continuity error of {:+.2f} % "
                    "(limit {:.0f} %): the model is numerically unstable, so its results cannot "
                    "be optimized. Fix the model first (e.g. conduits shorter than {:g} m).".format(
                        initial.get("continuity_error_pct") or 0.0,
                        getattr(settings, "max_continuity_error_pct", 5.0), MIN_CONDUIT_LENGTH_M)
                )
            if initial["feasible"]:
                QMessageBox.information(
                    self, "SWMM optimization",
                    "The model already meets the configured thresholds."
                )
                return
            self._set_temporal_source()
            os.makedirs(output_dir, exist_ok=True)
            progress = QProgressDialog("Preparing optimization...", "Cancel", 0, 0, self)
            progress.setWindowTitle("SWMM network optimization")
            progress.setWindowModality(Qt.WindowModal)
            progress.setMinimumDuration(0)
            self._start_swmm_pool(progress, "Optimization cancelled by the user.")

            def update_progress(run, action, metrics):
                progress.setLabelText(
                    "Simulation {}\n{}\nFlooding: {:.3f} m³ - cumulative surcharge: {:.2f}%".format(
                        run, action, metrics["flood_m3"], metrics["overload_pct"]
                    )
                )
                QApplication.processEvents()
                if progress.wasCanceled():
                    raise InterruptedError("Optimization cancelled by the user.")

            self.log_msg(
                "Starting SWMM optimization: {} flooded nodes, {} conduits above {:.1f}% filling.".format(
                    len(initial["flooded_nodes"]), len(initial["critical_links"]), settings.max_fill_pct
                ))
            result = engine.optimize(
                inp_path, rpt_path, output_dir, settings,
                self.run_swmm_with_orifice_flow_limits, update_progress)
            progress.setLabelText("Running the final simulation of the best configuration...")
            QApplication.processEvents()
            final_rpt = os.path.join(output_dir, "modello_swmm_ottimizzato.rpt")
            final_out = os.path.join(output_dir, "modello_swmm_ottimizzato.out")
            # Always run the selected final configuration again. This guarantees
            # that RPT/OUT match the delivered INP even when the search stopped
            # because it exhausted the available diameter catalogue or found no further improvement.
            self.run_swmm_with_orifice_flow_limits(result.best_inp, final_rpt, final_out)
            result.best_rpt = final_rpt
            result.best_out = final_out
            optimization_record = self._write_optimization_manifest(
                output_dir, dialog.mode, inp_path, rpt_path, result, settings, initial, final_rpt, conduit_ids)
            self._set_temporal_source(result.best_inp, final_out, self.get_layer(self.cmb_nodi))
            result_group = (Path(output_dir), "Optimized model")
            if self.temporal_source is not None:
                archive = self._archive_optimized_model(inp_path, result.best_inp, final_rpt, final_out,
                                                        self.temporal_source[2].toWkt(), output_dir)
                if archive is not None:
                    result_group = (archive, None)
                    self._set_temporal_source(str(archive / "modello_swmm_ottimizzato.inp"),
                                              str(archive / "modello_swmm_ottimizzato.out"),
                                              self.get_layer(self.cmb_nodi))
                    self._refresh_simulation_results(preferred=archive)
                    self.log_msg(
                        "Optimized model archived with the simulations: {}. In the temporal map, "
                        "\"Compare simulations\" overlays it on the original run (e.g. pump discharge "
                        "and pumped volume).".format(archive))
                else:
                    folder = Path(final_out).parent.resolve()
                    self.optimized_result = (folder, {"name": "Optimized model", "inp": Path(result.best_inp).name,
                                                       "out": Path(final_out).name,
                                                       "crs": self.temporal_source[2].toWkt(),
                                                       "optimization": str(Path(output_dir).resolve())})
                    self._refresh_simulation_results(preferred=folder)
            self.log_msg("Final simulation of the optimized model completed.")
            try:
                for warning in stability_checks.stability_warnings(result.best_inp, final_rpt, final_out):
                    self.log_msg("WARNING (optimized model): " + warning)
            except Exception as error:
                self.log_msg("Flow stability check skipped: {}".format(error))

            results_loaded = False
            if dialog.chk_load_final_results.isChecked():
                cond_layer = self.get_layer(self.cmb_condotte)
                nodi_layer = self.get_layer(self.cmb_nodi)
                if cond_layer is not None and nodi_layer is not None:
                    self.load_swmm_results_to_project(
                        cond_layer, nodi_layer, final_rpt, output_dir, final_out,
                        orifice_defs=None, pump_defs=None, weir_defs=None,
                        inp_file=result.best_inp,
                        simulation=result_group[0], simulation_name=result_group[1],
                    )
                    results_loaded = True
                    self.log_msg("Final results loaded into the QGIS project.")
                else:
                    self.log_msg(
                        "Final simulation complete. To load the results, "
                        "select the conduit and node layers in the SWMM Input tab."
                    )

            progress.close()
            accepted = sum(1 for trial in result.trials if trial.accepted)
            pump_lines = []
            for pump_id, info in sorted(result.pumps.items()):
                if not info.get("changed"):
                    line = "Pump {}: unchanged".format(pump_id)
                else:
                    line = "Pump station {}: total {:.1f} -> {:.1f} L/s (x{:.2f}), {} duty pump(s) of {:.1f} L/s{}".format(
                        pump_id, info["max_flow"], info["new_max_flow"], info["factor"], info["duty_pumps"],
                        info["flow_per_pump"], " + {} standby".format(info["standby_pumps"]) if info["standby_pumps"] else "")
                    levels = "; ".join("{} start {:.2f} m / stop {:.2f} m".format(p, *lv)
                                       for p, lv in zip(info["pump_ids"], info["levels"]) if lv[0] is not None)
                    if levels:
                        line += ". Levels above the wet-well invert: " + levels
                    if info["wet_well_area_m2"]:
                        line += ". Wet well {:.1f} m²{}".format(
                            info["wet_well_area_m2"],
                            " (x{:.2f})".format(info["wet_well_area_factor"]) if info["wet_well_area_factor"] > 1 else "")
                    if info["useful_volume_m3"]:
                        line += ", useful volume per pump {:.1f} m³".format(info["useful_volume_m3"])
                if info.get("starts_per_hour") is not None and info.get("starts_limit"):
                    line += ". Start-ups: {} per hour (limit {:g}){}".format(
                        info["starts_per_hour"], info["starts_limit"], "" if info["starts_ok"] else " - LIMIT EXCEEDED")
                pump_lines.append(line + ".")
            for pump_id in result.skipped_pumps:
                pump_lines.append("Pump {}: not optimized (ideal pump or unreadable curve).".format(pump_id))
            for line in pump_lines:
                self.log_msg(line)
            if any(info.get("changed") for info in result.pumps.values()):
                self.log_msg("The new pumps, curves, levels and wet-well areas are in the optimized INP; update "
                             "the pump and storage definitions in the plugin to keep them in the next models.")
            self.log_msg(
                "Optimization complete: {} simulations, {} accepted changes, model: {}".format(
                    result.simulations, accepted, result.best_inp
                )
            )
            status = "All thresholds met" if result.feasible else "Best solution found. Some thresholds are still exceeded."
            display_note = (
                "Final results were loaded into the QGIS project."
                if results_loaded else
                "The final RPT and OUT files are in the optimization folder."
            )
            if optimization_record is not None:
                self.log_msg("{} {}".format(status, display_note))
                self.show_optimization(output_dir)
            else:
                QMessageBox.information(
                    self, "SWMM optimization",
                    "{}\n\nOptimization simulations: {}\nAccepted changes: {}\n"
                    "Final simulation: complete\n{}\n{}\n\nOptimized model:\n{}\n\n"
                    "The CSV summary is in the same folder.".format(
                        status, result.simulations, accepted,
                        ("\n" + "\n".join(pump_lines)) if pump_lines else "",
                        display_note, result.best_inp
                    )
                )
        except InterruptedError as error:
            self.log_msg(str(error))
        except Exception as error:
            self.log_msg("Optimization error: {}".format(error))
            self._show_run_error()
            QMessageBox.critical(self, "SWMM optimization error", str(error))
        finally:
            self._stop_swmm_pool()

    def _write_optimization_manifest(self, output_dir, mode, inp_path, rpt_path, result, settings, initial,
                                     final_rpt, conduit_ids):
        """Archive what the optimizer did (optimization.json in its folder), for
        the summary window and the PDF report. Returns the record or None."""
        import dataclasses
        from . import optimizer as engine
        from .coordinated import _jsonable

        try:
            final = engine.hydraulic_metrics(final_rpt, settings, conduit_ids)
            before = engine.read_circular_diameters(inp_path)
            after = engine.read_circular_diameters(result.best_inp)
            lengths = {}
            for _i, tokens, _c in engine.InpDocument.read(inp_path).rows("CONDUITS"):
                try:
                    lengths[tokens[0]] = float(tokens[3])
                except (IndexError, ValueError):
                    pass
            speeds = (final.get("velocity") or {}).get("velocities") or {}
            conduits = [{"id": link, "length_m": lengths.get(link), "old_m": before[link], "new_m": after[link],
                         "changed": abs(after[link] - before[link]) > 1e-9, "v_max_ms": speeds.get(link)}
                        for link in sorted(set(before) & set(after) & set(lengths))]
            keys = ("flood_m3", "overload_pct", "flooded_nodes", "critical_links", "feasible",
                    "continuity_error_pct", "slow_links", "fast_links", "velocity")
            record = {
                "schema": 1, "mode": mode, "name": Path(inp_path).resolve().parent.name if mode else "",
                "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
                "source_inp": str(Path(inp_path).resolve()), "source_rpt": str(Path(rpt_path).resolve()),
                "best_inp": str(Path(result.best_inp).resolve()), "feasible": result.feasible,
                "simulations": result.simulations, "settings": dataclasses.asdict(settings),
                "initial": {k: initial.get(k) for k in keys}, "final": {k: final.get(k) for k in keys},
                "conduits": conduits, "pumps": result.pumps, "skipped_pumps": result.skipped_pumps,
                "trials": [{k: v for k, v in dataclasses.asdict(t).items()
                            if k not in ("inp_path", "rpt_path", "out_path")} for t in result.trials],
            }
            source_manifest = Path(inp_path).resolve().parent / "simulation.json"
            if source_manifest.is_file():
                record["name"] = read_manifest(source_manifest).get("name") or record["name"]
            record["warnings"] = velocity_checks.velocity_warnings(final.get("velocity"))
            for warning in record["warnings"]:
                self.log_msg("WARNING: " + warning)
            record = _jsonable(record)
            write_manifest(output_dir, "optimization.json", record)
            return record
        except Exception as error:  # the summary is a bonus: never lose the optimized model for it
            self.log_msg("The optimization summary could not be saved: {}".format(error))
            return None

    def _archive_optimized_model(self, source_inp, best_inp, final_rpt, final_out, crs_wkt, optimization=None):
        """Copy the optimized model into the Simulations archive, next to the
        original run, so the temporal map can compare the two.

        Scenario settings are taken from the original simulation when it was
        archived, otherwise from the current dialog. Returns the archive
        folder, or None when there is no output folder.
        """
        import shutil

        root = self.txt_outdir.text().strip()
        if not root or not all(os.path.isfile(path) for path in (best_inp, final_out)):
            return None
        source_manifest = Path(source_inp).resolve().parent / "simulation.json"
        source = {}
        if source_manifest.is_file():
            try:
                source = read_manifest(source_manifest)
            except (ValueError, OSError):
                source = {}
        base_name = source.get("name") or Path(source_inp).stem
        name = "Optimized · " + base_name
        archive = new_archive(root, "Simulations", name)
        for path in (best_inp, final_rpt, final_out):
            if os.path.isfile(path):
                shutil.copy2(path, archive / Path(path).name)
        write_manifest(archive, "simulation.json", {
            "schema": 1, "name": name,
            "settings": source.get("settings") or self._scenario_settings(),
            "additions": source.get("additions", self.applied_additions),
            "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
            "revision": source.get("revision"),
            "inp": Path(best_inp).name, "out": Path(final_out).name, "crs": crs_wkt,
            "optimized_from": str(Path(source_inp).resolve()),
            "optimization": str(Path(optimization).resolve()) if optimization else None,
        })
        return archive

    def run_storage_verification(self):
        """Run one rectangular storm per user duration and plot the maximum
        stored volume of every storage node against the duration."""
        from .storage_verification import parse_durations
        try:
            durations = parse_durations(self.txt_storage_durations.text())
        except ValueError as error:
            QMessageBox.warning(self, "Storage verification", str(error))
            return
        self.generate_model(run_simulation=True, storm_durations=durations)

    NETWORK_CHECK_SETTING = "SWMM_Sewer_Builder/network_check_warnings"

    def _log_network_issues(self, issues):
        if not issues:
            self.log_msg("Network check: no problems found.")
            return
        self.log_msg(f"Network check: {network_checks.issue_summary(issues)}.")
        for issue in issues[:40]:
            self.log_msg(f"- {issue['severity'].upper()} {issue['element']} {issue['id']}: {issue['message']}")
        if len(issues) > 40:
            self.log_msg(f"- ... and {len(issues) - 40} more (see the network check window).")

    def _discard_archive(self, archive):
        """Remove the folder of a run that was stopped before writing anything useful."""
        import shutil
        try:
            if archive and Path(archive).is_dir():
                shutil.rmtree(archive, ignore_errors=True)
                parent = Path(archive).parent
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
        except Exception:
            pass

    def _show_network_issues(self, issues, crs, check_only=False):
        """List the network problems; return True to go on with the run.

        Before a run the window opens when there is an error, or a warning
        while "Show warnings before every run" is ticked (default). A row
        zooms the map on the element.
        """
        from qgis.PyQt.QtCore import QSettings
        store = QSettings()
        show_warnings = str(store.value(self.NETWORK_CHECK_SETTING, "true")).lower() in ("true", "1")
        has_errors = any(i["severity"] == network_checks.ERROR for i in issues)
        if not check_only and not has_errors and not show_warnings:
            return True
        if check_only and not issues:
            QMessageBox.information(self, "Network check", "No problems found in the network.")
            return False

        dialog = QDialog(self)
        dialog.setWindowTitle("Network check")
        dialog.resize(860, 460)
        layout = QVBoxLayout(dialog)
        intro = QLabel(
            f"<b>{network_checks.issue_summary(issues).capitalize()}</b> found in the model data. "
            "Click a row to show the element on the map."
            + ("" if check_only else " SWMM can run anyway, but the results may be wrong."))
        intro.setWordWrap(True)
        layout.addWidget(intro)
        table = QTableWidget(len(issues), 4, dialog)
        table.setHorizontalHeaderLabels(["Severity", "Element", "ID", "Problem"])
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setSelectionMode(QTableWidget.SingleSelection)
        table.verticalHeader().setVisible(False)
        for row, issue in enumerate(issues):
            error = issue["severity"] == network_checks.ERROR
            cells = ["Error" if error else "Warning", issue["element"], issue["id"], issue["message"]]
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(issue["message"])
                if col == 0:
                    item.setForeground(QColor("#b3261e" if error else "#8a5a00"))
                table.setItem(row, col, item)
        header = table.horizontalHeader()
        for col in range(3):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        table.setWordWrap(False)
        layout.addWidget(table)
        detail = QLabel("")
        detail.setWordWrap(True)
        detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(detail)

        marker = {"item": None}

        def zoom(row):
            issue = issues[row] if 0 <= row < len(issues) else None
            if not issue or issue.get("x") is None or getattr(self, "canvas", None) is None:
                return
            try:
                point = self._preview_canvas_point(issue["x"], issue["y"], crs)
                if marker["item"] is None:
                    marker["item"] = QgsVertexMarker(self.canvas)
                    marker["item"].setIconType(QgsVertexMarker.ICON_CIRCLE)
                    marker["item"].setIconSize(22)
                    marker["item"].setPenWidth(3)
                    marker["item"].setColor(QColor("#b3261e"))
                marker["item"].setCenter(point)
                marker["item"].show()
                if self.canvas.mapSettings().destinationCrs().isGeographic():
                    self.canvas.setCenter(point)
                else:
                    half = 60.0
                    self.canvas.setExtent(QgsRectangle(point.x() - half, point.y() - half,
                                                       point.x() + half, point.y() + half))
                self.canvas.refresh()
            except Exception:
                pass

        def select(row):
            if 0 <= row < len(issues):
                issue = issues[row]
                detail.setText(f"<b>{issue['element']} {issue['id']}</b>: {issue['message']}")
            zoom(row)

        table.currentCellChanged.connect(lambda row, _c, _pr, _pc: select(row))

        chk = QCheckBox("Show warnings before every run (errors are always shown)")
        chk.setChecked(show_warnings)
        chk.toggled.connect(lambda on: store.setValue(self.NETWORK_CHECK_SETTING, "true" if on else "false"))
        layout.addWidget(chk)
        buttons = QDialogButtonBox(dialog)
        if check_only:
            buttons.addButton(QDialogButtonBox.Close)
            buttons.rejected.connect(dialog.reject)
        else:
            go = buttons.addButton("Run anyway", QDialogButtonBox.AcceptRole)
            stop = buttons.addButton("Stop and fix", QDialogButtonBox.RejectRole)
            (stop if has_errors else go).setDefault(True)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        try:
            result = dialog.exec_()
        finally:
            if marker["item"] is not None:
                try:
                    self.canvas.scene().removeItem(marker["item"])
                except Exception:
                    pass
        return (not check_only) and result == QDialog.Accepted

    def generate_model(self, *, run_simulation=True, storm_durations=None, weir_sizing=None, coordinated=None,
                       check_only=False):
        archive = None
        try:
            cond_layer = self.get_layer(self.cmb_condotte)
            nodi_layer = self.get_layer(self.cmb_nodi)
            if not cond_layer or not nodi_layer:
                raise Exception('Select the conduit layer and the node layer.')

            outdir = self.txt_outdir.text().strip()
            if not outdir:
                raise Exception('Select an output folder.')
            if not check_only and not self._confirm_additions():
                return
            settings = self._scenario_settings()
            fixed = settings["stage_mode"] == "FIXED"
            stage = _to_float(settings["stage"], None) if fixed else None
            if fixed and (stage is None or not math.isfinite(stage)):
                raise ValueError("Enter a valid FIXED outfall elevation.")
            name = self.txt_simulation_name.text().strip() or self._default_scenario_name()
            results_root = outdir
            if check_only:
                collection = "NetworkChecks"
            elif coordinated:
                collection = "CoordinatedSizings"
            elif weir_sizing:
                collection = "WeirSizings"
            elif storm_durations:
                collection = "StorageVerifications"
            else:
                collection = "Simulations" if run_simulation else "Exports"
            archive = new_archive(outdir, collection, name)
            outdir = str(archive)
            applied = self.applied_additions

            self.log.clear()
            self.log_msg("Starting model generation...")

            basin_geom, basin_source = self._resolve_basin_geometry(nodi_layer.crs())
            basin_area_mq = basin_geom.area()
            self.log_msg(
                "Catchment boundary from {}: {:.2f} m² ({:.4f} ha).".format(
                    basin_source, basin_area_mq, basin_area_mq / 10000.0))

            nodi, nodi_features = self.read_nodes(nodi_layer, basin_geom)
            extra_outfall_defs = self.apply_manual_network_additions(nodi, nodi_features, nodi_layer)
            if len(nodi_features) < 2:
                raise Exception('At least 2 nodes are required inside the catchment/model.')
            self.log_msg(f"Nodes in the model: {len(nodi_features)}")
            if extra_outfall_defs:
                self.log_msg(f"Manual outfalls added: {len(extra_outfall_defs)}")

            condotte = self.read_conduits(cond_layer, nodi_layer, nodi)
            manual_condotte = self.get_manual_conduit_definitions(nodi)
            if manual_condotte:
                condotte.extend(manual_condotte)
                self.log_msg(f"Manual conduits added: {len(manual_condotte)}")
            n_shape_overrides = self.apply_conduit_shape_overrides(condotte)
            if n_shape_overrides:
                self.log_msg(f"Conduit shape and size overrides applied: {n_shape_overrides}.")
            seen_cond_ids = set()
            for c in condotte:
                cid = str(c.get("cond_id"))
                if cid in seen_cond_ids:
                    raise Exception(f"Duplicate conduit or link ID in the model: {cid}.")
                seen_cond_ids.add(cid)
            self.log_msg(f"Conduits read: {len(condotte)}")
            if not condotte:
                raise Exception("No valid conduit was read.")

            outfall_node = self.txt_outfall.text().strip()
            self.lbl_outfall_resolved.hide()
            if not outfall_node:
                # The main outfall is the single terminal node of the network,
                # also when outfalls are drawn for weirs or overflows: a drawn
                # outfall must not silently turn the network end into a dead end.
                outfall_node = automatic_outfall_node(
                    condotte,
                    [link for name in ("weir_definitions", "orifice_definitions", "pump_definitions")
                     for link in getattr(self, name, ())],
                    extra_outfall_defs)
                if outfall_node:
                    self.lbl_outfall_resolved.setText(f"Automatically selected: {outfall_node}")
                    self.lbl_outfall_resolved.show()
            if outfall_node and outfall_node not in nodi:
                raise Exception(
                    f"Outfall node '{outfall_node}' is missing from the internal nodes and manual additions. "
                    'Check the node ID field or the catchment boundary.'
                )
            if outfall_node:
                self.log_msg(f"User-defined outfall node: {outfall_node}")
            outfall_ids = set([outfall_node] if outfall_node else []) | {str(o.get("node_id")) for o in extra_outfall_defs}
            storage_defs = self.get_storage_definitions(nodi, outfall_ids)
            if storm_durations and not storage_defs:
                raise ValueError(
                    "The storage verification needs at least one storage node. "
                    "Define it in Manual SWMM additions and apply the changes.")
            if storage_defs:
                self.log_msg(f"User-defined storage nodes: {len(storage_defs)}.")
                for storage_def in storage_defs:
                    self.log_msg(
                        f"- {storage_def['node_id']}: curve {storage_def['curve_name']} "
                        f"({len(storage_def['curve'])} points)."
                    )
            orifice_defs = self.get_orifice_definitions(condotte, nodi)
            if orifice_defs:
                self.log_msg(f"User-defined orifices: {len(orifice_defs)}.")
            weir_defs = self.get_weir_definitions(condotte, nodi)
            if weir_defs:
                self.log_msg(f"User-defined weirs: {len(weir_defs)}.")
            pump_defs = self.get_pump_definitions(condotte, nodi)
            used_replace_links = {}
            for label, items, key in [('orifice', orifice_defs, "link_id"), ("weir", weir_defs, "link_id"), ('pump', pump_defs, "pump_id")]:
                for item in items:
                    repl = str(item.get("replace_link", "") or "")
                    if not repl:
                        continue
                    if repl in used_replace_links:
                        raise Exception(f"Conduit {repl} cannot be replaced by both {used_replace_links[repl]} and {label}.")
                    used_replace_links[repl] = label
            if pump_defs:
                self.log_msg(f"User-defined pumps: {len(pump_defs)}.")

            # Validate converted boundary nodes against the links actually exported.
            endpoints = [(c["from_node"], c["to_node"]) for c in condotte if str(c["cond_id"]) not in used_replace_links]
            endpoints.extend((link["from_node"], link["to_node"])
                             for link in (*orifice_defs, *weir_defs, *pump_defs))
            for definition in extra_outfall_defs:
                if not definition.get("existing"):
                    continue
                node_id = definition["node_id"]
                if sum(str(end) == node_id for _, end in endpoints) != 1 or any(str(start) == node_id for start, _ in endpoints):
                    raise ValueError(f"Converted outfall '{node_id}' must have exactly one inlet link and no outgoing links.")
                if node_id == outfall_node:
                    self.log_msg(f"Outfall {node_id}: using the boundary configured in Manual SWMM additions.")

            # Preliminary network check: the problems that do not stop SWMM
            # but make the results wrong are listed before anything runs.
            issues = network_checks.network_issues(
                nodi, condotte, outfall_ids,
                regulator_links=[(d["link_id"], "Orifice", d["from_node"], d["to_node"]) for d in orifice_defs]
                + [(d["link_id"], "Weir", d["from_node"], d["to_node"]) for d in weir_defs]
                + [(d["pump_id"], "Pump", d["from_node"], d["to_node"]) for d in pump_defs],
                replaced_links=used_replace_links,
                storage_ids=[d["node_id"] for d in storage_defs])
            self._log_network_issues(issues)
            if check_only or issues:
                proceed = self._show_network_issues(issues, nodi_layer.crs(), check_only=check_only)
                if check_only or not proceed:
                    self.log_msg("Run stopped after the network check." if not check_only
                                 else "Network check finished.")
                    self._discard_archive(archive)
                    return

            self.export_manual_nodes_outfalls_to_gpkg(outdir, nodi_layer.crs(), nodi, simulation=(archive, name))
            self.export_added_elements_to_gpkg(
                outdir,
                nodi_layer.crs(),
                nodi,
                storage_defs=storage_defs,
                orifice_defs=orifice_defs,
                weir_defs=weir_defs,
                pump_defs=pump_defs,
                manual_conduits=manual_condotte,
                simulation=(archive, name),
            )
            # Definitive additional-element layers now replace the temporary
            # visual traces created while editing window 4.
            self._clear_additional_previews()

            subcatchments, sub_layer = self.create_subcatchments(nodi_layer, nodi_features, basin_geom, outfall_ids)
            self._sample_ponding_dtm(subcatchments, nodi, nodi_layer.crs())
            self.subcatch_layer = sub_layer
            self._add_result_layer(sub_layer, "model:subcatchments", archive, name)
            self.log_msg(f"Subcatchments generated: {len(subcatchments)}")

            if coordinated:
                self._run_coordinated_sizing(
                    coordinated, archive, results_root, name, settings, applied, nodi_layer,
                    (nodi, condotte, subcatchments, basin_geom, outfall_node, storage_defs,
                     orifice_defs, pump_defs, weir_defs, extra_outfall_defs))
                return
            if weir_sizing:
                self._run_weir_sizing(
                    weir_sizing, archive, results_root, name, settings, applied, nodi_layer,
                    (nodi, condotte, subcatchments, basin_geom, outfall_node, storage_defs,
                     orifice_defs, pump_defs, weir_defs, extra_outfall_defs))
                return
            if storm_durations:
                gpkg_path = os.path.join(outdir, "sottobacini_swmm.gpkg")
                QgsVectorFileWriter.writeAsVectorFormat(sub_layer, gpkg_path, "UTF-8", sub_layer.crs(), "GPKG")
                self._run_storage_durations(
                    storm_durations, archive, results_root, name, settings, applied, nodi_layer,
                    (nodi, condotte, subcatchments, basin_geom, outfall_node, storage_defs,
                     orifice_defs, pump_defs, weir_defs, extra_outfall_defs))
                return

            model_base = "modello_swmm"
            inp_file = os.path.join(outdir, model_base + ".inp")
            rpt_file = os.path.join(outdir, model_base + ".rpt")
            out_file = os.path.join(outdir, model_base + ".out")

            inp_text = self.build_inp(nodi, condotte, subcatchments, basin_geom, outfall_node, storage_defs, orifice_defs, pump_defs, weir_defs, extra_outfall_defs)
            with open(inp_file, "w", encoding="utf-8") as f:
                f.write(inp_text)
            self.log_msg(f"INP file created: {inp_file}")
            reduction_msg = stability_checks.reduction_warning(inp_text)
            if reduction_msg:
                self.log_msg("WARNING: " + reduction_msg)

            # Save subcatchments to GeoPackage.
            gpkg_path = os.path.join(outdir, "sottobacini_swmm.gpkg")
            QgsVectorFileWriter.writeAsVectorFormat(sub_layer, gpkg_path, "UTF-8", sub_layer.crs(), "GPKG")
            self.log_msg(f"Subcatchment layer saved: {gpkg_path}")

            if run_simulation:
                try:
                    self.run_swmm_with_orifice_flow_limits(inp_file, rpt_file, out_file)
                finally:
                    # QMAX calibration may change editor dimensions. Keep the revision
                    # as entered and retain calibrated geometry in this archived INP.
                    if self._capture_additions() != applied:
                        self._restore_additions(applied)
                self.log_msg(f"Report RPT: {rpt_file}")
                self.log_msg(f"Output OUT: {out_file}")
                continuity_msg = continuity_warning(rpt_file)
                if continuity_msg:
                    self.log_msg("WARNING: " + continuity_msg)
                velocity_msgs = []
                try:
                    velocity_msgs = velocity_checks.velocity_warnings(
                        velocity_checks.check_report(rpt_file, *velocity_limits()), "the simulated storm")
                except OSError:
                    pass
                for warning in velocity_msgs:
                    self.log_msg("WARNING: " + warning)
                try:
                    for warning in stability_checks.stability_warnings(inp_file, rpt_file, out_file):
                        self.log_msg("WARNING: " + warning)
                except Exception as error:
                    self.log_msg("Flow stability check skipped: {}".format(error))

                self.load_swmm_results_to_project(
                    cond_layer, nodi_layer, rpt_file, outdir, out_file,
                    orifice_defs, pump_defs, weir_defs, inp_file=inp_file,
                    add_to_project=self.chk_load_results.isChecked(),
                    simulation=archive, simulation_name=name,
                )

                write_manifest(archive, "simulation.json", {
                    "schema": 1, "name": name, "settings": settings, "additions": applied,
                    "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
                    "revision": str(self.active_revision.resolve()) if self.active_revision else None,
                    "inp": Path(inp_file).name, "out": Path(out_file).name,
                    "crs": nodi_layer.crs().toWkt(),
                })
                self._set_temporal_source(inp_file, out_file, nodi_layer)
                self._refresh_simulation_results(preferred=archive)
                self.log_msg(f"Simulation archived: {archive}")
            if run_simulation and continuity_msg:
                QMessageBox.warning(self, "SWMM Sewer Builder", continuity_msg)
            else:
                message = "SWMM simulation completed." if run_simulation else f"INP exported to:\n{inp_file}"
                if run_simulation and velocity_msgs:
                    message += "\n\nVelocity check (limits in the profile editor and sizing windows):\n- " + \
                        "\n- ".join(velocity_msgs)
                QMessageBox.information(self, "SWMM Sewer Builder", message)

        except InterruptedError as e:
            self.log_msg(str(e))
        except Exception as e:
            self.log_msg(f"Error: {e}")
            self._show_run_error()
            QMessageBox.critical(self, "Error", str(e))

    def _run_storage_durations(self, durations, base, results_root, name, settings, applied, nodi_layer, model):
        """Run the network once per rectangular storm duration and archive each run.

        Orifices with a flow limit (QMAX) are sized together with the storage:
        one single orifice is used for every duration, and its diameter is
        iterated until the largest peak discharge over all durations (the
        critical event, with the highest water level) equals the limit.
        """
        import copy
        import shutil
        from .optimizer import InpDocument
        from .storage_verification import (
            MANIFEST, ORIFICE_TOLERANCE, MAX_SIZING_ROUNDS, MAX_STORAGE_ROUNDS, critical_runs,
            governing_runs, hours, hours_label, limited_orifices, next_storage_volume, rectangular_storm,
            lost_volume, required_volume, resized_curve, storage_converged, storage_maxima, stuck_overflow,
            write_csv, emptying_window_hours, emptying_warnings, slowest_emptying, DEFAULT_EMPTYING_LIMIT_H,
            MIN_STORAGE_AREA_M2, is_manhole, manhole_curve, not_needed_warning, storage_not_needed)

        curve = self._idf()
        a, n = curve.a, curve.n
        emptying_limit = float(self.spn_storage_emptying_h.value()) if hasattr(self, "spn_storage_emptying_h") \
            else DEFAULT_EMPTYING_LIMIT_H
        crs_wkt = nodi_layer.crs().toWkt()
        model = list(model)
        model[5] = copy.deepcopy(model[5])
        orifices = copy.deepcopy(model[6])
        limits = limited_orifices(orifices)
        sizing_root = Path(base) / "orifice_sizing"
        self.log_msg(
            "Storage verification: {} rectangular (constant-intensity) storms from IDF {} "
            "(durations {} h).".format(len(durations), curve.formula(), ", ".join(hours(d) for d in durations)))
        if emptying_limit > 0:
            self.log_msg("Emptying check: every storage must empty within {:g} h of the end of the rain; "
                         "each run goes on for {:g} h after the rain.".format(
                             emptying_limit, max(self.spn_post_rain_hours.value(),
                                                 emptying_window_hours(emptying_limit))))
        if limits:
            self.log_msg("Orifices sized with the storage (one diameter for every duration): {}.".format(
                ", ".join(f"{link} Qlim {qmax:g} L/s" for link, qmax in limits.items())))
        progress = QProgressDialog("Preparing storage verification...", "Cancel", 0, 0, self)
        progress.setWindowTitle("Storage verification")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        self._start_swmm_pool(progress, "Storage verification cancelled by the user.")

        def step(text):
            progress.setLabelText(text)
            QApplication.processEvents()
            if progress.wasCanceled():
                raise InterruptedError("Storage verification cancelled by the user.")

        round_prefix = [""]

        def run_round(round_no):
            runs = []
            jobs = []
            diameters = ", ".join(f"{o['link_id']} Ø {float(o['height']):.3f} m"
                                  for o in orifices if str(o["link_id"]) in limits)
            # Every duration is written first, then they all run together
            # (in parallel when the SWMM workers are running).
            step("Round {}{}\n{} storms: {} h".format(
                round_no, f" · {diameters}" if diameters else "", len(durations),
                ", ".join(hours(d) for d in durations)))
            for index, duration in enumerate(durations):
                folder = sizing_root / f"{round_prefix[0]}round_{round_no}" / f"D{hours(duration)}h"
                folder.mkdir(parents=True, exist_ok=True)
                inp_file = str(folder / "modello_swmm.inp")
                args = list(model)
                args[6] = copy.deepcopy(orifices)
                self._storm_override = ("Rectangular", duration)
                self._post_rain_min_hours = emptying_window_hours(emptying_limit)
                try:
                    inp_text = self.build_inp(*args)
                finally:
                    self._storm_override = None
                    self._post_rain_min_hours = None
                with open(inp_file, "w", encoding="utf-8") as handle:
                    handle.write(inp_text)
                rpt_file, out_file = inp_file[:-4] + ".rpt", inp_file[:-4] + ".out"
                jobs.append((inp_file, rpt_file, out_file))
            self._run_swmm_batch(jobs)
            for duration, (inp_file, rpt_file, out_file) in zip(durations, jobs):
                peaks = peak_forward_flows(out_file)
                runs.append({"duration_min": duration, "inp": inp_file, "rpt": rpt_file, "out": out_file,
                             "peaks": peaks})
            return runs

        def size_orifices():
            """Run every duration, resizing the limited orifices until their
            largest discharge equals Qlim.  Returns (runs, orifice_results, sizing)."""
            sizing = []
            orifice_results = []
            runs = []
            for round_no in range(1, MAX_SIZING_ROUNDS + 1):
                runs = run_round(round_no)
                if not limits:
                    break
                governing = governing_runs(runs, limits)
                record = {"round": round_no, "orifices": {}}
                converged = True
                for link, (run, peak) in governing.items():
                    diameter = next(float(o["height"]) for o in orifices if str(o["link_id"]) == link)
                    error = abs(peak - limits[link]) / limits[link]
                    converged = converged and error <= ORIFICE_TOLERANCE
                    record["orifices"][link] = {"diameter_m": diameter, "peak_lps": peak,
                                                "governing_duration_min": run["duration_min"]}
                    self.log_msg(
                        "Sizing round {} - {}: Ø {:.4f} m, max discharge {:.2f} L/s (Qlim {:g}) at D {}.".format(
                            round_no, link, diameter, peak, limits[link], hours_label(run["duration_min"])))
                sizing.append(record)
                if converged or round_no == MAX_SIZING_ROUNDS:
                    if not converged:
                        self.log_msg("Warning: orifice sizing did not converge within {} rounds.".format(
                            MAX_SIZING_ROUNDS))
                    orifice_results = [
                        {"link_id": link, "qmax_lps": limits[link], "converged": converged, **values}
                        for link, values in record["orifices"].items()]
                    break
                # Resize each orifice on the event that governs it, then rerun every duration.
                for run in {id(run): run for run, _peak in governing.values()}.values():
                    step(f"Sizing orifices on the critical storm D {hours_label(run['duration_min'])}...")
                    try:
                        self.run_swmm_with_orifice_flow_limits(run["inp"], run["rpt"], run["out"])
                    finally:
                        if self._capture_additions() != applied:
                            self._restore_additions(applied)
                    sized = {}
                    for _row, tokens, _comment in InpDocument.read(run["inp"]).rows("XSECTIONS"):
                        if len(tokens) >= 3 and tokens[1].upper() == "CIRCULAR":
                            sized[tokens[0]] = float(tokens[2])
                    for orifice in orifices:
                        link = str(orifice["link_id"])
                        if link in governing and governing[link][0] is run and link in sized:
                            orifice["height"] = sized[link]
                            orifice["width"] = 0.0
                            orifice["shape"] = "CIRCULAR"

            return runs, orifice_results, sizing

        auto_size = bool(getattr(self, "chk_storage_autosize", None) and self.chk_storage_autosize.isChecked())
        count_overflow = bool(getattr(self, "chk_storage_count_overflow", None) is None
                              or self.chk_storage_count_overflow.isChecked())
        storage_sizing = {}
        history = {}
        original_curves = {str(d["node_id"]): [tuple(p) for p in d["curve"]] for d in model[5]}
        # A storage node that a pump draws from is the pump's wet well: its
        # volume belongs to the pump station sizing, never to this one.
        wet_wells = sorted({str(p.get("from_node")) for p in model[7]} & set(original_curves))
        if auto_size and wet_wells:
            self.log_msg("Pump wet well(s) {} verified but not sized as storage: size them with the pump station "
                         "(Size pumps from results or the coordinated sizing).".format(", ".join(wet_wells)))
        frozen = {}
        try:
            for storage_round in range(1, (MAX_STORAGE_ROUNDS if auto_size else 1) + 1):
                round_prefix[0] = f"s{storage_round}_" if auto_size else ""
                runs, orifice_results, sizing = size_orifices()
                if not auto_size:
                    break
                maxima_runs = [{"duration_min": run["duration_min"],
                                "storages": storage_maxima(run["inp"], run["out"])} for run in runs]
                done = True
                for definition in model[5]:
                    storage_id = str(definition["node_id"])
                    if storage_id in wet_wells:
                        continue
                    required, governing = required_volume(maxima_runs, storage_id, count_overflow)
                    if required is None:
                        continue
                    values = governing["storages"][storage_id]
                    capacity = values.get("capacity_m3")
                    flooding = max((run["storages"].get(storage_id) or {}).get("flooding_m3", 0.0)
                                   for run in maxima_runs)
                    spilled = max((run["storages"].get(storage_id) or {}).get("upstream_overflow_m3", 0.0)
                                  for run in maxima_runs)
                    lost = max(lost_volume(run["storages"].get(storage_id) or {}, count_overflow)
                               for run in maxima_runs)
                    if not capacity:
                        continue
                    if storage_id in frozen:
                        # Back to its original volume after an upstream spill
                        # that more storage cannot reduce: report, do not size.
                        storage_sizing[storage_id] = dict(frozen[storage_id], volume_m3=capacity,
                                                          required_m3=required, flooding_m3=flooding,
                                                          upstream_overflow_m3=spilled)
                        continue
                    max_stored = max((run["storages"].get(storage_id) or {}).get("max_volume_m3", 0.0)
                                     for run in maxima_runs)
                    history.setdefault(storage_id, []).append((capacity, required))
                    ok = storage_converged(capacity, required, lost)
                    # No volume needed: a manhole, not a near-zero area.
                    not_needed = storage_not_needed(definition["curve"], values.get("storage_depth_m") or 0.0,
                                                    required, lost)
                    manhole = not_needed and is_manhole(definition["curve"])
                    ok = ok or manhole
                    storage_sizing[storage_id] = {
                        "volume_m3": capacity, "required_m3": required, "flooding_m3": flooding,
                        "upstream_overflow_m3": spilled, "count_upstream_overflow": count_overflow,
                        "critical_duration_min": governing["duration_min"], "converged": ok,
                        "not_needed": manhole,
                        "rounds": [{"volume_m3": v, "required_m3": r} for v, r in history[storage_id]],
                        "curve": [list(point) for point in definition["curve"]],
                    }
                    self.log_msg(
                        "Storage sizing {} - {}: volume {:.1f} m³, required {:.1f} m³ (flooded {:.1f} m³, "
                        "spilled upstream {:.1f} m³) at D {}{}.".format(
                            storage_round, storage_id, capacity, required, flooding, spilled,
                            hours_label(governing["duration_min"]), " - converged" if ok else ""))
                    if not ok and count_overflow and stuck_overflow(max_stored, capacity, spilled):
                        weirs = sorted({w for run in maxima_runs
                                        for w in (run["storages"].get(storage_id) or {}).get("bypass_weirs") or []})
                        self.log_msg(
                            "Warning: the weirs upstream of storage {} ({}) spill {:.1f} m³ while the storage is "
                            "not full ({:.1f} of {:.1f} m³): more volume cannot hold that water. Enlarge the "
                            "sewers into the storage (e.g. with the optimizer) or raise the weir crest; untick "
                            "'count upstream overflow' for a designed overflow. The storage keeps its original volume.".format(
                                storage_id, ", ".join(weirs), spilled, max_stored, capacity))
                        frozen[storage_id] = dict(storage_sizing[storage_id], overflow_independent=True,
                                                  converged=False, curve=[list(p) for p in original_curves[storage_id]])
                        if definition["curve"] != original_curves[storage_id]:
                            definition["curve"] = list(original_curves[storage_id])
                            done = False
                        else:
                            storage_sizing[storage_id] = frozen[storage_id]
                        continue
                    if manhole:
                        self.log_msg("Warning: " + not_needed_warning(storage_id, required))
                    elif not_needed:
                        done = False
                        definition["curve"] = manhole_curve(definition["curve"])
                        self.log_msg("Storage sizing {} - {}: no volume needed, tried as a manhole of {:g} m².".format(
                            storage_round, storage_id, MIN_STORAGE_AREA_M2))
                    elif not ok:
                        done = False
                        target = next_storage_volume(history[storage_id])
                        definition["curve"], _factor = resized_curve(definition["curve"], capacity, target, margin=0.0)
                if done:
                    break
                if storage_round == MAX_STORAGE_ROUNDS:
                    self.log_msg("Warning: storage sizing did not converge within {} rounds.".format(MAX_STORAGE_ROUNDS))
                    break
                step("Storage resized, verifying again...")
            if auto_size and storage_sizing:
                self._write_sized_storage(storage_sizing, orifice_results)
                applied = self._capture_additions()

            # Archive the final round: one simulation per duration.
            step("Archiving simulations...")
            archived = []
            warnings = []
            for run in runs:
                duration = run["duration_min"]
                depth, intensity = rectangular_storm(curve, duration)
                folder = new_archive(results_root, "Simulations", f"{name}-D{hours(duration)}h")
                for key in ("inp", "rpt", "out"):
                    shutil.copy2(run[key], folder / Path(run[key]).name)
                inp_file, rpt_file, out_file = (str(folder / Path(run[key]).name) for key in ("inp", "rpt", "out"))
                warning = continuity_warning(rpt_file)
                if warning:
                    warnings.append(f"D {hours_label(duration)}: {warning}")
                    self.log_msg(f"WARNING (D {hours_label(duration)}): {warning}")
                maxima = storage_maxima(inp_file, out_file)
                for storage_id, values in maxima.items():
                    self.log_msg(
                        "D {} - {}: max volume {:.1f} m³, max depth {:.2f} m, outlet max {:.1f} L/s, "
                        "backflow upstream max {:.1f} L/s, spilled upstream {:.1f} m³.".format(
                            hours_label(duration), storage_id, values["max_volume_m3"], values["max_depth_m"],
                            values["outlet_lps"], values["backflow_lps"], values["upstream_overflow_m3"]))
                run_settings = dict(settings, spn_duration=float(duration),
                                    cmb_rain_type=self.cmb_rain_type.findText("Rectangular"))
                write_manifest(folder, "simulation.json", {
                    "schema": 1, "name": f"{name} · D {hours_label(duration)}", "settings": run_settings,
                    "additions": applied,
                    "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
                    "revision": str(self.active_revision.resolve()) if self.active_revision else None,
                    "inp": Path(inp_file).name, "out": Path(out_file).name, "crs": crs_wkt,
                    "verification": str(Path(base).resolve()),
                    "storm": {"type": "Rectangular", "duration_min": duration,
                              "depth_mm": depth, "intensity_mm_h": intensity},
                })
                archived.append({
                    "duration_min": duration, "depth_mm": depth, "intensity_mm_h": intensity,
                    "folder": str(folder.resolve()), "inp": Path(inp_file).name, "out": Path(out_file).name,
                    "storages": maxima, "continuity_warning": warning or None,
                })
            emptying = {}
            for storage_id in sorted({sid for run in archived for sid in run["storages"]}):
                if storage_id in wet_wells:
                    continue
                values, duration = slowest_emptying(archived, storage_id)
                if values is None:
                    continue
                emptying[storage_id] = {"duration_min": duration, "emptying_h": values.get("emptying_h"),
                                        "emptied": values.get("emptied"), "residual_m3": values.get("residual_m3"),
                                        "after_rain_h": values.get("after_rain_h")}
                self.log_msg("Emptying of {}: {} (slowest after D {}).".format(
                    storage_id, "{:.1f} h after the end of the rain".format(values["emptying_h"])
                    if values.get("emptied") else "not empty at the end of the run",
                    hours_label(duration)))
                for text in emptying_warnings(storage_id, values, duration, emptying_limit):
                    warnings.append(text)
                    self.log_msg("WARNING: " + text)
        finally:
            progress.close()
            self._stop_swmm_pool()
            shutil.rmtree(sizing_root, ignore_errors=True)

        runs = archived
        write_csv(Path(base) / "storage_verification.csv", runs, orifice_results)
        write_manifest(base, MANIFEST, {
            "schema": 1, "name": name, "a": a, "n": n, "idf": curve.as_dict(), "durations": list(durations),
            "emptying_limit_h": emptying_limit, "emptying": emptying,
            "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
            "crs": crs_wkt, "runs": runs, "orifices": orifice_results, "sizing_rounds": sizing,
            "storage_sizing": storage_sizing, "count_upstream_overflow": count_overflow,
            "pump_wet_wells": wet_wells,
        })
        critical = critical_runs(runs)
        for storage_id, run in critical.items():
            values = run["storages"][storage_id]
            self.log_msg(
                "Critical duration for {}: {}, required storage volume {:.1f} m³.".format(
                    storage_id, hours_label(run["duration_min"]), values["max_volume_m3"]))
        for orifice in orifice_results:
            self.log_msg("Sized orifice {}: Ø {:.3f} m, max discharge {:.2f} L/s (Qlim {:g} L/s).".format(
                orifice["link_id"], orifice["diameter_m"], orifice["peak_lps"], orifice["qmax_lps"]))
        self.log_msg(f"Storage verification archived: {base}")
        # Open the temporal map on the critical duration of the first storage.
        first = next(iter(critical.values()), runs[-1])
        folder = Path(first["folder"])
        self._set_temporal_source(str(folder / first["inp"]), str(folder / first["out"]), nodi_layer)
        self._refresh_simulation_results(preferred=folder)
        if warnings:
            QMessageBox.warning(self, "Storage verification", "\n".join(warnings))
        self.show_storage_verification(base)

    def open_storage_verification_dialog(self):
        """Show the storage verification window (durations, sizing, run)."""
        self.storage_check_dialog.show()
        self.storage_check_dialog.raise_()
        self.storage_check_dialog.activateWindow()

    def _run_storage_verification_from_dialog(self):
        self.storage_check_dialog.close()
        self.run_storage_verification()

    def _write_sized_storage(self, storage_sizing, orifice_results):
        """Write the automatically sized storages and orifices into Manual SWMM
        additions and save them as a new revision."""
        changed = []
        for item in self.storage_definitions:
            result = storage_sizing.get(str(item.get("node_id")))
            if result and not result.get("overflow_independent"):
                item["curve"] = [tuple(point) for point in result["curve"]]
                changed.append("storage {} {:.1f} m³".format(item["node_id"], result["volume_m3"]))
        sized = {str(o["link_id"]): float(o["diameter_m"]) for o in orifice_results or []}
        for item in self.orifice_definitions:
            link = str(item.get("link_id"))
            if link in sized:
                item.update(height=round(sized[link], 4), width=0.0, shape="CIRCULAR")
                changed.append(f"orifice {link} Ø {sized[link]:.3f} m")
        if not changed:
            return
        self._refresh_storage_definitions_table()
        self._refresh_orifice_table()
        self._save_revision()
        self.log_msg("Sized storage written into the model (new revision): " + ", ".join(changed) + ".")

    # ------------------------------------------------------------------
    # Overflow weir sizing from the activation flow
    # ------------------------------------------------------------------
    def open_weir_sizing_dialog(self):
        """Window of the overflow weir sizing (activation flow, head, type)."""
        from .weir_sizing import DEFAULT_CD
        if not self.weir_definitions:
            QMessageBox.information(
                self, "Overflow weir sizing",
                "Add the weir first in Manual SWMM additions (Weirs: draw it from the node where the "
                "overflow starts to the receiving outfall), apply the changes, then size it here.")
            return
        dialog = getattr(self, "weir_sizing_dialog", None)
        if dialog is None:
            dialog = self.weir_sizing_dialog = QDialog(self)
            dialog.setWindowTitle("Overflow weir sizing")
            dialog.resize(640, 520)
            layout = QVBoxLayout(dialog)
            note = QLabel(
                "Give the activation flow Qatt, the flow that must go on downstream before the weir "
                "starts to spill. The crest is set at the uniform-flow depth of the downstream conduit "
                "carrying Qatt; the crest length lets the design inflow spill with the allowed head "
                "(frontal: Q = Cd·L·√(2g)·h^1.5; lateral: De Marchi). SWMM then verifies the weir and "
                "crest and length are corrected until the simulated activation flow equals Qatt and the "
                "maximum head equals the design head. The result is written as a new revision.")
            note.setWordWrap(True)
            layout.addWidget(note)
            form = QFormLayout()
            self.cmb_ws_weir = QComboBox()
            form.addRow("Weir:", self.cmb_ws_weir)
            self.cmb_ws_kind = QComboBox()
            self.cmb_ws_kind.addItem("Frontal (transverse weir)", "frontal")
            self.cmb_ws_kind.addItem("Lateral (side weir, De Marchi)", "lateral")
            form.addRow("Weir type:", self.cmb_ws_kind)

            def spin(value, decimals, maximum, step, suffix, tip):
                box = QDoubleSpinBox()
                box.setRange(0.0, maximum)
                box.setDecimals(decimals)
                box.setSingleStep(step)
                box.setValue(value)
                box.setSuffix(suffix)
                box.setToolTip(tip)
                return box

            self.spn_ws_qatt = spin(50.0, 1, 100000.0, 5.0, " L/s",
                                    "Flow that goes on downstream before the weir starts to spill.")
            form.addRow("Activation flow Qatt:", self.spn_ws_qatt)
            self.spn_ws_qp = spin(0.0, 1, 100000.0, 10.0, " L/s",
                                  "Design inflow to the weir node. 0 = peak inflow read from a SWMM run "
                                  "with the current design storm.")
            self.spn_ws_qp.setSpecialValueText("from simulation")
            form.addRow("Design inflow Qp:", self.spn_ws_qp)
            self.spn_ws_head = spin(0.30, 3, 10.0, 0.05, " m",
                                    "Largest head allowed on the crest (free board available in the manhole).")
            form.addRow("Allowed head on the crest:", self.spn_ws_head)
            self.spn_ws_qdown = spin(0.0, 1, 100000.0, 5.0, " L/s",
                                     "Optional: largest flow allowed downstream while the weir spills. "
                                     "It lowers the design head when it is the stricter limit.")
            self.spn_ws_qdown.setSpecialValueText("no limit")
            form.addRow("Largest downstream flow:", self.spn_ws_qdown)
            self.spn_ws_cd = spin(DEFAULT_CD["frontal"], 3, 1.0, 0.01, "",
                                  "Discharge coefficient Cd (about 0.40-0.42 for sharp crests).")
            form.addRow("Discharge coefficient Cd:", self.spn_ws_cd)
            self.spn_ws_width = spin(0.0, 3, 20.0, 0.1, " m",
                                     "Lateral weirs: width of the channel along the weir. 0 = diameter of "
                                     "the largest incoming conduit.")
            self.spn_ws_width.setSpecialValueText("incoming conduit")
            form.addRow("Channel width (lateral):", self.spn_ws_width)
            self.chk_ws_verify = QCheckBox("Verify with SWMM and correct crest and length automatically")
            self.chk_ws_verify.setChecked(True)
            form.addRow(self.chk_ws_verify)
            layout.addLayout(form)

            def kind_changed():
                kind = self.cmb_ws_kind.currentData()
                self.spn_ws_width.setEnabled(kind == "lateral")
                self.spn_ws_cd.setValue(DEFAULT_CD[kind])

            self.cmb_ws_kind.currentIndexChanged.connect(kind_changed)
            kind_changed()
            buttons = QHBoxLayout()
            run = QPushButton("Size and verify weir")
            run.clicked.connect(self._run_weir_sizing_from_dialog)
            buttons.addWidget(run)
            results = QPushButton("Open sizing results…")
            results.clicked.connect(lambda: self.show_weir_sizing())
            buttons.addWidget(results)
            buttons.addStretch()
            close = QPushButton("Close")
            close.clicked.connect(dialog.close)
            buttons.addWidget(close)
            layout.addStretch()
            layout.addLayout(buttons)
        current = self.cmb_ws_weir.currentData()
        self.cmb_ws_weir.clear()
        for item in self.weir_definitions:
            self.cmb_ws_weir.addItem(
                "{} ({} → {})".format(item.get("link_id"), item.get("from_node"), item.get("to_node")),
                str(item.get("link_id")))
        index = self.cmb_ws_weir.findData(current)
        self.cmb_ws_weir.setCurrentIndex(max(index, 0))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _weir_sizing_params(self):
        return {
            "weir": self.cmb_ws_weir.currentData(),
            "kind": self.cmb_ws_kind.currentData(),
            "q_att_lps": float(self.spn_ws_qatt.value()),
            "q_design_lps": float(self.spn_ws_qp.value()),
            "max_head_m": float(self.spn_ws_head.value()),
            "q_down_max_lps": float(self.spn_ws_qdown.value()),
            "cd": float(self.spn_ws_cd.value()),
            "width_m": float(self.spn_ws_width.value()),
            "verify": self.chk_ws_verify.isChecked(),
        }

    def _run_weir_sizing_from_dialog(self):
        params = self._weir_sizing_params()
        if not params["weir"]:
            QMessageBox.warning(self, "Overflow weir sizing", "Choose the weir to size.")
            return
        if params["q_att_lps"] <= 0 or params["max_head_m"] <= 0:
            QMessageBox.warning(self, "Overflow weir sizing",
                                "Enter an activation flow and an allowed head greater than zero.")
            return
        self.weir_sizing_dialog.close()
        self.generate_model(run_simulation=True, weir_sizing=params)

    def _run_weir_sizing(self, params, base, results_root, name, settings, applied, nodi_layer, model):
        """Size the weir from Qatt, verify it with SWMM and correct it until it works."""
        import copy
        import shutil
        from .weir_sizing import (
            MANIFEST, MAX_ROUNDS, backwater_held, capacity, check, corrected, design, downstream_link,
            normal_depth, simulated, storage_warning)

        nodi, condotte = model[0], model[1]
        storage_defs, orifice_defs, pump_defs, weir_defs = model[5], model[6], model[7], model[8]
        weirs = copy.deepcopy(weir_defs)
        weir = next((w for w in weirs if str(w["link_id"]) == params["weir"]), None)
        if weir is None:
            raise ValueError(f"Weir {params['weir']} is not in the applied model: apply the changes first.")
        replaced = {str(item.get("replace_link")) for item in (*orifice_defs, *pump_defs, *weirs)
                    if item.get("replace_link")}
        links = [(c["cond_id"], c["from_node"], c["to_node"]) for c in condotte if str(c["cond_id"]) not in replaced]
        links += [(o["link_id"], o["from_node"], o["to_node"]) for o in orifice_defs]
        links += [(p["pump_id"], p["from_node"], p["to_node"]) for p in pump_defs]
        down_id = downstream_link(weir, links)
        conduit = next((c for c in condotte if str(c["cond_id"]) == str(down_id)), None)
        if conduit is None:
            raise ValueError(
                f"Node {weir['from_node']} of weir {weir['link_id']} needs a downstream conduit "
                "(the pipe that carries Qatt on): none found.")
        node_id = str(weir["from_node"])
        start, end = nodi[str(conduit["from_node"])], nodi[str(conduit["to_node"])]
        drop = (float(start["quota_fondo"]) + float(conduit.get("in_offset", 0.0) or 0.0)
                - float(end["quota_fondo"]) - float(conduit.get("out_offset", 0.0) or 0.0))
        pipe = {"shape": str(conduit.get("shape") or "CIRCULAR").upper(),
                "geom1": float(conduit.get("geom1", conduit.get("diam_m", 0.3)) or 0.3),
                "geom2": float(conduit.get("geom2", 0.0) or 0.0),
                "slope": drop / max(float(conduit["length"]), 1e-6), "n": float(conduit["roughness"]),
                "id": str(down_id), "length": float(conduit["length"])}
        node_depth = float(nodi[node_id]["max_depth"])
        incoming = [float(c.get("geom1", c.get("diam_m", 0.0)) or 0.0) for c in condotte
                    if str(c["to_node"]) == node_id and str(c["cond_id"]) not in replaced]
        width = params["width_m"] or max(incoming, default=pipe["geom1"])
        storage = None
        for definition in storage_defs:
            if str(definition["node_id"]) == str(conduit["to_node"]):
                storage = {"node_id": str(definition["node_id"]),
                           "invert": float(nodi[str(definition["node_id"])]["quota_fondo"]),
                           "max_depth": max(depth for depth, _area in definition["curve"])}
        invert = float(nodi[node_id]["quota_fondo"])
        self.log_msg(
            "Weir sizing {}: node {}, downstream conduit {} ({} {:.3f} m, slope {:.4f}, n {:.4f}, "
            "uniform-flow capacity {:.1f} L/s).".format(
                weir["link_id"], node_id, down_id, pipe["shape"], pipe["geom1"], pipe["slope"], pipe["n"],
                capacity(pipe) * 1000.0))
        if pipe["slope"] <= 0:
            self.log_msg("Warning: the downstream conduit has no positive slope; a minimum slope is used.")

        progress = QProgressDialog("Preparing weir sizing...", "Cancel", 0, 0, self)
        progress.setWindowTitle("Overflow weir sizing")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        self._start_swmm_pool(progress, "Weir sizing cancelled by the user.")

        def step(text):
            progress.setLabelText(text)
            QApplication.processEvents()
            if progress.wasCanceled():
                raise InterruptedError("Weir sizing cancelled by the user.")

        work = Path(base) / "rounds"

        def apply(crest, length, target):
            weir.update(offset=crest, width=length, coeff=target["coeff"] if target else weir["coeff"],
                        type=target["swmm_type"] if target else weir["type"], shape="RECT_OPEN", endcon=0.0,
                        height=max(node_depth - crest, 1.5 * (target["head_m"] if target else 0.3)))

        def simulate(label, crest, length, target):
            apply(crest, length, target)
            folder = work / label
            folder.mkdir(parents=True, exist_ok=True)
            inp_file = str(folder / "modello_swmm.inp")
            args = list(model)
            args[8] = weirs
            with open(inp_file, "w", encoding="utf-8") as handle:
                handle.write(self.build_inp(*args))
            rpt_file, out_file = inp_file[:-4] + ".rpt", inp_file[:-4] + ".out"
            self.run_swmm_qgis_python(inp_file, rpt_file, out_file)
            result = simulated(out_file, node_id, str(weir["link_id"]), str(down_id), crest)
            result.update(inp=inp_file, rpt=rpt_file, out=out_file)
            return result

        q_att = params["q_att_lps"]
        rounds = []
        final = None
        try:
            q_design = params["q_design_lps"]
            if q_design <= 0:
                step("Reading the design inflow from SWMM...")
                crest0 = normal_depth(pipe, q_att / 1000.0)
                # A long crest keeps the node level near the crest, so the upstream
                # network is not throttled and the peak inflow is the free one.
                preliminary = simulate("inflow", crest0, 50.0, None)
                q_design = preliminary["max_inflow_lps"]
                self.log_msg("Design inflow from SWMM at node {}: {:.1f} L/s.".format(node_id, q_design))
            target = design(pipe, q_att, q_design, params["max_head_m"], params["kind"], params["cd"],
                            width, params["q_down_max_lps"], node_depth)
            warning = storage_warning(invert + target["crest_m"], storage)
            if warning:
                target["warnings"].append(warning)
            for text in target["warnings"]:
                self.log_msg("Warning: " + text)
            self.log_msg(
                "Design {} weir: crest {:.3f} m above the invert of {} (uniform depth with Qatt {:.1f} L/s), "
                "design head {:.3f} m ({}), spill {:.1f} L/s, length {:.2f} m, SWMM {} Cw {:.3f}.".format(
                    target["kind"], target["crest_m"], node_id, q_att, target["head_m"], target["head_limit"],
                    target["spill_lps"], target["length_m"], target["swmm_type"], target["coeff"]))
            crest, length = target["crest_m"], target["length_m"]
            history = []
            if params["verify"]:
                for round_no in range(1, MAX_ROUNDS + 1):
                    step("Round {}: crest {:.3f} m, length {:.2f} m".format(round_no, crest, length))
                    result = simulate(f"round_{round_no}", crest, length, target)
                    history.append((crest, result["activation_lps"]))
                    flow_ok, head_ok = check(result, target, q_att, length)
                    rounds.append({
                        "round": round_no, "crest_m": crest, "length_m": length,
                        "activation_lps": result["activation_lps"], "max_head_m": result["max_head_m"],
                        "max_down_lps": result["max_down_lps"], "max_weir_lps": result["max_weir_lps"],
                        "max_inflow_lps": result["max_inflow_lps"], "spilled_m3": result["spilled_m3"],
                        "flow_ok": flow_ok, "head_ok": head_ok})
                    self.log_msg(
                        "Round {} - crest {:.3f} m, length {:.2f} m: activation {} (Qatt {:.1f}), max head "
                        "{:.3f} m (design {:.3f}), max downstream {:.1f} L/s, spilled {:.1f} m³.".format(
                            round_no, crest, length,
                            "never" if result["activation_lps"] is None else "{:.1f} L/s".format(
                                result["activation_lps"]),
                            q_att, result["max_head_m"], target["head_m"], result["max_down_lps"],
                            result["spilled_m3"]))
                    final = result
                    if flow_ok and head_ok:
                        break
                    if round_no == MAX_ROUNDS:
                        self.log_msg("Warning: the weir sizing did not converge within {} rounds.".format(MAX_ROUNDS))
                        break
                    new_crest, new_length = corrected(
                        pipe, {"crest_m": crest, "length_m": length}, result, target, history)
                    if backwater_held(new_crest, target):
                        crest = target["crest_m"]
                        self.log_msg(
                            "Warning: the weir starts to spill below Qatt because of backwater from downstream "
                            "(a storage filling above the crest, or a pump station too small for the flow "
                            "passed on). The design crest is kept: size the structures downstream first, or "
                            "use 'Size all structures together'.")
                        target["warnings"].append("Activation held down by backwater from downstream.")
                        final = simulate("design_crest", crest, length, target)
                        break
                    if abs(new_crest - crest) < 1e-4 and abs(new_length - length) < 1e-3:
                        self.log_msg("Warning: crest and length cannot be corrected further "
                                     "(length limit reached); check the allowed head.")
                        break
                    crest, length = new_crest, new_length
            apply(crest, length, target)
            converged = bool(rounds and rounds[-1]["flow_ok"] and rounds[-1]["head_ok"])
            self._write_sized_weir(weir)
            applied = self._capture_additions()

            archived = None
            if final is not None:
                step("Archiving the final simulation...")
                folder = new_archive(results_root, "Simulations", f"{name}-{weir['link_id']}")
                for key in ("inp", "rpt", "out"):
                    shutil.copy2(final[key], folder / Path(final[key]).name)
                write_manifest(folder, "simulation.json", {
                    "schema": 1, "name": f"{name} · weir {weir['link_id']}", "settings": settings,
                    "additions": applied,
                    "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
                    "revision": str(self.active_revision.resolve()) if self.active_revision else None,
                    "inp": Path(final["inp"]).name, "out": Path(final["out"]).name, "crs": nodi_layer.crs().toWkt(),
                    "weir_sizing": str(Path(base).resolve()),
                })
                archived = folder
                warning = continuity_warning(str(folder / Path(final["rpt"]).name))
                if warning:
                    self.log_msg("WARNING: " + warning)
        finally:
            progress.close()
            self._stop_swmm_pool()
            shutil.rmtree(work, ignore_errors=True)

        record = {
            "schema": 1, "name": name, "weir": str(weir["link_id"]), "node": node_id,
            "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
            "params": params, "pipe": pipe, "node_invert": invert, "node_depth": node_depth,
            "storage": storage, "design": target, "rounds": rounds, "converged": converged,
            "verified": final is not None,
            "final": {"crest_m": float(weir["offset"]), "crest_elevation": invert + float(weir["offset"]),
                      "length_m": float(weir["width"]), "coeff": float(weir["coeff"]),
                      "type": weir["type"], "height_m": float(weir["height"])},
            "result": {k: v for k, v in final.items() if k not in ("inp", "rpt", "out")} if final else None,
            "simulation": str(archived.resolve()) if archived else None,
        }
        write_manifest(base, MANIFEST, record)
        self.log_msg(
            "Sized weir {}: crest {:.3f} m (elevation {:.2f} m), length {:.2f} m, {} Cw {:.3f}{}.".format(
                weir["link_id"], float(weir["offset"]), invert + float(weir["offset"]), float(weir["width"]),
                weir["type"], float(weir["coeff"]),
                "" if final is None else (" - verified with SWMM" if converged else " - NOT converged")))
        self.log_msg(f"Weir sizing archived: {base}")
        if archived:
            self._set_temporal_source(str(archived / Path(final["inp"]).name),
                                      str(archived / Path(final["out"]).name), nodi_layer)
            self._refresh_simulation_results(preferred=archived)
        self.show_weir_sizing(base)

    def _write_sized_weir(self, sized):
        """Write crest, length and coefficient into Manual SWMM additions as a new revision."""
        for item in self.weir_definitions:
            if str(item.get("link_id")) == str(sized["link_id"]):
                item.update(
                    offset=round(float(sized["offset"]), 3), width=round(float(sized["width"]), 3),
                    coeff=round(float(sized["coeff"]), 3), type=sized["type"], shape="RECT_OPEN",
                    endcon=0.0, height=round(float(sized["height"]), 3))
                sized.update({key: item[key] for key in ("offset", "width", "coeff", "height")})
        self._refresh_weir_table()
        self._save_revision()
        self.log_msg("Sized weir {} written into the model (new revision).".format(sized["link_id"]))

    # ------------------------------------------------------------------
    # Coordinated sizing of every structure (weirs, storages, orifices, pumps)
    # ------------------------------------------------------------------
    def _coordinated_rows(self):
        """Structures of the applied model that the coordinated sizing can size:
        [(key, kind, id, label, default rain)]."""
        rows = []
        pumped = {str(p.get("from_node")) for p in self.pump_definitions}
        for item in self.weir_definitions:
            rows.append(("weir:{}".format(item.get("link_id")), "weir", str(item.get("link_id")),
                         "Overflow weir {} ({} → {})".format(item.get("link_id"), item.get("from_node"),
                                                            item.get("to_node"))))
        storages = {str(item.get("node_id")) for item in self.storage_definitions}
        limited = [item for item in self.orifice_definitions if float(item.get("qmax_lps", 0.0) or 0.0) > 0]
        for item in self.storage_definitions:
            node = str(item.get("node_id"))
            # A flow-limited orifice at the storage outlet is sized with it.
            outlets = ", ".join("{} (Qlim {:g} L/s)".format(o.get("link_id"), float(o["qmax_lps"]))
                                for o in limited if str(o.get("from_node")) == node)
            rows.append(("storage:" + node, "storage", node, "Storage {}{}{}".format(
                node, " + outlet orifice " + outlets if outlets else "",
                " (pump wet well)" if node in pumped else "")))
        for item in limited:
            if str(item.get("from_node")) not in storages:
                rows.append(("orifice:{}".format(item.get("link_id")), "orifice", str(item.get("link_id")),
                             "Orifice {} (Qlim {:g} L/s, from {})".format(
                                 item.get("link_id"), float(item["qmax_lps"]), item.get("from_node"))))
        for item in self.pump_definitions:
            rows.append(("pump:{}".format(item.get("pump_id")), "pump", str(item.get("pump_id")),
                         "Pump station {} (wet well {})".format(item.get("pump_id"), item.get("from_node"))))
        # The pipes come last in every pass: they are sized for the flows the
        # structures above them let through.
        rows.append(("conduits:network", "conduits", "network",
                     "Conduit diameters of the whole network (circular, from the catalogue; "
                     "after the structures in every pass)"))
        return rows

    def open_coordinated_sizing_dialog(self):
        """Window of the coordinated sizing: structures, storms and limits."""
        from .storage_verification import DEFAULT_DURATIONS
        from .weir_sizing import DEFAULT_CD

        rows = self._coordinated_rows()
        if not rows:
            QMessageBox.information(
                self, "Coordinated sizing",
                "Add the structures first in Manual SWMM additions (overflow weirs, storages with their "
                "flow-limited orifice, pumps), apply the changes, then size them together here.")
            return
        memory = getattr(self, "coordinated_memory", None) or {}
        dialog = self.coordinated_dialog = QDialog(self)
        dialog.setWindowTitle("Coordinated sizing of the structures")
        dialog.resize(1180, 720)
        layout = QVBoxLayout(dialog)
        note = QLabel(
            "Sizes every selected structure on whole-network SWMM runs, from upstream to downstream, and "
            "repeats the pass until the sizes no longer change: each structure is sized with the flows that "
            "the structures above it let through, and checked against the ones below it. Overflow weirs "
            "(activation flow Qatt), flow-limited orifices and pump stations are sized with the Chicago "
            "storm; storages and the orifice at their outlet with the rectangular storms of several "
            "durations. A storage emptied by pumps can be sized as a storage too (role 'Storage emptied by "
            "pumps'): its volume with the rectangular storms, its pumps scaled together so that all of them "
            "running deliver the Qlim entered in its row. When 'Conduit diameters' is ticked, at the end of every pass the circular conduits "
            "are sized too (Chicago storm, filling limit and catalogue below), on the network with every "
            "structure at its current size, so network and structures converge together. The single-element "
            "tools (conduits, weir sizing, storage verification, pumps) stay available to size one element "
            "at a time. The structures are written as a new revision; the diameters can be written into the "
            "conduit layer.")
        note.setWordWrap(True)
        layout.addWidget(note)
        table = self.tbl_coordinated = QTableWidget(len(rows), 7)
        table.setHorizontalHeaderLabels(["Size", "Structure", "Sized with", "Qatt / pumps Qlim [L/s]", "Head [m]",
                                         "Max down [L/s]", "Weir"])
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setStretchLastSection(True)
        self._coordinated_keys = []

        def spin(value, decimals, maximum, step, special=None):
            box = QDoubleSpinBox()
            box.setRange(0.0, maximum)
            box.setDecimals(decimals)
            box.setSingleStep(step)
            box.setValue(value)
            if special:
                box.setSpecialValueText(special)
            return box

        for row, (key, kind, ident, label) in enumerate(rows):
            self._coordinated_keys.append((key, kind, ident))
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(Qt.Checked if memory.get("include", {}).get(key, True) else Qt.Unchecked)
            table.setItem(row, 0, check)
            name = QTableWidgetItem(label)
            name.setFlags(Qt.ItemIsEnabled)
            table.setItem(row, 1, name)
            if kind == "storage":
                role = QComboBox()
                role.addItem("Detention storage · rectangular storms", "storage")
                role.addItem("Pump wet well · sized with the pump (Chicago)", "wet_well")
                pumped = any(str(p.get("from_node")) == ident for p in self.pump_definitions)
                if pumped:
                    role.addItem("Storage emptied by pumps · rectangular storms, pumps to Qlim", "pumped_storage")
                    role.setItemData(2, "Detention storage whose outlet is its pumps: the volume is sized with "
                                        "the rectangular storms and the pump curves are scaled so that the "
                                        "largest pumped flow is the Qlim entered in this row (number of pumps "
                                        "and start/stop levels as entered). Qlim 0: pumps kept as entered.",
                                     Qt.ToolTipRole)
                default = (memory.get("storage_roles") or memory.get("roles") or {}).get(
                    ident, "wet_well" if pumped else "storage")
                role.setCurrentIndex(max(0, role.findData(default)))
                table.setCellWidget(row, 2, role)
            else:
                text = QTableWidgetItem("Chicago storm")
                text.setFlags(Qt.ItemIsEnabled)
                table.setItem(row, 2, text)
            if kind == "storage" and table.cellWidget(row, 2).count() > 2:
                qlim = spin(float(memory.get("pump_qlim", {}).get(ident, 0.0)), 1, 100000.0, 5.0, "as entered")
                qlim.setToolTip("Storage emptied by pumps: largest pumped flow allowed [L/s] (Qlim of the pumps). "
                                "Used only with the 'Storage emptied by pumps' role.")
                table.setCellWidget(row, 3, qlim)
                for col in range(4, 7):
                    empty = QTableWidgetItem("")
                    empty.setFlags(Qt.NoItemFlags)
                    table.setItem(row, col, empty)
            elif kind == "weir":
                values = memory.get("weirs", {}).get(ident, {})
                table.setCellWidget(row, 3, spin(values.get("q_att_lps", 50.0), 1, 100000.0, 5.0))
                table.setCellWidget(row, 4, spin(values.get("max_head_m", 0.30), 3, 10.0, 0.05))
                table.setCellWidget(row, 5, spin(values.get("q_down_max_lps", 0.0), 1, 100000.0, 5.0, "no limit"))
                kind_box = QComboBox()
                kind_box.addItem("Frontal", "frontal")
                kind_box.addItem("Lateral (De Marchi)", "lateral")
                kind_box.setCurrentIndex(max(0, kind_box.findData(values.get("kind", "frontal"))))
                table.setCellWidget(row, 6, kind_box)
            else:
                for col in range(3, 7):
                    empty = QTableWidgetItem("")
                    empty.setFlags(Qt.NoItemFlags)
                    table.setItem(row, col, empty)
        table.resizeColumnsToContents()
        for col, width in ((2, 360), (3, 150), (4, 80), (5, 110)):
            table.setColumnWidth(col, width)
        layout.addWidget(table, 1)
        tip = QLabel(
            "A pump station below an overflow weir must pump at least the flow the weir passes on "
            "downstream at its design head: set 'Max down' on that weir to keep the pumps small.")
        tip.setWordWrap(True)
        layout.addWidget(tip)
        form = QFormLayout()
        self.spn_co_chicago = QSpinBox()
        self.spn_co_chicago.setRange(5, 2880)
        self.spn_co_chicago.setSuffix(" min")
        self.spn_co_chicago.setValue(int(memory.get("chicago_min", self._storm_duration_min())))
        form.addRow("Chicago storm duration:", self.spn_co_chicago)
        self.txt_co_durations = QLineEdit(memory.get("durations", self.txt_storage_durations.text()
                                                     if hasattr(self, "txt_storage_durations") else DEFAULT_DURATIONS))
        self.txt_co_durations.setToolTip("Durations of the rectangular storms for the storages, in hours.")
        form.addRow("Rectangular storm durations [h]:", self.txt_co_durations)
        self.spn_co_emptying = QDoubleSpinBox()
        self.spn_co_emptying.setRange(0.0, 720.0)
        self.spn_co_emptying.setDecimals(1)
        self.spn_co_emptying.setSuffix(" h")
        self.spn_co_emptying.setSpecialValueText("no check")
        self.spn_co_emptying.setValue(float(memory.get(
            "emptying_limit_h", self.spn_storage_emptying_h.value() if hasattr(self, "spn_storage_emptying_h") else 48.0)))
        self.spn_co_emptying.setToolTip(
            "Every storage must be empty within this time from the end of the rain. The final rectangular "
            "runs go on after the rain for this time plus a margin. 0 = no check.")
        form.addRow("Storages · maximum emptying time:", self.spn_co_emptying)
        self.chk_co_crest = QCheckBox("Keep each storage below the crest of the overflow weirs upstream of it")
        self.chk_co_crest.setChecked(memory.get("limit_storage_to_crest", True))
        form.addRow(self.chk_co_crest)
        self.chk_co_inlet = QCheckBox("Keep each storage below the filling limit of the sewers entering it")
        self.chk_co_inlet.setToolTip(
            "A storage filled above the filling limit of its incoming sewer backs water up into the network: "
            "the sewers hold the volume (and are enlarged for it) and slosh with the storage.")
        self.chk_co_inlet.setChecked(memory.get("limit_storage_to_inlet", True))
        form.addRow(self.chk_co_inlet)
        self.chk_co_overflow = QCheckBox("Count the water spilled by weirs upstream as missing storage volume")
        self.chk_co_overflow.setChecked(memory.get("count_overflow", False))
        self.chk_co_overflow.setToolTip("Off: the weirs being sized are designed overflows, their spill is wanted.")
        form.addRow(self.chk_co_overflow)
        self.spn_co_passes = QSpinBox()
        self.spn_co_passes.setRange(1, 10)
        self.spn_co_passes.setValue(int(memory.get("max_passes", 4)))
        form.addRow("Largest number of passes:", self.spn_co_passes)
        self.spn_co_starts = QDoubleSpinBox()
        self.spn_co_starts.setRange(0.0, 60.0)
        self.spn_co_starts.setValue(float(memory.get("max_starts_per_hour", 10.0)))
        self.spn_co_starts.setSpecialValueText("no check")
        form.addRow("Pump start-ups per hour (max):", self.spn_co_starts)
        self.spn_co_pumps = QSpinBox()
        self.spn_co_pumps.setRange(1, 6)
        self.spn_co_pumps.setValue(int(memory.get("max_duty_pumps", 3)))
        form.addRow("Duty pumps per station (max):", self.spn_co_pumps)
        self.spn_co_fill = QDoubleSpinBox()
        self.spn_co_fill.setRange(1.0, 200.0)
        self.spn_co_fill.setSuffix(" %")
        self.spn_co_fill.setValue(float(memory.get("max_fill_pct", 80.0)))
        form.addRow("Conduits · maximum filling:", self.spn_co_fill)
        self.spn_co_flood = QDoubleSpinBox()
        self.spn_co_flood.setRange(0.0, 1000000.0)
        self.spn_co_flood.setDecimals(3)
        self.spn_co_flood.setSuffix(" m³/node")
        self.spn_co_flood.setValue(float(memory.get("max_flood_m3", 0.0)))
        form.addRow("Conduits · allowable flooding:", self.spn_co_flood)
        self.spn_co_v_min, self.spn_co_v_max = velocity_spinboxes()
        form.addRow("Conduits · velocity (check only):", velocity_row(self.spn_co_v_min, self.spn_co_v_max))
        self.txt_co_diameters = QLineEdit(memory.get(
            "diameters", "0.20, 0.25, 0.30, 0.40, 0.50, 0.60, 0.80, 1.00, 1.20, 1.50, 2.00, 2.50"))
        self.txt_co_diameters.setToolTip(
            "Available internal diameters in metres, separated by commas. The diameters of the conduit "
            "layer are the smallest allowed: a conduit is never made smaller than entered.")
        form.addRow("Conduits · diameter catalogue [m]:", self.txt_co_diameters)
        self.chk_co_write_diameters = QCheckBox(
            "Write the sized diameters into the conduit layer (the entered ones are kept in a CSV)")
        self.chk_co_write_diameters.setChecked(memory.get("write_diameters", True))
        self.chk_co_write_diameters.setToolTip(
            "So that the next simulation, a new coordinated sizing or any single-element tool starts from "
            "the sized network. Off: the diameters are only in the results (archived models, results layer, "
            "coordinated_diameters.csv).")
        form.addRow(self.chk_co_write_diameters)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        run = QPushButton("Size all structures together")
        run.clicked.connect(self._run_coordinated_sizing_from_dialog)
        buttons.addWidget(run)
        results = QPushButton("Open coordinated sizing results…")
        results.clicked.connect(lambda: self.show_coordinated_sizing())
        buttons.addWidget(results)
        buttons.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(dialog.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self._coordinated_default_cd = DEFAULT_CD
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _coordinated_params(self):
        from .storage_verification import parse_durations

        table = self.tbl_coordinated
        include, roles, weirs, pump_qlim = {}, {}, {}, {}
        for row, (key, kind, ident) in enumerate(self._coordinated_keys):
            include[key] = table.item(row, 0).checkState() == Qt.Checked
            if kind == "storage":
                roles[ident] = table.cellWidget(row, 2).currentData()
                if isinstance(table.cellWidget(row, 3), QDoubleSpinBox):
                    pump_qlim[ident] = float(table.cellWidget(row, 3).value())
            if kind == "weir":
                kind_value = table.cellWidget(row, 6).currentData()
                weirs[ident] = {
                    "q_att_lps": float(table.cellWidget(row, 3).value()),
                    "max_head_m": float(table.cellWidget(row, 4).value()),
                    "q_down_max_lps": float(table.cellWidget(row, 5).value()),
                    "kind": kind_value, "cd": self._coordinated_default_cd[kind_value],
                }
        params = {
            "include": include, "storage_roles": roles, "weirs": weirs, "pump_qlim": pump_qlim,
            "chicago_min": int(self.spn_co_chicago.value()),
            "durations": self.txt_co_durations.text(),
            "duration_list": parse_durations(self.txt_co_durations.text()),
            "limit_storage_to_crest": self.chk_co_crest.isChecked(),
            "limit_storage_to_inlet": self.chk_co_inlet.isChecked(),
            "count_overflow": self.chk_co_overflow.isChecked(),
            "emptying_limit_h": float(self.spn_co_emptying.value()),
            "idf": self._idf().as_dict(),
            "max_passes": int(self.spn_co_passes.value()),
            "max_starts_per_hour": float(self.spn_co_starts.value()),
            "max_duty_pumps": int(self.spn_co_pumps.value()),
            "size_conduits": include.get("conduits:network", False),
            "max_fill_pct": float(self.spn_co_fill.value()),
            "max_flood_m3": float(self.spn_co_flood.value()),
            "min_velocity_ms": float(self.spn_co_v_min.value()),
            "max_velocity_ms": float(self.spn_co_v_max.value()),
            "diameters": self.txt_co_diameters.text(),
            "diameters_m": parse_diameter_catalogue(self.txt_co_diameters.text()),
            "write_diameters": self.chk_co_write_diameters.isChecked(),
        }
        self.coordinated_memory = {k: v for k, v in params.items() if k != "duration_list"}
        save_velocity_limits(params["min_velocity_ms"], params["max_velocity_ms"])
        return params

    def _run_coordinated_sizing_from_dialog(self):
        try:
            params = self._coordinated_params()
        except ValueError as error:
            QMessageBox.warning(self, "Coordinated sizing", str(error))
            return
        selected = [key for key, on in params["include"].items() if on]
        if not selected:
            QMessageBox.warning(self, "Coordinated sizing", "Tick at least one structure to size.")
            return
        for key in selected:
            kind, ident = key.split(":", 1)
            if kind == "weir" and (params["weirs"][ident]["q_att_lps"] <= 0 or params["weirs"][ident]["max_head_m"] <= 0):
                QMessageBox.warning(self, "Coordinated sizing",
                                    f"Weir {ident}: enter an activation flow and a head on the crest greater than zero.")
                return
        self.coordinated_dialog.close()
        self.generate_model(run_simulation=True, coordinated=params)

    def _start_swmm_pool(self, progress, cancel_message):
        """Start the SWMM worker processes (parallel_runs.py) for one sizing:
        every simulation then runs outside QGIS, which keeps redrawing, and
        Cancel stops it at once; independent storms run in parallel.  Without
        a usable interpreter the simulations run inside QGIS as before."""
        from .parallel_runs import SwmmError, SwmmPool, default_workers

        self._stop_swmm_pool()
        if default_workers() <= 0:
            return None

        def tick():
            QApplication.processEvents()
            if progress.wasCanceled():
                raise InterruptedError(cancel_message)

        try:
            pool = SwmmPool(poll=tick, log=self.log_msg)
        except SwmmError as error:
            self.log_msg("SWMM runs inside QGIS (no parallel workers: {}).".format(error))
            return None
        self.log_msg("SWMM runs in {} parallel worker process(es) ({}); QGIS stays responsive.".format(
            pool.size, pool.python))
        self._swmm_pool = pool
        return pool

    def _stop_swmm_pool(self):
        pool = getattr(self, "_swmm_pool", None)
        self._swmm_pool = None
        if pool is not None:
            pool.close(kill=True)

    def _pool_run(self, pool, inp_file, rpt_file, out_file):
        from .parallel_runs import SwmmError

        try:
            pool.run(inp_file, rpt_file, out_file)
        except SwmmError as error:
            raise Exception("The SWMM simulation of {} returned an error: {}".format(inp_file, error))

    def _run_swmm_batch(self, jobs, quiet=False):
        """Run independent simulations [(inp, rpt, out)]: in parallel when
        the workers are running, else one by one inside QGIS."""
        from .parallel_runs import SwmmError

        pool = getattr(self, "_swmm_pool", None)
        if pool is None:
            for inp_file, rpt_file, out_file in jobs:
                (self._quiet_swmm if quiet else self.run_swmm_qgis_python)(inp_file, rpt_file, out_file)
            return
        if not quiet:
            self.log_msg("Running {} SWMM simulations in parallel:".format(len(jobs)))
            for inp_file, _rpt_file, _out_file in jobs:
                self.log_msg(f"INP: {inp_file}")
        try:
            pool.run_many(jobs)
        except SwmmError as error:
            raise Exception("The SWMM simulation returned an error. Check the log and the .rpt file. "
                            "Original error: {}".format(error))

    def _quiet_swmm(self, inp_file, rpt_file, out_file):
        """Run SWMM without the log lines of run_swmm_qgis_python (hundreds of runs)."""
        pool = getattr(self, "_swmm_pool", None)
        if pool is not None:
            return self._pool_run(pool, inp_file, rpt_file, out_file)
        try:
            from swmm.toolkit import solver
        except Exception as error:
            raise Exception("swmm-toolkit is not installed in the QGIS Python environment: {}".format(error))
        from .optimizer import run_stable

        runner = getattr(solver, "run", None) or getattr(solver, "swmm_run")
        try:
            run_stable(runner, inp_file, rpt_file, out_file, log=self.log_msg)
        except Exception as error:
            raise Exception("The SWMM simulation of {} returned an error: {}".format(inp_file, error))

    def _run_coordinated_sizing(self, params, base, results_root, name, settings, applied, nodi_layer, model):
        """Size the selected structures together (see coordinated.py)."""
        import shutil
        from . import coordinated as co
        from .optimizer import InpDocument, OptimizerSettings
        from .storage_verification import hours, hours_label, rectangular_storm

        curve = self._idf()
        crs_wkt = nodi_layer.crs().toWkt()
        include = {key for key, on in params["include"].items() if on}
        try:
            self._storm_override = ("Chicago", params["chicago_min"])
            chicago_text = self.build_inp(*model)
            chicago = co.Storm.from_inp(chicago_text, co.CHICAGO, params["chicago_min"])
            rectangular = []
            for duration in params["duration_list"]:
                self._storm_override = ("Rectangular", duration)
                rectangular.append(co.Storm.from_inp(self.build_inp(*model), co.RECTANGULAR, duration,
                                                     rectangular_storm(curve, duration)[0]))
        finally:
            self._storm_override = None
        base_inp = os.path.join(str(base), "modello_base_chicago.inp")
        with open(base_inp, "w", encoding="utf-8") as handle:
            handle.write(chicago_text)
        optimizer_settings = OptimizerSettings(
            max_starts_per_hour=params["max_starts_per_hour"], max_duty_pumps=params["max_duty_pumps"],
            max_fill_pct=params.get("max_fill_pct", 80.0), max_flood_m3=params.get("max_flood_m3", 0.0),
            min_velocity_ms=params.get("min_velocity_ms", velocity_checks.MIN_VELOCITY_MS),
            max_velocity_ms=params.get("max_velocity_ms", velocity_checks.MAX_VELOCITY_MS),
            diameters_m=tuple(params.get("diameters_m") or OptimizerSettings().diameters_m))
        progress = QProgressDialog("Preparing coordinated sizing...", "Cancel", 0, 0, self)
        progress.setWindowTitle("Coordinated sizing")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        pool = self._start_swmm_pool(progress, "Coordinated sizing cancelled by the user.")

        def step(text):
            progress.setLabelText(text)
            QApplication.processEvents()
            if progress.wasCanceled():
                raise InterruptedError("Coordinated sizing cancelled by the user.")

        work = Path(base) / "work"
        try:
            coordinator = co.Coordinator(
                InpDocument(chicago_text), str(work), chicago, rectangular, params, self._quiet_swmm,
                settings=optimizer_settings, progress=step, log=self.log_msg, include=include,
                run_many=(lambda jobs: self._run_swmm_batch(jobs, quiet=True)) if pool is not None else None)
            result = coordinator.run()
            step("Writing the sized structures into the model...")
            conduit_layer = None
            if result.get("conduits"):
                co.write_conduits_csv(Path(base) / "coordinated_diameters.csv", result)
                if params.get("write_diameters"):
                    conduit_layer = self._write_coordinated_diameters(result["conduits"])
            changed = self._write_coordinated_sizes(result)
            if conduit_layer and (conduit_layer.get("written") or conduit_layer.get("additions")):
                changed.append("{} conduit diameters{}".format(
                    conduit_layer["written"] + conduit_layer["additions"],
                    " in layer " + conduit_layer["layer"] if conduit_layer.get("written") else ""))
            applied = self._capture_additions()
            # Archive the final runs: the Chicago storm and the critical
            # rectangular storm of every storage.
            archived = []
            files = result["files"]
            runs = [("Chicago {} min".format(params["chicago_min"]), files["chicago"], None)]
            critical = {c.get("critical_duration_min") for c in result["checks"].values()
                        if c.get("critical_duration_min")}
            runs += [("D {}".format(hours_label(r["duration_min"])), r, r["duration_min"])
                     for r in files["rectangular"] if r["duration_min"] in critical]
            for label, paths, duration in runs:
                folder = new_archive(results_root, "Simulations", "{}-{}".format(
                    name, "chicago" if duration is None else "D{}h".format(hours(duration))))
                for key in ("inp", "rpt", "out"):
                    shutil.copy2(paths[key], folder / Path(paths[key]).name)
                run_settings = settings if duration is None else dict(
                    settings, spn_duration=float(duration), cmb_rain_type=self.cmb_rain_type.findText("Rectangular"))
                write_manifest(folder, "simulation.json", {
                    "schema": 1, "name": "{} · {}".format(name, label), "settings": run_settings,
                    "additions": applied,
                    "completed_at": datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"),
                    "revision": str(self.active_revision.resolve()) if self.active_revision else None,
                    "inp": Path(paths["inp"]).name, "out": Path(paths["out"]).name, "crs": crs_wkt,
                    "coordinated": str(Path(base).resolve()),
                })
                archived.append({"label": label, "folder": str(folder.resolve()),
                                 "inp": Path(paths["inp"]).name, "out": Path(paths["out"]).name})
        finally:
            progress.close()
            self._stop_swmm_pool()
            shutil.rmtree(work, ignore_errors=True)
        record = {k: v for k, v in result.items() if k != "files"}
        if conduit_layer:
            record["conduit_layer"] = conduit_layer
        record.update(schema=1, name=name, params={k: v for k, v in params.items() if k != "include"},
                      include=sorted(include), simulations_archived=archived, changed=changed,
                      completed_at=datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S.%f"), crs=crs_wkt)
        write_manifest(base, co.MANIFEST, record)
        co.write_csv(Path(base) / "coordinated_sizing.csv", record)
        for warning in result["warnings"]:
            self.log_msg("Warning: " + warning)
        self.log_msg("Coordinated sizing {} in {} pass(es), {} simulations. Archived: {}".format(
            "converged" if result["converged"] else "NOT converged", len(result["passes"]),
            result["simulations"], base))
        if archived:
            first = archived[0]
            self._set_temporal_source(str(Path(first["folder"]) / first["inp"]),
                                      str(Path(first["folder"]) / first["out"]), nodi_layer)
            self._refresh_simulation_results(preferred=Path(first["folder"]))
        self.show_coordinated_sizing(base)

    def _write_coordinated_sizes(self, result):
        """Write every sized structure into Manual SWMM additions as one revision."""
        state = result["state"]
        sized = set(result.get("details") or {})
        changed = []
        for item in self.weir_definitions:
            link = str(item.get("link_id"))
            values = state["weirs"].get(link)
            if values and "weir:" + link in sized:
                item.update(offset=round(values["offset"], 3), width=round(values["width"], 3),
                            coeff=round(values["coeff"], 3), type=values["type"], shape="RECT_OPEN",
                            endcon=0.0, height=round(values["height"], 3))
                changed.append("weir {} crest {:.3f} m, length {:.2f} m".format(link, item["offset"], item["width"]))
        details = result.get("details") or {}
        sized_orifices = {key.split(":", 1)[1] for key in sized if key.startswith("orifice:")}
        sized_orifices |= {o for detail in details.values() for o in (detail.get("orifices") or {})}
        for item in self.orifice_definitions:
            link = str(item.get("link_id"))
            diameter = state["orifices"].get(link)
            if link in sized_orifices and diameter:
                item.update(height=round(diameter, 4), width=0.0, shape="CIRCULAR")
                changed.append("orifice {} Ø {:.3f} m".format(link, diameter))
        for item in self.storage_definitions:
            node = str(item.get("node_id"))
            if "storage:" + node in sized and node in state["storages"]:
                item["curve"] = [tuple(point) for point in state["storages"][node]]
                changed.append("storage {}".format(node))
        stations = result.get("pump_stations") or {}
        for pump, station in stations.items():
            if not station.get("changed"):
                continue
            main = next((p for p in self.pump_definitions if str(p.get("pump_id")) == pump), None)
            if main is None:
                continue
            # Duty pumps of an earlier sizing are replaced by the new station.
            # A pump of a storage emptied by pumps only has its curve scaled:
            # the other pumps of that storage stay as entered.
            if not station.get("plain"):
                self.pump_definitions = [p for p in self.pump_definitions
                                         if not re.fullmatch(re.escape(pump) + r"_\d+", str(p.get("pump_id")))]
            scale = float(station["scale"])
            if abs(scale - 1.0) > 1e-9:
                shared = any(p is not main and str(p.get("curve")) == str(main.get("curve"))
                             for p in self.pump_definitions)
                if shared:
                    main["curve"] = "{}_{}".format(main.get("curve"), pump)
                main["curve_points"] = [(float(x), round(float(y) * scale, 4)) for x, y in main["curve_points"]]
            levels = station["levels"]
            if levels and levels[0][0] is not None:
                main["startup"], main["shutoff"] = round(levels[0][0], 3), round(levels[0][1], 3)
            index = self.pump_definitions.index(main)
            for number, pump_id in enumerate(station["ids"][1:], start=2):
                extra = json.loads(json.dumps(main))
                extra["pump_id"] = pump_id
                extra["replace_link"] = ""
                start, stop = levels[number - 1] if len(levels) >= number else levels[-1]
                extra["startup"], extra["shutoff"] = round(start, 3), round(stop, 3)
                self.pump_definitions.insert(index + number - 1, extra)
            if abs(float(station.get("area_factor", 1.0)) - 1.0) > 1e-9:
                for storage in self.storage_definitions:
                    if str(storage.get("node_id")) == str(station["wet_well"]):
                        storage["curve"] = [(float(d), round(float(a) * station["area_factor"], 3))
                                            for d, a in storage["curve"]]
            changed.append("pump {} of storage {}: {:.1f} L/s".format(pump, station["wet_well"], station["flow_per_pump"])
                           if station.get("plain") else "pump station {}: {} x {:.1f} L/s".format(
                               pump, len(station["ids"]), station["flow_per_pump"]))
        if not changed:
            return changed
        self._refresh_storage_definitions_table()
        self._refresh_orifice_table()
        self._refresh_weir_table()
        self._refresh_pump_table()
        self._save_revision()
        self.log_msg("Coordinated sizing written into the model (new revision): " + "; ".join(changed) + ".")
        return changed

    def _write_coordinated_diameters(self, conduits):
        """Write the sized diameters where the model reads them: a conduit
        shape override or a manual conduit (Manual SWMM additions, new
        revision), otherwise the conduit layer (every diameter field it has,
        in metres or millimetres; a diam_m field is added when it has none).
        Returns {"layer", "fields", "written", "additions"}."""
        changed = {c["id"]: float(c["final_m"]) for c in conduits if c.get("changed")}
        info = {"layer": "", "fields": [], "written": 0, "additions": 0}
        if not changed:
            return info
        for table, column in ((self.tbl_conduit_shape_overrides, 2), (self.tbl_extra_links, 4)):
            for row in range(table.rowCount()):
                link = self._table_text(table, row, 0)
                if link in changed and self._table_text(table, row, column - 1, "CIRCULAR").upper() == "CIRCULAR":
                    table.setItem(row, column, QTableWidgetItem("{:.3f}".format(changed.pop(link))))
                    info["additions"] += 1
        if info["additions"]:
            self._save_revision()
        layer = self.get_layer(self.cmb_condotte)
        if layer is None or not changed:
            return info
        info["layer"] = layer.name()
        names = layer.fields().names()
        metres = [n for n in ("D", "diam_m") if n in names]
        millimetres = [n for n in ("diam_mm", "DN", "diametro", "D_mm") if n in names]
        was_editing = layer.isEditable()
        if not was_editing and not layer.startEditing():
            self.log_msg("Warning: the conduit layer {} cannot be edited: the sized diameters are in "
                         "coordinated_diameters.csv.".format(layer.name()))
            return info
        if not metres and not millimetres:
            layer.addAttribute(QgsField("diam_m", QVariant.Double))
            layer.updateFields()
            metres = ["diam_m"]
        fields = layer.fields()
        for feature in layer.getFeatures():
            link = self._conduit_id_from_feature(feature)
            if link not in changed:
                continue
            for name in metres + millimetres:
                index = fields.indexOf(name)
                value = changed[link] if name in metres else changed[link] * 1000.0
                if fields.at(index).type() in (QVariant.Int, QVariant.LongLong):
                    value = int(round(value))
                layer.changeAttributeValue(feature.id(), index, value)
            info["written"] += 1
        if not was_editing and not layer.commitChanges():
            self.log_msg("Warning: the diameters could not be saved in {}: {}".format(
                layer.name(), "; ".join(layer.commitErrors())))
            layer.rollBack()
            info["written"] = 0
            return info
        info["fields"] = metres + millimetres
        self.log_msg("{} sized conduit diameters written into layer {} ({}){}.".format(
            info["written"], layer.name(), ", ".join(info["fields"]),
            "; save the layer edits to keep them" if was_editing else ""))
        return info

    def show_coordinated_sizing(self, folder=None):
        """Summary window of a coordinated sizing: sizes per pass and final checks."""
        from .coordinated import MANIFEST, summary_rows

        if folder is None:
            choice = self._choose_saved_archive("CoordinatedSizings", MANIFEST, "Open coordinated sizing")
            if choice is None:
                return
            folder = choice[0]
        try:
            record = read_manifest(Path(folder) / MANIFEST)
        except (OSError, ValueError):
            record = None
        if not record:
            QMessageBox.warning(self, "Coordinated sizing", f"No coordinated sizing results in {folder}.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Coordinated sizing · {}".format(record.get("name", "")))
        dialog.resize(1100, 700)
        layout = QVBoxLayout(dialog)
        status = QLabel("<b>{}</b> · {} pass(es) · {} SWMM simulations · Chicago {} min, rectangular storms {} h".format(
            "Sizes consistent with each other" if record.get("converged") else "Sizes still changing",
            len(record.get("passes", [])), record.get("simulations"),
            (record.get("chicago") or {}).get("duration_min"),
            ", ".join("{:g}".format(d / 60.0) for d in record.get("durations", []))))
        status.setWordWrap(True)
        layout.addWidget(status)
        headers, rows = summary_rows(record)
        table = QTableWidget(len(rows), len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                table.setItem(r, c, item)
        table.setWordWrap(True)
        table.resizeColumnsToContents()
        for col in range(2, len(headers)):
            table.setColumnWidth(col, min(table.columnWidth(col), 330))
        table.resizeRowsToContents()
        table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(table, 1)
        sized = [c for c in record.get("conduits") or [] if c.get("changed")]
        if record.get("conduits"):
            written = (record.get("conduit_layer") or {})
            where = ("written into layer {}".format(written["layer"]) if written.get("written")
                     else "not written into the conduit layer (see coordinated_diameters.csv)")
            caption = QLabel("<b>Conduit diameters</b> · {} of {} changed{}".format(
                len(sized), len(record["conduits"]), ", " + where if sized else ""))
            caption.setWordWrap(True)
            layout.addWidget(caption)
        if sized:
            velocity = record.get("velocity") or {}
            pipes = QTableWidget(len(sized), 5)
            pipes.setHorizontalHeaderLabels(["Conduit", "Length [m]", "Ø entered [m]", "Ø sized [m]", "v max [m/s]"])
            pipes.verticalHeader().setVisible(False)
            for r, c in enumerate(sized):
                speed = c.get("v_max_ms")
                flag = {"low": " (low)", "high": " (high)"}.get(
                    velocity_checks.status(speed, velocity.get("min_ms"), velocity.get("max_ms")), "")
                for col, value in enumerate((c["id"], "{:.1f}".format(c.get("length_m") or 0.0),
                                             "{:.3f}".format(c["input_m"]), "{:.3f}".format(c["final_m"]),
                                             "" if speed is None else "{:.2f}{}".format(speed, flag))):
                    item = QTableWidgetItem(value)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    pipes.setItem(r, col, item)
            pipes.horizontalHeader().setStretchLastSection(True)
            pipes.setMaximumHeight(170)
            layout.addWidget(pipes)
        warnings = record.get("warnings") or []
        text = QLabel("<b>Checks with the final sizes</b><br>" + (
            "<br>".join("• " + w for w in warnings) if warnings else "Every structure meets its target."))
        text.setWordWrap(True)
        text.setTextFormat(Qt.RichText)
        layout.addWidget(text)
        buttons = QHBoxLayout()
        open_folder = QPushButton("Open folder")
        open_folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))
        buttons.addWidget(self._report_button(folder, dialog))
        buttons.addWidget(open_folder)
        buttons.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        dialog.exec_()

    def show_weir_sizing(self, folder=None):
        """Summary window of a weir sizing: design, SWMM rounds and hydrograph."""
        from .weir_sizing import MANIFEST
        from .weir_view import WeirSizingPanel

        if folder is None:
            choice = self._choose_saved_archive("WeirSizings", MANIFEST, "Open weir sizing")
            if choice is None:
                return
            folder = choice[0]
        try:
            record = read_manifest(Path(folder) / MANIFEST)
        except (OSError, ValueError):
            record = None
        if not record:
            QMessageBox.warning(self, "Overflow weir sizing", f"No weir sizing results in {folder}.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Overflow weir sizing · {record['weir']} · {record['name']}")
        dialog.resize(1000, 980)
        layout = QVBoxLayout(dialog)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(WeirSizingPanel(record))
        layout.addWidget(scroll, 1)
        buttons = QHBoxLayout()
        buttons.addWidget(self._report_button(folder, dialog))
        buttons.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        dialog.exec_()

    def show_optimization(self, folder=None):
        """Summary window of a conduit / pump-station sizing (optimizer)."""
        if folder is None:
            path, _filter = QFileDialog.getOpenFileName(
                self, "Open conduit/pump sizing", self.output_dir_path(), "Optimization summary (optimization.json)")
            if not path:
                return
            folder = Path(path).parent
        try:
            record = read_manifest(Path(folder) / "optimization.json")
        except (OSError, ValueError):
            record = None
        if not record:
            QMessageBox.warning(self, "Conduit and pump sizing", f"No optimization results in {folder}.")
            return
        pumps_only = record.get("mode") == "pumps"
        initial, final = record.get("initial") or {}, record.get("final") or {}
        dialog = QDialog(self)
        dialog.setWindowTitle("{} · {}".format("Pump station sizing" if pumps_only else "Conduit and pump sizing",
                                               record.get("name", "")))
        dialog.resize(1000, 720)
        layout = QVBoxLayout(dialog)
        status = QLabel("<b>{}</b> · {} SWMM simulations, {} accepted changes".format(
            ("All thresholds met" + (" (velocity warnings below)" if record.get("warnings") else ""))
            if record.get("feasible") else "Best solution found: some thresholds are still exceeded",
            record.get("simulations"), sum(1 for t in record.get("trials") or [] if t.get("accepted"))))
        status.setWordWrap(True)
        layout.addWidget(status)

        def fill(table, headers, rows):
            table.setColumnCount(len(headers))
            table.setRowCount(len(rows))
            table.setHorizontalHeaderLabels(headers)
            table.verticalHeader().setVisible(False)
            for r, values in enumerate(rows):
                for c, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    table.setItem(r, c, item)
            table.resizeColumnsToContents()
            table.horizontalHeader().setStretchLastSection(True)

        def names(values):
            return ", ".join(values or []) or "-"

        velocity = final.get("velocity") or {}

        def speed_names(metrics, kind):
            values = (metrics.get("velocity") or {}).get(kind) or {}
            return ", ".join("{} ({:.2f})".format(k, v) for k, v in sorted(values.items())) or "-"

        compare = QTableWidget()
        fill(compare, ["", "Starting model", "Sized model"], [
            ["Flooding above the allowed [m³]", "{:.1f}".format(initial.get("flood_m3") or 0.0),
             "{:.1f}".format(final.get("flood_m3") or 0.0)],
            ["Flooded nodes", names(initial.get("flooded_nodes")), names(final.get("flooded_nodes"))],
            ["Conduits above the filling limit", names(initial.get("critical_links")),
             names(final.get("critical_links"))],
            ["Summed excess filling [%]", "{:.1f}".format(initial.get("overload_pct") or 0.0),
             "{:.1f}".format(final.get("overload_pct") or 0.0)],
        ] + ([
            ["Conduits below {:g} m/s (self-cleaning)".format(velocity["min_ms"]),
             speed_names(initial, "slow"), speed_names(final, "slow")],
            ["Conduits above {:g} m/s".format(velocity["max_ms"]),
             speed_names(initial, "fast"), speed_names(final, "fast")],
        ] if velocity else []))
        height = 175 + (60 if velocity else 0)
        compare.setMinimumHeight(height)
        compare.setMaximumHeight(height)
        layout.addWidget(compare)
        if record.get("warnings"):
            note = QLabel("<b>Warnings</b><br>" + "<br>".join(
                "• " + w.replace("&", "&amp;").replace("<", "&lt;") for w in record["warnings"]))
            note.setWordWrap(True)
            note.setStyleSheet("color: #a15c00;")
            layout.addWidget(note)
        if not pumps_only:
            changed = [c for c in record.get("conduits") or [] if c.get("changed")]
            layout.addWidget(QLabel("<b>Conduits changed: {}</b>".format(len(changed))))
            conduits = QTableWidget()
            fill(conduits, ["Conduit", "Length [m]", "Ø before [m]", "Ø after [m]", "v max [m/s]"],
                 [[c["id"], "{:.1f}".format(c.get("length_m") or 0.0), "{:.3f}".format(c["old_m"]),
                   "{:.3f}".format(c["new_m"]),
                   "" if c.get("v_max_ms") is None else "{:.2f}{}".format(c["v_max_ms"], {
                       "low": " (low)", "high": " (high)"}.get(velocity_checks.status(
                           c["v_max_ms"], velocity.get("min_ms"), velocity.get("max_ms")), ""))]
                  for c in changed])
            layout.addWidget(conduits, 2)
        pumps = record.get("pumps") or {}
        if pumps:
            layout.addWidget(QLabel("<b>Pump stations</b>"))
            table = QTableWidget()
            rows = []
            for pump, info in sorted(pumps.items()):
                if not info.get("changed"):
                    rows.append([pump, "{:.1f}".format(info.get("max_flow") or 0.0), "unchanged", "", "", ""])
                    continue
                rows.append([pump, "{:.1f}".format(info.get("max_flow") or 0.0),
                             "{:.1f}".format(info.get("new_max_flow") or 0.0),
                             "{} x {:.1f}{}".format(info.get("duty_pumps"), info.get("flow_per_pump") or 0.0,
                                                    " + standby" if info.get("standby_pumps") else ""),
                             "" if not info.get("wet_well_area_m2") else "{:.1f}".format(info["wet_well_area_m2"]),
                             "" if info.get("starts_per_hour") is None else "{} (limit {:g})".format(
                                 info["starts_per_hour"], info.get("starts_limit") or 0)])
            fill(table, ["Pump", "Q before [L/s]", "Q after [L/s]", "Duty pumps [L/s]", "Wet well [m²]",
                         "Start-ups/h"], rows)
            layout.addWidget(table, 1)
        buttons = QHBoxLayout()
        buttons.addWidget(self._report_button(folder, dialog))
        open_folder = QPushButton("Open folder")
        open_folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))
        buttons.addWidget(open_folder)
        buttons.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(dialog.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        dialog.exec_()

    def show_storage_verification(self, folder=None):
        """Show the max-volume-vs-duration chart of a storage verification."""
        from .idf import Idf
        from .verification_view import VerificationPanel, load_verification

        if folder is None:
            choice = self._choose_saved_archive("StorageVerifications", "verification.json", "Open storage verification")
            if choice is None:
                return
            folder = choice[0]
        record = load_verification(folder)
        if record is None:
            QMessageBox.warning(self, "Storage verification", f"No verification results in {folder}.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Storage verification · {record['name']}")
        dialog.resize(980, 900)
        layout = QVBoxLayout(dialog)
        info = QLabel(
            "Rectangular storms (constant intensity i = h/D for the whole duration D) from "
            "IDF/LSPP {} (D in hours, h in mm). One SWMM simulation per duration; each one is archived and can be opened "
            "in the temporal map.".format(Idf.from_record(record).formula()))
        info.setWordWrap(True)
        layout.addWidget(info)
        panel = VerificationPanel(record)
        layout.addWidget(panel, 1)
        buttons = QHBoxLayout()
        btn_map = QPushButton("Open critical duration in temporal map")
        buttons.addWidget(btn_map)
        btn_png = QPushButton("Export chart as PNG…")
        buttons.addWidget(btn_png)
        buttons.addWidget(self._report_button(folder, dialog))
        btn_orifice = QPushButton("Use sized orifice in the model")
        btn_orifice.setToolTip("Write the sized orifice diameter into Manual SWMM additions and apply it as a new revision.")
        btn_orifice.setVisible(bool(record.get("orifices")))
        buttons.addWidget(btn_orifice)
        btn_storage = QPushButton("Size storage to required volume")
        btn_storage.setToolTip(
            "Scale the depth–area curve of the selected storage in Manual SWMM additions (same "
            "maximum depth) so that its volume equals the required volume plus 10 %, and apply "
            "it as a new revision. Run the verification again to confirm: a different volume "
            "changes the levels and the outflow.")
        buttons.addWidget(btn_storage)
        btn_folder = QPushButton("Open folder")
        buttons.addWidget(btn_folder)
        buttons.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(dialog.reject)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        def open_critical():
            run = panel.critical_run()
            if run is None:
                return
            run_folder = Path(run["folder"])
            crs = QgsCoordinateReferenceSystem()
            crs.createFromWkt(record["crs"])
            self._refresh_simulation_results(preferred=run_folder)
            self._close_temporal_dock()
            self.temporal_source = (str(run_folder / run["inp"]), str(run_folder / run["out"]), crs)
            dialog.accept()
            self.open_temporal_swmm_map()
            dock = self.temporal_dock
            if dock is not None and getattr(dock, "verification_panel", None) is not None:
                dock.verification_panel.select_storage(panel.cmb_storage.currentText())

        def export_png():
            filename, _ = QFileDialog.getSaveFileName(
                dialog, "Export chart", str(Path(folder) / "storage_verification.png"), "PNG image (*.png)")
            if filename:
                if not filename.lower().endswith(".png"):
                    filename += ".png"
                if not panel.chart.grab().save(filename, "PNG"):
                    QMessageBox.warning(dialog, "Export chart", "Could not save the PNG image.")

        def use_sized_orifice():
            sized = {str(o["link_id"]): float(o["diameter_m"]) for o in record.get("orifices") or []}
            changed = []
            for item in self.orifice_definitions:
                link = str(item.get("link_id"))
                if link in sized:
                    item.update(height=round(sized[link], 4), width=0.0, shape="CIRCULAR")
                    changed.append(f"{link} Ø {sized[link]:.3f} m")
            if not changed:
                QMessageBox.warning(dialog, "Sized orifice", "The sized orifices are no longer in Manual SWMM additions.")
                return
            self._refresh_orifice_table()
            self._save_revision()
            self.log_msg("Sized orifice written into the model: " + ", ".join(changed) + ".")
            QMessageBox.information(dialog, "Sized orifice",
                                    "Orifice diameter updated in Manual SWMM additions:\n" + "\n".join(changed))

        def use_required_volume():
            from .storage_verification import STORAGE_MARGIN, required_volume, resized_curve
            storage = panel.cmb_storage.currentText()
            required, run = required_volume(panel.runs, storage, record.get("count_upstream_overflow", True))
            values = (run or {}).get("storages", {}).get(storage) or {}
            definition = next((item for item in self.storage_definitions
                               if str(item.get("node_id", "")).casefold() == storage.casefold()), None)
            if required is None or definition is None:
                QMessageBox.warning(dialog, "Storage volume",
                                    f"Storage {storage} is no longer in Manual SWMM additions.")
                return
            try:
                curve, factor = resized_curve(definition.get("curve") or [], values.get("capacity_m3"), required)
            except ValueError as error:
                QMessageBox.warning(dialog, "Storage volume", str(error))
                return
            capacity = values["capacity_m3"]
            from .storage_verification import stuck_overflow
            max_stored = max(((r["storages"].get(storage) or {}).get("max_volume_m3") or 0.0) for r in panel.runs)
            spilled = max(((r["storages"].get(storage) or {}).get("upstream_overflow_m3") or 0.0) for r in panel.runs)
            if record.get("count_upstream_overflow", True) and stuck_overflow(max_stored, capacity, spilled):
                QMessageBox.warning(
                    dialog, "Storage volume",
                    "Storage {}: the weirs upstream spill {:.1f} m³ while the storage is not full "
                    "({:.1f} of {:.1f} m³). More volume cannot hold that water: enlarge the sewers into "
                    "the storage or raise the weir crest, or untick the overflow count for a designed overflow.".format(
                        storage, spilled, max_stored, capacity))
                return
            new_volume = capacity * factor
            answer = QMessageBox.question(
                dialog, "Storage volume",
                "Storage {}: volume in the model {:.1f} m³, required {:.1f} m³.\n\n"
                "Scale every area of its curve by {:.3f} (same maximum depth) to get {:.1f} m³ "
                "(required + {:.0f} %)?".format(storage, capacity, required, factor, new_volume,
                                                 STORAGE_MARGIN * 100))
            if answer != QMessageBox.Yes:
                return
            definition["curve"] = curve
            self._refresh_storage_definitions_table()
            self._refresh_additional_previews()
            self._save_revision()
            self.log_msg("Storage {} resized: {:.1f} m³ -> {:.1f} m³ (areas × {:.3f}). "
                         "Run the storage verification again to confirm.".format(
                             storage, capacity, new_volume, factor))
            QMessageBox.information(
                dialog, "Storage volume",
                "Storage {} updated in Manual SWMM additions: {:.1f} m³.\n"
                "Run the storage verification again to confirm it.".format(storage, new_volume))

        btn_storage.clicked.connect(use_required_volume)
        btn_orifice.clicked.connect(use_sized_orifice)
        btn_map.clicked.connect(open_critical)
        btn_png.clicked.connect(export_png)
        btn_folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))
        self.storage_verification_dialog = dialog
        dialog.exec_()

    def attr(self, feat, names, default=None):
        """Read the first available field from names.
        A default value is also accepted for compatibility with snap utilities.
        """
        available = feat.fields().names()
        for n in names:
            if n in available:
                v = feat[n]
                if v not in (None, ""):
                    return v
        return default

    def attr_float(self, feat, names, default=None):
        v = self.attr(feat, names)
        if v is None:
            return default
        try:
            return float(str(v).replace(",", "."))
        except Exception:
            return default

    def read_nodes(self, nodi_layer, basin_geom):
        nodi = {}
        feats = []
        for f in nodi_layer.getFeatures():
            g = f.geometry()
            if not g or g.isEmpty():
                continue
            if not (basin_geom.contains(g) or basin_geom.intersects(g)):
                continue
            field_names = f.fields().names()
            if "source_ground" in field_names or "source_invert" in field_names:
                ground_source = str(f["source_ground"] or "") if "source_ground" in field_names else ""
                invert_source = str(f["source_invert"] or "") if "source_invert" in field_names else ""
                if ground_source.startswith("unresolved") or invert_source.startswith("unresolved"):
                    unresolved_id = self.attr(f, ["node_id", "NODE_ID", "id", "ID"], f.id())
                    raise Exception(
                        f"Verified existing node '{unresolved_id}' still has provisional elevations. "
                        "Open its profile branch, correct it and save before running SWMM."
                    )
            p = g.asPoint()
            node_id = self.attr(f, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"])
            if node_id is None:
                node_id = f"N{f.id()}"
            quota_terr = self.attr_float(f, ["elevaz", "ELEVaz", "ELEVAZ", "quota_terr", "Quota_T", "ground_elevation", "ELEVATION", "q_terr"], None)
            ground_missing = quota_terr is None
            if ground_missing:
                quota_terr = 0.0
            quota_fondo = self.attr_float(f, ["q_scorr", "Q_SCORR", "quota_fondo", "invert", "Invert", "invert_elevation", "q_fondo"], None)
            invert_missing = quota_fondo is None
            if invert_missing:
                quota_fondo = quota_terr - 2.0
            max_depth = self.attr_float(f, ["prof_scav", "PROF_SCAV", "max_depth", "prof", "excavation_depth", "depth"], max(0.1, quota_terr - quota_fondo))
            ponded_manual = self.attr_float(f, list(ponding.MANUAL_FIELDS), None)
            nodi[str(node_id)] = {
                "node_id": str(node_id),
                "ponded_manual": ponded_manual,
                "fid": f.id(),
                "x": p.x(),
                "y": p.y(),
                "quota_terr": quota_terr,
                "quota_fondo": quota_fondo,
                "max_depth": max_depth,
                "ground_missing": ground_missing,
                "invert_missing": invert_missing,
                "feature": f,
            }
            feats.append(QgsFeature(f))
        return nodi, feats

    def read_conduits(self, cond_layer, nodi_layer, nodi):
        node_index = QgsSpatialIndex()
        fid_to_node = {}
        node_ids_set = set(nodi.keys())
        for n in nodi.values():
            feat = n["feature"]
            node_index.addFeature(feat)
            fid_to_node[feat.id()] = n

        conduits = []
        for f in cond_layer.getFeatures():
            g = f.geometry()
            if not g or g.isEmpty():
                continue
            line = self.first_polyline(g)
            if not line or len(line) < 2:
                continue

            cond_id = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
            if cond_id is None:
                cond_id = f"COND_{f.id()}"
            cond_id = str(cond_id)

            from_node = self.attr(f, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"])
            to_node = self.attr(f, ["id_valle", "ID_VALLE", "to_node", "TO_NODE", "A", "nodo_valle", "to"])

            # A missing or unknown end node is taken from the geometry, but
            # only if a manhole of the catchment lies within the snap
            # tolerance of the conduit end.  Snapping at any distance used to
            # attach a conduit whose manhole is outside the catchment to the
            # nearest manhole inside it, which created e.g. B2 -> B2.
            if from_node is None or str(from_node) not in node_ids_set:
                from_node = self.nearest_node_id(node_index, fid_to_node, QgsPointXY(line[0]), self.CONDUIT_SNAP_TOLERANCE_M)
            if to_node is None or str(to_node) not in node_ids_set:
                to_node = self.nearest_node_id(node_index, fid_to_node, QgsPointXY(line[-1]), self.CONDUIT_SNAP_TOLERANCE_M)
            if not from_node or not to_node:
                self.log_msg(
                    f"Warning: conduit {cond_id} skipped: its upstream or downstream manhole is not "
                    f"in the catchment (no manhole within {self.CONDUIT_SNAP_TOLERANCE_M:g} m of the conduit end)."
                )
                continue
            if str(from_node) not in node_ids_set or str(to_node) not in node_ids_set:
                # Use only conduits inside the catchment in this first implementation.
                continue
            if str(from_node) == str(to_node):
                self.log_msg(f"Warning: conduit {cond_id} skipped: both ends are connected to node {from_node}.")
                continue

            diam_mm = self.attr_float(f, ["diam_mm", "DN", "diametro", "D_mm"], None)
            diam_m = self.attr_float(f, ["D", "diam_m"], None)
            if diam_m is None:
                if "topology_src" in f.fields().names():
                    raise Exception(
                        f"Verified existing conduit '{cond_id}' has no diameter. "
                        "Open its profile branch, assign the diameter and save before running SWMM."
                    )
                diam_missing = not diam_mm
                diam_m = (diam_mm / 1000.0) if diam_mm else 0.300
            else:
                diam_missing = False

            field_names = f.fields().names()
            manual_edit = (
                "edit_source" in field_names
                and str(f["edit_source"] or "").strip().lower() == "manual"
            )
            # A manually edited verified conduit keeps its own Manning value;
            # other layers continue to use the global simulation setting.
            roughness = self.attr_float(f, ["roughness"], None) if manual_edit else None
            if roughness is None or roughness <= 0:
                roughness = self.spn_roughness.value()

            length_field = self.attr_float(f, ["Lenght", "LENGHT", "length", "Length", "LENGTH", "lunghezza"], None)
            length = length_field if length_field and length_field > 0 else g.length()

            z_monte = self.attr_float(f, ["z_monte", "Z_MONTE", "scorr_monte", "q_monte"], None)
            z_valle = self.attr_float(f, ["z_valle", "Z_VALLE", "scorr_valle", "q_valle"], None)

            quota_monte_nodo = nodi[str(from_node)]["quota_fondo"]
            quota_valle_nodo = nodi[str(to_node)]["quota_fondo"]

            # Preserve the endpoint elevations written by
            # ``Create/update verified conduits``.  At an invert-drop node the
            # incoming conduit ends at ``invert_top`` while the node invert and
            # the outgoing conduit use ``invert_bottom``.  Overwriting both
            # endpoints with the node invert would silently remove the drop
            # from the SWMM model (all offsets would become zero).
            #
            # Fall back to the node invert only when an endpoint elevation is
            # genuinely unavailable, e.g. for an older verified layer that has
            # not yet been rebuilt.
            if "topology_src" in field_names and not manual_edit:
                if z_monte is None:
                    z_monte = quota_monte_nodo
                if z_valle is None:
                    z_valle = quota_valle_nodo

            in_offset = 0.0 if z_monte is None else z_monte - quota_monte_nodo
            out_offset = 0.0 if z_valle is None else z_valle - quota_valle_nodo

            # Negative offsets are not allowed in SWMM. If conduit invert elevations
            # are lower than the node invert elevation, offsets are set to 0
            # and the anomaly is reported in the log.
            in_offset_clipped = out_offset_clipped = None
            if in_offset < 0:
                self.log_msg(f"Warning for conduit {cond_id}: InOffset is negative ({in_offset:.3f} m). Set to 0.")
                in_offset_clipped, in_offset = in_offset, 0.0
            if out_offset < 0:
                self.log_msg(f"Warning for conduit {cond_id}: OutOffset is negative ({out_offset:.3f} m). Set to 0.")
                out_offset_clipped, out_offset = out_offset, 0.0

            slope = self.attr_float(f, ["Slope", "SLOPE", "pendenza", "Pendenza"], None)

            conduits.append({
                "cond_id": cond_id,
                "from_node": str(from_node),
                "to_node": str(to_node),
                "length": max(length, 0.1),
                "diam_m": max(diam_m, 0.05),
                "shape": "CIRCULAR",
                "geom1": max(diam_m, 0.05),
                "geom2": 0.0,
                "geom3": 0.0,
                "geom4": 0.0,
                "roughness": roughness,
                "z_monte": z_monte,
                "z_valle": z_valle,
                "in_offset": in_offset,
                "out_offset": out_offset,
                "slope": slope,
                "diam_missing": diam_missing,
                "in_offset_clipped": in_offset_clipped,
                "out_offset_clipped": out_offset_clipped,
                # Actual vertices of the conduit geometry. They are written
                # to the [VERTICES] section of the INP file to make the model
                # more compatible with viewers/plugins that rebuild the map.
                "vertices": [(QgsPointXY(p).x(), QgsPointXY(p).y()) for p in line],
            })
        too_short = short_conduits(conduits)
        if too_short:
            listed = ", ".join(f"{cid} ({length:.2f} m)" for cid, length in too_short[:10])
            more = f" and {len(too_short) - 10} more" if len(too_short) > 10 else ""
            self.log_msg(
                f"WARNING: conduits shorter than {MIN_CONDUIT_LENGTH_M:g} m can make SWMM unstable: "
                f"{listed}{more}. Merge them with the adjacent conduit."
            )
        return conduits

    def first_polyline(self, geom):
        if geom.isMultipart():
            m = geom.asMultiPolyline()
            return m[0] if m else None
        return geom.asPolyline()

    # Maximum distance between a conduit end and a manhole for the end to be
    # connected to that manhole when the conduit has no valid node ID.
    CONDUIT_SNAP_TOLERANCE_M = 1.0

    def nearest_node_id(self, index, fid_to_node, point, max_distance=None):
        ids = index.nearestNeighbor(point, 1)
        if not ids:
            return None
        node = fid_to_node[ids[0]]
        if max_distance is not None:
            if math.hypot(node["x"] - point.x(), node["y"] - point.y()) > max_distance:
                return None
        return node["node_id"]

    def run_processing_first_available(self, alg_ids, params, feedback=None):
        """Run the first available Processing algorithm among the provided IDs.

        This improves compatibility with portable QGIS installations and different
        QGIS versions, where the same algorithm may be registered with different
        IDs, such as native:... or qgis:...
        """
        last_error = None
        for alg_id in alg_ids:
            try:
                return processing.run(alg_id, params, feedback=feedback)
            except Exception as e:
                last_error = e
                continue

        raise Exception(
            "None of the required Processing algorithms is available: "
            + ", ".join(alg_ids)
            + ". Check that the QGIS 'Processing' plugin is enabled. "
            + f"Last error: {last_error}"
        )


    def _make_valid_polygon_geometry(self, geom, label="geometria"):
        """Return a valid copy of the polygon geometry, when possible.

        This is mainly required for manually drawn catchments: if the polygon has
        self-intersections or minor topology issues, Processing algorithms may
        fail. The function first tries makeValid() and then the standard buffer(0)
        fallback.
        """
        if geom is None:
            return QgsGeometry()
        try:
            g = QgsGeometry(geom)
        except Exception:
            g = geom
        if g is None or g.isEmpty():
            return QgsGeometry()

        try:
            if hasattr(g, "isGeosValid") and not g.isGeosValid():
                if hasattr(g, "makeValid"):
                    gv = g.makeValid()
                    if gv is not None and not gv.isEmpty():
                        g = gv
                try:
                    if hasattr(g, "isGeosValid") and not g.isGeosValid():
                        gb = g.buffer(0, 8)
                        if gb is not None and not gb.isEmpty():
                            g = gb
                except Exception:
                    pass
        except Exception:
            try:
                gb = g.buffer(0, 8)
                if gb is not None and not gb.isEmpty():
                    g = gb
            except Exception:
                pass
        return g

    def _manual_clip_polygons(self, input_layer, overlay_geom, crs_auth, out_name="clip_interno_swmm"):
        """Perform an internal geometry clip without using Processing.

        This avoids failures when native:clip/qgis:clip are not available or when
        Processing rejects invalid geometries. The function returns a memory layer
        containing the input fields and geometries intersected with the catchment.
        """
        out_layer = QgsVectorLayer(f"MultiPolygon?crs={crs_auth}", out_name, "memory")
        pr = out_layer.dataProvider()
        pr.addAttributes(input_layer.fields())
        out_layer.updateFields()

        ov = self._make_valid_polygon_geometry(overlay_geom, "bacino")
        if ov is None or ov.isEmpty() or ov.area() <= 0:
            raise Exception('The catchment polygon is invalid or has zero area.')

        feats = []
        for f in input_layer.getFeatures():
            try:
                fg = self._make_valid_polygon_geometry(f.geometry(), "Voronoi polygon")
                if fg is None or fg.isEmpty():
                    continue
                if not fg.intersects(ov):
                    continue
                inter = fg.intersection(ov)
                inter = self._make_valid_polygon_geometry(inter, "intersezione")
                if inter is None or inter.isEmpty() or inter.area() <= 0:
                    continue
                nf = QgsFeature(out_layer.fields())
                nf.setAttributes(f.attributes())
                nf.setGeometry(inter)
                feats.append(nf)
            except Exception:
                continue
        if feats:
            pr.addFeatures(feats)
        out_layer.updateExtents()
        return out_layer

    def geometry_polygon_parts(self, geom):
        """Return a list of single Polygon geometries from a Polygon or MultiPolygon."""
        if geom is None or geom.isEmpty():
            return []
        if not geom.isMultipart():
            return [QgsGeometry(geom)]

        parts = []
        try:
            for poly in geom.asMultiPolygon():
                if poly:
                    g = QgsGeometry.fromPolygonXY(poly)
                    if g and not g.isEmpty() and g.area() > 0:
                        parts.append(g)
        except Exception:
            try:
                for g0 in geom.asGeometryCollection():
                    g = QgsGeometry(g0)
                    if g and not g.isEmpty() and g.area() > 0:
                        parts.append(g)
            except Exception:
                pass
        return parts

    def sample_dtm_value(self, raster_layer, point_xy, source_crs=None):
        """Sample the DTM at a point.

        point_xy must be expressed in source_crs. If the raster uses a different
        CRS, the point is transformed to the raster CRS before identify() is called.
        Returns a float value or None.
        """
        if raster_layer is None:
            return None
        try:
            sample_pt = QgsPointXY(point_xy)
            if source_crs is not None and raster_layer.crs().isValid() and source_crs.isValid() and source_crs != raster_layer.crs():
                tr = QgsCoordinateTransform(source_crs, raster_layer.crs(), QgsProject.instance())
                sample_pt = tr.transform(sample_pt)
            ident = raster_layer.dataProvider().identify(sample_pt, QgsRaster.IdentifyFormatValue)
            if not ident.isValid():
                return None
            vals = list(ident.results().values())
            if not vals:
                return None
            val = vals[0]
            if val is None:
                return None
            try:
                fval = float(val)
                if math.isnan(fval):
                    return None
                return fval
            except Exception:
                return None
        except Exception:
            return None

    def subcatchment_slope_from_dtm(self, polygon_geom, node_feat, node_point_xy, avg_flow_len, default_slope, raster_layer, source_crs):
        """Estimate the slope of a subcatchment from the DTM.

        Samples used: polygon vertices plus centroid/internal point.
        Main formula:
            slope = (mean_sample_elevation - manhole_ground_elevation) / mean_flow_length
        If the elevation drop toward the manhole is not positive, the sampled
        elevation range is used as a fallback:
            slope = (max_elevation - min_elevation) / mean_flow_length
        The value is returned in m/m and constrained to a useful SWMM range.
        """
        try:
            if raster_layer is None or not avg_flow_len or avg_flow_len <= 0:
                return float(default_slope), "manuale_fallback"

            samples = []
            try:
                # Subcatchment vertices.
                for v in polygon_geom.vertices():
                    z = self.sample_dtm_value(raster_layer, QgsPointXY(v.x(), v.y()), source_crs)
                    if z is not None:
                        samples.append(z)
            except Exception:
                pass

            # Representative internal point/centroid: use pointOnSurface to remain inside the polygon.
            try:
                cpt = polygon_geom.pointOnSurface().asPoint()
                zc = self.sample_dtm_value(raster_layer, QgsPointXY(cpt), source_crs)
                if zc is not None:
                    samples.append(zc)
            except Exception:
                try:
                    cpt = polygon_geom.centroid().asPoint()
                    zc = self.sample_dtm_value(raster_layer, QgsPointXY(cpt), source_crs)
                    if zc is not None:
                        samples.append(zc)
                except Exception:
                    pass

            if not samples:
                return float(default_slope), "manuale_fallback"

            # Manhole ground elevation: prefer the attribute field; if missing, sample the DTM at the node.
            z_node = self.attr_float(node_feat, ["elevaz", "ground_elevation", "quota_terr", "Quota_T", "ELEVATION"], None)
            if z_node is None:
                z_node = self.sample_dtm_value(raster_layer, node_point_xy, source_crs)

            z_mean = sum(samples) / len(samples)
            z_min = min(samples)
            z_max = max(samples)

            if z_node is not None:
                dz = z_mean - float(z_node)
            else:
                dz = z_max - z_min

            # If the node is not lower than the sampled mean elevation, still use
            # the internal elevation variability of the subcatchment.
            if dz <= 0:
                dz = z_max - z_min

            if dz <= 0:
                return float(default_slope), "manuale_fallback"

            slope = float(dz) / float(avg_flow_len)
            # Avoid null/anomalous values; SWMM requires a positive slope.
            slope = max(0.0001, min(slope, 1.0))
            return slope, "DTM"
        except Exception:
            return float(default_slope), "manuale_fallback"


    def _prepare_imperv_surface_config(self, source_crs):
        """Prepare polygon layers used for weighted imperviousness calculation.

        The computation is intentionally lightweight: each subcatchment is
        intersected only with the roof and road layers selected by the user, using
        a spatial index to reduce the candidate features.
        """
        surfaces = []
        if not hasattr(self, "cmb_imperv_mode") or self.cmb_imperv_mode.currentText() != 'Compute from roofs/roads':
            return surfaces

        def _add_surface(combo_name, coeff_widget_name, label):
            combo = getattr(self, combo_name, None)
            coeff_widget = getattr(self, coeff_widget_name, None)
            if combo is None or coeff_widget is None:
                return
            layer_id = combo.currentData()
            if not layer_id:
                return
            layer = QgsProject.instance().mapLayer(layer_id)
            if layer is None or not isinstance(layer, QgsVectorLayer):
                return
            if QgsWkbTypes.geometryType(layer.wkbType()) != QgsWkbTypes.PolygonGeometry:
                return
            try:
                index = QgsSpatialIndex(layer.getFeatures())
            except Exception:
                index = None
            surfaces.append({
                "layer": layer,
                "index": index,
                "coeff": float(coeff_widget.value()),
                "label": label,
                "crs": layer.crs(),
            })

        _add_surface("cmb_imperv_roofs", "spn_coeff_roofs", "tetti")
        _add_surface("cmb_imperv_roads", "spn_coeff_roads", "strade")

        if not surfaces:
            self.log_msg('Imperviousness calculation from roofs/roads was requested, but no valid polygon layers were selected: check the selection; if the method is active but there are no intersections, the minimum value of 10% will be applied.')
        return surfaces

    def _intersection_area_with_surface(self, sub_geom, source_crs, surface):
        """Return the intersection area between a subcatchment and a surface layer."""
        try:
            layer = surface.get("layer")
            if layer is None:
                return 0.0

            geom = QgsGeometry(sub_geom)
            if source_crs is not None and layer.crs().isValid() and source_crs.isValid() and source_crs != layer.crs():
                tr = QgsCoordinateTransform(source_crs, layer.crs(), QgsProject.instance())
                geom.transform(tr)

            if geom is None or geom.isEmpty():
                return 0.0

            bbox = geom.boundingBox()
            index = surface.get("index")
            if index is not None:
                candidate_ids = index.intersects(bbox)
                req = QgsFeatureRequest().setFilterFids(candidate_ids) if candidate_ids else QgsFeatureRequest().setFilterFids([])
            else:
                req = QgsFeatureRequest().setFilterRect(bbox)

            area = 0.0
            for sf in layer.getFeatures(req):
                sg = sf.geometry()
                if sg is None or sg.isEmpty():
                    continue
                if not geom.intersects(sg):
                    continue
                try:
                    inter = geom.intersection(sg)
                    if inter and not inter.isEmpty():
                        area += max(0.0, inter.area())
                except Exception:
                    continue
            return area
        except Exception:
            return 0.0

    def impervious_from_surfaces(self, sub_geom, area_mq, source_crs, default_imperv, surfaces):
        """Compute percent imperviousness from a weighted average of impervious surfaces.

        Formula:
            %Imperv = ((A_roofs*C_roofs + A_roads*C_roads) / A_subcatchment) * 100
        where the areas are those falling within the subcatchment.
        """
        # If the method is manual or no valid area is available, use the manual value.
        # If the user selected roofs/roads and the layers are available, the value
        # final value must always be the one computed by the formula, even when it is 0.
        # This way, the manual value no longer acts as a maximum/minimum/fallback
        # when the geometric calculation is actually active.
        if not surfaces or area_mq is None or area_mq <= 0:
            return float(default_imperv), "manuale", 0.0, 0.0, None

        weighted = 0.0
        area_roofs = 0.0
        area_roads = 0.0

        for surface in surfaces:
            a = self._intersection_area_with_surface(sub_geom, source_crs, surface)
            coeff = max(0.0, min(float(surface.get("coeff", 0.0)), 1.0))
            weighted += a * coeff
            if surface.get("label") == "tetti":
                area_roofs += a
            elif surface.get("label") == "strade":
                area_roads += a

        imperv_calc = (weighted / float(area_mq)) * 100.0 if area_mq and area_mq > 0 else 0.0
        imperv_calc = max(0.0, min(imperv_calc, 100.0))

        # If the roof/road calculation is active but there are no intersections,
        # still assign the minimum 10% value requested by the user,
        # avoiding fallback to the manual value.
        if weighted <= 0.0:
            return 10.0, "tetti_strade_min10", area_roofs, area_roads, imperv_calc

        # Even with very small intersections, enforce the minimum 10%
        # when the roof/road method is active.
        imperv_final = max(10.0, imperv_calc)
        return imperv_final, "tetti_strade", area_roofs, area_roads, imperv_calc

    def average_vertex_distance_to_point(self, polygon_geom, point_xy):
        """Compute the mean distance between subcatchment vertices and the manhole.

        This distance represents the mean flow length used to estimate SWMM Width
        as: Width = Area / mean_distance.
        """
        distances = []

        try:
            for vertex in polygon_geom.vertices():
                dx = vertex.x() - point_xy.x()
                dy = vertex.y() - point_xy.y()
                d = math.sqrt(dx * dx + dy * dy)
                if d > 0:
                    distances.append(d)
        except Exception:
            return None

        if not distances:
            return None

        return sum(distances) / len(distances)

    def _prepare_cn_layer(self, target_crs):
        layer = self.cmb_cn_layer.currentLayer()
        field = self.cmb_cn_field.currentField()
        if layer is None or not field or layer.fields().indexFromName(field) < 0:
            raise ValueError("Select a polygon layer and a numeric Curve Number field.")
        if not layer.crs().isValid() or not target_crs.isValid():
            raise ValueError("The CN layer and subcatchments must have a valid coordinate reference system.")

        transform = QgsCoordinateTransform(layer.crs(), target_crs, QgsProject.instance())
        request = QgsFeatureRequest().setSubsetOfAttributes([field], layer.fields())
        index = QgsSpatialIndex()
        polygons = {}
        for feature in layer.getFeatures(request):
            cn = _to_float(feature[field], None)
            if cn is None or not (1 <= cn <= 100) or not feature.hasGeometry():
                continue
            geom = feature.geometry()
            if layer.crs() != target_crs:
                geom.transform(transform)
            geom = self._make_valid_polygon_geometry(geom, f"CN polygon {feature.id()}")
            if geom is None or geom.isEmpty() or geom.area() <= 0:
                continue
            index.addFeature(feature.id(), geom.boundingBox())
            polygons[feature.id()] = (geom, cn)

        return index, polygons

    def _curve_number_for_subcatchment(self, geom, sub_id, config):
        index, polygons = config
        intersections = []
        weighted_area = 0.0
        covered_area = 0.0
        for fid in index.intersects(geom.boundingBox()):
            polygon, cn = polygons[fid]
            clipped = geom.intersection(polygon)
            if clipped.lastError():
                raise ValueError(f"{sub_id}: intersection with the CN layer failed ({clipped.lastError()}).")
            area = clipped.area()
            if area > 0:
                intersections.append(clipped)
                weighted_area += area * cn
                covered_area += area

        if not intersections:
            fallback = self.spn_curve_number.value()
            self.log_msg(f"{sub_id}: no intersection with a valid CN. Using manual CN {fallback:.1f}.")
            return fallback

        tolerance = geom.area() * 1e-8
        if len(intersections) > 1:
            union = QgsGeometry.unaryUnion(intersections)
            if union.isNull() or union.lastError():
                raise ValueError(f"{sub_id}: could not check the CN layer for overlapping polygons.")
            if covered_area - union.area() > tolerance:
                raise ValueError(f"{sub_id}: CN polygons overlap. Fix the overlaps in the CN layer.")
        if geom.area() - covered_area > tolerance:
            self.log_msg(f"{sub_id}: valid CN coverage is {100 * covered_area / geom.area():.1f}%. The mean uses the covered area only.")
        return weighted_area / covered_area

    def create_subcatchments(self, nodi_layer, nodi_features, basin_geom, outfall_node=None):
        crs_auth = nodi_layer.crs().authid()
        cn_mode = self.cmb_pervious_runoff.currentIndex()
        cn_config = None
        if cn_mode == 2:
            area_crs = QgsCoordinateReferenceSystem("EPSG:6933")
            cn_config = self._prepare_cn_layer(area_crs)
            cn_transform = QgsCoordinateTransform(nodi_layer.crs(), area_crs, QgsProject.instance())

        pts_layer = QgsVectorLayer(f"Point?crs={crs_auth}", "nodi_bacino_swmm", "memory")
        pr = pts_layer.dataProvider()
        pr.addAttributes(nodi_layer.fields())
        pts_layer.updateFields()
        pr.addFeatures(nodi_features)
        pts_layer.updateExtents()

        basin_geom = self._make_valid_polygon_geometry(basin_geom, "bacino")
        if basin_geom is None or basin_geom.isEmpty() or basin_geom.area() <= 0:
            raise Exception(
                'The catchment polygon is invalid or has zero area. '
                'Redraw the catchment avoiding self-intersections, or fix the geometry.'
            )

        basin_layer = QgsVectorLayer(f"MultiPolygon?crs={crs_auth}", "bacino_swmm", "memory")
        bpr = basin_layer.dataProvider()
        bpr.addAttributes([QgsField("id", QVariant.Int)])
        basin_layer.updateFields()
        bf = QgsFeature(basin_layer.fields())
        bf["id"] = 1
        bf.setGeometry(basin_geom)
        bpr.addFeature(bf)
        basin_layer.updateExtents()

        feedback = QgsProcessingFeedback()

        # Compatibility across QGIS versions:
        # in some installations, the Voronoi algorithm is registered as
        # native:voronoipolygons, in altre come qgis:voronoipolygons.
        vor = self.run_processing_first_available(
            ["native:voronoipolygons", "qgis:voronoipolygons"],
            {
                "INPUT": pts_layer,
                "BUFFER": 100.0,
                "OUTPUT": "memory:"
            },
            feedback
        )["OUTPUT"]

        try:
            clipped = self.run_processing_first_available(
                ["native:clip", "qgis:clip"],
                {
                    "INPUT": vor,
                    "OVERLAY": basin_layer,
                    "OUTPUT": "memory:"
                },
                feedback
            )["OUTPUT"]
        except Exception as e:
            # In some QGIS installations, Processing clip fails if the catchment
            # is even slightly invalid or if Processing is not active.
            # To avoid blocking model generation, use an internal clip
            # basato su QgsGeometry.intersection().
            self.log_msg(
                "Subcatchment clipping with Processing failed: using the internal geometry clip. "
                f"Details: {e}"
            )
            clipped = self._manual_clip_polygons(vor, basin_geom, crs_auth, "sottobacini_clip_interno")

        fields = QgsFields()
        for name, typ in [
            ("sub_id", QVariant.String), ("node_id", QVariant.String), ("outlet", QVariant.String),
            ("area_mq", QVariant.Double), ("area_ha", QVariant.Double), ("imperv", QVariant.Double),
            ("imperv_src", QVariant.String), ("imperv_calc", QVariant.Double), ("area_tetti", QVariant.Double), ("area_strad", QVariant.Double),
            ("width", QVariant.Double), ("slope", QVariant.Double), ("slope_src", QVariant.String), ("curb_len", QVariant.Double)
        ]:
            fields.append(QgsField(name, typ))

        if cn_mode:
            fields.append(QgsField("curve_num", QVariant.Double))
        out_layer = QgsVectorLayer(f"MultiPolygon?crs={crs_auth}", "sottobacini_swmm", "memory")
        opr = out_layer.dataProvider()
        opr.addAttributes(fields)
        out_layer.updateFields()

        node_index = QgsSpatialIndex()
        fid_to_feat = {}
        for f in nodi_features:
            node_index.addFeature(f)
            fid_to_feat[f.id()] = f

        subcatchments = []
        imperv = self.spn_imperv.value()
        imperv_surfaces = self._prepare_imperv_surface_config(nodi_layer.crs())
        default_slope = self.spn_slope.value()
        use_dtm_slope = bool(getattr(self, "chk_slope_dtm", None) and self.chk_slope_dtm.isChecked())
        dtm_layer = None
        if use_dtm_slope and hasattr(self, "cmb_dtm"):
            try:
                dtm_layer = QgsProject.instance().mapLayer(self.cmb_dtm.currentData())
            except Exception:
                dtm_layer = None
            if dtm_layer is None:
                self.log_msg('Subcatchment slope from DEM was requested, but no valid DEM was selected: the manual slope will be used as fallback.')

        used_sub_ids = {}

        for poly in clipped.getFeatures():
            for geom in self.geometry_polygon_parts(poly.geometry()):
                if not geom or geom.isEmpty() or geom.area() <= 0:
                    continue

                p = geom.pointOnSurface().asPoint()
                ids = node_index.nearestNeighbor(QgsPointXY(p), 1)
                if not ids:
                    continue

                nf = fid_to_feat[ids[0]]
                node_id = self.attr(nf, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"])
                if node_id is None:
                    node_id = f"N{nf.id()}"
                node_id = str(node_id)

                # The user-selected outfall represents the final discharge node:
                # it must not have an associated subcatchment, so it is excluded from both
                # both from the subcatchment layer and from the [SUBCATCHMENTS]/[POLYGONS] sections
                # the INP file.
                if outfall_node is not None:
                    outfall_set = set(outfall_node) if isinstance(outfall_node, (set, list, tuple)) else {str(outfall_node)}
                    if node_id in outfall_set:
                        continue

                area_mq = geom.area()
                area_ha = area_mq / 10000.0

                # SWMM hydraulic width: area divided by mean flow length.
                # Mean flow length is estimated as the mean of the
                # distances between subcatchment vertices and the manhole/outlet.
                # For anomalous geometries, a conservative fallback is used.
                node_point = nf.geometry().asPoint()
                avg_flow_len = self.average_vertex_distance_to_point(geom, QgsPointXY(node_point))
                if avg_flow_len and avg_flow_len > 0:
                    width = max(area_mq / avg_flow_len, 1.0)
                else:
                    width = max(math.sqrt(area_mq), 1.0)

                base_sub_id = f"S_{node_id}"
                used_sub_ids[base_sub_id] = used_sub_ids.get(base_sub_id, 0) + 1
                sub_id = base_sub_id if used_sub_ids[base_sub_id] == 1 else f"{base_sub_id}_{used_sub_ids[base_sub_id]}"

                of = QgsFeature(out_layer.fields())
                of.setGeometry(geom)
                of["sub_id"] = sub_id
                of["node_id"] = node_id
                of["outlet"] = node_id
                imperv_value, imperv_src, area_tetti, area_strade, imperv_calc = self.impervious_from_surfaces(
                    geom, area_mq, nodi_layer.crs(), imperv, imperv_surfaces
                )

                of["area_mq"] = area_mq
                of["area_ha"] = area_ha
                of["imperv"] = imperv_value
                if "imperv_src" in [fld.name() for fld in out_layer.fields()]:
                    of["imperv_src"] = imperv_src
                if "imperv_calc" in [fld.name() for fld in out_layer.fields()]:
                    of["imperv_calc"] = imperv_calc if imperv_calc is not None else imperv_value
                if "area_tetti" in [fld.name() for fld in out_layer.fields()]:
                    of["area_tetti"] = area_tetti
                if "area_strad" in [fld.name() for fld in out_layer.fields()]:
                    of["area_strad"] = area_strade
                of["width"] = width
                if use_dtm_slope and dtm_layer is not None:
                    slope_value, slope_src = self.subcatchment_slope_from_dtm(
                        geom, nf, QgsPointXY(node_point), avg_flow_len, default_slope, dtm_layer, nodi_layer.crs()
                    )
                else:
                    slope_value, slope_src = default_slope, "manuale"

                of["slope"] = slope_value
                if "slope_src" in [fld.name() for fld in out_layer.fields()]:
                    of["slope_src"] = slope_src
                of["curb_len"] = 0.0
                curve_number = None
                if cn_mode:
                    curve_number = self.spn_curve_number.value()
                    if cn_config is not None:
                        area_geom = QgsGeometry(geom)
                        area_geom.transform(cn_transform)
                        curve_number = self._curve_number_for_subcatchment(area_geom, sub_id, cn_config)
                    of["curve_num"] = round(curve_number, 2)
                opr.addFeature(of)

                subcatchments.append({
                    "sub_id": sub_id, "node_id": node_id, "outlet": node_id,
                    "area_mq": area_mq, "area_ha": area_ha, "imperv": imperv_value,
                    "imperv_src": imperv_src, "imperv_calc": imperv_calc if imperv_calc is not None else imperv_value, "area_tetti": area_tetti, "area_strade": area_strade,
                    "width": width, "slope": slope_value, "slope_src": slope_src, "geometry": geom,
                    "curve_num": curve_number
                })

        out_layer.updateExtents()
        return subcatchments, out_layer

    def terminal_nodes(self, conduits):
        froms = {c["from_node"] for c in conduits}
        tos = {c["to_node"] for c in conduits}
        terms = sorted(tos - froms)
        return terms if terms else sorted(tos)[-1:]

    def _format_swmm_time(self, minutes):
        minutes = int(round(minutes))
        h = minutes // 60
        m = minutes % 60
        return f"{h:02d}:{m:02d}"

    def _storm_type(self):
        """Storm type used for the INP: the editor value unless a storage
        verification run overrides it with a rectangular storm."""
        override = getattr(self, "_storm_override", None)
        if override:
            return override[0]
        return self.cmb_rain_type.currentText() if hasattr(self, "cmb_rain_type") else "Rectangular"

    def _storm_duration_min(self):
        override = getattr(self, "_storm_override", None)
        if override:
            return max(1, int(override[1]))
        return max(1, int(round(self.spn_duration.value())))

    def _update_lspp_segments(self, *_args):
        """Enable the short-duration a, n and warn when the two segments do not join at 1 h."""
        two = self.chk_lspp_two_segment.isChecked()
        for widget in (self.lbl_ch_a_short, self.spn_ch_a_short, self.lbl_ch_n_short, self.spn_ch_n_short):
            widget.setEnabled(two)
        jump = self._idf().jump_pct() if two else 0.0
        self.lbl_lspp_jump.setVisible(abs(jump) > 5.0)
        self.lbl_lspp_jump.setText(
            "The two segments give depths {:.0f} % apart at 1 h ({:.1f} mm below, {:.1f} mm above): check a and n."
            .format(abs(jump), self.spn_ch_a_short.value(), self.spn_ch_a.value()))

    def _idf(self):
        """IDF/LSPP curve of tab 3, in one segment or in two (below and above 1 h)."""
        from .idf import Idf

        a = float(self.spn_ch_a.value()) if hasattr(self, "spn_ch_a") else float(self.spn_rain.value())
        n = float(self.spn_ch_n.value()) if hasattr(self, "spn_ch_n") else 1.0
        two = bool(getattr(self, "chk_lspp_two_segment", None) and self.chk_lspp_two_segment.isChecked())
        if not two:
            return Idf(a, n)
        return Idf(a, n, float(self.spn_ch_a_short.value()), float(self.spn_ch_n_short.value()), True)

    def _rain_timeseries(self):
        """
        Return a list of (minute, intensity_mm_h) tuples for TS_PIOGGIA.
        Supported hyetograph types:
        - Rectangular: constant mean intensity computed from the IDF curve h=a*t^n.
        - Chicago Keifer-Chu from the IDF curve h = a * t^n, with t in hours and h in mm.

        Continuous Chicago formulation, consistent with the equations reported
        in the referenced document:

            i(theta) = n * a * theta^(n-1)

        with the time origin at the peak. For an event duration D and peak at
        theta_p = r * D:

            before the peak: i_b(theta_b) = n * a * (theta_b / r)^(n-1)
            after  the peak: i_a(theta_a) = n * a * (theta_a / (1-r))^(n-1)

        The plugin discretizes the curve by analytically integrating these two
        functions over each time interval, then computes the mean block intensity
        as i = Delta_h / Delta_t.  With a two-segment IDF curve the same
        construction is applied to h(D) of each segment (see idf.py).
        """
        rain_type = self._storm_type()
        duration_min = self._storm_duration_min()
        step_min = max(1, int(round(self.spn_rain_step.value()))) if hasattr(self, "spn_rain_step") else 5

        curve = self._idf()

        if not str(rain_type).lower().startswith("chicago"):
            # Rectangular rainfall from the IDF curve:
            #   h = a * D^n     with D in hours and h in mm (a, n of the segment of D)
            #   i = h / D       in mm/h
            _depth, rain_intensity = curve.rectangular(duration_min)
            rain_intensity = max(0.0, rain_intensity)

            blocks = []
            t = 0
            while t < duration_min:
                t_next = min(duration_min, t + step_min)
                blocks.append((t, t_next, rain_intensity))
                t += step_min
            return self._rain_blocks_to_series(blocks, duration_min, step_min)

        blocks = curve.chicago_blocks(duration_min, step_min, float(self.spn_ch_r.value()))
        return self._rain_blocks_to_series(blocks, duration_min, step_min)

    def _rain_gage_interval_min(self):
        """Recording interval [min] of RG1 for the current storm settings.

        SWMM holds every time-series value for exactly one recording interval
        and aborts with ERROR 159 when two entries are closer than that.  When
        the duration is a whole number of steps this is simply the step; when
        it is not (e.g. 62 min with 5 min steps, or 45 min with 60 min steps)
        the greatest common divisor is used so every block fits exactly.
        """
        duration_min = self._storm_duration_min()
        step_min = max(1, int(round(self.spn_rain_step.value()))) if hasattr(self, "spn_rain_step") else 5
        return math.gcd(step_min, duration_min)

    def _rain_blocks_to_series(self, blocks, duration_min, step_min):
        """Convert rainfall blocks (t0, t1, intensity) into TS_PIOGGIA entries.

        Keeps the original convention: the first entry is 0 at minute 0, the
        intensity of the block [t0, t1] is written from t0 + step onwards and
        a closing 0 is written at duration + step.  With a whole number of
        steps the output is identical to earlier versions.  Otherwise each
        block is written every gage interval, so SWMM applies it for exactly
        t1 - t0 minutes and the total depth matches the IDF curve.
        """
        interval = math.gcd(step_min, duration_min)
        series = [(0, 0.0)]
        for t0, t1, intensity in blocks:
            t = t0
            while t < t1:
                series.append((t + step_min, intensity))
                t += interval
        series.append((duration_min + step_min, 0.0))
        return series

    def show_rain_graph(self):
        """Display the hyetograph that will be written to the INP file."""
        try:
            series = self._rain_timeseries()
            if not series:
                QMessageBox.warning(self, "Rainfall", 'No storm time series was generated.')
                return

            dlg = QDialog(self)
            dlg.setWindowTitle("Hyetograph chart - TS_PIOGGIA")
            dlg.resize(850, 560)
            lay = QVBoxLayout(dlg)

            rain_type = self.cmb_rain_type.currentText() if hasattr(self, "cmb_rain_type") else "Rectangular"
            step_min = max(1, int(round(self.spn_rain_step.value()))) if hasattr(self, "spn_rain_step") else 5
            durata_min = max(1, int(round(self.spn_duration.value()))) if hasattr(self, "spn_duration") else 60

            info = QLabel(
                f"Storm type: <b>{rain_type}</b> &nbsp; | &nbsp; "
                f"Storm duration: <b>{durata_min} min</b> &nbsp; | &nbsp; "
                f"Time interval: <b>{step_min} min</b>"
            )
            info.setWordWrap(True)
            lay.addWidget(info)

            # Integrated matplotlib plot. If matplotlib is not available, still display the table.
            try:
                from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
                from matplotlib.figure import Figure

                fig = Figure(figsize=(8, 4), dpi=100)
                ax = fig.add_subplot(111)
                x = [float(t) for t, _v in series]
                y = [float(v) for _t, v in series]
                ax.plot(x, y, marker="o", linewidth=1.8)
                ax.fill_between(x, y, step="pre", alpha=0.20)
                ax.set_title("Hyetograph generated - TS_PIOGGIA")
                ax.set_xlabel("Time [min]")
                ax.set_ylabel("Intensity [mm/h]")
                ax.grid(True)
                fig.tight_layout()
                canvas = FigureCanvas(fig)
                lay.addWidget(canvas)
            except Exception as e:
                warn = QLabel(
                    'Matplotlib is not available or an error occurred while creating the chart. '
                    "The value table will be displayed.\n" + str(e)
                )
                warn.setWordWrap(True)
                lay.addWidget(warn)

            table = QTableWidget()
            table.setColumnCount(3)
            table.setHorizontalHeaderLabels(["Time [min]", "SWMM time", "Intensity [mm/h]"])
            table.setRowCount(len(series))
            for r, (minute, intensity) in enumerate(series):
                table.setItem(r, 0, QTableWidgetItem(str(int(round(minute)))))
                table.setItem(r, 1, QTableWidgetItem(self._format_swmm_time(minute)))
                table.setItem(r, 2, QTableWidgetItem(f"{float(intensity):.3f}"))
            table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            lay.addWidget(table)

            btns = QDialogButtonBox(QDialogButtonBox.Close)
            btns.rejected.connect(dlg.reject)
            lay.addWidget(btns)
            dlg.exec_()

        except Exception as e:
            QMessageBox.critical(self, 'Error chart storm', str(e))

    def _ponding_settings(self):
        """Ponding options of tab 3 (off when the dialog has no such widgets)."""
        if not hasattr(self, "chk_ponding"):
            return ponding.PondingSettings()
        return ponding.PondingSettings(
            enabled=self.chk_ponding.isChecked(), depth_m=self.spn_pond_depth.value(),
            fraction_pct=self.spn_pond_fraction.value(), min_area_m2=self.spn_pond_min_area.value())

    def _sample_ponding_dtm(self, subcatchments, nodi, source_crs, max_samples=10000):
        """Store in each subcatchment ``pond_dtm_m2``: its area whose DEM ground is
        at most the allowed surface depth above the rim of its manhole.

        The DEM is sampled on a regular grid inside the polygon (at the DEM
        resolution, coarser for large polygons): the area is the share of
        samples below the threshold times the polygon area, so it does not
        depend on the DEM's CRS units.
        """
        pond = self._ponding_settings()
        if not pond.enabled:
            return
        dtm_layer = None
        if hasattr(self, "cmb_dtm") and self.cmb_dtm.currentData():
            dtm_layer = QgsProject.instance().mapLayer(self.cmb_dtm.currentData())
        if not isinstance(dtm_layer, QgsRasterLayer):
            self.log_msg("Ponding: no DEM selected, ponded areas from road areas or the subcatchment share.")
            return
        transform = None
        if source_crs is not None and source_crs.isValid() and dtm_layer.crs().isValid() and source_crs != dtm_layer.crs():
            transform = QgsCoordinateTransform(source_crs, dtm_layer.crs(), QgsProject.instance())
        provider = dtm_layer.dataProvider()
        res_x = abs(dtm_layer.rasterUnitsPerPixelX()) or 1.0
        res_y = abs(dtm_layer.rasterUnitsPerPixelY()) or 1.0
        measured = 0
        for sub in subcatchments:
            node = nodi.get(str(sub.get("outlet")))
            geom = sub.get("geometry")
            if node is None or geom is None or geom.isEmpty():
                continue
            geom = QgsGeometry(geom)
            if transform is not None:
                geom.transform(transform)
            box = geom.boundingBox()
            cols = max(1, int(math.ceil(box.width() / res_x)))
            rows = max(1, int(math.ceil(box.height() / res_y)))
            scale = max(1.0, math.sqrt(cols * rows / float(max_samples)))
            cols, rows = max(1, int(cols / scale)), max(1, int(rows / scale))
            block = provider.block(1, box, cols, rows)
            if block is None or not block.isValid():
                continue
            engine = QgsGeometry.createGeometryEngine(geom.constGet())
            engine.prepareGeometry()
            dx, dy = box.width() / cols, box.height() / rows
            values = []
            for r in range(rows):
                y = box.yMaximum() - (r + 0.5) * dy
                for c in range(cols):
                    if not engine.contains(QgsPoint(box.xMinimum() + (c + 0.5) * dx, y)):
                        continue
                    values.append(None if block.isNoData(r, c) else block.value(r, c))
            share = ponding.dtm_fraction(values, ponding.rim_elevation(node) + pond.depth_m)
            if share is not None:
                sub["pond_dtm_m2"] = share * float(sub.get("area_ha") or 0.0) * 10000.0
                measured += 1
        self.log_msg(f"Ponding: area below rim + {pond.depth_m:.2f} m measured on the DEM for {measured} subcatchments.")

    def build_inp(self, nodi, conduits, subs, basin_geom, outfall_node, storage_defs=None, orifice_defs=None, pump_defs=None, weir_defs=None, extra_outfall_defs=None):
        now = datetime.datetime.now().strftime("%d/%m/%Y %H:%M")
        terminal = {str(outfall_node)} if outfall_node else set()
        extra_outfall_defs = extra_outfall_defs or []
        extra_outfall_by_id = {str(o.get("node_id")): o for o in extra_outfall_defs}
        terminal.update(extra_outfall_by_id.keys())
        if isinstance(storage_defs, dict):
            storage_defs = [storage_defs]
        storage_defs = storage_defs or []
        storage_nodes = {str(definition["node_id"]) for definition in storage_defs}
        orifice_defs = orifice_defs or []
        weir_defs = weir_defs or []
        pump_defs = pump_defs or []
        orifice_replace_links = {str(o.get("replace_link")) for o in orifice_defs if o.get("replace_link")}
        weir_replace_links = {str(w.get("replace_link")) for w in weir_defs if w.get("replace_link")}
        pump_replace_links = {str(p.get("replace_link")) for p in pump_defs if p.get("replace_link")}
        regulator_replace_links = orifice_replace_links | weir_replace_links | pump_replace_links
        validate_model_ids(
            nodes=nodi, conduits=conduits, subcatchments=subs, storage=storage_defs,
            orifices=orifice_defs, weirs=weir_defs, pumps=pump_defs, outfalls=extra_outfall_defs,
        )
        rain_series = self._rain_timeseries()
        max_rain_min = max([t for t, _v in rain_series], default=self._storm_duration_min())
        start = datetime.datetime(2026, 1, 1)
        post_rain_hours = self.spn_post_rain_hours.value()
        # Storage runs last long enough to see the storage empty (emptying check).
        post_rain_hours = max(post_rain_hours, getattr(self, "_post_rain_min_hours", None) or 0.0)
        post_rain_seconds = round(post_rain_hours * 3600)
        end = start + datetime.timedelta(minutes=max_rain_min, seconds=post_rain_seconds)
        use_curve_number = self.cmb_pervious_runoff.currentIndex() != 0
        infiltration_method = "CURVE_NUMBER" if use_curve_number else "HORTON"
        pond = self._ponding_settings()
        ponded = ponding.node_ponded_areas(nodi, subs, pond, terminal | storage_nodes) if pond.enabled else {}

        lines = []
        a = lines.append
        a("[TITLE]")
        a(f"; Model generated automatically by SWMM Sewer Builder - {now}")
        a("")
        a("[OPTIONS]")
        opts = [
            ("FLOW_UNITS", "LPS"), ("INFILTRATION", infiltration_method), ("FLOW_ROUTING", "DYNWAVE"),
            ("LINK_OFFSETS", "DEPTH"), ("MIN_SLOPE", "0"), ("ALLOW_PONDING", "YES" if pond.enabled else "NO"),
            ("START_DATE", start.strftime("%m/%d/%Y")), ("START_TIME", "00:00:00"),
            ("REPORT_START_DATE", start.strftime("%m/%d/%Y")), ("REPORT_START_TIME", "00:00:00"),
            ("END_DATE", end.strftime("%m/%d/%Y")), ("END_TIME", end.strftime("%H:%M:%S")),
            ("REPORT_STEP", "00:01:00"), ("WET_STEP", "00:05:00"), ("DRY_STEP", "01:00:00"),
            ("ROUTING_STEP", "00:00:30"), ("INERTIAL_DAMPING", "PARTIAL"),
            ("NORMAL_FLOW_LIMITED", "BOTH"), ("VARIABLE_STEP", "0.75"),
            ("MAX_TRIALS", "8"), ("HEAD_TOLERANCE", "0.0015"), ("THREADS", "1")
        ]
        for k, v in opts:
            a(f"{k:<22} {v}")
        a("")

        a("[RAINGAGES]")
        a(";;Name           Format    Interval    SCF    Source")
        a(f"RG1              INTENSITY {self._format_swmm_time(self._rain_gage_interval_min()):<10} 1.0    TIMESERIES TS_PIOGGIA")
        a("")

        a("[SUBCATCHMENTS]")
        a(";;Name           Raingage        Outlet          Area       %Imperv    Width      Slope      CurbLen    SnowPack")
        for s in subs:
            slope_percent = s["slope"] * 100.0
            a(f"{s['sub_id']:<16} {'RG1':<15} {s['outlet']:<15} {s['area_ha']:<10.4f} {s['imperv']:<10.2f} {s['width']:<10.2f} {slope_percent:<10.3f} {0:<10.2f}")
        a("")

        a("[SUBAREAS]")
        a(";;Subcatchment   N-Imperv    N-Perv      S-Imperv    S-Perv      PctZero    RouteTo    PctRouted")
        for s in subs:
            a(f"{s['sub_id']:<16} {0.015:<11.3f} {0.100:<11.3f} {1.0:<11.3f} {5.0:<11.3f} {25:<10.2f} {'OUTLET':<10} {100:<10.2f}")
        a("")

        a("[INFILTRATION]")
        if use_curve_number:
            a(";;Subcatchment   CurveNumber   Unused   DryingDays   Method")
            drying_days = self.spn_cn_drying_days.value()
            for s in subs:
                curve_number = s.get("curve_num")
                if curve_number is None:
                    curve_number = self.spn_curve_number.value()
                a(f"{s['sub_id']:<16} {curve_number:.2f} 0 {drying_days:.1f} {infiltration_method}")
        else:
            a(";;Subcatchment   MaxRate       MinRate  Decay       DryingDays   MaxVolume   Method")
            parameters = "99999999.0 99999999.0 0.0001 0.0 NaN"
            for s in subs:
                a(f"{s['sub_id']:<16} {parameters} {infiltration_method}")
        a("")

        a("[JUNCTIONS]")
        a(";;Name           Elevation     MaxDepth     InitDepth    SurDepth     Aponded")
        for node_id, n in nodi.items():
            if node_id in terminal or node_id in storage_nodes:
                continue
            area, source = ponded.get(str(node_id), (0.0, ""))
            note = f" ; pond={source}" if source else ""
            a(f"{node_id:<16} {n['quota_fondo']:<12.3f} {n['max_depth']:<12.3f} {0:<12.3f} {0:<12.3f} {area:<12.3f}{note}")
        a("")

        a("[OUTFALLS]")
        a(";;Name           Elevation     Type       Stage Data       Gated    Route To")
        fixed_stage_raw = ""
        if hasattr(self, "txt_outfall_fixed_stage") and self.cmb_main_outfall_mode.currentText() == "FIXED":
            fixed_stage_raw = self.txt_outfall_fixed_stage.text().strip().replace(",", ".")
        fixed_stage = _to_float(fixed_stage_raw, None) if fixed_stage_raw else None
        for node_id in sorted(terminal):
            n = nodi.get(node_id)
            if not n:
                continue
            if node_id in extra_outfall_by_id:
                stage = extra_outfall_by_id[node_id].get("stage")
                gated = extra_outfall_by_id[node_id].get("gated", "NO") or "NO"
            else:
                stage = fixed_stage
                gated = "NO"
            if stage is not None:
                a(f"{node_id:<16} {n['quota_fondo']:<12.3f} {'FIXED':<10} {float(stage):<15.3f} {gated:<8}")
            else:
                a(f"{node_id:<16} {n['quota_fondo']:<12.3f} {'FREE':<10} {'':<15} {gated:<8}")
        a("")

        if storage_defs:
            a("[STORAGE]")
            a(";;Name           Elevation     MaxDepth     InitDepth    Shape      CurveName       SurDepth    Fevap")
            for storage_def in storage_defs:
                storage_node = storage_def["node_id"]
                n = nodi[storage_node]
                curve_name = storage_def["curve_name"]
                storage_max_depth = max(float(n["max_depth"]), max(depth for depth, _area in storage_def["curve"]))
                a(f"{storage_node:<16} {n['quota_fondo']:<12.3f} {storage_max_depth:<12.3f} {0:<12.3f} {'TABULAR':<10} {curve_name:<15} {0:<12.3f} {0:<8.3f}")
            a("")

        a("[CONDUITS]")
        a(";;Name           FromNode        ToNode          Length       Roughness    InOffset     OutOffset    InitFlow    MaxFlow")
        for c in conduits:
            if str(c["cond_id"]) in regulator_replace_links:
                continue
            a(f"{c['cond_id']:<16} {c['from_node']:<15} {c['to_node']:<15} {c['length']:<12.3f} {c['roughness']:<12.5f} {c['in_offset']:<12.3f} {c['out_offset']:<12.3f} {0:<12.3f} {0:<12.3f}")
        a("")

        if orifice_defs:
            a("[ORIFICES]")
            a(";;Name           FromNode        ToNode          Type       Offset      Qcoeff      Gated    CloseTime")
            for o in orifice_defs:
                offset = float(o.get("offset", 0.0) or 0.0)
                qmax_note = ""
                if float(o.get("qmax_lps", 0.0) or 0.0) > 0:
                    qmax_note = " ; QMAX_LPS={:.3f}".format(float(o["qmax_lps"]))
                a(
                    f"{o['link_id']:<16} {o['from_node']:<15} {o['to_node']:<15} "
                    f"{o['type']:<10} {offset:<11.3f} {float(o['coeff']):<11.3f} {'NO':<8} {0:<10.3f}{qmax_note}"
                )
            a("")

        if weir_defs:
            a("[WEIRS]")
            a(";;Name           FromNode        ToNode          Type          CrestHt     Qcoeff      Gated    EndCon   EndCoeff   Surcharge")
            for w in weir_defs:
                crest_offset = float(w.get("offset", 0.0) or 0.0)
                a(
                    f"{w['link_id']:<16} {w['from_node']:<15} {w['to_node']:<15} "
                    f"{w['type']:<13} {crest_offset:<11.3f} {float(w['coeff']):<11.3f} {'NO':<8} {int(float(w.get('endcon', 0))):<8} {0:<10.3f} {'NO':<10}"
                )
            a("")

        if pump_defs:
            a("[PUMPS]")
            a(";;Name           FromNode        ToNode          PumpCurve       Status     Startup     Shutoff")
            for p in pump_defs:
                a(
                    f"{p['pump_id']:<16} {p['from_node']:<15} {p['to_node']:<15} "
                    f"{p['curve']:<15} {p['status']:<10} {float(p['startup']):<11.3f} {float(p['shutoff']):<11.3f}"
                )
            a("")

        a("[XSECTIONS]")
        a(";;Link           Shape        Geom1       Geom2       Geom3       Geom4       Barrels")
        for c in conduits:
            if str(c["cond_id"]) in regulator_replace_links:
                continue
            shape = str(c.get("shape") or "CIRCULAR").upper()
            geom1 = float(c.get("geom1", c.get("diam_m", 0.3)) or c.get("diam_m", 0.3) or 0.3)
            geom2 = float(c.get("geom2", 0.0) or 0.0)
            geom3 = float(c.get("geom3", 0.0) or 0.0)
            geom4 = float(c.get("geom4", 0.0) or 0.0)
            a(f"{c['cond_id']:<16} {shape:<12} {geom1:<11.3f} {geom2:<11.3f} {geom3:<11.3f} {geom4:<11.3f} {1:<11}")
        for o in orifice_defs:
            geom2 = o["width"] if o["shape"] != "CIRCULAR" else 0.0
            a(f"{o['link_id']:<16} {o['shape']:<12} {float(o['height']):<11.3f} {float(geom2):<11.3f} {0:<11.3f} {0:<11.3f} {1:<11}")
        for w in weir_defs:
            # SWMM [XSECTIONS] convention for weirs:
            # Geom1 = opening height (yFull), Geom2 = crest length (wMax).
            a(f"{w['link_id']:<16} {w['shape']:<12} {float(w['height']):<11.3f} {float(w['width']):<11.3f} {0:<11.3f} {0:<11.3f} {1:<11}")
        a("")

        a("[TIMESERIES]")
        a(";;Name           Date            Time            Value")
        for minute, intensity in rain_series:
            timestamp = start + datetime.timedelta(minutes=minute)
            a(f"TS_PIOGGIA       {timestamp:%m/%d/%Y}      {timestamp:%H:%M:%S}           {float(intensity):.3f}")
        a("")

        if storage_defs or pump_defs:
            a("[CURVES]")
            a(";;Name           Type       X-Value      Y-Value")
            for storage_def in storage_defs:
                curve_name = storage_def["curve_name"]
                first = True
                for depth, area in storage_def["curve"]:
                    curve_type = "STORAGE" if first else ""
                    a(f"{curve_name:<16} {curve_type:<10} {depth:<12.3f} {area:<12.3f}")
                    first = False

        if pump_defs:
            curve_written = set()
            curve_types = {}
            for p in pump_defs:
                curve_name = str(p["curve"])
                curve_type = str(p.get("curve_type", "PUMP3"))
                if curve_name in curve_types and curve_types[curve_name] != curve_type:
                    raise Exception(f"Pump curve '{curve_name}' is used with different types: {curve_types[curve_name]} and {curve_type}.")
                curve_types[curve_name] = curve_type
            for p in pump_defs:
                curve_name = str(p["curve"])
                if curve_name in curve_written:
                    continue
                curve_written.add(curve_name)
                first = True
                for x, y in p["curve_points"]:
                    curve_type = str(p.get("curve_type", "PUMP3")) if first else ""
                    a(f"{curve_name:<16} {curve_type:<10} {x:<12.3f} {y:<12.3f}")
                    first = False
        if storage_defs or pump_defs:
            a("")

        control_lines = []
        for o in orifice_defs:
            if o.get("rules"):
                if control_lines:
                    control_lines.append("")
                control_lines.extend(o["rules"])
        for w in weir_defs:
            if w.get("rules"):
                if control_lines:
                    control_lines.append("")
                control_lines.extend(w["rules"])
        if pump_defs:
            pump_rules = pump_defs[0].get("rules") or []
            if pump_rules:
                if control_lines:
                    control_lines.append("")
                control_lines.extend(pump_rules)
        if control_lines:
            a("[CONTROLS]")
            for line in control_lines:
                a(line)
            a("")

        a("[REPORT]")
        a("INPUT      NO")
        a(f"CONTROLS   {'YES' if control_lines else 'NO'}")
        a("SUBCATCHMENTS ALL")
        a("NODES ALL")
        a("LINKS ALL")
        a("")

        a("[COORDINATES]")
        a(";;Node           X-Coord         Y-Coord")
        for node_id, n in nodi.items():
            a(f"{node_id:<16} {n['x']:<15.3f} {n['y']:<15.3f}")
        a("")

        a("[VERTICES]")
        a(";;Link           X-Coord         Y-Coord")
        for c in conduits:
            if str(c["cond_id"]) in regulator_replace_links:
                continue
            verts = c.get("vertices") or []
            # In SWMM, link endpoints are already defined by nodes in
            # [COORDINATES]; only optional intermediate vertices are written here.
            if len(verts) > 2:
                for x, y in verts[1:-1]:
                    a(f"{c['cond_id']:<16} {float(x):<15.3f} {float(y):<15.3f}")
        for o in orifice_defs:
            verts = o.get("vertices") or []
            if len(verts) > 2:
                for x, y in verts[1:-1]:
                    a(f"{o['link_id']:<16} {float(x):<15.3f} {float(y):<15.3f}")
        for w in weir_defs:
            verts = w.get("vertices") or []
            if len(verts) > 2:
                for x, y in verts[1:-1]:
                    a(f"{w['link_id']:<16} {float(x):<15.3f} {float(y):<15.3f}")
        for p in pump_defs:
            verts = p.get("vertices") or []
            if len(verts) > 2:
                for x, y in verts[1:-1]:
                    a(f"{p['pump_id']:<16} {float(x):<15.3f} {float(y):<15.3f}")
        a("")

        a("[POLYGONS]")
        a(";;Subcatchment   X-Coord         Y-Coord")
        for s in subs:
            geom = s["geometry"]
            poly = geom.asPolygon()
            if not poly and geom.isMultipart():
                mp = geom.asMultiPolygon()
                poly = mp[0] if mp else []
            if poly:
                for p in poly[0]:
                    a(f"{s['sub_id']:<16} {p.x():<15.3f} {p.y():<15.3f}")
        a("")

        a("[SYMBOLS]")
        a(";;Gage           X-Coord         Y-Coord")
        c = basin_geom.centroid().asPoint()
        a(f"RG1              {c.x():<15.3f} {c.y():<15.3f}")
        a("")
        # SWMM does not require the [END] section; some solvers report it as an invalid keyword.
        return "\n".join(lines)

    def run_swmm_with_orifice_flow_limits(self, inp_file, rpt_file, out_file, max_iterations=8, tolerance=0.01):
        """Run SWMM and iteratively size QMAX-tagged detention outlets."""
        from .optimizer import InpDocument, apply_orifice_flow_limits

        def sync_final_dimensions(document):
            dimensions = {}
            for _row, tokens, _comment in document.rows("XSECTIONS"):
                if len(tokens) >= 3 and tokens[1].upper() == "CIRCULAR":
                    try:
                        dimensions[tokens[0]] = float(tokens[2])
                    except ValueError:
                        pass
            for item in self.orifice_definitions:
                link_id = str(item.get("link_id", ""))
                if link_id in dimensions:
                    item["height"] = dimensions[link_id]
                    item["width"] = 0.0
                    item["shape"] = "CIRCULAR"
            self._refresh_orifice_table()

        self.run_swmm_qgis_python(inp_file, rpt_file, out_file)
        iterations = 0
        while iterations < int(max_iterations):
            document = InpDocument.read(inp_file)
            try:
                forward = peak_forward_flows(out_file) if out_file and os.path.isfile(out_file) else None
            except Exception:
                forward = None
            changes = apply_orifice_flow_limits(document, rpt_file, tolerance, peaks=forward)
            if not changes:
                sync_final_dimensions(document)
                if iterations:
                    self.log_msg("Orifice flow limits converged within {:.1f}%.".format(tolerance * 100.0))
                return iterations + 1
            iterations += 1
            for change in changes:
                self.log_msg(
                    "Orifice calibration {} - Qsim {:.3f} L/s, Qmax {:.3f} L/s, diameter {:.4f} -> {:.4f} m.".format(
                        change["link_id"], change["simulated_lps"], change["target_lps"],
                        change["old_diameter_m"], change["new_diameter_m"],
                    )
                )
            document.write(inp_file)
            self.run_swmm_qgis_python(inp_file, rpt_file, out_file)

        self.log_msg(
            "Warning: orifice calibration reached the limit of {} iterations. "
            "Check the final report for deviations from the maximum flow.".format(max_iterations)
        )
        sync_final_dimensions(InpDocument.read(inp_file))
        return iterations + 1

    def run_swmm_qgis_python(self, inp_file, rpt_file, out_file):
        """Run SWMM using the internal QGIS Python environment.

        Requires swmm-toolkit to be installed in the same Python environment used
        by QGIS. Supports both solver.run and solver.swmm_run API variants.
        """
        self.log_msg('Starting SWMM simulation with the internal QGIS Python environment...')
        self.log_msg(f"INP: {inp_file}")
        self.log_msg(f"RPT: {rpt_file}")
        self.log_msg(f"OUT: {out_file}")

        pool = getattr(self, "_swmm_pool", None)
        if pool is not None:
            self._pool_run(pool, inp_file, rpt_file, out_file)
            self.log_msg('SWMM simulation completed in a worker process.')
            return

        try:
            from swmm.toolkit import solver
        except Exception as e:
            raise Exception(
                "swmm-toolkit is not installed in the internal QGIS Python environment or cannot be imported. "
                'Install swmm-toolkit in the QGIS Python environment and try again. Original error: '
                f"{e}"
            )

        try:
            from .optimizer import run_stable

            if hasattr(solver, "run"):
                run_stable(solver.run, inp_file, rpt_file, out_file, log=self.log_msg)
            elif hasattr(solver, "swmm_run"):
                run_stable(solver.swmm_run, inp_file, rpt_file, out_file, log=self.log_msg)
            else:
                raise AttributeError(
                    "The installed swmm-toolkit library contains neither solver.run nor solver.swmm_run."
                )
        except Exception as e:
            raise Exception(
                "The SWMM simulation returned an error. "
                'Check the log and the .rpt file. Original error: '
                f"{e}"
            )

        self.log_msg('SWMM simulation completed with the internal QGIS Python environment.')

    def run_swmm_external(self, python_exe, runner, inp_file, rpt_file, out_file):
        cmd = [python_exe, runner, inp_file, rpt_file, out_file]

        # QGIS/OSGeo4W sets its own Python environment variables.
        # If inherited by the external Python environment, Python 3.13 may try to
        # load libraries from the QGIS Python runtime, for example Python 3.7, causing errors
        # such as "SRE module mismatch" or importlib._bootstrap_external._w_long.
        env = os.environ.copy()
        for key in (
            "PYTHONHOME",
            "PYTHONPATH",
            "PYTHONUSERBASE",
            "PYTHONSTARTUP",
        ):
            env.pop(key, None)

        py_dir = os.path.dirname(python_exe)
        py_scripts = os.path.join(py_dir, "Scripts")
        old_path = env.get("PATH", "")
        env["PATH"] = os.pathsep.join([py_dir, py_scripts, old_path])

        self.log_msg('Starting SWMM simulation with external Python...')
        self.log_msg(" ".join([f'"{x}"' if " " in x else x for x in cmd]))
        result = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if result.stdout:
            self.log_msg(result.stdout)
        if result.stderr:
            self.log_msg(result.stderr)
        if result.returncode != 0:
            raise Exception('The SWMM simulation returned an error. Check the log and the .rpt file.')


    def safe_float(self, value, default=None):
        try:
            return float(str(value).replace(",", "."))
        except Exception:
            return default

    def parse_swmm_rpt_results(self, rpt_file):
        """Read the maximum summary results produced by SWMM from the .rpt file.

        Extracted sections:
        - Link Flow Summary: Maximum Flow, Maximum Velocity, Maximum Depth and
          Max/Full Depth for each conduit;
        - Node Depth Summary: Maximum Depth and Maximum HGL for each node;
        - Node Flooding Summary: total flooded volume and maximum flooding rate
          for flooded nodes.

        Unit note: with FLOW_UNITS = LPS, link flow is expressed in L/s and the
        flooded volume reported by SWMM is normally expressed in 10^6 liters; it
        is therefore also converted to m³ using a factor of 1000. Nodes missing
        from the Flooding Summary are still loaded into the result layer with
        flooded volume equal to 0.
        """
        link_results = {}
        node_results = {}

        if not os.path.exists(rpt_file):
            raise Exception(f"RPT file not found: {rpt_file}")

        with open(rpt_file, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()

        def section_bounds(title):
            start = None
            for i, line in enumerate(lines):
                if title.lower() in line.lower():
                    start = i
                    break
            if start is None:
                return None, None

            # Never allow a parser to cross into the following report
            # section.  This is especially important for empty summaries:
            # when SWMM writes "No nodes were flooded." there are no dashed
            # table separators, so the old parser continued into the Storage
            # Volume Summary and interpreted its first row as flooding data.
            end = len(lines)
            for j in range(start + 1, len(lines)):
                txt = lines[j].strip().lower()
                if "summary" in txt:
                    end = j
                    break
            return start, end

        def data_lines_after(title):
            start, end = section_bounds(title)
            if start is None:
                return []

            section_text = "\n".join(lines[start + 1:end]).lower()
            if (
                "no nodes were flooded" in section_text
                or "no nodes were surcharged" in section_text
                or "no conduits were surcharged" in section_text
            ):
                return []

            # Search for the last separator line before the data.
            sep_count = 0
            data_start = None
            for j in range(start + 1, end):
                txt = lines[j].strip()
                if txt and set(txt) <= set("- ") and "-" in txt:
                    sep_count += 1
                    data_start = j + 1
                    if sep_count >= 2:
                        break
            if data_start is None:
                return []

            out = []
            for j in range(data_start, end):
                raw = lines[j].rstrip("\n")
                txt = raw.strip()
                if not txt:
                    if out:
                        break
                    continue
                if txt.startswith("*") or txt.startswith("["):
                    if out:
                        break
                    continue
                if set(txt) <= set("- ") and "-" in txt:
                    continue
                if txt.startswith(";"):
                    continue
                out.append(txt)
            return out

        def numeric_tokens(tokens):
            vals = []
            for t in tokens:
                if re.match(r"^[+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?$", t):
                    vals.append(float(t))
            return vals

        def section_header_text(title):
            start, end = section_bounds(title)
            if start is None:
                return ""
            header_lines = []
            sep_count = 0
            for j in range(start + 1, end):
                txt = lines[j].rstrip("\n")
                header_lines.append(txt)
                st = txt.strip()
                if st and set(st) <= set("- ") and "-" in st:
                    sep_count += 1
                    if sep_count >= 2:
                        break
            return "\n".join(header_lines).lower()

        # Link Flow Summary. Some SWMM versions/reports directly provide
        # the Maximum Depth column in length units; in that case, hmax_m is
        # read directly from the report. If the column does not exist,
        # Max/Full Depth is interpreted as a relative filling ratio.
        link_header = section_header_text("Link Flow Summary")
        has_absolute_depth_col = ("maximum" in link_header and "depth" in link_header and "max/full" not in link_header.replace(" ", "")) or ("maximum depth" in link_header) or ("max depth" in link_header)

        for txt in data_lines_after("Link Flow Summary"):
            parts = txt.split()
            if len(parts) < 4:
                continue
            link_id = parts[0]
            if link_id.lower() in ("link", "name", "----"):
                continue
            vals = numeric_tokens(parts[1:])
            qmax = vals[0] if len(vals) >= 1 else None
            hmax_m = None
            vmax = None
            max_full_depth = None

            if has_absolute_depth_col and len(vals) >= 6:
                # Schema atteso: MaxFlow, day, MaximumDepth, MaxVelocity, Max/FullFlow, Max/FullDepth
                hmax_m = vals[2]
                vmax = vals[3]
                max_full_depth = vals[5]
            else:
                # Schema classico: MaxFlow, day, MaxVelocity, Max/FullFlow, Max/FullDepth
                vmax = vals[2] if len(vals) >= 3 else (vals[1] if len(vals) >= 2 else None)
                max_full_depth = vals[4] if len(vals) >= 5 else None

            if qmax is not None or vmax is not None or hmax_m is not None:
                link_results[link_id] = {
                    "qmax_lps": qmax,
                    "vmax_ms": vmax,
                    "hmax_m": hmax_m,
                    "max_full_depth": max_full_depth,
                }


        # Node Depth Summary: dati tipici:
        # Node Type AverageDepth MaximumDepth TimeDay TimeHr ReportedMaxDepth MaxHGL
        # Used to assign a maximum value also to nodes that are not listed as flooded.
        for txt in data_lines_after("Node Depth Summary"):
            parts = txt.split()
            if len(parts) < 4:
                continue
            node_id = parts[0]
            if node_id.lower() in ("node", "name", "----"):
                continue
            vals = numeric_tokens(parts[1:])
            if len(vals) < 2:
                continue

            avg_depth = vals[0] if len(vals) >= 1 else None
            max_depth = vals[1] if len(vals) >= 2 else None
            max_hgl = vals[-1] if len(vals) >= 4 else None

            node_results.setdefault(node_id, {})
            node_results[node_id].update({
                "avg_depth_m": avg_depth,
                "max_depth_m": max_depth,
                "max_hgl_m": max_hgl,
            })

        # Node Flooding Summary: dati tipici:
        # Node HoursFlooded MaxRate TimeDay TimeHr TotalFloodVolume
        for txt in data_lines_after("Node Flooding Summary"):
            parts = txt.split()
            if len(parts) < 3:
                continue
            node_id = parts[0]
            if node_id.lower() in ("node", "name", "----"):
                continue
            vals = numeric_tokens(parts[1:])
            if not vals:
                continue
            hours = vals[0] if len(vals) >= 1 else None
            max_rate = vals[1] if len(vals) >= 2 else None
            # SWMM 5.1/5.2 columns: Hours Flooded, Maximum Rate, Time of Max
            # (days, hr:min), Total Flood Volume [10^6 ltr], Maximum Ponded
            # Depth.  "hr:min" is not numeric, so the numeric values are
            # [hours, rate, days, volume, ponded_depth].  The last value is the
            # ponded depth (always 0 without ponding), not the volume.
            volume_raw = vals[3] if len(vals) >= 4 else None
            volume_m3 = volume_raw * 1000.0 if volume_raw is not None else None
            pond_depth = vals[4] if len(vals) >= 5 else None
            node_results.setdefault(node_id, {})
            node_results[node_id].update({
                "pond_h_m": pond_depth,
                "flood_h": hours,
                "flood_lps": max_rate,
                "flood_10e6l": volume_raw,
                "flood_m3": volume_m3,
            })

        return link_results, node_results

    def unique_field_name(self, existing, desired):
        name = desired[:10]
        if name not in existing:
            existing.add(name)
            return name
        base = name[:8]
        i = 1
        while True:
            candidate = f"{base}_{i}"[:10]
            if candidate not in existing:
                existing.add(candidate)
                return candidate
            i += 1

    def make_memory_layer_like(self, source_layer, name, extra_fields):
        geom_name = QgsWkbTypes.displayString(source_layer.wkbType())
        crs_auth = source_layer.crs().authid()
        layer = QgsVectorLayer(f"{geom_name}?crs={crs_auth}", name, "memory")
        pr = layer.dataProvider()
        fields = QgsFields()
        existing = set()
        for fld in source_layer.fields():
            fields.append(fld)
            existing.add(fld.name())
        actual_extra = []
        for fname, ftype in extra_fields:
            unique = self.unique_field_name(existing, fname)
            fields.append(QgsField(unique, ftype))
            actual_extra.append(unique)
        pr.addAttributes(fields)
        layer.updateFields()
        return layer, actual_extra

    def _make_result_symbol(self, geom_type, color, width=None, size=None):
        symbol = QgsSymbol.defaultSymbol(geom_type)
        if symbol is None:
            return None
        symbol.setColor(QColor(color))
        try:
            if width is not None and hasattr(symbol, "setWidth"):
                symbol.setWidth(float(width))
        except Exception:
            pass
        try:
            if size is not None and hasattr(symbol, "setSize"):
                symbol.setSize(float(size))
        except Exception:
            pass
        return symbol

    def apply_condotte_results_style(self, layer, direction_field=None):
        """Style conduit result layers by maximum filling percentage hmax_pct."""
        try:
            ranges = []
            specs = [
                (0.0, 50.0, "≤ 50% - regolare", "#2c7bb6", 0.45),
                (50.0, 80.0, "50–80% - warning", "#1a9641", 0.65),
                (80.0, 100.0, "80–100% - critico", "#fdae61", 0.90),
                (100.0, 999999.0, "> 100% / in pressione", "#d7191c", 1.20),
            ]
            for low, high, label, color, width in specs:
                sym = self._make_result_symbol(layer.geometryType(), color, width=width)
                if sym is not None:
                    if direction_field:
                        add_flow_arrow(sym, direction_field)
                    ranges.append(QgsRendererRange(low, high, sym, label))
            renderer = QgsGraduatedSymbolRenderer("hmax_pct", ranges)
            renderer.setMode(QgsGraduatedSymbolRenderer.Custom)
            layer.setRenderer(renderer)
            layer.triggerRepaint()
            self.log_msg("Style applied to condotte_swmm_risultati: color by hmax_pct.")
        except Exception as e:
            self.log_msg(f"Warning: could not style the conduit results layer: {e}")

    def apply_nodi_results_style(self, layer):
        """Style node result layers by maximum flooding flow flood_lps."""
        try:
            ranges = []
            specs = [
                (0.0, 0.000001, "No flooding", "#2c7bb6", 2.2),
                (0.000001, 10.0, "0–10 L/s", "#ffffbf", 3.2),
                (10.0, 50.0, "10–50 L/s", "#fdae61", 4.6),
                (50.0, 999999999.0, "> 50 L/s", "#d7191c", 6.2),
            ]
            for low, high, label, color, size in specs:
                sym = self._make_result_symbol(layer.geometryType(), color, size=size)
                if sym is not None:
                    ranges.append(QgsRendererRange(low, high, sym, label))
            renderer = QgsGraduatedSymbolRenderer("flood_lps", ranges)
            renderer.setMode(QgsGraduatedSymbolRenderer.Custom)
            layer.setRenderer(renderer)
            layer.triggerRepaint()
            self.log_msg("Style applied to nodi_swmm_risultati: color by flood_lps.")
        except Exception as e:
            self.log_msg(f"Warning: could not style the node results layer: {e}")


    def _safe_filename_part(self, value):
        txt = str(value) if value is not None else ""
        txt = re.sub(r"[^A-Za-z0-9_\-]+", "_", txt).strip("_")
        return txt or "profilo"

    def _node_id_from_feature(self, f):
        v = self.attr(f, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"])
        return str(v) if v is not None else f"N{f.id()}"

    def _conduit_id_from_feature(self, f):
        v = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
        return str(v) if v is not None else f"COND_{f.id()}"

    def _profile_link_length(self, link_def, nodes):
        """Compute an indicative length for regulator links drawn in profile views."""
        verts = link_def.get("vertices") or []
        try:
            pts = [(float(x), float(y)) for x, y in verts]
        except Exception:
            pts = []
        if len(pts) >= 2:
            total = 0.0
            for (x0, y0), (x1, y1) in zip(pts[:-1], pts[1:]):
                total += math.hypot(x1 - x0, y1 - y0)
            if total > 0:
                return total
        n0 = nodes.get(str(link_def.get("from_node")), {})
        n1 = nodes.get(str(link_def.get("to_node")), {})
        if n0.get("x") is not None and n0.get("y") is not None and n1.get("x") is not None and n1.get("y") is not None:
            return math.hypot(float(n1["x"]) - float(n0["x"]), float(n1["y"]) - float(n0["y"]))
        return 1.0

    def _merge_profile_regulator_links(self, conduits, nodes, orifice_defs=None, pump_defs=None, weir_defs=None):
        """Merge pumps, orifices and weirs into the link list used by profile views.

        Regulators created by converting an existing conduit retain the position
        of the original conduit but are drawn with a dedicated symbol/type.
        Regulators drawn from scratch are added as links between the selected
        nodes.
        """
        out = [dict(c) for c in (conduits or [])]
        by_id = {str(c.get("cond_id")): i for i, c in enumerate(out)}

        def base_link(item, link_id, link_type):
            from_node = str(item.get("from_node", ""))
            to_node = str(item.get("to_node", ""))
            repl = str(item.get("replace_link", "") or "")
            base = None
            if repl and repl in by_id:
                base = dict(out[by_id[repl]])
            d = base or {}
            d["cond_id"] = str(link_id)
            d["from_node"] = from_node or str(d.get("from_node", ""))
            d["to_node"] = to_node or str(d.get("to_node", ""))
            d["link_type"] = link_type
            d["replace_link"] = repl
            if item.get("vertices"):
                d["vertices"] = list(item.get("vertices") or [])
            if not d.get("length") or float(d.get("length") or 0) <= 0:
                d["length"] = self._profile_link_length(d, nodes)
            if d.get("z_monte") is None:
                d["z_monte"] = nodes.get(d.get("from_node"), {}).get("invert")
            if d.get("z_valle") is None:
                d["z_valle"] = nodes.get(d.get("to_node"), {}).get("invert")
            return d, repl

        def upsert(item, link_id, link_type, display_depth=None, extra=None):
            d, repl = base_link(item, link_id, link_type)
            if display_depth is not None:
                try:
                    d["diam_m"] = max(0.05, float(display_depth))
                except Exception:
                    d["diam_m"] = 0.30
            else:
                d["diam_m"] = float(d.get("diam_m") or 0.30)
            d["regulator_label"] = extra or ""
            d["qmax_lps"] = d.get("qmax_lps")
            d["vmax_ms"] = d.get("vmax_ms")
            d["hmax_m"] = d.get("hmax_m")
            d["hmax_pct"] = d.get("hmax_pct")
            if repl and repl in by_id:
                out[by_id[repl]] = d
                by_id[str(link_id)] = by_id[repl]
            elif str(link_id) in by_id:
                out[by_id[str(link_id)]].update(d)
            else:
                by_id[str(link_id)] = len(out)
                out.append(d)

        for o in (orifice_defs or getattr(self, "orifice_definitions", []) or []):
            lid = str(o.get("link_id") or o.get("replace_link") or "ORIFICE")
            height = o.get("height", o.get("geom1", 0.30))
            label = f"{o.get('type','ORIFICE')} / {o.get('shape','')}"
            upsert(o, lid, "ORIFICE", height, label)
        for w in (weir_defs or getattr(self, "weir_definitions", []) or []):
            lid = str(w.get("link_id") or w.get("replace_link") or "WEIR")
            height = w.get("height", 0.30)
            label = f"{w.get('type','WEIR')} / crest={float(height):.2f} m"
            upsert(w, lid, "WEIR", max(float(height or 0.30), 0.20), label)
        for pmp in (pump_defs or getattr(self, "pump_definitions", []) or []):
            lid = str(pmp.get("pump_id") or pmp.get("replace_link") or "PUMP")
            label = f"{pmp.get('curve_type','PUMP')} / {pmp.get('curve','')}"
            upsert(pmp, lid, "PUMP", 0.35, label)
        return out

    def _profile_link_symbol(self, ax, x0, x1, z0, z1, link_type, label=None):
        """Draw a simple symbol for pumps, orifices and weirs in static profiles."""
        link_type = str(link_type or "CONDUIT").upper()
        xm = (float(x0) + float(x1)) / 2.0
        ym = (float(z0) + float(z1)) / 2.0
        if link_type == "PUMP":
            ax.plot([x0, x1], [z0, z1], color="#7b3294", linewidth=2.2, linestyle="-")
            ax.scatter([xm], [ym], s=180, facecolors="white", edgecolors="#7b3294", linewidths=2.0, zorder=6)
            ax.text(xm, ym, "P", ha="center", va="center", fontsize=8, color="#7b3294", fontweight="bold", zorder=7)
        elif link_type == "ORIFICE":
            ax.plot([x0, x1], [z0, z1], color="#d95f02", linewidth=2.0, linestyle="-")
            ax.scatter([xm], [ym], marker="s", s=120, facecolors="white", edgecolors="#d95f02", linewidths=2.0, zorder=6)
            ax.text(xm, ym, "O", ha="center", va="center", fontsize=8, color="#d95f02", fontweight="bold", zorder=7)
        elif link_type == "WEIR":
            ax.plot([x0, x1], [z0, z1], color="#1b9e77", linewidth=2.0, linestyle="-")
            ax.scatter([xm], [ym], marker="^", s=150, facecolors="white", edgecolors="#1b9e77", linewidths=2.0, zorder=6)
            ax.text(xm, ym, "W", ha="center", va="center", fontsize=8, color="#1b9e77", fontweight="bold", zorder=7)
        if label:
            ax.annotate(str(label), (xm, ym), xytext=(0, -18), textcoords="offset points", ha="center", fontsize=7,
                        bbox=dict(boxstyle="round,pad=0.20", fc="white", ec="#aaaaaa", alpha=0.90))

    def _build_profile_paths(self, conduits):
        """Build upstream-to-downstream paths used for result profile views.

        Each network source generates a downstream profile. In a typical sewer
        network, this produces one image for each pipe path.
        """
        outgoing = {}
        incoming = {}
        nodes = set()
        for c in conduits:
            fn = c.get("from_node")
            tn = c.get("to_node")
            if not fn or not tn:
                continue
            outgoing.setdefault(fn, []).append(c)
            incoming[tn] = incoming.get(tn, 0) + 1
            nodes.add(fn); nodes.add(tn)

        for lst in outgoing.values():
            lst.sort(key=lambda x: (str(x.get("to_node")), str(x.get("cond_id"))))

        sources = sorted([n for n in nodes if outgoing.get(n) and incoming.get(n, 0) == 0], key=str)
        if not sources:
            sources = sorted([n for n in outgoing.keys()], key=str)

        paths = []
        max_paths = 80

        def dfs(node, path, seen):
            if len(paths) >= max_paths:
                return
            nexts = outgoing.get(node, [])
            if not nexts:
                if path:
                    paths.append(list(path))
                return
            progressed = False
            for c in nexts:
                cid = c.get("cond_id")
                tn = c.get("to_node")
                key = (cid, tn)
                if key in seen:
                    continue
                progressed = True
                path.append(c)
                seen.add(key)
                dfs(tn, path, seen)
                seen.remove(key)
                path.pop()
            if not progressed and path:
                paths.append(list(path))

        for src in sources:
            dfs(src, [], set())

        # Deduplicate identical paths.
        unique = []
        seen_keys = set()
        for pth in paths:
            key = tuple(c.get("cond_id") for c in pth)
            if key and key not in seen_keys:
                seen_keys.add(key)
                unique.append(pth)
        return unique

    def _profile_color_for_pct(self, pct):
        """Return the SWMM criticality color for a filling percentage."""
        try:
            pct = float(pct)
        except Exception:
            return "#4a90e2"
        if pct < 50:
            return "#2c7bb6"
        if pct < 80:
            return "#1a9641"
        if pct <= 100:
            return "#fdae61"
        return "#d7191c"

    def _write_profile_html_viewer(self, profile_dir, profiles_payload):
        """Create a small interactive HTML viewer for generated profiles."""
        try:
            out_html = os.path.join(profile_dir, "viewer_profili_swmm_qmax.html")
            payload = json.dumps(profiles_payload, ensure_ascii=False)
            html = f"""<!doctype html>
<html lang=\"en\">
<head>
<meta charset=\"utf-8\">
<title>SWMM Qmax Profiles</title>
<style>
body {{ font-family: Arial, sans-serif; margin: 18px; background:#fafafa; color:#222; }}
#wrap {{ max-width: 1200px; margin:auto; }}
.card {{ background:white; border:1px solid #ddd; border-radius:10px; padding:14px; box-shadow:0 2px 8px rgba(0,0,0,.08); }}
img {{ max-width:100%; border:1px solid #ddd; background:white; }}
.controls {{ display:flex; gap:12px; align-items:center; margin: 12px 0; flex-wrap:wrap; }}
.note {{ color:#666; font-size: 13px; line-height: 1.4; }}
.badge {{ display:inline-block; padding:3px 8px; border-radius:999px; background:#eef; }}
</style>
</head>
<body>
<div id=\"wrap\" class=\"card\">
<h2>SWMM Profiles - Qmax / hmax / filling</h2>
<div class=\"controls\">
<label>Profile: <select id=\"sel\"></select></label>
<button onclick=\"prev()\">◀</button>
<button onclick=\"next()\">▶</button>
<span id=\"info\" class=\"badge\"></span>
</div>
<img id=\"img\" alt=\"SWMM profile\">
<p class=\"note\">This viewer shows the critical profiles generated from the SWMM report: Qmax, hmax and hmax_pct. The timestep-by-timestep dynamic view is created separately in the dynamic_swmm_profiles folder when the .OUT file can be read.</p>
</div>
<script>
const profiles = {payload};
let idx = 0;
const sel = document.getElementById('sel');
const img = document.getElementById('img');
const info = document.getElementById('info');
profiles.forEach((p,i)=>{{ const o=document.createElement('option'); o.value=i; o.textContent=p.title; sel.appendChild(o); }});
function show(i) {{
  if (!profiles.length) return;
  idx = (i + profiles.length) % profiles.length;
  sel.value = idx;
  img.src = profiles[idx].file;
  info.textContent = (idx+1) + ' / ' + profiles.length;
}}
function prev() {{ show(idx-1); }}
function next() {{ show(idx+1); }}
sel.onchange = () => show(parseInt(sel.value));
show(0);
</script>
</body>
</html>"""
            with open(out_html, "w", encoding="utf-8") as f:
                f.write(html)
            return out_html
        except Exception as e:
            self.log_msg(f"Warning: unable to create SWMM profile HTML viewer: {e}")
            return None

    def create_swmm_profile_images(self, cond_layer, nodi_layer, link_results, outdir, out_file=None, orifice_defs=None, pump_defs=None, weir_defs=None):
        """Create PNG images of SWMM profiles in hydraulic profile style.

        Each pipe path is represented with terrain, manholes, conduits, water
        filling proportional to hmax_m/hmax_pct, Qmax_lps and hmax_pct. Values
        available from the report are summary maxima; true time-based animation
        requires time series from the .OUT file.
        """
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            from matplotlib.patches import Polygon
        except Exception as e:
            self.log_msg(f"Warning: could not create profile images because Matplotlib is unavailable: {e}")
            return []

        profile_dir = os.path.join(outdir, "profili_swmm_qmax")
        os.makedirs(profile_dir, exist_ok=True)

        nodes = {}
        for f in nodi_layer.getFeatures():
            g = f.geometry()
            if not g or g.isEmpty():
                continue
            nid = self._node_id_from_feature(f)
            pt = g.asPoint()
            ground = self.attr_float(f, ["elevaz", "ELEVAZ", "quota_terr", "ground_elevation", "ELEVATION", "q_terr"], None)
            invert = self.attr_float(f, ["q_scorr", "Q_SCORR", "quota_fondo", "invert", "invert_elevation", "q_fondo"], None)
            prof = self.attr_float(f, ["prof_scav", "PROF_SCAV", "excavation_depth", "max_depth", "depth"], None)
            if ground is None and invert is not None and prof is not None:
                ground = invert + prof
            nodes[nid] = {"ground": ground, "invert": invert, "x": pt.x(), "y": pt.y()}

        conduits = []
        for f in cond_layer.getFeatures():
            cid = self._conduit_id_from_feature(f)
            fn = self.attr(f, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"])
            tn = self.attr(f, ["id_valle", "ID_VALLE", "to_node", "TO_NODE", "A", "nodo_valle", "to"])
            if fn is None or tn is None:
                continue
            fn = str(fn); tn = str(tn)
            length = self.attr_float(f, ["Lenght", "LENGHT", "length", "Length", "LENGTH", "lunghezza"], None)
            geom = f.geometry()
            if (length is None or length <= 0) and geom and not geom.isEmpty():
                length = geom.length()
            length = max(float(length or 0.0), 0.0)
            diam_mm = self.attr_float(f, ["diam_mm", "DN", "diametro", "D_mm"], None)
            diam_m = self.attr_float(f, ["D", "diam_m"], None)
            if diam_m is None:
                diam_m = (diam_mm / 1000.0) if diam_mm else None
            z_monte = self.attr_float(f, ["z_monte", "Z_MONTE", "scorr_monte", "q_monte"], None)
            z_valle = self.attr_float(f, ["z_valle", "Z_VALLE", "scorr_valle", "q_valle"], None)
            if z_monte is None:
                z_monte = nodes.get(fn, {}).get("invert")
            if z_valle is None:
                z_valle = nodes.get(tn, {}).get("invert")
            res = link_results.get(cid, {})
            hmax_m = res.get("hmax_m")
            max_full_depth = res.get("max_full_depth")
            if hmax_m is None and max_full_depth is not None and diam_m not in (None, 0):
                hmax_m = float(max_full_depth) * float(diam_m)
            if hmax_m is not None and diam_m not in (None, 0):
                hmax_pct = float(hmax_m) / float(diam_m) * 100.0
            elif max_full_depth is not None:
                hmax_pct = float(max_full_depth) * 100.0
            else:
                hmax_pct = None
            conduits.append({
                "cond_id": cid,
                "from_node": fn,
                "to_node": tn,
                "length": length,
                "diam_m": diam_m,
                "z_monte": z_monte,
                "z_valle": z_valle,
                "qmax_lps": res.get("qmax_lps"),
                "vmax_ms": res.get("vmax_ms"),
                "hmax_m": hmax_m,
                "hmax_pct": hmax_pct,
            })

        conduits = self._merge_profile_regulator_links(conduits, nodes, orifice_defs, pump_defs, weir_defs)
        paths = self._build_profile_paths(conduits)
        if not paths:
            self.log_msg('Warning: no valid path found to create SWMM profiles.')
            return []

        created = []
        viewer_payload = []
        for idx, path in enumerate(paths, start=1):
            if not path:
                continue
            x_vals = [0.0]
            node_seq = [path[0]["from_node"]]
            for c in path:
                x_vals.append(x_vals[-1] + float(c.get("length") or 0.0))
                node_seq.append(c.get("to_node"))

            terrain = [nodes.get(n, {}).get("ground") for n in node_seq]
            invert_nodes = [nodes.get(n, {}).get("invert") for n in node_seq]
            q_values = [c.get("qmax_lps") for c in path if c.get("qmax_lps") is not None]
            branch_qmax = max(q_values) if q_values else None
            branch_q_link = None
            if branch_qmax is not None:
                for c in path:
                    if c.get("qmax_lps") == branch_qmax:
                        branch_q_link = c.get("cond_id")
                        break

            fig, ax = plt.subplots(figsize=(13.0, 5.8), dpi=160)
            fig.patch.set_facecolor("white")
            ax.set_facecolor("#fbfbfb")
            ax.grid(True, which="major", color="#d9d9d9", linewidth=0.6)
            ax.grid(True, which="minor", color="#eeeeee", linewidth=0.4)
            ax.minorticks_on()

            if any(v is not None for v in terrain):
                ax.plot(x_vals, [float(v) if v is not None else math.nan for v in terrain], color="#333333", marker="o", markersize=4, linewidth=1.6, label="Ground level")
            if any(v is not None for v in invert_nodes):
                ax.plot(x_vals, [float(v) if v is not None else math.nan for v in invert_nodes], color="#666666", marker="s", markersize=3, linewidth=1.0, linestyle="--", label='Manhole invert')

            for x, nid in zip(x_vals, node_seq):
                zt = nodes.get(nid, {}).get("ground")
                zi = nodes.get(nid, {}).get("invert")
                if zt is not None and zi is not None:
                    ax.plot([x, x], [float(zi), float(zt)], color="#444444", linewidth=1.0)
                    ax.annotate(str(nid), (x, float(zt)), xytext=(0, 6), textcoords="offset points", ha="center", fontsize=8, color="#111111")

            for i, c in enumerate(path):
                x0, x1 = x_vals[i], x_vals[i + 1]
                z0 = c.get("z_monte") or nodes.get(c.get("from_node"), {}).get("invert")
                z1 = c.get("z_valle") or nodes.get(c.get("to_node"), {}).get("invert")
                if z0 is None or z1 is None:
                    continue
                z0 = float(z0); z1 = float(z1)
                d = c.get("diam_m")
                d = float(d) if d not in (None, 0) else 0.30
                h = c.get("hmax_m")
                pct = c.get("hmax_pct")
                if h is None and pct is not None:
                    h = d * float(pct) / 100.0
                if h is None:
                    h = 0.0
                h_plot = max(0.0, min(float(h), d))
                color = self._profile_color_for_pct(pct)
                is_critical = (branch_q_link is not None and c.get("cond_id") == branch_q_link)
                link_type = str(c.get("link_type", "CONDUIT") or "CONDUIT").upper()

                if link_type == "CONDUIT":
                    pipe_poly = Polygon([(x0, z0), (x1, z1), (x1, z1 + d), (x0, z0 + d)], closed=True,
                                        facecolor="#f7f7f7", edgecolor=color, linewidth=2.2 if is_critical else 1.4, alpha=0.95)
                    ax.add_patch(pipe_poly)
                    if h_plot > 0:
                        water_poly = Polygon([(x0, z0), (x1, z1), (x1, z1 + h_plot), (x0, z0 + h_plot)], closed=True,
                                             facecolor="#7ec8e3", edgecolor="none", alpha=0.75)
                        ax.add_patch(water_poly)
                    if pct is not None and float(pct) > 100.0:
                        ax.plot([x0, x1], [z0 + d + 0.05, z1 + d + 0.05], color="#d7191c", linewidth=2.0, linestyle="--")
                else:
                    self._profile_link_symbol(ax, x0, x1, z0, z1, link_type, c.get("regulator_label"))

                xm = (x0 + x1) / 2.0
                ym = (z0 + z1) / 2.0 + d + 0.04
                label = f"{c.get('cond_id')}"
                if link_type != "CONDUIT":
                    label += f"\n{link_type}"
                if c.get("qmax_lps") is not None:
                    label += f"\nQmax={float(c['qmax_lps']):.2f} L/s"
                if c.get("hmax_m") is not None:
                    label += f"\nhmax={float(c['hmax_m']):.2f} m"
                if pct is not None:
                    label += f"\nhmax={float(pct):.1f}%"
                if link_type == "CONDUIT":
                    label += f"\nDN {int(round(d*1000))}"
                ax.annotate(label, (xm, ym), xytext=(0, 8), textcoords="offset points", ha="center", fontsize=7.4,
                            bbox=dict(boxstyle="round,pad=0.25", fc="white", ec="#999999", alpha=0.92),
                            arrowprops=dict(arrowstyle="-", color="#777777", lw=0.6))

            start = node_seq[0]
            end = node_seq[-1]
            title = f"Critical SWMM profile {idx}: {start} → {end}"
            if branch_qmax is not None:
                title += f" | Branch peak flow = {branch_qmax:.2f} L/s"
                if branch_q_link:
                    title += f" ({branch_q_link})"
            ax.set_title(title, fontsize=11, fontweight="bold")
            ax.set_xlabel("Chainage [m]")
            ax.set_ylabel('Elevation [m]')
            ax.legend(loc="best")

            all_y = []
            for v in terrain + invert_nodes:
                if v is not None:
                    all_y.append(float(v))
            for c in path:
                for v in (c.get("z_monte"), c.get("z_valle")):
                    if v is not None:
                        all_y.append(float(v))
                        if c.get("diam_m"):
                            all_y.append(float(v) + float(c.get("diam_m")))
            if all_y:
                ymin, ymax = min(all_y), max(all_y)
                pad = max(0.5, (ymax - ymin) * 0.15)
                ax.set_ylim(ymin - pad, ymax + pad)
            fig.tight_layout()

            fname = f"profilo_swmm_critico_{idx:02d}_{self._safe_filename_part(start)}_{self._safe_filename_part(end)}.png"
            out_png = os.path.join(profile_dir, fname)
            fig.savefig(out_png)
            plt.close(fig)
            created.append(out_png)
            viewer_payload.append({"title": title, "file": fname})

        html = self._write_profile_html_viewer(profile_dir, viewer_payload) if viewer_payload else None
        if html:
            self.log_msg(f"SWMM profile HTML viewer created: {html}")
        self.log_msg(f"Critical SWMM profiles created: {len(created)} image(s) in {profile_dir}")
        return created



    def _read_out_timeseries_with_pyswmm(self, out_file, link_ids, node_ids):
        """Read time series from the .OUT file using PySWMM, when available.

        Returns a dictionary with:
        - times: list of date/time strings
        - links: {link_id: {q, h, v, capacity}}
        - nodes: {node_id: {depth, head, flooding}}

        Note: PySWMM reads the binary .OUT file directly through the Output,
        LinkSeries and NodeSeries classes. If PySWMM is not installed in the QGIS
        Python environment, a clear exception is raised.
        """
        if not out_file or not os.path.exists(out_file):
            raise Exception(f"OUT file not found: {out_file}")

        try:
            from pyswmm import Output, LinkSeries, NodeSeries
        except Exception as e:
            raise Exception(
                "PySWMM must be available in the QGIS Python environment to create timestep-by-timestep dynamic profiles. "
                'Install with python -m pip install pyswmm. Import error:  ' + str(e)
            )

        link_ids = [str(x) for x in link_ids if x]
        node_ids = [str(x) for x in node_ids if x]
        data = {"times": [], "links": {}, "nodes": {}}

        def _series_values(series_dict, base_times=None):
            if series_dict is None:
                return [], []
            try:
                items = list(series_dict.items())
            except Exception:
                return [], []
            items.sort(key=lambda kv: kv[0])
            times = [k for k, v in items]
            vals = []
            for k, v in items:
                try:
                    vals.append(float(v))
                except Exception:
                    vals.append(None)
            return times, vals

        def _to_str_times(times):
            out = []
            for t in times:
                try:
                    out.append(t.strftime("%Y-%m-%d %H:%M:%S"))
                except Exception:
                    out.append(str(t))
            return out

        with Output(out_file) as out:
            available_links = set(str(x) for x in getattr(out, "links", []))
            available_nodes = set(str(x) for x in getattr(out, "nodes", []))

            ls = LinkSeries(out)
            ns = NodeSeries(out)
            base_times = None

            for lid in link_ids:
                if available_links and lid not in available_links:
                    continue
                try:
                    obj = ls[lid]
                except Exception:
                    continue
                rec = {}
                for attr_name, key in (("flow_rate", "q"), ("flow_depth", "h"), ("flow_velocity", "v"), ("capacity", "capacity")):
                    try:
                        times, vals = _series_values(getattr(obj, attr_name))
                    except Exception:
                        times, vals = [], []
                    if base_times is None and times:
                        base_times = times
                    rec[key] = vals
                data["links"][lid] = rec

            for nid in node_ids:
                if available_nodes and nid not in available_nodes:
                    continue
                try:
                    obj = ns[nid]
                except Exception:
                    continue
                rec = {}
                for attr_name, key in (("invert_depth", "depth"), ("hydraulic_head", "head"), ("flooding_losses", "flooding")):
                    try:
                        times, vals = _series_values(getattr(obj, attr_name))
                    except Exception:
                        times, vals = [], []
                    if base_times is None and times:
                        base_times = times
                    rec[key] = vals
                data["nodes"][nid] = rec

        data["times"] = _to_str_times(base_times or [])
        return data

    def _write_dynamic_swmm_profile_html(self, dynamic_dir, payload):
        out_html = os.path.join(dynamic_dir, "dynamic_swmm_out_viewer.html")
        js_payload = json.dumps(payload, ensure_ascii=False)
        html = f"""<!doctype html>
<html lang=\"en\">
<head>
<meta charset=\"utf-8\">
<title>Dynamic SWMM Profiles from OUT</title>
<style>
body {{ font-family: Arial, sans-serif; margin:18px; background:#f7f7f7; color:#222; }}
#wrap {{ max-width:1280px; margin:auto; background:#fff; border:1px solid #ddd; border-radius:12px; padding:14px; box-shadow:0 2px 10px rgba(0,0,0,.08); }}
.controls {{ display:flex; gap:12px; align-items:center; flex-wrap:wrap; margin:10px 0 14px; }}
select,input,button {{ font-size:14px; padding:5px 8px; }}
#timeSlider {{ width:420px; }}
.badge {{ background:#eef; padding:4px 8px; border-radius:999px; }}
.note {{ color:#666; font-size:13px; line-height:1.4; }}
svg {{ width:100%; height:610px; border:1px solid #ddd; background:#fbfbfb; }}
.label {{ font-size:11px; fill:#111; }}
.small {{ font-size:10px; fill:#333; }}
.grid {{ stroke:#ddd; stroke-width:0.7; }}
.pipe {{ fill:#f7f7f7; stroke:#555; stroke-width:1.5; }}
.water {{ fill:#7ec8e3; opacity:.75; }}
.hgl {{ fill:none; stroke:#006fc9; stroke-width:3; stroke-linejoin:round; stroke-linecap:round; }}
.hglPoint {{ fill:#fff; stroke:#006fc9; stroke-width:2; }}
.hglLabel {{ font-size:10px; fill:#005a9c; font-weight:bold; paint-order:stroke; stroke:#fff; stroke-width:3px; }}
.terrain {{ fill:none; stroke:#333; stroke-width:2; }}
.invert {{ fill:none; stroke:#666; stroke-width:1.2; stroke-dasharray:5 3; }}
.well {{ stroke:#444; stroke-width:1.2; }}
.nodeNormal {{ fill:#fff; stroke:#245b9c; stroke-width:1.6; }}
.nodeFlood {{ fill:#d7191c; stroke:#8b0000; stroke-width:2.0; }}
.floodLabel {{ font-size:11px; fill:#b00000; font-weight:bold; }}
.nodeLabel {{ font-size:10px; fill:#245b9c; }}
</style>
</head>
<body>
<div id=\"wrap\">
<h2>Dynamic SWMM profiles from .OUT file</h2>
<div class=\"controls\">
<label>Pipe: <select id=\"branchSel\"></select></label>
<label>Timestep: <input id=\"timeSlider\" type=\"range\" min=\"0\" max=\"0\" value=\"0\"></label>
<button id=\"playBtn\">▶ Play</button>
<button id=\"critBtn\">Go to critical timestep</button>
<span id=\"timeInfo\" class=\"badge\"></span>
</div>
<svg id=\"svg\" viewBox=\"0 0 1200 610\"></svg>
<p class=\"note\">The blue piezometric line represents the hydraulic head at every node for the selected timestep. When hydraulic head is unavailable, the viewer uses invert elevation plus node water depth. The critical timestep is the one where the maximum flow is observed among the conduits of the selected pipe path.</p>
</div>
<script>
const DATA = {js_payload};
let currentBranch = 0;
let timer = null;
const branchSel = document.getElementById('branchSel');
const slider = document.getElementById('timeSlider');
const timeInfo = document.getElementById('timeInfo');
const svg = document.getElementById('svg');
const playBtn = document.getElementById('playBtn');
const critBtn = document.getElementById('critBtn');

function esc(s) {{ return String(s ?? '').replace(/[&<>]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;'}}[c])); }}
function num(v, d=2) {{ return (v === null || v === undefined || Number.isNaN(Number(v))) ? '-' : Number(v).toFixed(d); }}
function colorPct(p) {{
  if (p === null || p === undefined || Number.isNaN(Number(p))) return '#4a90e2';
  p = Number(p);
  if (p < 50) return '#2c7bb6';
  if (p < 80) return '#1a9641';
  if (p <= 100) return '#fdae61';
  return '#d7191c';
}}
function init() {{
  DATA.branches.forEach((b,i)=>{{ const o=document.createElement('option'); o.value=i; o.textContent=b.title; branchSel.appendChild(o); }});
  slider.max = Math.max(0, (DATA.times || []).length - 1);
  branchSel.onchange = () => {{ currentBranch = Number(branchSel.value); draw(Number(slider.value)); }};
  slider.oninput = () => draw(Number(slider.value));
  playBtn.onclick = togglePlay;
  critBtn.onclick = () => {{ const b=DATA.branches[currentBranch]; slider.value = b.critical_index || 0; draw(Number(slider.value)); }};
  draw(0);
}}
function togglePlay() {{
  if (timer) {{ clearInterval(timer); timer=null; playBtn.textContent='▶ Play'; return; }}
  playBtn.textContent='⏸ Pausa';
  timer = setInterval(()=>{{ let i=Number(slider.value)+1; if (i>Number(slider.max)) i=0; slider.value=i; draw(i); }}, 650);
}}
function draw(ti) {{
  const b = DATA.branches[currentBranch];
  if (!b) return;
  const W=1200, H=610, ml=65, mr=35, mt=50, mb=65;
  const xs = b.x || [];
  let ys=[];
  (b.nodes || []).forEach(n=>{{ if(n.ground!==null) ys.push(Number(n.ground)); if(n.invert!==null) ys.push(Number(n.invert)); }});
  const nodeWaterLevels = (b.nodes || []).map(n=>{{
    const head = (n.head || [])[ti];
    if (head !== null && head !== undefined && !Number.isNaN(Number(head))) return Number(head);
    const depth = (n.depth || [])[ti];
    if (n.invert !== null && n.invert !== undefined && depth !== null && depth !== undefined && !Number.isNaN(Number(depth))) return Number(n.invert) + Number(depth);
    return null;
  }});
  nodeWaterLevels.forEach(level=>{{ if(level !== null && Number.isFinite(level)) ys.push(level); }});
  (b.links || []).forEach(l=>{{ if(l.z0!==null) {{ ys.push(Number(l.z0)); ys.push(Number(l.z0)+Number(l.diam||0.3)); }} if(l.z1!==null) {{ ys.push(Number(l.z1)); ys.push(Number(l.z1)+Number(l.diam||0.3)); }} }});
  if (!ys.length) ys=[0,1];
  const xmin = Math.min(...xs, 0), xmax = Math.max(...xs, 1);
  let ymin = Math.min(...ys), ymax = Math.max(...ys);
  const pad = Math.max(0.5, (ymax-ymin)*0.18); ymin -= pad; ymax += pad;
  function X(x) {{ return ml + (Number(x)-xmin)/(xmax-xmin || 1)*(W-ml-mr); }}
  function Y(y) {{ return mt + (ymax-Number(y))/(ymax-ymin || 1)*(H-mt-mb); }}
  let out = '';
  out += `<rect x="0" y="0" width="${{W}}" height="${{H}}" fill="#fbfbfb"/>`;
  for (let k=0;k<6;k++) {{ const y=ymin+(ymax-ymin)*k/5; out += `<line class="grid" x1="${{ml}}" y1="${{Y(y)}}" x2="${{W-mr}}" y2="${{Y(y)}}"/><text class="small" x="8" y="${{Y(y)+4}}">${{num(y,2)}}</text>`; }}
  const terrainPts = (b.nodes || []).map((n,i)=> n.ground===null ? null : `${{X(xs[i])}},${{Y(n.ground)}}`).filter(Boolean).join(' ');
  const invertPts = (b.nodes || []).map((n,i)=> n.invert===null ? null : `${{X(xs[i])}},${{Y(n.invert)}}`).filter(Boolean).join(' ');
  if (terrainPts) out += `<polyline class="terrain" points="${{terrainPts}}"/>`;
  if (invertPts) out += `<polyline class="invert" points="${{invertPts}}"/>`;
  let floodedNodes = [];
  (b.nodes || []).forEach((n,i)=>{{
    const x = X(xs[i]);
    const gy = Y(n.ground ?? n.invert ?? ymin);
    if(n.ground!==null && n.invert!==null) out += `<line class="well" x1="${{x}}" y1="${{Y(n.ground)}}" x2="${{x}}" y2="${{Y(n.invert)}}"/>`;
    const flood = (n.flooding || [])[ti];
    const dep = (n.depth || [])[ti];
    const head = (n.head || [])[ti];
    const isFlood = flood !== null && flood !== undefined && !Number.isNaN(Number(flood)) && Math.abs(Number(flood)) > 1e-9;
    out += `<circle class="${{isFlood ? 'nodeFlood' : 'nodeNormal'}}" cx="${{x}}" cy="${{gy-18}}" r="6"><title>${{esc(n.id)}}\nDepth=${{num(dep,3)}} m\nHead=${{num(head,3)}} m\nFlooding=${{num(flood,3)}} L/s</title></circle>`;
    out += `<text class="label" text-anchor="middle" x="${{x}}" y="${{gy-28}}">${{esc(n.id)}}</text>`;
    out += `<text class="nodeLabel" text-anchor="middle" x="${{x}}" y="${{gy+14}}">d=${{num(dep,2)}} m</text>`;
    if (isFlood) {{
      floodedNodes.push(`${{esc(n.id)}}=${{num(flood,2)}} L/s`);
      out += `<text class="floodLabel" text-anchor="middle" x="${{x}}" y="${{gy-42}}">Flood ${{num(flood,2)}} L/s</text>`;
    }}
  }});
  (b.links || []).forEach((l,i)=>{{
    const x0=xs[i], x1=xs[i+1], z0=Number(l.z0), z1=Number(l.z1), d=Number(l.diam || 0.3);
    const q = (l.q || [])[ti], h = (l.h || [])[ti], v = (l.v || [])[ti];
    const typ = String(l.type || 'CONDUIT').toUpperCase();
    let pct = null;
    if (h !== null && h !== undefined && d>0) pct = Number(h)/d*100.0;
    else if ((l.capacity || [])[ti] !== undefined && (l.capacity || [])[ti] !== null) pct = Number((l.capacity || [])[ti])*100.0;
    const hp = Math.max(0, Math.min(Number(h || 0), d));
    const col = colorPct(pct);
    const sx0=X(x0), sx1=X(x1), sy0=Y(z0), sy1=Y(z1);
    if (typ === 'CONDUIT') {{
      out += `<polygon class="pipe" points="${{sx0}},${{sy0}} ${{sx1}},${{sy1}} ${{X(x1)}},${{Y(z1+d)}} ${{X(x0)}},${{Y(z0+d)}}" style="stroke:${{col}}"/>`;
      if (hp>0) out += `<polygon class="water" points="${{X(x0)}},${{Y(z0)}} ${{X(x1)}},${{Y(z1)}} ${{X(x1)}},${{Y(z1+hp)}} ${{X(x0)}},${{Y(z0+hp)}}"/>`;
    }} else {{
      const xm0=(sx0+sx1)/2, ym0=(sy0+sy1)/2;
      const regColor = typ === 'PUMP' ? '#7b3294' : (typ === 'WEIR' ? '#1b9e77' : '#d95f02');
      const sym = typ === 'PUMP' ? 'P' : (typ === 'WEIR' ? 'W' : 'O');
      out += `<line x1="${{sx0}}" y1="${{sy0}}" x2="${{sx1}}" y2="${{sy1}}" style="stroke:${{regColor}};stroke-width:2.2"/>`;
      out += `<circle cx="${{xm0}}" cy="${{ym0}}" r="13" style="fill:white;stroke:${{regColor}};stroke-width:2.2"><title>${{esc(l.id)}} - ${{typ}}\nQ=${{num(q,2)}} L/s</title></circle>`;
      out += `<text class="label" text-anchor="middle" x="${{xm0}}" y="${{ym0+4}}" style="fill:${{regColor}};font-weight:bold">${{sym}}</text>`;
    }}
    const xm=(X(x0)+X(x1))/2, ym=(Y(z0+d)+Y(z1+d))/2 - 8;
    out += `<text class="small" text-anchor="middle" x="${{xm}}" y="${{ym}}">${{esc(l.id)}} | ${{typ}} | Q=${{num(q,1)}} L/s | h%=${{num(pct,0)}} | v=${{num(v,2)}} m/s</text>`;
  }});
  let hglSegment = [];
  const hglSegments = [];
  nodeWaterLevels.forEach((level,i)=>{{
    if (level !== null && Number.isFinite(level) && xs[i] !== undefined) {{
      hglSegment.push(`${{X(xs[i])}},${{Y(level)}}`);
    }} else {{
      if (hglSegment.length > 1) hglSegments.push(hglSegment.join(' '));
      hglSegment = [];
    }}
  }});
  if (hglSegment.length > 1) hglSegments.push(hglSegment.join(' '));
  hglSegments.forEach(points=>{{ out += `<polyline class="hgl" points="${{points}}"/>`; }});
  nodeWaterLevels.forEach((level,i)=>{{
    if (level === null || !Number.isFinite(level) || xs[i] === undefined) return;
    const x = X(xs[i]), y = Y(level);
    const node = (b.nodes || [])[i] || {{}};
    out += `<circle class="hglPoint" cx="${{x}}" cy="${{y}}" r="4"><title>${{esc(node.id)}}\nPiezometric level=${{num(level,3)}} m</title></circle>`;
    out += `<text class="hglLabel" text-anchor="middle" x="${{x}}" y="${{y-8}}">HGL=${{num(level,2)}} m</text>`;
  }});
  out += `<circle class="nodeNormal" cx="${{W-250}}" cy="24" r="6"/><text class="small" x="${{W-238}}" y="28">Node without flooding</text>`;
  out += `<circle class="nodeFlood" cx="${{W-250}}" cy="43" r="6"/><text class="small" x="${{W-238}}" y="47">Flooded node</text>`;
  out += `<line class="hgl" x1="${{W-250}}" y1="62" x2="${{W-220}}" y2="62"/><circle class="hglPoint" cx="${{W-235}}" cy="62" r="4"/><text class="small" x="${{W-212}}" y="66">Hydraulic grade line</text>`;
  if (floodedNodes.length) out += `<text class="floodLabel" x="${{ml}}" y="45">Flooded nodes: ${{floodedNodes.join(' | ')}}</text>`;
  out += `<text class="label" x="${{W/2}}" y="24" text-anchor="middle">${{esc(b.title)}} - ${{esc(DATA.times[ti] || '')}}</text>`;
  out += `<text class="small" x="${{ml}}" y="${{H-18}}">Chainage [m]</text>`;
  svg.innerHTML = out;
  timeInfo.textContent = `${{ti+1}} / ${{DATA.times.length}} - ${{DATA.times[ti] || ''}}`;
}}
init();
</script>
</body>
</html>"""
        with open(out_html, "w", encoding="utf-8") as f:
            f.write(html)
        return out_html

    def create_swmm_dynamic_profiles_from_out(self, cond_layer, nodi_layer, out_file, outdir, orifice_defs=None, pump_defs=None, weir_defs=None):
        """Create a dynamic HTML profile viewer by reading time series from the .OUT file.

        Static plots with maximum results are kept separate, and a new
        dynamic_swmm_profiles folder is added containing:
        - dynamic_swmm_out_viewer.html
        - link_time_series.csv
        - node_time_series.csv
        """
        try:
            import csv
        except Exception:
            csv = None

        if not out_file or not os.path.exists(out_file):
            self.log_msg('Warning: .OUT file not found; dynamic profiles cannot be created.')
            return None

        dynamic_dir = os.path.join(outdir, "dynamic_swmm_profiles")
        os.makedirs(dynamic_dir, exist_ok=True)

        nodes = {}
        for f in nodi_layer.getFeatures():
            g = f.geometry()
            if not g or g.isEmpty():
                continue
            nid = self._node_id_from_feature(f)
            try:
                pt = g.asPoint()
                x_pt, y_pt = pt.x(), pt.y()
            except Exception:
                x_pt, y_pt = None, None
            ground = self.attr_float(f, ["elevaz", "ELEVAZ", "quota_terr", "ground_elevation", "ELEVATION", "q_terr"], None)
            invert = self.attr_float(f, ["q_scorr", "Q_SCORR", "quota_fondo", "invert", "invert_elevation", "q_fondo"], None)
            prof = self.attr_float(f, ["prof_scav", "PROF_SCAV", "excavation_depth", "max_depth", "depth"], None)
            if ground is None and invert is not None and prof is not None:
                ground = invert + prof
            nodes[nid] = {"ground": ground, "invert": invert, "x": x_pt, "y": y_pt}

        conduits = []
        for f in cond_layer.getFeatures():
            cid = self._conduit_id_from_feature(f)
            fn = self.attr(f, ["id_monte", "ID_MONTE", "from_node", "FROM_NODE", "Da", "nodo_monte", "from"])
            tn = self.attr(f, ["id_valle", "ID_VALLE", "to_node", "TO_NODE", "A", "nodo_valle", "to"])
            if fn is None or tn is None:
                continue
            fn = str(fn); tn = str(tn)
            length = self.attr_float(f, ["Lenght", "LENGHT", "length", "Length", "LENGTH", "lunghezza"], None)
            geom = f.geometry()
            if (length is None or length <= 0) and geom and not geom.isEmpty():
                length = geom.length()
            length = max(float(length or 0.0), 0.0)
            diam_mm = self.attr_float(f, ["diam_mm", "DN", "diametro", "D_mm"], None)
            diam_m = self.attr_float(f, ["D", "diam_m"], None)
            if diam_m is None:
                diam_m = (diam_mm / 1000.0) if diam_mm else None
            z_monte = self.attr_float(f, ["z_monte", "Z_MONTE", "scorr_monte", "q_monte"], None)
            z_valle = self.attr_float(f, ["z_valle", "Z_VALLE", "scorr_valle", "q_valle"], None)
            if z_monte is None:
                z_monte = nodes.get(fn, {}).get("invert")
            if z_valle is None:
                z_valle = nodes.get(tn, {}).get("invert")
            conduits.append({
                "cond_id": cid,
                "from_node": fn,
                "to_node": tn,
                "length": length,
                "diam_m": float(diam_m) if diam_m not in (None, 0) else 0.30,
                "z_monte": z_monte,
                "z_valle": z_valle,
            })

        conduits = self._merge_profile_regulator_links(conduits, nodes, orifice_defs, pump_defs, weir_defs)
        paths = self._build_profile_paths(conduits)
        if not paths:
            self.log_msg('Warning: no valid path for dynamic profiles.')
            return None

        link_ids = [c["cond_id"] for c in conduits]
        node_ids = list(nodes.keys())
        ts = self._read_out_timeseries_with_pyswmm(out_file, link_ids, node_ids)
        times = ts.get("times") or []
        if not times:
            self.log_msg('Warning: the .OUT file does not contain readable timesteps for dynamic profiles.')
            return None

        # Summary CSV of link time series, useful for external checks.
        if csv is not None:
            csv_path = os.path.join(dynamic_dir, "link_time_series.csv")
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["time", "link_id", "q_lps", "h_m", "v_ms", "capacity"])
                for lid, rec in ts.get("links", {}).items():
                    q = rec.get("q") or []
                    h = rec.get("h") or []
                    v = rec.get("v") or []
                    cap = rec.get("capacity") or []
                    for i, tm in enumerate(times):
                        w.writerow([tm, lid, q[i] if i < len(q) else None, h[i] if i < len(h) else None, v[i] if i < len(v) else None, cap[i] if i < len(cap) else None])
            self.log_msg(f"Link time-series CSV created: {csv_path}")

            node_csv_path = os.path.join(dynamic_dir, "node_time_series.csv")
            with open(node_csv_path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["time", "node_id", "depth_m", "head_m", "flooding_lps"])
                for nid, rec in ts.get("nodes", {}).items():
                    depth = rec.get("depth") or []
                    head = rec.get("head") or []
                    flooding = rec.get("flooding") or []
                    for i, tm in enumerate(times):
                        w.writerow([
                            tm,
                            nid,
                            depth[i] if i < len(depth) else None,
                            head[i] if i < len(head) else None,
                            flooding[i] if i < len(flooding) else None,
                        ])
            self.log_msg(f"Node time-series CSV created: {node_csv_path}")

        branches = []
        for idx, path in enumerate(paths, start=1):
            if not path:
                continue
            x_vals = [0.0]
            node_seq = [path[0]["from_node"]]
            for c in path:
                x_vals.append(x_vals[-1] + float(c.get("length") or 0.0))
                node_seq.append(c.get("to_node"))

            links_payload = []
            branch_qmax = -1e99
            branch_crit_idx = 0
            for c in path:
                cid = c.get("cond_id")
                rec = ts.get("links", {}).get(cid, {})
                q = rec.get("q") or []
                h = rec.get("h") or []
                v = rec.get("v") or []
                cap = rec.get("capacity") or []
                for i, val in enumerate(q):
                    if val is not None and float(val) > branch_qmax:
                        branch_qmax = float(val)
                        branch_crit_idx = i
                links_payload.append({
                    "id": cid,
                    "type": c.get("link_type", "CONDUIT"),
                    "label": c.get("regulator_label", ""),
                    "from": c.get("from_node"),
                    "to": c.get("to_node"),
                    "z0": c.get("z_monte"),
                    "z1": c.get("z_valle"),
                    "diam": c.get("diam_m") or 0.30,
                    "q": q,
                    "h": h,
                    "v": v,
                    "capacity": cap,
                })

            nodes_payload = []
            for nid in node_seq:
                nd = nodes.get(nid, {})
                nrec = ts.get("nodes", {}).get(nid, {})
                nodes_payload.append({
                    "id": nid,
                    "ground": nd.get("ground"),
                    "invert": nd.get("invert"),
                    "depth": nrec.get("depth") or [],
                    "head": nrec.get("head") or [],
                    "flooding": nrec.get("flooding") or [],
                })

            start = node_seq[0]
            end = node_seq[-1]
            title = f"Dynamic profile {idx}: {start} → {end}"
            branches.append({
                "title": title,
                "x": x_vals,
                "nodes": nodes_payload,
                "links": links_payload,
                "critical_index": int(branch_crit_idx),
            })

        payload = {"times": times, "branches": branches}
        html = self._write_dynamic_swmm_profile_html(dynamic_dir, payload)
        self.log_msg(f"Dynamic SWMM viewer created from .OUT: {html}")
        return html
    def _flow_geometry_directions(self, inp_file, nodi_layer, cond_layer):
        """Read model endpoints in the conduit layer CRS."""
        from .optimizer import InpDocument
        document = InpDocument.read(inp_file)
        points = {row[0].casefold(): QgsPointXY(float(row[1]), float(row[2]))
                  for _, row, _ in document.rows("COORDINATES")}
        if nodi_layer.crs() != cond_layer.crs():
            transform = QgsCoordinateTransform(nodi_layer.crs(), cond_layer.crs(), QgsProject.instance())
            points = {key: transform.transform(point) for key, point in points.items()}
        return {row[0].casefold(): (points[row[1].casefold()], points[row[2].casefold()])
                for _, row, _ in document.rows("CONDUITS")
                if all(key.casefold() in points for key in row[1:3])}

    def _save_flow_results_style(self, layer, path, title):
        saved = QgsVectorLayer(path, title, "ogr")
        if saved.isValid():
            saved.setRenderer(layer.renderer().clone())
            error = saved.saveStyleToDatabase(title, "Flow direction at the saved peak", True, "")
            if error:
                self.log_msg(f"Warning: could not save the flow direction style: {error}")

    def _add_result_layer(self, layer, role, simulation=None, simulation_name=None):
        """Load a result layer into the group of its simulation (see result_groups)."""
        from .result_groups import add_result_layer
        if simulation is None:
            QgsProject.instance().addMapLayer(layer)
            return
        add_result_layer(simulation, layer, role, simulation_name)

    def _save_extra_link_flow_results(self, inp_file, peaks, included, crs, outdir, add_to_project,
                                      simulation=None, simulation_name=None):
        from .optimizer import InpDocument
        document = InpDocument.read(inp_file)
        points = {row[0].casefold(): QgsPointXY(float(row[1]), float(row[2]))
                  for _, row, _ in document.rows("COORDINATES")}
        vertices = {}
        for _, row, _ in document.rows("VERTICES"):
            vertices.setdefault(row[0].casefold(), []).append(QgsPointXY(float(row[1]), float(row[2])))
        layer = QgsVectorLayer("LineString", "SWMM · Additional link flow directions", "memory")
        layer.setCrs(crs)
        provider = layer.dataProvider()
        provider.addAttributes([QgsField("link_id", QVariant.String), QgsField("link_type", QVariant.String),
                                QgsField("qpk_s_lps", QVariant.Double), QgsField("peak_dir", QVariant.Int),
                                QgsField("flow_rev", QVariant.Int)])
        layer.updateFields()
        for section in ("CONDUITS", "PUMPS", "ORIFICES", "WEIRS", "OUTLETS"):
            for _, row, _ in document.rows(section):
                key, start, end = (value.casefold() for value in row[:3])
                if key in included or key not in peaks or start not in points or end not in points:
                    continue
                peak, reversal = peaks[key]
                feature = QgsFeature(layer.fields())
                feature.setGeometry(QgsGeometry.fromPolylineXY([points[start], *vertices.get(key, ()), points[end]]))
                feature.setAttributes([row[0], section, peak, flow_direction(peak), int(reversal)])
                provider.addFeatures([feature])
        if not layer.featureCount():
            return
        layer.updateExtents()
        symbol = self._make_result_symbol(layer.geometryType(), "#667c91", width=0.65)
        add_flow_arrow(symbol, "peak_dir")
        layer.renderer().setSymbol(symbol)
        path = os.path.join(outdir, "swmm_additional_link_flows.gpkg")
        QgsVectorFileWriter.writeAsVectorFormat(layer, path, "UTF-8", crs, "GPKG")
        self._save_flow_results_style(layer, path, "SWMM additional link flows")
        if add_to_project:
            self._add_result_layer(layer, "max:extra_links", simulation, simulation_name)
        self.log_msg(f"Additional link flow directions saved: {path}")

    def load_swmm_results_to_project(self, cond_layer, nodi_layer, rpt_file, outdir, out_file=None, orifice_defs=None, pump_defs=None, weir_defs=None, inp_file=None, add_to_project=True, simulation=None, simulation_name=None):
        """Write the maximum results and load them into QGIS, in the layer group
        named like the simulation (simulation = its archive folder, default outdir)."""
        if simulation is None:
            simulation = outdir
        link_results, node_results = self.parse_swmm_rpt_results(rpt_file)
        peaks = {}
        endpoints = {}
        if out_file and os.path.isfile(out_file):
            try:
                peaks = peak_link_flows(out_file)
                if inp_file and os.path.isfile(inp_file):
                    endpoints = self._flow_geometry_directions(inp_file, nodi_layer, cond_layer)
            except Exception as error:
                self.log_msg(f"Warning: flow direction information is incomplete: {error}")
        final_diameters = {}
        if inp_file and os.path.isfile(inp_file):
            try:
                from .optimizer import read_circular_diameters
                final_diameters = read_circular_diameters(inp_file)
            except Exception as e:
                self.log_msg(f"Warning: could not read final diameters from the INP: {e}")
        flooded_count = sum(1 for r in node_results.values() if (r.get("flood_m3") or 0) > 0)
        self.log_msg(f"Results read from RPT: {len(link_results)} conduits and {len(node_results)} nodes with peak results, {flooded_count} flooded nodes.")

        # Conduit layer with Qmax and Vmax
        cond_res_layer, cond_extra = self.make_memory_layer_like(
            cond_layer,
            "condotte_swmm_risultati",
            [("qmax_lps", QVariant.Double), ("vmax_ms", QVariant.Double), ("hmax_m", QVariant.Double), ("hmax_pct", QVariant.Double),
             ("v_check", QVariant.String), ("qpk_s_lps", QVariant.Double), ("peak_dir", QVariant.Int),
             ("flow_rev", QVariant.Int), ("map_dir", QVariant.Int)]
        )
        cpr = cond_res_layer.dataProvider()
        direction_field = cond_extra[-1]
        v_min, v_max = velocity_limits()
        try:  # only CONDUIT rows: orifices, weirs and pumps have no velocity check
            conduit_speeds = velocity_checks.conduit_velocities(rpt_file)
        except OSError:
            conduit_speeds = {}
        source_field_names = cond_layer.fields().names()
        updated_diameter_count = 0
        included = set()
        for f in cond_layer.getFeatures():
            cond_id = self.attr(f, ["cond_id", "COND_ID", "link_id", "id", "Id", "ID", "nome"])
            cond_id = str(cond_id) if cond_id is not None else f"COND_{f.id()}"
            res = link_results.get(cond_id, {})
            diam_mm = self.attr_float(f, ["diam_mm", "DN", "diametro", "D_mm"], None)
            diam_m = self.attr_float(f, ["D", "diam_m"], None)
            if diam_m is None:
                diam_m = (diam_mm / 1000.0) if diam_mm else None
            optimized_diameter = final_diameters.get(cond_id)
            if optimized_diameter is not None:
                diam_m = optimized_diameter
            max_full_depth = res.get("max_full_depth")
            hmax_m = res.get("hmax_m")
            # If the report does not contain the absolute water depth, use only as fallback
            # the Max/Full Depth ratio multiplied by the diameter.
            if hmax_m is None and max_full_depth is not None and diam_m is not None:
                hmax_m = max_full_depth * diam_m
            if hmax_m is not None and diam_m not in (None, 0):
                hmax_pct = (hmax_m / diam_m) * 100.0
            else:
                hmax_pct = (max_full_depth * 100.0) if max_full_depth is not None else None
            nf = QgsFeature(cond_res_layer.fields())
            nf.setGeometry(f.geometry())
            attrs = list(f.attributes())
            if optimized_diameter is not None:
                for field_index, field_name in enumerate(source_field_names):
                    normalized = field_name.lower()
                    if normalized in ("diam_m", "d"):
                        attrs[field_index] = optimized_diameter
                    elif normalized in ("diam_mm", "dn", "diametro", "d_mm"):
                        attrs[field_index] = optimized_diameter * 1000.0
                updated_diameter_count += 1
            attrs += [res.get("qmax_lps"), res.get("vmax_ms"), hmax_m, hmax_pct,
                      velocity_checks.status(conduit_speeds.get(cond_id), v_min, v_max)]
            key = cond_id.casefold()
            if key in endpoints:
                included.add(key)
            peak, reversal = peaks.get(key, (None, None)) if key in endpoints else (None, None)
            direction = flow_direction(peak)
            map_direction = None
            if direction and key in endpoints:
                start, end = endpoints[key]
                geometry = f.geometry()
                parts = geometry.asMultiPolyline() if geometry.isMultipart() else [geometry.asPolyline()]
                parts = [part for part in parts if part]
                if parts:
                    first, last = QgsPointXY(parts[0][0]), QgsPointXY(parts[-1][-1])
                    forward = first.sqrDist(start) + last.sqrDist(end)
                    backward = first.sqrDist(end) + last.sqrDist(start)
                    if forward != backward:
                        map_direction = direction if forward < backward else -direction
            attrs += [peak, direction, int(reversal) if reversal is not None else None, map_direction]
            nf.setAttributes(attrs)
            cpr.addFeature(nf)
        cond_res_layer.updateExtents()
        if final_diameters:
            self.log_msg(f"Diameters updated in the results layer from the final INP: {updated_diameter_count}.")
        self.apply_condotte_results_style(cond_res_layer, direction_field)
        if add_to_project:
            self._add_result_layer(cond_res_layer, "max:conduits", simulation, simulation_name)
        cond_path = os.path.join(outdir, "condotte_swmm_risultati.gpkg")
        QgsVectorFileWriter.writeAsVectorFormat(cond_res_layer, cond_path, "UTF-8", cond_res_layer.crs(), "GPKG")
        self._save_flow_results_style(cond_res_layer, cond_path, "SWMM conduit results")
        self.log_msg(f"Conduit results GeoPackage saved: {cond_path}")
        if peaks and inp_file and os.path.isfile(inp_file):
            self._save_extra_link_flow_results(inp_file, peaks, included, nodi_layer.crs(), outdir, add_to_project,
                                               simulation, simulation_name)

        # Node layer with flooding results. Nodes missing from Node Flooding Summary have zero volume.
        nodi_res_layer, nodi_extra = self.make_memory_layer_like(
            nodi_layer,
            "nodi_swmm_risultati",
            [
                ("max_dep_m", QVariant.Double),
                ("max_hgl_m", QVariant.Double),
                ("avg_dep_m", QVariant.Double),
                ("flood_h", QVariant.Double),
                ("flood_lps", QVariant.Double),
                ("flood_m3", QVariant.Double),
                ("flood_10e6l", QVariant.Double),
                ("a_pond_m2", QVariant.Double),
                ("pond_src", QVariant.String),
                ("pond_h_m", QVariant.Double),
                ("pond_m3", QVariant.Double),
            ]
        )
        npr = nodi_res_layer.dataProvider()
        ponded_areas = {}
        if inp_file and os.path.isfile(inp_file):
            with open(inp_file, "r", encoding="utf-8", errors="ignore") as handle:
                ponded_areas = ponding.junction_ponding_from_inp(handle.read())
        for f in nodi_layer.getFeatures():
            node_id = self.attr(f, ["node_id", "NODE_ID", "id", "Id", "ID", "nome", "Name"])
            node_id = str(node_id) if node_id is not None else f"N{f.id()}"
            res = node_results.get(node_id, {})
            nf = QgsFeature(nodi_res_layer.fields())
            nf.setGeometry(f.geometry())
            attrs = list(f.attributes()) + [
                res.get("max_depth_m"),
                res.get("max_hgl_m"),
                res.get("avg_depth_m"),
                res.get("flood_h", 0.0),
                res.get("flood_lps", 0.0),
                res.get("flood_m3", 0.0),
                res.get("flood_10e6l", 0.0),
            ]
            area, source = ponded_areas.get(node_id, (0.0, ""))
            pond_h = res.get("pond_h_m") if area > 0 else None
            attrs += [area, source or None, pond_h, pond_h * area if pond_h is not None else None]
            nf.setAttributes(attrs)
            npr.addFeature(nf)
        nodi_res_layer.updateExtents()
        self.apply_nodi_results_style(nodi_res_layer)
        if add_to_project:
            self._add_result_layer(nodi_res_layer, "max:nodes", simulation, simulation_name)
        nodi_path = os.path.join(outdir, "nodi_swmm_risultati.gpkg")
        QgsVectorFileWriter.writeAsVectorFormat(nodi_res_layer, nodi_path, "UTF-8", nodi_res_layer.crs(), "GPKG")
        self.log_msg(f"Node results GeoPackage saved: {nodi_path}")

        # Also create PNG images of longitudinal profiles in SWMM style,
        # using Qmax_lps, hmax_m and hmax_pct read from or derived from the report.
        try:
            self.create_swmm_profile_images(cond_res_layer, nodi_layer, link_results, outdir, out_file, orifice_defs, pump_defs, weir_defs)
        except Exception as e:
            self.log_msg(f"Warning: could not create SWMM profile images: {e}")

        # Also create the timestep-by-timestep dynamic profile by reading the .OUT file.
        # Requires PySWMM installed in the QGIS Python environment. If unavailable,
        # the simulation and maximum results remain available.
        try:
            self.create_swmm_dynamic_profiles_from_out(cond_res_layer, nodi_layer, out_file, outdir, orifice_defs, pump_defs, weir_defs)
        except Exception as e:
            self.log_msg(f"Warning: could not create the dynamic profile from the OUT file: {e}")


class SewerSWMMBuilderPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.action = None
        self.dialog = None

    def initGui(self):
        icon_path = os.path.join(self.plugin_dir, "icon.png")
        self.action = QAction(QIcon(icon_path), "SWMM Sewer Builder", self.iface.mainWindow())
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        try:
            self.iface.mainWindow().setIconSize(QSize(32, 32))
        except Exception:
            pass
        self.iface.addPluginToMenu("&SWMM Sewer Builder", self.action)

    def unload(self):
        dialog, self.dialog = self.dialog, None
        if dialog is not None and not sip.isdeleted(dialog):
            dialog._close_temporal_dock()
            dialog.close()
            dialog.deleteLater()
        if self.action is not None and not sip.isdeleted(self.action):
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu("&SWMM Sewer Builder", self.action)

    def run(self):
        if self.dialog is None or sip.isdeleted(self.dialog) or (not self.dialog.isVisible() and self.dialog.temporal_source is None):
            self.dialog = SewerSWMMBuilderDialog(self.iface, self.plugin_dir, self.iface.mainWindow())
        self.dialog.show()
        self.dialog.raise_()

# -*- coding: utf-8 -*-
"""Plugin class: toolbar button, building the clip area and starting the export task."""

import os
from datetime import datetime

from qgis.core import (
    QgsApplication,
    QgsGeometry,
    QgsMapLayer,
    QgsReadWriteContext,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtGui import QDesktopServices, QIcon
from qgis.PyQt.QtXml import QDomDocument
from qgis.PyQt.QtWidgets import QMessageBox, QPushButton

try:  # Qt5 (and QGIS' Qt6 shim)
    from qgis.PyQt.QtWidgets import QAction
except ImportError:  # Qt6: QAction lives in QtGui
    from qgis.PyQt.QtGui import QAction

from .clip_tools import buffer_in_meters, format_stamp, make_valid, safe_name, union_of_features, unique_name
from .compat import enum_value, message_level
from .dialog import AreaExtractSnapshotDialog
from .help import close_help, show_help
from .export_task import ExportTask, LayerJob, remove_marker, write_marker

PLUGIN_NAME = "Area Extract Snapshot"


class AreaExtractSnapshotPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.action = None
        self.dialog = None
        self.task = None

    # ------------------------------------------------------------ QGIS API
    def initGui(self):  # noqa: N802
        icon = QIcon(os.path.join(self.plugin_dir, "icon.svg"))
        self.action = QAction(icon, "Create area snapshot…", self.iface.mainWindow())
        self.action.setObjectName("AreaExtractSnapshotAction")
        self.action.setToolTip("Save a local, clipped copy of selected vector layers")
        self.action.triggered.connect(self.show_dialog)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToVectorMenu("&" + PLUGIN_NAME, self.action)

        self.help_action = QAction(QIcon(os.path.join(self.plugin_dir, "icon.svg")), "Help", self.iface.mainWindow())
        self.help_action.setObjectName("AreaExtractSnapshotHelpAction")
        self.help_action.triggered.connect(lambda: show_help(self.iface.mainWindow()))
        self.iface.addPluginToVectorMenu("&" + PLUGIN_NAME, self.help_action)

    def unload(self):
        if self.task is not None:
            try:
                self.task.cancel()
            except RuntimeError:
                pass
        if self.dialog is not None:
            self.dialog.disconnect_project()
            self.dialog.close()
            self.dialog.deleteLater()
            self.dialog = None
        if self.action is not None:
            self.iface.removePluginVectorMenu("&" + PLUGIN_NAME, self.action)
            if getattr(self, "help_action", None) is not None:
                self.iface.removePluginVectorMenu("&" + PLUGIN_NAME, self.help_action)
                self.help_action.deleteLater()
                self.help_action = None
            close_help()
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
            self.action = None

    # -------------------------------------------------------------- dialog
    def show_dialog(self):
        if self.dialog is None:
            self.dialog = AreaExtractSnapshotDialog(self.iface, self.run_export)
        self.dialog.use_clip_layer(self.iface.activeLayer())
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def _warn(self, text):
        QMessageBox.warning(self.dialog, PLUGIN_NAME, text)

    # ----------------------------------------------------------- clip area
    def _build_clip_geometry(self, dlg):
        """Return (geometry, crs, description) or raise ValueError."""
        if dlg.rb_layer.isChecked():
            layer = dlg.clip_layer_combo.currentLayer()
            if layer is None:
                raise ValueError("Choose a polygon layer to clip with.")
            if dlg.cb_selected_only.isChecked() and layer.selectedFeatureCount() > 0:
                features = layer.getSelectedFeatures()
                description = "{} ({} selected features)".format(layer.name(), layer.selectedFeatureCount())
            else:
                features = layer.getFeatures()
                description = "{} (all features)".format(layer.name())
            geom = union_of_features(features)
            crs = layer.crs()
        else:
            settings = self.iface.mapCanvas().mapSettings()
            # visiblePolygon() also handles a rotated map canvas
            ring = [QgsPointXY(pt.x(), pt.y()) for pt in settings.visiblePolygon()]
            if ring and ring[0] != ring[-1]:
                ring.append(ring[0])  # visiblePolygon() is not closed
            geom = QgsGeometry.fromPolygonXY([ring])
            crs = settings.destinationCrs()
            description = "Map canvas extent"

        geom = make_valid(geom)
        if geom.isEmpty():
            raise ValueError("The clip area is empty.")

        buffer_m = dlg.buffer_spin.value()
        if buffer_m > 0:
            geom = make_valid(buffer_in_meters(geom, crs, buffer_m))
            description += ", buffer {:g} m".format(buffer_m)
        return geom, crs, description

    # -------------------------------------------------------------- export
    def run_export(self, dlg):
        if self.task is not None:
            self._warn("An export is already running.")
            return

        layers = dlg.checked_layers()
        if not layers:
            self._warn("Tick at least one layer to export.")
            return

        base_folder = dlg.folder_widget.filePath()
        if not base_folder or not os.path.isdir(base_folder):
            self._warn("Choose an existing output folder.")
            return
        if not os.access(base_folder, os.W_OK):
            self._warn("The output folder is not writable:\n{}".format(base_folder))
            return

        try:
            clip_geom, clip_crs, description = self._build_clip_geometry(dlg)
        except ValueError as e:
            self._warn(str(e))
            return

        now = datetime.now()
        try:
            out_dir = self._reserve_folder(base_folder, dlg.subfolder_name(now))
        except OSError as e:
            self._warn("Could not create the output folder in\n{}\n\n{}".format(base_folder, e))
            return
        sub = os.path.basename(out_dir)

        used = {"clip_boundary"} if dlg.cb_include_boundary.isChecked() else set()
        jobs = [
            LayerJob(lyr, unique_name(safe_name(lyr.name()), used), dlg.export_field_names(lyr))
            for lyr in layers
        ]

        params = {
            "jobs": jobs,
            "out_dir": out_dir,
            "gpkg_path": os.path.join(out_dir, sub + ".gpkg"),
            "single_gpkg": dlg.rb_single.isChecked(),
            "format_label": dlg.format_combo.currentText(),
            "clip_geom": clip_geom,
            "clip_crs": clip_crs,
            "clip_description": description,
            "buffer_m": dlg.buffer_spin.value(),
            "clip_features": dlg.cb_clip_features.isChecked(),
            "include_boundary": dlg.cb_include_boundary.isChecked(),
            "skip_empty": dlg.cb_skip_empty.isChecked(),
            "transform_context": QgsProject.instance().transformContext(),
            "timestamp": format_stamp(now),
            # used on the main thread when the task has finished
            "save_styles": dlg.cb_styles.isChecked(),
            "add_to_project": dlg.cb_add_to_project.isChecked(),
            "group_name": sub,
        }

        self.task = ExportTask("{}: {}".format(PLUGIN_NAME, sub), params, self._on_task_finished)
        dlg.set_running(True)
        QgsApplication.taskManager().addTask(self.task)
        self.iface.messageBar().pushMessage(
            PLUGIN_NAME,
            "Exporting {} layer(s) to {} …".format(len(jobs), out_dir),
            message_level("Info"),
            5,
        )

    @staticmethod
    def _reserve_folder(base_folder, name):
        """Atomically create a new, unused subfolder and mark it as incomplete.

        os.mkdir() fails if the folder exists, so two QGIS sessions writing to the
        same shared drive in the same minute can never get the same folder.
        """
        suffix = 1
        while True:
            folder_name = name if suffix == 1 else "{}_{}".format(name, suffix)
            out_dir = os.path.join(base_folder, folder_name)
            try:
                os.mkdir(out_dir)
            except FileExistsError:
                suffix += 1
                if suffix > 999:
                    raise OSError("No free folder name for '{}'".format(name))
                continue
            write_marker(out_dir, "Export started {} by {}.".format(
                format_stamp(datetime.now()), _user_name()))
            return out_dir

    # ----------------------------------------------------- after the task
    def _on_task_finished(self, task, success):
        self.task = None
        if self.dialog is not None:
            self.dialog.set_running(False)

        p = task.params
        out_dir = p["out_dir"]
        stamp = format_stamp(datetime.now())
        if task.exception:
            self._mark_incomplete(out_dir, "Export FAILED {} with an unexpected error:\n\n{}".format(
                stamp, task.exception))
            QMessageBox.critical(
                self.iface.mainWindow(), PLUGIN_NAME,
                "The export failed with an unexpected error. The folder is marked as incomplete:"
                "\n{}\n\n{}".format(out_dir, task.exception),
            )
            return
        if not success:
            self._mark_incomplete(out_dir, "Export CANCELLED {}.".format(stamp))
            self._push_with_folder_button(
                "Export cancelled – the folder is marked as incomplete: {}".format(out_dir),
                out_dir, message_level("Warning"), 0,
            )
            return

        project = QgsProject.instance()
        group = None
        if p["add_to_project"] and task.results:
            group = project.layerTreeRoot().insertGroup(0, p["group_name"])

        for res in task.results:
            if not (p["save_styles"] or group is not None):
                break
            out_layer = QgsVectorLayer(res["uri"], res["display_name"], "ogr")
            if not out_layer.isValid():
                task.errors.append("Could not open {} after export".format(res["uri"]))
                continue
            src = project.mapLayer(res["source_layer_id"]) if res["source_layer_id"] else None
            if src is not None:
                err = _copy_style(src, out_layer)
                if err:
                    task.errors.append("{}: style not copied ({})".format(res["display_name"], err))
                if p["save_styles"]:
                    err = self._save_style(out_layer, res)
                    if err:
                        task.errors.append("{}: style not saved ({})".format(res["display_name"], err))
            if group is not None:
                project.addMapLayer(out_layer, False)
                node = group.addLayer(out_layer)
                if node is not None:
                    node.setExpanded(False)  # don't show every symbology category

        # Only now is everything written: report first, then remove the marker –
        # unless features are known to be missing (server errors).
        info_ok = task.write_info_file()
        if task.incomplete:
            self._mark_incomplete(out_dir, "Export finished {} but data is MISSING because of server errors:\n\n{}"
                                  "\n\nSee export_info.txt. Run the export again.".format(
                                      format_stamp(datetime.now()), "\n".join(task.incomplete)))
        elif info_ok and not remove_marker(out_dir):
            task.errors.append("Could not remove {} – the export is complete".format("INCOMPLETE_EXPORT.txt"))
        self._report(task)

    def _mark_incomplete(self, out_dir, reason):
        try:
            write_marker(out_dir, reason)
        except OSError as e:
            QgsApplication.messageLog().logMessage(
                "Could not update the incomplete-export marker in {}: {}".format(out_dir, e),
                PLUGIN_NAME, message_level("Warning"))

    def _push_with_folder_button(self, text, out_dir, level, duration):
        bar = self.iface.messageBar()
        widget = bar.createMessage(PLUGIN_NAME, text)
        button = QPushButton("Open folder")
        button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(out_dir)))
        widget.layout().addWidget(button)
        bar.pushWidget(widget, level, duration)

    @staticmethod
    def _save_style(layer, res):
        """Store the style inside the GeoPackage, or as a .qml sidecar for other formats."""
        if res["driver"] == "GPKG":
            name = res["layer_name"]
            try:
                if hasattr(layer, "saveStyleToDatabaseV2"):
                    # QGIS >= 3.40: returns (SaveStyleResults, message)
                    result = layer.saveStyleToDatabaseV2(
                        name, "Copied by Area Extract Snapshot", True, "", style_categories())
                    return (result[-1] if isinstance(result, tuple) else "") or ""
                return layer.saveStyleToDatabase(name, "Copied by Area Extract Snapshot", True, "") or ""
            except Exception as e:  # noqa: BLE001
                return str(e)
        qml = os.path.splitext(res["path"])[0] + ".qml"
        result = layer.saveNamedStyle(qml, style_categories())
        ok = result[1] if isinstance(result, tuple) else True
        return "" if ok else str(result[0])

    def _report(self, task):
        p = task.params
        n_layers = len([r for r in task.results if r["source_layer_id"]])
        n_feats = sum(r["count"] for r in task.results if r["source_layer_id"])
        text = "{} layer(s), {} feature(s) saved in {}".format(n_layers, n_feats, p["out_dir"])
        if task.skipped:
            text += " – {} layer(s) without features in the clip area not saved".format(len(task.skipped))
        level = message_level("Success")
        if task.incomplete:
            text = "INCOMPLETE export – {} layer(s) are missing features because of server errors. {}".format(
                len(task.incomplete), text)
            level = message_level("Critical")
            for err in task.errors:
                QgsApplication.messageLog().logMessage(err, PLUGIN_NAME, message_level("Warning"))
        elif task.errors:
            text += " – with {} warning(s), see export_info.txt / log".format(len(task.errors))
            level = message_level("Warning")
            for err in task.errors:
                QgsApplication.messageLog().logMessage(err, PLUGIN_NAME, message_level("Warning"))

        self._push_with_folder_button(text, p["out_dir"], level, 0 if (task.errors or task.incomplete) else 15)


# Only these parts of a layer style are copied. Everything else (forms, field
# configuration, actions, joins, layer flags such as "Layer required by the
# project", variables, diagrams …) is left at QGIS defaults on the copy.
STYLE_CATEGORY_NAMES = ("Symbology", "Labeling", "Rendering", "MapTips")


def style_categories():
    categories = None
    for name in STYLE_CATEGORY_NAMES:
        try:
            value = enum_value(QgsMapLayer, "StyleCategory", name)
        except AttributeError:  # category not available in this QGIS version
            continue
        categories = value if categories is None else categories | value
    return categories


def _copy_style(src, dest):
    """Copy only the chosen style categories from ``src`` to ``dest``. Returns an error text."""
    categories = style_categories()
    doc = QDomDocument("qgis")
    err = src.exportNamedStyle(doc, QgsReadWriteContext(), categories)
    if err:
        return err
    result = dest.importNamedStyle(doc, categories)
    ok, msg = (result[0], result[1]) if isinstance(result, tuple) else (bool(result), "")
    if not ok:
        return msg or "import failed"
    dest.triggerRepaint()
    return ""


def _user_name():
    import getpass
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001
        return "unknown user"

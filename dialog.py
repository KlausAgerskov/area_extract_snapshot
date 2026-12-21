# -*- coding: utf-8 -*-
"""Main dialog. Built in code (no .ui file) so it behaves the same on Qt5 and Qt6."""

import json
import os
from datetime import datetime

from qgis.core import QgsProject, QgsSettings, QgsVectorLayer
from qgis.gui import QgsDoubleSpinBox, QgsFileWidget, QgsMapLayerComboBox
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .clip_tools import format_stamp, safe_name
from .compat import enum_value, field_origin_is, is_polygon_layer, polygon_layer_filter
from .export_task import FORMATS
from .help import show_help

SETTINGS_PREFIX = "AreaExtractSnapshot/"
# Stored on each layer and therefore saved in the .qgz project file
EXCLUDED_FIELDS_PROPERTY = "area_extract_snapshot/excluded_fields"
# Names used before the plugin was renamed (read once, then migrated)
OLD_SETTINGS_PREFIX = "LocalClipExport/"
OLD_EXCLUDED_FIELDS_PROPERTY = "local_clip_export/excluded_fields"


def migrate_old_settings():
    """Copy settings saved under the plugin's former name 'Local Clip Export'."""
    s = QgsSettings()
    for key in s.allKeys():
        if key.startswith(OLD_SETTINGS_PREFIX):
            new_key = SETTINGS_PREFIX + key[len(OLD_SETTINGS_PREFIX):]
            if not s.contains(new_key):
                s.setValue(new_key, s.value(key))
            s.remove(key)

CHECKED = Qt.CheckState.Checked
UNCHECKED = Qt.CheckState.Unchecked
USER_ROLE = Qt.ItemDataRole.UserRole


class AreaExtractSnapshotDialog(QDialog):
    """Collects all user choices. The plugin class does the actual work."""

    def __init__(self, iface, run_callback, parent=None):
        super().__init__(parent or iface.mainWindow())
        self.iface = iface
        self.run_callback = run_callback
        self._clip_layer = None
        self._name_edited = False

        self.setWindowTitle("Area Extract Snapshot")
        self.setMinimumWidth(720)
        self._build_ui()
        migrate_old_settings()
        self._load_settings()
        self._connect()
        self._on_clip_layer_changed(self.clip_layer_combo.currentLayer())
        self._update_mode_widgets()

    # ================================================================== UI
    def _build_ui(self):
        main = QVBoxLayout(self)

        # ---- Clip area
        clip_box = QGroupBox("Clip area")
        clip_layout = QVBoxLayout(clip_box)

        self.rb_layer = QRadioButton("Polygon layer")
        self.rb_extent = QRadioButton("Current map canvas extent")
        self.clip_mode_group = QButtonGroup(self)
        self.clip_mode_group.addButton(self.rb_layer)
        self.clip_mode_group.addButton(self.rb_extent)
        self.rb_layer.setChecked(True)

        self.clip_layer_combo = QgsMapLayerComboBox()
        self.clip_layer_combo.setFilters(polygon_layer_filter())
        self.cb_selected_only = QCheckBox("Selected features only")
        self.lbl_selection = QLabel()
        self.lbl_selection.setStyleSheet("color: gray;")

        layer_row = QHBoxLayout()
        layer_row.addWidget(self.rb_layer)
        layer_row.addWidget(self.clip_layer_combo, 1)
        clip_layout.addLayout(layer_row)
        sel_row = QHBoxLayout()
        sel_row.addSpacing(24)
        sel_row.addWidget(self.cb_selected_only)
        sel_row.addWidget(self.lbl_selection, 1)
        clip_layout.addLayout(sel_row)
        clip_layout.addWidget(self.rb_extent)

        buf_row = QHBoxLayout()
        buf_row.addWidget(QLabel("Buffer around clip area"))
        self.buffer_spin = QgsDoubleSpinBox()
        self.buffer_spin.setRange(0, 1000000)
        self.buffer_spin.setDecimals(1)
        self.buffer_spin.setSingleStep(10)
        self.buffer_spin.setSuffix(" m")
        self.buffer_spin.setClearValue(0)
        self.buffer_spin.setShowClearButton(True)
        buf_row.addWidget(self.buffer_spin)
        buf_row.addStretch(1)
        clip_layout.addLayout(buf_row)

        main.addWidget(clip_box)

        # ---- Layers
        layers_box = QGroupBox("Layers to export")
        layers_layout = QVBoxLayout(layers_box)
        self.layer_filter = QLineEdit()
        self.layer_filter.setPlaceholderText("Filter layers…")
        self.layer_filter.setClearButtonEnabled(True)
        layers_layout.addWidget(self.layer_filter)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.layer_list = QListWidget()
        self.layer_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.layer_list.setMinimumHeight(200)
        left_layout.addWidget(self.layer_list)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self.lbl_fields = QLabel("Fields – click a layer")
        self.lbl_fields.setWordWrap(True)
        right_layout.addWidget(self.lbl_fields)
        self.field_list = QListWidget()
        self.field_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        right_layout.addWidget(self.field_list)
        self.lbl_field_note = QLabel("Unticked fields are remembered. New fields in the source are exported.")
        self.lbl_field_note.setWordWrap(True)
        self.lbl_field_note.setStyleSheet("color: gray;")
        right_layout.addWidget(self.lbl_field_note)
        field_btn_row = QHBoxLayout()
        self.btn_fields_all = QPushButton("All fields")
        self.btn_fields_none = QPushButton("No fields")
        field_btn_row.addWidget(self.btn_fields_all)
        field_btn_row.addWidget(self.btn_fields_none)
        field_btn_row.addStretch(1)
        right_layout.addLayout(field_btn_row)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layers_layout.addWidget(splitter)

        self.cb_exclude_hidden = QCheckBox("Never export fields that are hidden in the attribute form")
        self.cb_exclude_hidden.setToolTip(
            "Fields with the 'Hidden' widget type are left out of every layer.\n"
            "Field choices per layer are saved in the QGIS project.")

        btn_row = QHBoxLayout()
        self.btn_all = QPushButton("Select all")
        self.btn_none = QPushButton("Select none")
        self.btn_visible = QPushButton("Visible layers")
        self.lbl_count = QLabel()
        for b in (self.btn_all, self.btn_none, self.btn_visible):
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        btn_row.addWidget(self.lbl_count)
        layers_layout.addLayout(btn_row)

        self.cb_clip_features = QCheckBox("Clip features at the boundary (otherwise keep whole intersecting features)")
        self.cb_clip_features.setChecked(True)
        self.cb_include_boundary = QCheckBox("Include the clip area as a layer (clip_boundary)")
        self.cb_include_boundary.setChecked(True)
        layers_layout.addWidget(self.cb_exclude_hidden)
        layers_layout.addWidget(self.cb_clip_features)
        layers_layout.addWidget(self.cb_include_boundary)
        self.cb_skip_empty = QCheckBox("Skip layers with no features in the clip area")
        self.cb_skip_empty.setChecked(True)
        layers_layout.addWidget(self.cb_skip_empty)
        main.addWidget(layers_box)

        # ---- Output
        out_box = QGroupBox("Output")
        form = QFormLayout(out_box)

        self.folder_widget = QgsFileWidget()
        self.folder_widget.setStorageMode(enum_value(QgsFileWidget, "StorageMode", "GetDirectory"))
        self.folder_widget.setDialogTitle("Select output folder")
        form.addRow("Folder", self.folder_widget)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("e.g. project area name")
        form.addRow("Name", self.name_edit)

        self.lbl_preview = QLabel()
        self.lbl_preview.setStyleSheet("color: gray;")
        self.lbl_preview.setWordWrap(True)
        self.lbl_preview.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("Subfolder", self.lbl_preview)

        self.rb_single = QRadioButton("One GeoPackage with all layers")
        self.rb_separate = QRadioButton("Separate file per layer")
        self.out_mode_group = QButtonGroup(self)
        self.out_mode_group.addButton(self.rb_single)
        self.out_mode_group.addButton(self.rb_separate)
        self.rb_single.setChecked(True)
        self.format_combo = QComboBox()
        self.format_combo.addItems(list(FORMATS.keys()))
        sep_row = QHBoxLayout()
        sep_row.addWidget(self.rb_separate)
        sep_row.addWidget(self.format_combo, 1)
        mode_col = QVBoxLayout()
        mode_col.addWidget(self.rb_single)
        mode_col.addLayout(sep_row)
        form.addRow("Format", mode_col)

        self.cb_styles = QCheckBox("Save layer styles with the data")
        self.cb_styles.setChecked(True)
        self.cb_add_to_project = QCheckBox("Add exported layers to the project")
        self.cb_add_to_project.setChecked(False)
        form.addRow("", self.cb_styles)
        form.addRow("", self.cb_add_to_project)
        main.addWidget(out_box)

        # ---- Buttons
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Help | QDialogButtonBox.StandardButton.Close)
        self.btn_run = self.button_box.addButton("Export", QDialogButtonBox.ButtonRole.AcceptRole)
        main.addWidget(self.button_box)

    def _connect(self):
        self.rb_layer.toggled.connect(self._update_mode_widgets)
        self.rb_single.toggled.connect(self._update_mode_widgets)
        self.clip_layer_combo.layerChanged.connect(self._on_clip_layer_changed)
        self.layer_filter.textChanged.connect(self._apply_filter)
        self.layer_list.itemChanged.connect(self._update_count)
        self.btn_all.clicked.connect(lambda: self._set_all_checked(True))
        self.btn_none.clicked.connect(lambda: self._set_all_checked(False))
        self.btn_visible.clicked.connect(self._check_visible)
        self.layer_list.currentItemChanged.connect(self._show_fields)
        self.field_list.itemChanged.connect(self._on_field_toggled)
        self.btn_fields_all.clicked.connect(lambda: self._set_all_fields(True))
        self.btn_fields_none.clicked.connect(lambda: self._set_all_fields(False))
        self.cb_exclude_hidden.toggled.connect(self._on_exclude_hidden_toggled)
        self.name_edit.textEdited.connect(self._on_name_edited)
        self.name_edit.textChanged.connect(self._update_preview)
        self.folder_widget.fileChanged.connect(self._update_preview)
        self.button_box.rejected.connect(self.close)
        self.button_box.helpRequested.connect(lambda: show_help(self))
        self.btn_run.clicked.connect(self._on_run)

        project = QgsProject.instance()
        project.layersAdded.connect(self.refresh_layers)
        project.layersRemoved.connect(self.refresh_layers)

    def disconnect_project(self):
        project = QgsProject.instance()
        for sig in (project.layersAdded, project.layersRemoved):
            try:
                sig.disconnect(self.refresh_layers)
            except (TypeError, RuntimeError):
                pass
        self._watch_selection(None)

    # ============================================================ settings
    def _load_settings(self):
        s = QgsSettings()
        self.folder_widget.setFilePath(s.value(SETTINGS_PREFIX + "folder", os.path.expanduser("~")))
        self.buffer_spin.setValue(float(s.value(SETTINGS_PREFIX + "buffer", 0.0)))
        single = s.value(SETTINGS_PREFIX + "single_gpkg", True, type=bool)
        (self.rb_single if single else self.rb_separate).setChecked(True)
        idx = self.format_combo.findText(s.value(SETTINGS_PREFIX + "format", ""))
        if idx >= 0:
            self.format_combo.setCurrentIndex(idx)
        self.cb_exclude_hidden.setChecked(s.value(SETTINGS_PREFIX + "exclude_hidden", False, type=bool))
        self.cb_clip_features.setChecked(s.value(SETTINGS_PREFIX + "clip_features", True, type=bool))
        self.cb_include_boundary.setChecked(s.value(SETTINGS_PREFIX + "include_boundary", True, type=bool))
        self.cb_skip_empty.setChecked(s.value(SETTINGS_PREFIX + "skip_empty", True, type=bool))
        self.cb_styles.setChecked(s.value(SETTINGS_PREFIX + "styles", True, type=bool))
        self.cb_add_to_project.setChecked(s.value(SETTINGS_PREFIX + "add_to_project", False, type=bool))

    def _save_settings(self):
        s = QgsSettings()
        s.setValue(SETTINGS_PREFIX + "folder", self.folder_widget.filePath())
        s.setValue(SETTINGS_PREFIX + "buffer", self.buffer_spin.value())
        s.setValue(SETTINGS_PREFIX + "single_gpkg", self.rb_single.isChecked())
        s.setValue(SETTINGS_PREFIX + "format", self.format_combo.currentText())
        s.setValue(SETTINGS_PREFIX + "exclude_hidden", self.cb_exclude_hidden.isChecked())
        s.setValue(SETTINGS_PREFIX + "clip_features", self.cb_clip_features.isChecked())
        s.setValue(SETTINGS_PREFIX + "include_boundary", self.cb_include_boundary.isChecked())
        s.setValue(SETTINGS_PREFIX + "skip_empty", self.cb_skip_empty.isChecked())
        s.setValue(SETTINGS_PREFIX + "styles", self.cb_styles.isChecked())
        s.setValue(SETTINGS_PREFIX + "add_to_project", self.cb_add_to_project.isChecked())

    # ======================================================== clip widgets
    def _update_mode_widgets(self, *_):
        layer_mode = self.rb_layer.isChecked()
        self.clip_layer_combo.setEnabled(layer_mode)
        self._update_selection_widgets()
        self.format_combo.setEnabled(self.rb_separate.isChecked())
        self._suggest_name()

    def use_clip_layer(self, layer):
        """Use ``layer`` (normally the active layer) as clip layer if it is a polygon layer."""
        if not is_polygon_layer(layer):
            return
        self.clip_layer_combo.setLayer(layer)
        self.rb_layer.setChecked(True)

    def _watch_selection(self, layer):
        if self._clip_layer is not None:
            try:
                self._clip_layer.selectionChanged.disconnect(self._update_selection_widgets)
            except (TypeError, RuntimeError):
                pass
        self._clip_layer = layer
        if layer is not None:
            layer.selectionChanged.connect(self._update_selection_widgets)

    def _on_clip_layer_changed(self, layer):
        self._watch_selection(layer if isinstance(layer, QgsVectorLayer) else None)
        self._update_selection_widgets(auto_check=True)
        self._suggest_name()

    def _update_selection_widgets(self, *args, auto_check=True):
        layer = self._clip_layer
        layer_mode = self.rb_layer.isChecked()
        n_sel = layer.selectedFeatureCount() if layer is not None else 0
        n_all = layer.featureCount() if layer is not None else 0
        self.cb_selected_only.setEnabled(layer_mode and n_sel > 0)
        if auto_check:
            # A selection on the clip layer is used automatically
            self.cb_selected_only.setChecked(n_sel > 0)
        if layer is None:
            self.lbl_selection.setText("")
        elif n_sel:
            self.lbl_selection.setText("{} of {} features selected".format(n_sel, n_all))
        else:
            self.lbl_selection.setText("no selection – all {} features are used".format(n_all))
        self.lbl_selection.setEnabled(layer_mode)
        self._suggest_name()

    # ========================================================= layer list
    def refresh_layers(self, *_):
        """(Re)populate the layer list in layer tree order, keeping check states."""
        previously = {}
        for i in range(self.layer_list.count()):
            item = self.layer_list.item(i)
            previously[item.data(USER_ROLE)] = item.checkState()
        current = self.layer_list.currentItem()
        current_id = current.data(USER_ROLE) if current is not None else None

        self.layer_list.blockSignals(True)
        self.layer_list.clear()
        root = QgsProject.instance().layerTreeRoot()
        for node in root.findLayers():
            layer = node.layer()
            if not isinstance(layer, QgsVectorLayer) or not layer.isSpatial():
                continue
            item = QListWidgetItem()
            item.setData(USER_ROLE, layer.id())
            self._update_layer_item_text(item, layer)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(previously.get(layer.id(), UNCHECKED))
            item.setToolTip(layer.publicSource())
            icon = self._layer_icon(layer)
            if icon is not None:
                item.setIcon(icon)
            self.layer_list.addItem(item)
            if layer.id() == current_id:
                self.layer_list.setCurrentItem(item)
        self.layer_list.blockSignals(False)
        self._apply_filter(self.layer_filter.text())
        self._update_count()
        self._show_fields(self.layer_list.currentItem())

    @staticmethod
    def _layer_icon(layer):
        try:
            from qgis.core import QgsIconUtils
            return QgsIconUtils.iconForLayer(layer)
        except Exception:
            return None

    def _apply_filter(self, text):
        text = (text or "").lower()
        for i in range(self.layer_list.count()):
            item = self.layer_list.item(i)
            item.setHidden(bool(text) and text not in item.text().lower())

    def _set_all_checked(self, checked):
        self.layer_list.blockSignals(True)
        for i in range(self.layer_list.count()):
            item = self.layer_list.item(i)
            if not item.isHidden():
                item.setCheckState(CHECKED if checked else UNCHECKED)
        self.layer_list.blockSignals(False)
        self._update_count()

    def _check_visible(self):
        root = QgsProject.instance().layerTreeRoot()
        self.layer_list.blockSignals(True)
        for i in range(self.layer_list.count()):
            item = self.layer_list.item(i)
            node = root.findLayer(item.data(USER_ROLE))
            visible = node is not None and node.isVisible()
            item.setCheckState(CHECKED if visible else UNCHECKED)
        self.layer_list.blockSignals(False)
        self._update_count()

    def _update_count(self, *_):
        n = len(self.checked_layers())
        self.lbl_count.setText("{} of {} selected".format(n, self.layer_list.count()))

    def checked_layers(self):
        project = QgsProject.instance()
        layers = []
        for i in range(self.layer_list.count()):
            item = self.layer_list.item(i)
            if item.checkState() == CHECKED:
                layer = project.mapLayer(item.data(USER_ROLE))
                if layer is not None:
                    layers.append(layer)
        return layers

    # ============================================================== fields
    @staticmethod
    def _stored_excluded(layer):
        raw = layer.customProperty(EXCLUDED_FIELDS_PROPERTY, "")
        if not raw:  # saved by the plugin under its former name
            raw = layer.customProperty(OLD_EXCLUDED_FIELDS_PROPERTY, "")
        try:
            names = json.loads(raw) if raw else []
            return set(n for n in names if isinstance(n, str))
        except (TypeError, ValueError):
            return set()

    @staticmethod
    def _store_excluded(layer, names):
        layer.removeCustomProperty(OLD_EXCLUDED_FIELDS_PROPERTY)
        if names:
            layer.setCustomProperty(EXCLUDED_FIELDS_PROPERTY, json.dumps(sorted(names)))
        else:
            layer.removeCustomProperty(EXCLUDED_FIELDS_PROPERTY)

    @staticmethod
    def _is_hidden(layer, index):
        try:
            return layer.editorWidgetSetup(index).type() == "Hidden"
        except Exception:  # noqa: BLE001
            return False

    def export_field_names(self, layer):
        """Names of the fields of ``layer`` that will be exported."""
        excluded = self._stored_excluded(layer)
        hide = self.cb_exclude_hidden.isChecked()
        fields = layer.fields()
        return [
            fields.at(i).name() for i in range(fields.count())
            if fields.at(i).name() not in excluded and not (hide and self._is_hidden(layer, i))
        ]

    def _update_layer_item_text(self, item, layer):
        n_all = layer.fields().count()
        n_out = len(self.export_field_names(layer))
        text = layer.name()
        if n_out < n_all:
            text += "   ({} of {} fields)".format(n_out, n_all)
        item.setText(text)

    def _current_layer(self):
        item = self.layer_list.currentItem()
        if item is None:
            return None, None
        return item, QgsProject.instance().mapLayer(item.data(USER_ROLE))

    def _show_fields(self, item, *_):
        self.field_list.blockSignals(True)
        self.field_list.clear()
        layer = QgsProject.instance().mapLayer(item.data(USER_ROLE)) if item is not None else None
        if layer is None:
            self.lbl_fields.setText("Fields – click a layer")
            self.field_list.blockSignals(False)
            return
        self.lbl_fields.setText("Fields exported from <b>{}</b>".format(layer.name()))
        excluded = self._stored_excluded(layer)
        hide = self.cb_exclude_hidden.isChecked()
        fields = layer.fields()
        for i in range(fields.count()):
            field = fields.at(i)
            notes = []
            hidden = self._is_hidden(layer, i)
            if hidden:
                notes.append("hidden in form")
            if field_origin_is(fields, i, "Join"):
                notes.append("joined")
            elif field_origin_is(fields, i, "Expression"):
                notes.append("virtual")
            label = field.name()
            if field.alias():
                label += " ({})".format(field.alias())
            if notes:
                label += "  – " + ", ".join(notes)
            fitem = QListWidgetItem(label)
            fitem.setData(USER_ROLE, field.name())
            flags = fitem.flags() | Qt.ItemFlag.ItemIsUserCheckable
            if hide and hidden:
                flags &= ~Qt.ItemFlag.ItemIsEnabled
                fitem.setToolTip("Excluded: hidden in the attribute form")
            fitem.setFlags(flags)
            included = field.name() not in excluded and not (hide and hidden)
            fitem.setCheckState(CHECKED if included else UNCHECKED)
            self.field_list.addItem(fitem)
        self.field_list.blockSignals(False)

    def _on_field_toggled(self, fitem):
        item, layer = self._current_layer()
        if layer is None:
            return
        if not (fitem.flags() & Qt.ItemFlag.ItemIsEnabled):
            return
        excluded = self._stored_excluded(layer)
        name = fitem.data(USER_ROLE)
        if fitem.checkState() == CHECKED:
            excluded.discard(name)
        else:
            excluded.add(name)
        self._store_excluded(layer, excluded)
        self._update_layer_item_text(item, layer)

    def _set_all_fields(self, checked):
        item, layer = self._current_layer()
        if layer is None:
            return
        excluded = set()
        if not checked:
            excluded = {f.name() for f in layer.fields()}
        self._store_excluded(layer, excluded)
        self._update_layer_item_text(item, layer)
        self._show_fields(item)

    def _on_exclude_hidden_toggled(self, *_):
        project = QgsProject.instance()
        for i in range(self.layer_list.count()):
            item = self.layer_list.item(i)
            layer = project.mapLayer(item.data(USER_ROLE))
            if layer is not None:
                self._update_layer_item_text(item, layer)
        self._show_fields(self.layer_list.currentItem())

    # ============================================================== naming
    def _on_name_edited(self, text):
        self._name_edited = bool(text.strip())

    def _suggest_name(self):
        """Fill in a sensible name until the user types their own."""
        if self._name_edited:
            return
        if self.rb_layer.isChecked() and self._clip_layer is not None:
            name = self._clip_layer.name()
            if self.cb_selected_only.isChecked() and self._clip_layer.selectedFeatureCount() == 1:
                name = self._single_feature_label(self._clip_layer) or name
        else:
            name = QgsProject.instance().baseName() or "map_extent"
        self.name_edit.setText(safe_name(name, "extract"))

    @staticmethod
    def _single_feature_label(layer):
        """Display-expression value of a single selected feature (if any)."""
        try:
            from qgis.core import QgsExpression, QgsExpressionContext, QgsExpressionContextUtils
            feat = next(layer.getSelectedFeatures())
            expr = QgsExpression(layer.displayExpression())
            ctx = QgsExpressionContext()
            ctx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
            ctx.setFeature(feat)
            value = expr.evaluate(ctx)
            return str(value) if value not in (None, "") else None
        except Exception:
            return None

    def subfolder_name(self, when=None):
        when = when or datetime.now()
        return "{}_{}".format(safe_name(self.name_edit.text(), "extract"), format_stamp(when, for_folder=True))

    def _update_preview(self, *_):
        folder = self.folder_widget.filePath() or "…"
        self.lbl_preview.setText(os.path.join(folder, self.subfolder_name()))

    # ================================================================= run
    def _on_run(self):
        self._save_settings()
        self.run_callback(self)

    def set_running(self, running):
        self.btn_run.setEnabled(not running)
        self.btn_run.setText("Exporting…" if running else "Export")

    def showEvent(self, event):  # noqa: N802
        self.refresh_layers()
        self._update_selection_widgets(auto_check=True)
        self._suggest_name()
        self._update_preview()
        super().showEvent(event)

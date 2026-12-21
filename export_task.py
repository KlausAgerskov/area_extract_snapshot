# -*- coding: utf-8 -*-
"""Background task that clips the selected layers and writes them to disk.

All layer access in ``run()`` goes through ``QgsVectorLayerFeatureSource``
objects created on the main thread, which is the thread-safe way of reading
layer data from a QgsTask.
"""

import os
import time
import traceback
from datetime import datetime
from urllib.parse import unquote

from qgis.core import (
    QgsApplication,
    QgsDataSourceUri,
    QgsCoordinateTransform,
    QgsCsException,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsTask,
    QgsVectorFileWriter,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import Qt

from .clip_tools import conform_geometry, extract_geometry_type, format_stamp
from .compat import enum_value, field_type, is_integer_field

FORMATS = {
    # label: (OGR driver, extension)
    "GeoPackage (.gpkg)": ("GPKG", "gpkg"),
    "ESRI Shapefile (.shp)": ("ESRI Shapefile", "shp"),
    "FlatGeobuf (.fgb)": ("FlatGeobuf", "fgb"),
    "GeoJSON (.geojson)": ("GeoJSON", "geojson"),
}

CHECK_CANCEL_EVERY = 200
# A layer read from a web service is read again (up to this many times in total)
# if network errors were logged for it – the provider then silently drops features.
MAX_ATTEMPTS = 3
RETRY_PAUSE_S = 3


def _normalise_url(url):
    return unquote(url or "").split("?")[0].rstrip("/").lower()


def service_url(layer):
    """Base URL of a web-service layer (ArcGIS REST, WFS, OGC API …) or None."""
    try:
        url = QgsDataSourceUri(layer.source()).param("url")
    except Exception:  # noqa: BLE001
        url = ""
    url = _normalise_url(url)
    return url or None


def _writer_no_error():
    return enum_value(QgsVectorFileWriter, "WriterError", "NoError")


def _action(member):
    return enum_value(QgsVectorFileWriter, "ActionOnExistingFile", member)


def _point_geometry_type():
    # QgsWkbTypes.PointGeometry (3.x) / Qgis.GeometryType.Point (3.30+ / 4.x)
    from qgis.core import Qgis
    geom_type = getattr(Qgis, "GeometryType", None)
    if geom_type is not None and hasattr(geom_type, "Point"):
        return geom_type.Point
    return QgsWkbTypes.PointGeometry



class LayerJob:
    """Everything the task needs to know about one layer (captured on the main thread)."""

    def __init__(self, layer, out_name, field_names=None):
        """``field_names``: names of the fields to export (None = all fields)."""
        from qgis.core import QgsVectorLayerFeatureSource

        self.layer_id = layer.id()
        self.layer_name = layer.name()
        self.out_name = out_name
        self.source = QgsVectorLayerFeatureSource(layer)
        all_fields = layer.fields()
        wanted = None if field_names is None else set(field_names)
        self.attr_indexes = [
            i for i in range(all_fields.count())
            if wanted is None or all_fields.at(i).name() in wanted
        ]
        self.fields = QgsFields()
        for i in self.attr_indexes:
            self.fields.append(QgsField(all_fields.at(i)))
        self.excluded_fields = [
            all_fields.at(i).name() for i in range(all_fields.count()) if i not in self.attr_indexes
        ]
        self.url = service_url(layer)
        self.wkb_type = layer.wkbType()
        self.crs = layer.crs()
        self.feature_count = max(layer.featureCount(), 0)
        # Is a field called 'fid' the provider's primary key (e.g. a GeoPackage source)?
        fid_idx = all_fields.lookupField("fid")
        try:
            pk = list(layer.dataProvider().pkAttributeIndexes())
        except Exception:
            pk = []
        self.fid_is_pk = fid_idx >= 0 and fid_idx in pk


class ExportTask(QgsTask):
    """Clip + write a list of LayerJob objects."""

    def __init__(self, description, params, on_finished):
        super().__init__(description, enum_value(QgsTask, "Flag", "CanCancel"))
        self.params = params
        self.on_finished = on_finished
        self.results = []   # dicts: path, layer_name, uri, source_layer_id, display_name, count, driver
        self.errors = []    # strings
        self.skipped = []   # names of layers without features in the clip area
        self.incomplete = []  # reasons why the data is known to be incomplete
        self.retries = []     # informational: layers that needed another attempt
        # Network errors logged by QGIS while a layer is read. DirectConnection makes the
        # slot run in whichever thread logs the message; it only appends to a list.
        self._net_errors = []
        self._watch_url = None
        self._log = QgsApplication.messageLog()
        self._log.messageReceived.connect(self._on_log_message, Qt.ConnectionType.DirectConnection)
        self.exception = None
        self._gpkg_created = False  # set only once the shared GeoPackage really exists

    # ------------------------------------------------------------------ run
    def run(self):
        try:
            return self._run()
        except Exception:  # never let exceptions escape a QgsTask
            self.exception = traceback.format_exc()
            return False

    def _run(self):
        p = self.params
        # The folder is reserved (created) by the plugin before the task starts,
        # together with the INCOMPLETE_EXPORT.txt marker.
        os.makedirs(p["out_dir"], exist_ok=True)
        jobs = p["jobs"]
        total = len(jobs) + (1 if p["include_boundary"] else 0)
        step = 0

        if p["include_boundary"]:
            self._write_boundary()
            step += 1
            self.setProgress(100.0 * step / total)

        for job in jobs:
            if self.isCanceled():
                return False
            self._export_layer_with_retry(job, step, total)
            step += 1
            self.setProgress(100.0 * step / total)

        # export_info.txt and removal of the marker happen on the main thread,
        # after layer styles have been saved (see plugin.py).
        return not self.isCanceled()

    def _data_loss(self, reason):
        """Record an error that means data is missing: the export is INCOMPLETE."""
        self.errors.append(reason)
        self.incomplete.append(reason)

    # ------------------------------------------------ network error handling
    def _on_log_message(self, message, tag="", level=None):
        url = self._watch_url
        if url and url in unquote(message or "").lower():
            self._net_errors.append(message)

    def _disconnect_log(self):
        try:
            self._log.messageReceived.disconnect(self._on_log_message)
        except (TypeError, RuntimeError):
            pass

    def _export_layer_with_retry(self, job, step, total):
        if not job.url:
            self._export_layer(job, step, total)
            return
        self._watch_url = job.url
        try:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                mark = len(self._net_errors)
                n_results, n_skipped, n_errors = len(self.results), len(self.skipped), len(self.errors)
                n_incomplete = len(self.incomplete)
                self._export_layer(job, step, total)
                failed_requests = len(self._net_errors) - mark
                if failed_requests == 0 or self.isCanceled():
                    if attempt > 1:
                        self.retries.append("{}: complete after {} attempts".format(job.layer_name, attempt))
                    return
                if attempt < MAX_ATTEMPTS:
                    # Undo this attempt's bookkeeping; the file is overwritten next time.
                    del self.results[n_results:]
                    del self.skipped[n_skipped:]
                    del self.errors[n_errors:]
                    del self.incomplete[n_incomplete:]
                    for _ in range(RETRY_PAUSE_S * 10 * attempt):
                        if self.isCanceled():
                            return
                        time.sleep(0.1)
                else:
                    reason = ("{}: {} request(s) to the server failed in the last of {} attempts – "
                              "features are MISSING from this layer".format(job.layer_name, failed_requests, MAX_ATTEMPTS))
                    self._data_loss(reason)
        finally:
            self._watch_url = None

    # ------------------------------------------------------- path handling
    def _target(self, out_name):
        """Return (path, driver, layer_name, action)."""
        p = self.params
        if p["single_gpkg"]:
            action = _action("CreateOrOverwriteLayer") if self._gpkg_created else _action("CreateOrOverwriteFile")
            return p["gpkg_path"], "GPKG", out_name, action
        driver, ext = FORMATS[p["format_label"]]
        path = os.path.join(p["out_dir"], "{}.{}".format(out_name, ext))
        return path, driver, out_name, _action("CreateOrOverwriteFile")

    def _create_writer(self, path, driver, layer_name, action, fields, wkb_type, crs):
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = driver
        opts.layerName = layer_name
        opts.fileEncoding = "UTF-8"
        opts.actionOnExistingFile = action
        writer = QgsVectorFileWriter.create(
            path, fields, wkb_type, crs, self.params["transform_context"], opts
        )
        if writer.hasError() != _writer_no_error():
            msg = writer.errorMessage()
            del writer
            raise RuntimeError(msg)
        if self.params["single_gpkg"]:
            self._gpkg_created = True
        return writer

    @staticmethod
    def _plain_field(field):
        """Copy of ``field`` without QGIS field configuration (alias, default value,
        constraints). Only name, type, length and precision are written – the
        writer would otherwise store e.g. aliases in the GeoPackage schema."""
        out = QgsField(field.name(), field.type(), field.typeName(), field.length(), field.precision())
        try:
            out.setSubType(field.subType())
        except AttributeError:
            pass
        return out

    @staticmethod
    def _output_fields(fields, driver, fid_is_pk=False):
        """GeoPackage uses 'fid' as primary key. A 'fid' field that is not an integer
        primary key in the source (and therefore may hold duplicates) is renamed."""
        if driver != "GPKG":
            out = QgsFields()
            for f in fields:
                out.append(ExportTask._plain_field(f))
            return out
        out = QgsFields()
        names = {f.name().lower() for f in fields}
        for f in fields:
            field = ExportTask._plain_field(f)
            if f.name().lower() == "fid" and not (fid_is_pk and is_integer_field(f)):
                new_name = "fid_orig"
                i = 2
                while new_name.lower() in names:
                    new_name = "fid_orig_{}".format(i)
                    i += 1
                field.setName(new_name)
            out.append(field)
        return out

    # ------------------------------------------------------------ boundary
    def _write_boundary(self):
        p = self.params
        path, driver, layer_name, action = self._target("clip_boundary")
        fields = QgsFields()
        fields.append(QgsField("source", field_type("String")))
        fields.append(QgsField("buffer_m", field_type("Double")))
        fields.append(QgsField("created", field_type("String")))
        geom = QgsGeometry(p["clip_geom"])
        geom.convertToMultiType()
        try:
            writer = self._create_writer(path, driver, layer_name, action, fields, geom.wkbType(), p["clip_crs"])
        except RuntimeError as e:
            self._data_loss("clip_boundary: {}".format(e))
            return False
        feat = QgsFeature(fields)
        feat.setAttributes([p["clip_description"], float(p["buffer_m"]), p["timestamp"]])
        feat.setGeometry(geom)
        ok = writer.addFeature(feat)
        writer_error = "" if ok else writer.errorMessage()
        del writer
        if not ok:
            self._data_loss("clip_boundary: the clip area could not be written ({})".format(
                writer_error or "unknown error"))
            return False
        self._add_result(path, driver, layer_name, None, "clip_boundary", 1)
        return True

    # --------------------------------------------------------------- layer
    def _export_layer(self, job, step, total):
        p = self.params
        path, driver, layer_name, action = self._target(job.out_name)

        # Clip geometry in the layer's CRS
        clip = QgsGeometry(p["clip_geom"])
        if job.crs.isValid() and p["clip_crs"].isValid() and job.crs != p["clip_crs"]:
            try:
                clip.transform(QgsCoordinateTransform(p["clip_crs"], job.crs, p["transform_context"]))
            except QgsCsException as e:
                self._data_loss("{}: could not transform clip area to layer CRS ({}) – layer not exported".format(job.layer_name, e))
                return
        if clip.isEmpty():
            self._data_loss("{}: clip area is empty in layer CRS – layer not exported".format(job.layer_name))
            return

        geom_type = QgsWkbTypes.geometryType(job.wkb_type)
        is_point = geom_type == _point_geometry_type()
        do_clip = p["clip_features"]
        if do_clip and not is_point:
            out_wkb = QgsWkbTypes.multiType(QgsWkbTypes.linearType(job.wkb_type))
        else:
            out_wkb = job.wkb_type

        out_fields = self._output_fields(job.fields, driver, job.fid_is_pk)

        # The writer is created lazily on the first feature, so layers without
        # features in the clip area leave no file / GeoPackage table behind.
        writer = None

        def open_writer():
            try:
                return self._create_writer(path, driver, layer_name, action, out_fields, out_wkb, job.crs)
            except RuntimeError as e:
                self._data_loss("{}: could not create output ({}) – layer not exported".format(job.layer_name, e))
                return None

        engine = QgsGeometry.createGeometryEngine(clip.constGet())
        engine.prepareGeometry()

        request = QgsFeatureRequest().setFilterRect(clip.boundingBox())
        request.setSubsetOfAttributes(job.attr_indexes)
        attr_indexes = job.attr_indexes
        written = 0
        failed = 0
        last_error = ""
        seen = 0
        for feat in job.source.getFeatures(request):
            seen += 1
            if seen % CHECK_CANCEL_EVERY == 0:
                if self.isCanceled():
                    break
                if job.feature_count:
                    frac = min(seen / float(job.feature_count), 1.0)
                    self.setProgress(100.0 * (step + frac) / total)

            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                continue
            if not engine.intersects(geom.constGet()):
                continue

            out_geom = geom
            if do_clip:
                if is_point:
                    if geom.isMultipart() and not engine.contains(geom.constGet()):
                        out_geom = geom.intersection(clip)
                elif not engine.contains(geom.constGet()):
                    out_geom, clip_error = self._clip_geometry(geom, clip, geom_type)
                    if clip_error:
                        failed += 1
                        last_error = clip_error
                        continue
                    if out_geom is None:
                        # Only touches the clip area (shared edge/corner): nothing to keep
                        continue
                else:
                    out_geom = QgsGeometry(geom)
                    out_geom.convertToMultiType()
                if out_geom is None or out_geom.isEmpty():
                    continue

            out_geom = conform_geometry(out_geom, out_wkb)
            out_feat = QgsFeature(out_fields)
            attrs = feat.attributes()
            out_feat.setAttributes([attrs[i] for i in attr_indexes])
            out_feat.setGeometry(out_geom)
            if writer is None:
                writer = open_writer()
                if writer is None:
                    return
            if writer.addFeature(out_feat):
                written += 1
            else:
                failed += 1
                last_error = writer.errorMessage() or last_error

        if self.isCanceled():
            del writer
            return

        if writer is None:
            if failed:
                # Nothing could be written – this is not "no features in the clip area"
                self._data_loss("{}: {} feature(s) could not be clipped ({}) – layer not exported".format(
                    job.layer_name, failed, last_error or "unknown error"))
                return
            if p.get("skip_empty", False):
                self.skipped.append(job.layer_name)
                return
            writer = open_writer()  # write an empty layer
            if writer is None:
                return

        writer_error = writer.errorMessage() if failed else ""
        del writer  # flush + close

        if failed:
            msg = "{}: {} feature(s) could not be clipped or written – they are MISSING".format(job.layer_name, failed)
            detail = writer_error or last_error
            if detail:
                msg += " ({})".format(detail)
            self._data_loss(msg)
        self._add_result(path, driver, layer_name, job.layer_id, job.layer_name, written,
                         [f.name() for f in out_fields], job.excluded_fields)

    @staticmethod
    def _clip_geometry(geom, clip, geom_type):
        """Return (geometry, error).

        geometry is None without an error when the feature only touches the clip
        area (the intersection is a line or point on the boundary) – that is not
        a failure. An error text is returned only when the intersection failed.
        """
        result = geom.intersection(clip)
        error = result.lastError() if result is not None else "intersection failed"
        if error:
            # Invalid input geometries are a classic reason for failing intersections
            fixed = geom.makeValid()
            if fixed is not None and not fixed.isEmpty():
                result = fixed.intersection(clip)
                error = result.lastError() if result is not None else "intersection failed"
        if error:
            return None, error
        if result.isEmpty():
            return None, None
        return extract_geometry_type(result, geom_type), None

    # ------------------------------------------------------------- results
    def _add_result(self, path, driver, layer_name, source_layer_id, display_name, count,
                    fields=None, excluded=None):
        if driver == "GPKG":
            uri = "{}|layername={}".format(path, layer_name)
        else:
            uri = path
        self.results.append({
            "path": path,
            "driver": driver,
            "layer_name": layer_name,
            "uri": uri,
            "source_layer_id": source_layer_id,
            "display_name": display_name,
            "count": count,
            "fields": fields,
            "excluded": excluded or [],
        })

    def write_info_file(self):
        """Write export_info.txt. Called on the main thread when everything is done."""
        p = self.params
        lines = [
            "Area Extract Snapshot",
            "Created: {}".format(p["timestamp"]),
            "Clip area: {}".format(p["clip_description"]),
            "Clip CRS: {}".format(p["clip_crs"].authid()),
            "Buffer: {} m".format(p["buffer_m"]),
            "Features clipped at boundary: {}".format("yes" if p["clip_features"] else "no (whole intersecting features)"),
            "Output: {}".format("single GeoPackage" if p["single_gpkg"] else p["format_label"]),
            "",
            "Layers:",
        ]
        for r in self.results:
            lines.append("  {} -> {} ({} features)".format(r["display_name"], os.path.basename(r["uri"]), r["count"]))
            if r["fields"] is not None:
                lines.append("      fields: {}".format(", ".join(r["fields"]) or "(none)"))
            if r["excluded"]:
                lines.append("      excluded fields: {}".format(", ".join(r["excluded"])))
        if self.incomplete:
            lines.append("")
            lines.append("INCOMPLETE – data is missing:")
            lines.extend("  " + r for r in self.incomplete)
        if self.retries:
            lines.append("")
            lines.append("Read again after network errors:")
            lines.extend("  " + r for r in self.retries)
        if self.skipped:
            lines.append("")
            lines.append("Not saved – no features in the clip area:")
            lines.extend("  " + name for name in self.skipped)
        if self.errors:
            lines.append("")
            lines.append("Warnings / errors:")
            lines.extend("  " + e for e in self.errors)
        try:
            with open(os.path.join(p["out_dir"], INFO_NAME), "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            return True
        except OSError as e:
            self.errors.append("Could not write {}: {}".format(INFO_NAME, e))
            return False

    # ------------------------------------------------------------ finished
    def finished(self, result):
        # Runs on the main thread
        self._disconnect_log()
        if self.on_finished:
            self.on_finished(self, result)


# ------------------------------------------------------------------ marker
MARKER_NAME = "INCOMPLETE_EXPORT.txt"
INFO_NAME = "export_info.txt"


def write_marker(out_dir, reason):
    """(Re)write the marker that tells others the folder content is not a complete export."""
    text = (
        "THIS EXPORT IS NOT COMPLETE - do not use the data in this folder.\n\n"
        "{}\n\n"
        "Area Extract Snapshot removes this file only when all layers, styles and\n"
        "{} have been written. If it is still here, the export was cancelled,\n"
        "failed, or QGIS was closed while it was running.\n"
    ).format(reason, INFO_NAME)
    with open(os.path.join(out_dir, MARKER_NAME), "w", encoding="utf-8") as fh:
        fh.write(text)


def remove_marker(out_dir):
    try:
        os.remove(os.path.join(out_dir, MARKER_NAME))
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def timestamp_now():
    return format_stamp(datetime.now())

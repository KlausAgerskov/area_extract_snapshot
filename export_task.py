# -*- coding: utf-8 -*-
"""Background task that clips the selected layers and writes them to disk.

All layer access in ``run()`` goes through ``QgsVectorLayerFeatureSource``
objects created on the main thread, which is the thread-safe way of reading
layer data from a QgsTask.
"""

import os
import traceback
from datetime import datetime

from qgis.core import (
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
from .clip_tools import extract_geometry_type
from .compat import enum_value, field_type, is_integer_field

FORMATS = {
    # label: (OGR driver, extension)
    "GeoPackage (.gpkg)": ("GPKG", "gpkg"),
    "ESRI Shapefile (.shp)": ("ESRI Shapefile", "shp"),
    "FlatGeobuf (.fgb)": ("FlatGeobuf", "fgb"),
    "GeoJSON (.geojson)": ("GeoJSON", "geojson"),
}

CHECK_CANCEL_EVERY = 200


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

    def __init__(self, layer, out_name):
        from qgis.core import QgsVectorLayerFeatureSource

        self.layer_id = layer.id()
        self.layer_name = layer.name()
        self.out_name = out_name
        self.source = QgsVectorLayerFeatureSource(layer)
        self.fields = QgsFields(layer.fields())
        self.wkb_type = layer.wkbType()
        self.crs = layer.crs()
        self.feature_count = max(layer.featureCount(), 0)
        # Is a field called 'fid' the provider's primary key (e.g. a GeoPackage source)?
        fid_idx = self.fields.lookupField("fid")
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
        self.exception = None

    # ------------------------------------------------------------------ run
    def run(self):
        try:
            return self._run()
        except Exception:  # never let exceptions escape a QgsTask
            self.exception = traceback.format_exc()
            return False

    def _run(self):
        p = self.params
        os.makedirs(p["out_dir"], exist_ok=True)
        jobs = p["jobs"]
        total = len(jobs) + (1 if p["include_boundary"] else 0)
        gpkg_created = False
        step = 0

        if p["include_boundary"]:
            ok, gpkg_created = self._write_boundary(gpkg_created)
            step += 1
            self.setProgress(100.0 * step / total)

        for job in jobs:
            if self.isCanceled():
                return False
            gpkg_created = self._export_layer(job, gpkg_created, step, total)
            step += 1
            self.setProgress(100.0 * step / total)

        self._write_info_file()
        return not self.isCanceled()

    # ------------------------------------------------------- path handling
    def _target(self, out_name, gpkg_created):
        """Return (path, driver, layer_name, action, gpkg_created)."""
        p = self.params
        if p["single_gpkg"]:
            action = _action("CreateOrOverwriteLayer") if gpkg_created else _action("CreateOrOverwriteFile")
            return p["gpkg_path"], "GPKG", out_name, action, True
        driver, ext = FORMATS[p["format_label"]]
        path = os.path.join(p["out_dir"], "{}.{}".format(out_name, ext))
        return path, driver, out_name, _action("CreateOrOverwriteFile"), gpkg_created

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
        return writer

    @staticmethod
    def _output_fields(fields, driver, fid_is_pk=False):
        """GeoPackage uses 'fid' as primary key. A 'fid' field that is not an integer
        primary key in the source (and therefore may hold duplicates) is renamed."""
        if driver != "GPKG":
            return QgsFields(fields)
        out = QgsFields()
        names = {f.name().lower() for f in fields}
        for f in fields:
            field = QgsField(f)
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
    def _write_boundary(self, gpkg_created):
        p = self.params
        path, driver, layer_name, action, gpkg_created = self._target("clip_boundary", gpkg_created)
        fields = QgsFields()
        fields.append(QgsField("source", field_type("String")))
        fields.append(QgsField("buffer_m", field_type("Double")))
        fields.append(QgsField("created", field_type("String")))
        geom = QgsGeometry(p["clip_geom"])
        geom.convertToMultiType()
        try:
            writer = self._create_writer(path, driver, layer_name, action, fields, geom.wkbType(), p["clip_crs"])
        except RuntimeError as e:
            self.errors.append("clip_boundary: {}".format(e))
            return False, gpkg_created
        feat = QgsFeature(fields)
        feat.setAttributes([p["clip_description"], float(p["buffer_m"]), p["timestamp"]])
        feat.setGeometry(geom)
        writer.addFeature(feat)
        del writer
        self._add_result(path, driver, layer_name, None, "clip_boundary", 1)
        return True, gpkg_created

    # --------------------------------------------------------------- layer
    def _export_layer(self, job, gpkg_created, step, total):
        p = self.params
        path, driver, layer_name, action, gpkg_created = self._target(job.out_name, gpkg_created)

        # Clip geometry in the layer's CRS
        clip = QgsGeometry(p["clip_geom"])
        if job.crs.isValid() and p["clip_crs"].isValid() and job.crs != p["clip_crs"]:
            try:
                clip.transform(QgsCoordinateTransform(p["clip_crs"], job.crs, p["transform_context"]))
            except QgsCsException as e:
                self.errors.append("{}: could not transform clip area to layer CRS ({})".format(job.layer_name, e))
                return gpkg_created
        if clip.isEmpty():
            self.errors.append("{}: clip area is empty in layer CRS".format(job.layer_name))
            return gpkg_created

        geom_type = QgsWkbTypes.geometryType(job.wkb_type)
        is_point = geom_type == _point_geometry_type()
        do_clip = p["clip_features"]
        if do_clip and not is_point:
            out_wkb = QgsWkbTypes.multiType(QgsWkbTypes.linearType(job.wkb_type))
        else:
            out_wkb = job.wkb_type

        out_fields = self._output_fields(job.fields, driver, job.fid_is_pk)
        try:
            writer = self._create_writer(path, driver, layer_name, action, out_fields, out_wkb, job.crs)
        except RuntimeError as e:
            self.errors.append("{}: {}".format(job.layer_name, e))
            return gpkg_created

        engine = QgsGeometry.createGeometryEngine(clip.constGet())
        engine.prepareGeometry()

        request = QgsFeatureRequest().setFilterRect(clip.boundingBox())
        written = 0
        failed = 0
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
                    out_geom = self._clip_geometry(geom, clip, geom_type)
                    if out_geom is None:
                        failed += 1
                        continue
                else:
                    out_geom = QgsGeometry(geom)
                    out_geom.convertToMultiType()
                if out_geom is None or out_geom.isEmpty():
                    continue

            out_feat = QgsFeature(out_fields)
            out_feat.setAttributes(feat.attributes())
            out_feat.setGeometry(out_geom)
            if writer.addFeature(out_feat):
                written += 1
            else:
                failed += 1

        writer_error = writer.errorMessage() if failed else ""
        del writer  # flush + close

        if failed:
            msg = "{}: {} feature(s) could not be written".format(job.layer_name, failed)
            if writer_error:
                msg += " ({})".format(writer_error)
            self.errors.append(msg)
        self._add_result(path, driver, layer_name, job.layer_id, job.layer_name, written)
        return gpkg_created

    @staticmethod
    def _clip_geometry(geom, clip, geom_type):
        result = geom.intersection(clip)
        if result is None or result.isEmpty():
            # Invalid input geometries are a classic reason for failing intersections
            fixed = geom.makeValid()
            if fixed is not None and not fixed.isEmpty():
                result = fixed.intersection(clip)
        return extract_geometry_type(result, geom_type)

    # ------------------------------------------------------------- results
    def _add_result(self, path, driver, layer_name, source_layer_id, display_name, count):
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
        })

    def _write_info_file(self):
        p = self.params
        lines = [
            "Local Clip Export",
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
        if self.errors:
            lines.append("")
            lines.append("Warnings / errors:")
            lines.extend("  " + e for e in self.errors)
        try:
            with open(os.path.join(p["out_dir"], "export_info.txt"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError as e:
            self.errors.append("Could not write export_info.txt: {}".format(e))

    # ------------------------------------------------------------ finished
    def finished(self, result):
        # Runs on the main thread
        if self.on_finished:
            self.on_finished(self, result)


def timestamp_now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")

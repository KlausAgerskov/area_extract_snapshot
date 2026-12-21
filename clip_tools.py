# -*- coding: utf-8 -*-
"""Geometry helpers: building the clip geometry and buffering it in meters."""

import re

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsProject,
    QgsUnitTypes,
)

from .compat import meters_unit

BUFFER_SEGMENTS = 16


def safe_name(text, fallback="layer"):
    """Make a string safe as file or GeoPackage layer name (keeps æøå etc.)."""
    cleaned = re.sub(r"[^\w\-]+", "_", text or "", flags=re.UNICODE).strip("_")
    return cleaned or fallback


def unique_name(name, used):
    """Return ``name`` or ``name_2``, ``name_3`` ... not yet in ``used`` (case-insensitive)."""
    candidate = name
    counter = 2
    lowered = {u.lower() for u in used}
    while candidate.lower() in lowered:
        candidate = "{}_{}".format(name, counter)
        counter += 1
    used.add(candidate)
    return candidate


def union_of_features(features):
    """Unary union of all non-empty geometries in an iterable of features."""
    geoms = [f.geometry() for f in features if f.hasGeometry() and not f.geometry().isEmpty()]
    if not geoms:
        return QgsGeometry()
    if len(geoms) == 1:
        return QgsGeometry(geoms[0])
    return QgsGeometry.unaryUnion(geoms)


def make_valid(geom):
    if geom.isEmpty():
        return geom
    if not geom.isGeosValid():
        fixed = geom.makeValid()
        if fixed and not fixed.isEmpty():
            return fixed
    return geom


def _utm_crs_for(geom, crs):
    """A WGS84/UTM CRS matching the centroid of ``geom`` (given in ``crs``)."""
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    centroid = geom.centroid()
    if crs != wgs84:
        centroid.transform(QgsCoordinateTransform(crs, wgs84, QgsProject.instance()))
    pt = centroid.asPoint()
    zone = max(1, min(60, int((pt.x() + 180.0) / 6.0) + 1))
    epsg = (32600 if pt.y() >= 0 else 32700) + zone
    return QgsCoordinateReferenceSystem("EPSG:{}".format(epsg))


def buffer_in_meters(geom, crs, distance_m):
    """Buffer ``geom`` (in ``crs``) by ``distance_m`` meters and return it in ``crs``.

    Geographic CRSs are temporarily projected to the matching UTM zone so the
    buffer distance is a true metric distance.
    """
    if distance_m <= 0 or geom.isEmpty():
        return geom

    if crs.isGeographic():
        utm = _utm_crs_for(geom, crs)
        project = QgsProject.instance()
        g = QgsGeometry(geom)
        g.transform(QgsCoordinateTransform(crs, utm, project))
        g = g.buffer(distance_m, BUFFER_SEGMENTS)
        g.transform(QgsCoordinateTransform(utm, crs, project))
        return g

    factor = 1.0
    try:
        factor = QgsUnitTypes.fromUnitToUnitFactor(meters_unit(), crs.mapUnits())
    except Exception:  # unknown units -> assume meters
        factor = 1.0
    if not factor or factor != factor:  # 0 or NaN
        factor = 1.0
    return geom.buffer(distance_m * factor, BUFFER_SEGMENTS)


def extract_geometry_type(geom, geometry_type):
    """Keep only parts of ``geom`` matching ``geometry_type`` and return a multi geometry.

    Intersections may return GeometryCollections (e.g. polygon + line slivers);
    only the parts of the layer's own geometry type are kept. Returns ``None``
    if nothing usable remains.
    """
    if geom is None or geom.isEmpty():
        return None

    if geom.type() == geometry_type:
        out = QgsGeometry(geom)
        out.convertToMultiType()
        return out

    # Mixed results come back as a (multipart) GeometryCollection; pick matching parts.
    if geom.isMultipart():
        collection = geom.constGet()
        parts = []
        for i in range(collection.numGeometries()):
            part = QgsGeometry(collection.geometryN(i).clone())
            if not part.isEmpty() and part.type() == geometry_type:
                parts.append(part)
        if not parts:
            return None
        out = QgsGeometry.collectGeometry(parts)
        out.convertToMultiType()
        return out

    return None


def conform_geometry(geom, target_wkb):
    """Make ``geom`` match the output layer type ``target_wkb``.

    Some sources declare a layer as e.g. MultiPolygon while the individual
    geometries are stored as MultiSurface/CurvePolygon (typical for data from
    ArcGIS / SQL Server). GPKG and Shapefile accept that silently, but strict
    drivers such as FlatGeobuf reject every such feature ("Mismatched geometry
    type"). Curves are linearised and single/multi is aligned with the layer.
    """
    from qgis.core import QgsWkbTypes

    if geom is None or geom.isEmpty():
        return geom
    out = geom
    if QgsWkbTypes.isCurvedType(out.wkbType()) and not QgsWkbTypes.isCurvedType(target_wkb):
        out = QgsGeometry(out.constGet().segmentize())
    target_multi = QgsWkbTypes.isMultiType(target_wkb)
    if target_multi and not out.isMultipart():
        out = QgsGeometry(out)
        out.convertToMultiType()
    elif not target_multi and out.isMultipart() and out.constGet().partCount() == 1:
        out = QgsGeometry(out)
        out.convertToSingleType()
    return out


# Fixed English month abbreviations: unambiguous (12 -> dec) and independent of
# the computer's locale (strftime("%b") would vary between machines).
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def format_stamp(when, for_folder=False):
    """'2026-dec-21 13:13', or '2026-dec-21_1313' for folder names."""
    date = "{:04d}-{}-{:02d}".format(when.year, MONTHS[when.month - 1], when.day)
    if for_folder:
        return "{}_{:02d}{:02d}".format(date, when.hour, when.minute)
    return "{} {:02d}:{:02d}".format(date, when.hour, when.minute)

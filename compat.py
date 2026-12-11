# -*- coding: utf-8 -*-
"""Small helpers that keep the plugin working across QGIS 3 (Qt5) and QGIS 4 (Qt6).

QGIS 3.x exposes many enums both unscoped (``QgsTask.CanCancel``) and scoped
(``QgsTask.Flag.CanCancel``), while Qt6 builds only expose the scoped form and
some older QGIS 3 builds only the unscoped form. ``enum_value`` tries the scoped
form first and falls back to the unscoped one.
"""

from qgis.core import Qgis, QgsUnitTypes


def enum_value(owner, enum_name, member):
    """Return ``owner.enum_name.member`` or, failing that, ``owner.member``."""
    enum_cls = getattr(owner, enum_name, None)
    if enum_cls is not None and hasattr(enum_cls, member):
        return getattr(enum_cls, member)
    return getattr(owner, member)


def message_level(name):
    """Qgis.MessageLevel.<name> with fallback to Qgis.<name>."""
    return enum_value(Qgis, "MessageLevel", name)


def meters_unit():
    """Distance unit 'meters' (Qgis.DistanceUnit.Meters or QgsUnitTypes.DistanceMeters)."""
    unit_enum = getattr(Qgis, "DistanceUnit", None)
    if unit_enum is not None and hasattr(unit_enum, "Meters"):
        return unit_enum.Meters
    return QgsUnitTypes.DistanceMeters


def polygon_layer_filter():
    """Layer filter for polygon layers in QgsMapLayerComboBox."""
    layer_filter = getattr(Qgis, "LayerFilter", None)
    if layer_filter is not None and hasattr(layer_filter, "PolygonLayer"):
        return layer_filter.PolygonLayer
    from qgis.core import QgsMapLayerProxyModel
    return enum_value(QgsMapLayerProxyModel, "Filter", "PolygonLayer")


# --------------------------------------------------------------- field types
def _use_qmetatype():
    """QgsField takes QMetaType.Type from QGIS 3.38; Qt6 builds have no QVariant.Type."""
    return Qgis.QGIS_VERSION_INT >= 33800


def field_type(name):
    """Field type for 'String', 'Double', 'Int', 'LongLong', 'UInt', 'ULongLong'."""
    if _use_qmetatype():
        from qgis.PyQt.QtCore import QMetaType
        qmt_name = "QString" if name == "String" else name
        return getattr(QMetaType.Type, qmt_name)
    from qgis.PyQt.QtCore import QVariant
    return getattr(QVariant, name)


def is_integer_field(field):
    ints = []
    for n in ("Int", "LongLong", "UInt", "ULongLong"):
        try:
            ints.append(field_type(n))
        except AttributeError:
            pass
    return field.type() in ints


# -------------------------------------------------------------- field origin
def field_origin_is(fields, index, kind):
    """True if field ``index`` has origin ``kind`` ('Join' or 'Expression')."""
    origin_enum = getattr(Qgis, "FieldOrigin", None)
    if origin_enum is not None and hasattr(origin_enum, kind):
        target = getattr(origin_enum, kind)
    else:
        from qgis.core import QgsFields
        target = getattr(QgsFields, "Origin" + kind)
    try:
        return fields.fieldOrigin(index) == target
    except Exception:  # noqa: BLE001
        return False


def is_polygon_layer(layer):
    """True for a vector layer with polygon geometry (Qt5/Qt6, old/new enums)."""
    from qgis.core import QgsVectorLayer, QgsWkbTypes
    if not isinstance(layer, QgsVectorLayer) or not layer.isSpatial():
        return False
    geom_enum = getattr(Qgis, "GeometryType", None)
    if geom_enum is not None and hasattr(geom_enum, "Polygon"):
        polygon = geom_enum.Polygon
    else:
        polygon = QgsWkbTypes.PolygonGeometry
    return layer.geometryType() == polygon

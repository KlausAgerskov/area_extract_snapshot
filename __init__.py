# -*- coding: utf-8 -*-
"""Area Extract Snapshot - QGIS plugin entry point."""


def classFactory(iface):  # noqa: N802 (QGIS naming)
    from .plugin import AreaExtractSnapshotPlugin
    return AreaExtractSnapshotPlugin(iface)

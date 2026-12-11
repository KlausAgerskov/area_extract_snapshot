# -*- coding: utf-8 -*-
"""Local Clip Export - QGIS plugin entry point."""


def classFactory(iface):  # noqa: N802 (QGIS naming)
    from .plugin import LocalClipExportPlugin
    return LocalClipExportPlugin(iface)

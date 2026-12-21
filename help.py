# -*- coding: utf-8 -*-
"""Help window: shows the plugin's README.md inside QGIS."""

import os

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QTextBrowser, QVBoxLayout

HELP_FILE = os.path.join(os.path.dirname(__file__), "README.md")


class HelpDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Area Extract Snapshot – Help")
        self.resize(720, 640)
        layout = QVBoxLayout(self)

        self.browser = QTextBrowser()
        self.browser.setOpenExternalLinks(True)
        layout.addWidget(self.browser)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)

        self.load()

    def load(self):
        try:
            with open(HELP_FILE, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as e:
            self.browser.setPlainText("The help file could not be read:\n{}\n\n{}".format(HELP_FILE, e))
            return
        if hasattr(self.browser, "setMarkdown"):  # Qt >= 5.14
            self.browser.setMarkdown(text)
        else:
            self.browser.setPlainText(text)


_help_dialog = None


def show_help(parent=None):
    """Open (or raise) the single, non-modal help window."""
    global _help_dialog
    if _help_dialog is None:
        _help_dialog = HelpDialog(parent)
        _help_dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    _help_dialog.show()
    _help_dialog.raise_()
    _help_dialog.activateWindow()
    return _help_dialog


def close_help():
    global _help_dialog
    if _help_dialog is not None:
        _help_dialog.close()
        _help_dialog.deleteLater()
        _help_dialog = None

# SPDX-FileCopyrightText: 2026 Kenneth Nondo
# SPDX-License-Identifier: GPL-2.0-or-later
"""QGIS plugin class: toolbar button and menu entry for the Dr Shp dialog."""

import os

from qgis.PyQt.QtGui import QIcon

try:
    from qgis.PyQt.QtGui import QAction         # Qt 6
except ImportError:
    from qgis.PyQt.QtWidgets import QAction     # Qt 5

MENU = "&Dr Shp"


class DrShpPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dialog = None

    def initGui(self):  # noqa: N802 (QGIS API name)
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))
        self.action = QAction(icon, "Dr Shp…", self.iface.mainWindow())
        self.action.setToolTip("Diagnose and repair a broken shapefile")
        self.action.triggered.connect(self.run)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToVectorMenu(MENU, self.action)

    def unload(self):
        if self.dialog is not None:
            self.dialog.shut_down()
            self.dialog = None
        if self.action is not None:
            self.iface.removePluginVectorMenu(MENU, self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
            self.action = None

    def run(self):
        if self.dialog is None:
            from .dialog import DrShpDialog
            self.dialog = DrShpDialog(self.iface)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

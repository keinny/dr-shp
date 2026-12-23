# SPDX-FileCopyrightText: 2026 Kenneth Nondo
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests of the plugin and its dialog inside QGIS, on a made-up broken shapefile.

Run from the folder that contains dr_shp, with the Python that QGIS uses:
    QT_QPA_PLATFORM=offscreen python3 -m unittest dr_shp.test.test_dialog
"""

import os
import struct
import time
import unittest
from unittest import mock

from qgis.core import QgsApplication, QgsProject
from qgis.PyQt.QtWidgets import QMainWindow

from dr_shp import classFactory
from dr_shp.test import test_core

APP = QgsApplication([], True)
APP.initQgis()


class DialogTest(test_core.Case):
    def setUp(self):
        super().setUp()
        self.rows[2] = ("******", "plot3")
        self.shapes[4] = test_core.NULL
        self.build()
        test_core.patch(self.shp, self.offsets[9] + 8 + 48, struct.pack("<2d", 6e131, 1.0))
        os.remove(self.shx)

        self.window = QMainWindow()
        self.iface = mock.Mock()
        self.iface.mainWindow.return_value = self.window
        self.plugin = classFactory(self.iface)
        self.plugin.initGui()
        self.plugin.run()
        self.dialog = self.plugin.dialog
        self.addCleanup(QgsProject.instance().clear)

    def wait(self):
        end = time.time() + 20
        while self.dialog._task is not None and time.time() < end:
            APP.processEvents()
            time.sleep(0.005)
        self.assertIsNone(self.dialog._task)

    def test_diagnose_then_repair(self):
        dialog = self.dialog
        self.assertFalse(dialog.btn_repair.isEnabled())
        dialog.source.setFilePath(self.shp)
        self.assertEqual(os.path.basename(dialog.target.filePath()), "fixed")
        dialog.btn_diagnose.click()
        self.wait()
        text = dialog.report.toPlainText()
        for expected in (".shx index is missing", "shape 10: impossible coordinates", "Empty shapes", "'id'"):
            self.assertIn(expected, text)

        dialog.cmb_renumber.setCurrentIndex(1)
        dialog.btn_repair.click()
        self.wait()
        self.assertIn("Done. Saved 18 shapes", dialog.report.toPlainText())
        layer, = QgsProject.instance().mapLayers().values()
        self.assertTrue(layer.isValid())
        features = list(layer.getFeatures())
        self.assertEqual(len(features), 18)
        for f in features:
            corner = f.geometry().boundingBox()
            i = int(f["name"][4:]) - 1
            self.assertEqual((corner.xMinimum(), corner.yMinimum()), test_core.square(i)[0])
            self.assertTrue(f.geometry().isGeosValid())
        self.assertEqual([f["id"] for f in features if f["name"] == "plot3"], [21])
        self.assertEqual(os.path.basename(dialog.target.filePath()), "fixed_2")

    def test_errors_are_shown(self):
        with open(self.shp, "wb") as f:
            f.write(b"not a shapefile")
        self.dialog.source.setFilePath(self.shp)
        self.dialog.btn_repair.click()
        self.wait()
        self.assertIn("Stopped: This is not a shapefile", self.dialog.report.toPlainText())
        self.assertTrue(self.dialog.btn_repair.isEnabled())

    def test_cancel(self):
        self.dialog.source.setFilePath(self.shp)
        self.dialog.btn_repair.click()
        self.dialog._cancel()
        self.wait()
        self.assertIn("Cancelled", self.dialog.report.toPlainText())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "fixed")))

    def test_unload_while_working(self):
        self.dialog.source.setFilePath(self.shp)
        self.dialog.btn_repair.click()
        self.plugin.unload()
        for _ in range(50):
            APP.processEvents()
            time.sleep(0.005)
        self.iface.removePluginVectorMenu.assert_called_once()
        self.iface.removeToolBarIcon.assert_called_once()


if __name__ == "__main__":
    unittest.main()

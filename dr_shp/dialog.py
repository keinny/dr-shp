# SPDX-FileCopyrightText: 2026 Kenneth Nondo
# SPDX-License-Identifier: GPL-2.0-or-later
"""The Dr Shp dialog. All file work happens in background tasks."""

import os

from qgis.core import Qgis, QgsApplication, QgsMessageLog, QgsProject, QgsTask, QgsVectorLayer
from qgis.gui import QgsFileWidget
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from . import core

LOG_TAG = "Dr Shp"
MAX_LISTED = 50     # shapes named one by one in the report


class DrShpDialog(QDialog):
    def __init__(self, iface, parent=None):
        super().__init__(parent or iface.mainWindow())
        self.iface = iface
        self._task = None
        self._closing = False
        self.setWindowTitle("Dr Shp")
        self.resize(680, 620)
        self._build_ui()
        self._on_path_changed()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        main = QVBoxLayout(self)

        files = QFormLayout()
        self.source = QgsFileWidget()
        self.source.setFilter("Shapefiles (*.shp *.SHP)")
        self.source.setDialogTitle("Choose a shapefile")
        self.source.lineEdit().setPlaceholderText("Choose the broken .shp file, or drop it here")
        self.target = QgsFileWidget()
        self.target.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        self.target.setDialogTitle("Folder for the repaired copy")
        files.addRow("Shapefile", self.source)
        files.addRow("Save repaired copy in", self.target)
        main.addLayout(files)

        box = QGroupBox("Repair options")
        form = QFormLayout(box)
        self.chk_nulls = QCheckBox("Remove empty shapes")
        self.chk_nulls.setChecked(True)
        self.chk_corrupt = QCheckBox("Remove corrupt shapes")
        self.chk_corrupt.setChecked(True)
        self.chk_corrupt.setToolTip("If unticked, a corrupt shape becomes an empty one, so its table row is kept.")
        form.addRow(self.chk_nulls)
        form.addRow(self.chk_corrupt)

        self.cmb_attributes = QComboBox()
        self.cmb_attributes.addItem("Keep them if they clearly match the shapes (recommended)", core.ATTR_AUTO)
        self.cmb_attributes.addItem("Keep them in file order, even if the counts differ", core.ATTR_KEEP)
        self.cmb_attributes.addItem("Start a new table with a new id", core.ATTR_REBUILD)
        self.cmb_attributes.setToolTip(
            "A shapefile links rows to shapes only by their order. If the counts disagree,\n"
            "keeping the rows can put the wrong attributes on a shape.\n"
            "Rows that are not used are saved in a separate table, so nothing is lost.")
        form.addRow("Attributes", self.cmb_attributes)

        self.cmb_renumber = QComboBox()
        self.cmb_renumber.setToolTip(
            "Numbers that were empty or did not fit are stored as asterisks. Diagnose fills this list.\n"
            "New numbers start after the highest one still in the column.")
        form.addRow("Give new numbers to *****", self.cmb_renumber)
        self.chk_load = QCheckBox("Add the repaired layer to the map")
        self.chk_load.setChecked(True)
        form.addRow(self.chk_load)
        main.addWidget(box)

        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setPlaceholderText("Diagnose checks the file and changes nothing. "
                                       "Repair writes a new copy and leaves the original as it is.")
        main.addWidget(self.report, 1)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        main.addWidget(self.progress)

        row = QHBoxLayout()
        self.btn_diagnose = QPushButton("Diagnose")
        self.btn_repair = QPushButton("Repair")
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        for button in (self.btn_diagnose, self.btn_repair, self.btn_cancel):
            row.addWidget(button)
        row.addStretch()
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.close)
        row.addWidget(close)
        main.addLayout(row)

        self.source.fileChanged.connect(self._on_path_changed)
        self.btn_diagnose.clicked.connect(self.run_diagnose)
        self.btn_repair.clicked.connect(self.run_repair)
        self.btn_cancel.clicked.connect(self._cancel)

    def _shp_path(self):
        return self.source.filePath().strip().strip('"')

    def _on_path_changed(self, *_):
        path = self._shp_path()
        usable = os.path.isfile(path) and path.lower().endswith(".shp")
        self.btn_diagnose.setEnabled(usable and self._task is None)
        self.btn_repair.setEnabled(usable and self._task is None)
        self._fill_renumber({})
        self.report.clear()
        self.target.setFilePath(self._default_target(path) if usable else "")

    @staticmethod
    def _default_target(path):
        try:
            return core.default_output_dir(path)
        except OSError:
            return ""

    def _fill_renumber(self, overflow):
        self.cmb_renumber.clear()
        self.cmb_renumber.addItem("Leave as they are", None)
        for name, count in overflow.items():
            self.cmb_renumber.addItem("%s (%d values)" % (name, count), name)
        self.cmb_renumber.setEnabled(bool(overflow))

    # --------------------------------------------------------------- tasks
    def _start(self, title, work, done):
        """Run work(progress) in the background, then done(result) in the main thread."""
        def body(task):
            def progress(value):
                if task.isCanceled():
                    raise core.Cancelled()
                task.setProgress(value)
            return work(progress)

        def finished(error, result=None):
            if self._closing:
                return
            cancelled = isinstance(error, core.Cancelled) or task.isCanceled()
            self._task = None
            self._set_busy(False)
            if result is not None:
                done(result)
            elif cancelled:
                self.report.appendPlainText("Cancelled. Nothing was saved.")
            elif isinstance(error, (core.ShapefileError, OSError)):
                self.report.appendPlainText("Stopped: %s" % error)
            else:
                QgsMessageLog.logMessage("%s: %r" % (title, error), LOG_TAG, Qgis.MessageLevel.Critical)
                self.report.appendPlainText("Something unexpected went wrong: %r" % error)

        task = QgsTask.fromFunction("Dr Shp: " + title, body, on_finished=finished)
        self._task = task       # QGIS does not keep the Python side of the task alive
        self._task.progressChanged.connect(self._on_progress)
        self._set_busy(True)
        QgsApplication.taskManager().addTask(self._task)

    def _on_progress(self, value):
        if not self._closing:
            self.progress.setValue(int(value))

    def _set_busy(self, busy):
        self.progress.setValue(0)
        self.progress.setVisible(busy)
        for widget in (self.btn_diagnose, self.btn_repair, self.source, self.target):
            widget.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy)

    def _cancel(self):
        if self._task is not None:
            self._task.cancel()

    def shut_down(self):
        """Called when the plugin is unloaded."""
        self._closing = True
        self._cancel()
        self.close()
        self.deleteLater()

    # ------------------------------------------------------------ diagnose
    def run_diagnose(self):
        path = self._shp_path()
        self.report.setPlainText("Checking %s …" % os.path.basename(path))
        self._start("diagnose", lambda progress: core.diagnose(path, progress), self._show_diagnosis)

    def _show_diagnosis(self, rep):
        self._fill_renumber(rep["overflow_fields"])
        self.report.setPlainText(diagnosis_text(rep))

    # -------------------------------------------------------------- repair
    def run_repair(self):
        path = self._shp_path()
        options = {
            "out_dir": self.target.filePath().strip() or None,
            "drop_nulls": self.chk_nulls.isChecked(),
            "drop_corrupt": self.chk_corrupt.isChecked(),
            "attributes": self.cmb_attributes.currentData(),
            "renumber_field": self.cmb_renumber.currentData(),
        }
        self.report.appendPlainText("\nRepairing …")
        self._start("repair", lambda progress: core.repair(path, progress=progress, **options), self._show_repair)

    def _show_repair(self, res):
        self.report.appendPlainText(repair_text(res))
        for number, reason in res["dropped"]:
            QgsMessageLog.logMessage("Removed shape %d: %s" % (number, reason), LOG_TAG, Qgis.MessageLevel.Info)
        self.target.setFilePath(self._default_target(self._shp_path()))     # ready for another run
        if self.chk_load.isChecked():
            self._load(res["output"])

    def _load(self, path):
        name = os.path.splitext(os.path.basename(path))[0] + " (fixed)"
        layer = QgsVectorLayer(path, name, "ogr")
        if layer.isValid():
            QgsProject.instance().addMapLayer(layer)
            self.iface.messageBar().pushSuccess("Dr Shp", "Repaired layer added to the map.")
        else:
            self.report.appendPlainText("QGIS could not open the repaired file: %s" % path)


# ------------------------------------------------------------- report text

def _listed(shapes):
    lines = ["  - shape %d: %s" % item for item in shapes[:MAX_LISTED]]
    if len(shapes) > MAX_LISTED:
        lines.append("  … and %d more" % (len(shapes) - MAX_LISTED))
    return lines


def _count(value):
    return "none" if value is None else format(value, ",")


def diagnosis_text(rep):
    lines = ["%s shapefile" % rep["shape_type"],
             "Shapes in .shp: %s    Entries in .shx: %s    Rows in .dbf: %s (header says %s)" % (
                 _count(rep["shapes"]), _count(rep["shx_entries"]),
                 _count(rep["dbf_rows"]), _count(rep["dbf_header_rows"])), ""]
    if rep["ok"]:
        lines.append("No problems found.")
    else:
        lines.append("Problems found:")
        lines += ["  - " + p for p in rep["problems"]]
    if rep["corrupt_shapes"]:
        lines += ["", "Corrupt shapes:"] + _listed(rep["corrupt_shapes"])
    if rep["fixable_shapes"]:
        lines += ["", "Shapes that Repair can fix:"] + _listed(rep["fixable_shapes"])
    if rep["null_shapes"]:
        lines += ["", "Empty shapes:"] + _listed([(n, "no geometry") for n in rep["null_shapes"]])
    if rep["notes"]:
        lines += ["", "Notes:"] + ["  - " + n for n in rep["notes"]]
    return "\n".join(lines)


def repair_text(res):
    lines = ["Done. Saved %s to:" % core.count_of(res["kept"], "shape"), res["output"], "", res["attributes"]]
    if res["side_table"]:
        lines.append("The original rows were saved separately in %s." % os.path.basename(res["side_table"]))
    if res["renumbered"]:
        lines.append("Gave new numbers to %s." % core.count_of(res["renumbered"], "value"))
    if res["blank_rows"]:
        lines.append("%s blank attributes because the table rows are missing."
                     % core.count_of(res["blank_rows"], "shape has", "shapes have"))
    if res["emptied"]:
        lines.append("%s now empty." % core.count_of(len(res["emptied"]), "corrupt shape is", "corrupt shapes are"))
    if res["lost_shapes"]:
        lines.append("%s in damaged parts of the file could not be read."
                     % core.count_of(res["lost_shapes"], "shape"))
    if res["cut_short"]:
        lines.append("The end of the original file is missing, so shapes from there may need to be redrawn.")
    if res["dropped"]:
        lines += ["", "Removed %s:" % core.count_of(len(res["dropped"]), "shape")] + _listed(res["dropped"])
    if res["fixed"]:
        lines += ["", "Fixed %s (please check the result):" % core.count_of(len(res["fixed"]), "shape")]
        lines += _listed(res["fixed"])
    if res["remaining_problems"]:
        lines += ["", "Still true of the repaired copy:"] + ["  - " + p for p in res["remaining_problems"]]
    return "\n".join(lines)

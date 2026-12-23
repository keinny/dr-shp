# SPDX-FileCopyrightText: 2026 Kenneth Nondo
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for core.py on made-up shapefiles, each broken in one known way.

Run from the folder that contains dr_shp:
    python3 -m unittest dr_shp.test.test_core
"""

import os
import shutil
import struct
import tempfile
import unittest

from dr_shp import core

X0, Y0 = 500000.0, 8500000.0


def square(i, size=50.0):
    x, y = X0 + 100 * (i % 10), Y0 + 100 * (i // 10)
    return [(x, y), (x, y + size), (x + size, y + size), (x + size, y), (x, y)]


def polygon(rings, box=None, kind=5, z=None):
    points = [p for ring in rings for p in ring]
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    box = box or (min(xs), min(ys), max(xs), max(ys))
    starts, n = [], 0
    for ring in rings:
        starts.append(n)
        n += len(ring)
    out = struct.pack("<i4d2i", kind, *box, len(rings), n) + struct.pack("<%di" % len(starts), *starts)
    out += b"".join(struct.pack("<2d", *p) for p in points)
    if z is not None:
        out += struct.pack("<2d", min(z), max(z)) + struct.pack("<%dd" % n, *z)
    return out


NULL = struct.pack("<i", 0)


def write_shp(path, contents, kind=5, numbers=None):
    """Write .shp and .shx. Returns the byte offset of every record."""
    boxes = [struct.unpack_from("<4d", c, 4) for c in contents if len(c) > 36]
    box = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    records, index, offsets, pos = [], b"", [], 100
    for i, c in enumerate(contents):
        offsets.append(pos)
        index += struct.pack(">2i", pos // 2, len(c) // 2)
        records.append(struct.pack(">2i", numbers[i] if numbers else i + 1, len(c) // 2) + c)
        pos += len(records[-1])
    body = b"".join(records)

    def header(size):
        return struct.pack(">7i", 9994, 0, 0, 0, 0, 0, size // 2) + struct.pack("<2i8d", 1000, kind, *box, 0, 0, 0, 0)
    with open(path + ".shp", "wb") as f:
        f.write(header(100 + len(body)) + body)
    with open(path + ".shx", "wb") as f:
        f.write(header(100 + len(index)) + index)
    return offsets


def write_dbf(path, rows, stated=None, id_width=6, eof=b"\x1a"):
    """Table with a numeric id and a name; rows are (id text, name)."""
    fields = [(b"id", b"N", id_width), (b"name", b"C", 10)]
    size = 1 + id_width + 10
    head = struct.pack("<4BIHH", 3, 126, 1, 1, len(rows) if stated is None else stated, 97, size) + b"\0" * 20
    for name, kind, width in fields:
        head += name.ljust(11, b"\0") + kind + b"\0" * 4 + bytes((width, 0)) + b"\0" * 14
    body = b"".join(b" " + str(a).encode().rjust(id_width) + str(b).encode().ljust(10) for a, b in rows)
    with open(path, "wb") as f:
        f.write(head + b"\x0d" + body + eof)
    return 97, size


def read_dbf(path):
    with open(path, "rb") as f:
        data = f.read()
    n, head, size = struct.unpack_from("<IHH", data, 4)
    fields, pos, offset = [], 32, 1
    while data[pos] != 0x0D:
        fields.append((data[pos:pos + 11].strip(b"\0").decode(), offset, data[pos + 16]))
        offset += data[pos + 16]
        pos += 32
    if offset != size or len(data) != head + n * size + 1:
        raise ValueError("the table does not have the size its header promises")
    return [{name: data[head + i * size + o:head + i * size + o + w].decode().strip() for name, o, w in fields}
            for i in range(n)]


def patch(path, offset, new):
    with open(path, "r+b") as f:
        f.seek(offset)
        f.write(new)


def read(path):
    with open(path, "rb") as f:
        return f.read()


class Case(unittest.TestCase):
    N = 20

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.base = os.path.join(self.dir, "parcels")
        self.shp, self.shx, self.dbf = (self.base + e for e in (".shp", ".shx", ".dbf"))
        self.shapes = [polygon([square(i)]) for i in range(self.N)]
        self.rows = [(i + 1, "plot%d" % (i + 1)) for i in range(self.N)]
        self.build()
        for ext, text in ((".prj", "PROJCS[...]"), (".cpg", "UTF-8")):
            with open(self.base + ext, "w") as f:
                f.write(text)

    def build(self, **dbf):
        self.offsets = write_shp(self.base, self.shapes)
        self.dbf_head, self.row = write_dbf(self.dbf, self.rows, **dbf)

    def cut(self, path, size):
        with open(path, "r+b") as f:
            f.truncate(size)

    def repair(self, **options):
        """Repair, then check that the original is untouched and the names still match the shapes."""
        before = {n: read(os.path.join(self.dir, n)) for n in os.listdir(self.dir)
                  if os.path.isfile(os.path.join(self.dir, n))}
        res = core.repair(self.shp, **options)
        for name, content in before.items():
            self.assertEqual(content, read(os.path.join(self.dir, name)))
        self.assertFalse([n for n in os.listdir(os.path.dirname(res["output"])) if ".part" in n])
        return res

    def output(self, res):
        """[(row, x of lower left corner)] of the repaired copy."""
        data = read(res["output"])
        rows, pos, found = read_dbf(res["output"][:-4] + ".dbf"), 100, []
        while pos < len(data):
            size = struct.unpack_from(">i", data, pos + 4)[0] * 2
            kind, = struct.unpack_from("<i", data, pos + 8)
            found.append(None if kind == 0 else struct.unpack_from("<2d", data, pos + 12))
            pos += 8 + size
        self.assertEqual(len(rows), len(found))
        return list(zip(rows, found))

    def assertMatched(self, res, column="name", prefix="plot"):  # noqa: N802
        """Every row must sit on the shape it was made for."""
        for row, corner in self.output(res):
            if corner is not None and row[column]:
                i = int(row[column][len(prefix):]) - 1
                self.assertEqual(corner, square(i)[0])

    def assertProblem(self, text, rep=None):  # noqa: N802
        problems = (rep or core.diagnose(self.shp))["problems"]
        self.assertTrue(any(text in p for p in problems), problems)


class HealthyFile(Case):
    def test_clean(self):
        rep = core.diagnose(self.shp)
        self.assertEqual(rep["problems"], [])
        self.assertEqual(rep["notes"], [])
        self.assertTrue(rep["ok"] and rep["attributes_match"])

    def test_repair_is_lossless(self):
        res = self.repair()
        for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            self.assertEqual(read(self.base + ext), read(res["output"][:-4] + ext), ext)

    def test_diagnose_writes_nothing(self):
        before = sorted(os.listdir(self.dir))
        core.diagnose(self.shp)
        self.assertEqual(before, sorted(os.listdir(self.dir)))


class ShpDamage(Case):
    def test_cut_mid_record(self):
        self.cut(self.shp, self.offsets[-1] + 60)
        rep = core.diagnose(self.shp)
        self.assertProblem("cut short", rep)
        self.assertTrue(rep["attributes_match"])
        res = self.repair()
        self.assertEqual(res["kept"], self.N - 1)
        self.assertTrue(res["attributes_kept"] and res["cut_short"])
        self.assertMatched(res)

    def test_cut_between_records_and_inside_a_header(self):
        for extra in (0, 5):
            self.build()
            self.cut(self.shp, self.offsets[-2] + extra)
            res = self.repair()
            self.assertEqual(res["kept"], self.N - 2)
            self.assertTrue(res["attributes_kept"])
            self.assertMatched(res)

    def test_garbage_in_the_middle_loses_only_the_damaged_shapes(self):
        # Wipe shapes 6 and 7 including their headers; the rest must survive, with the right rows.
        patch(self.shp, self.offsets[5], b"\xff" * (self.offsets[7] - self.offsets[5]))
        rep = core.diagnose(self.shp)
        self.assertEqual((rep["shapes"], rep["lost_shapes"]), (self.N - 2, 2))
        res = self.repair()
        self.assertEqual(res["kept"], self.N - 2)
        self.assertTrue(res["attributes_kept"])
        self.assertMatched(res)
        self.assertNotIn("plot6", [r["name"] for r, _ in self.output(res)])

    def test_bytes_missing_from_the_middle(self):
        data = read(self.shp)
        with open(self.shp, "wb") as f:
            f.write(data[:self.offsets[8] + 40] + data[self.offsets[8] + 71:])
        res = self.repair()
        self.assertEqual(res["kept"], self.N - 1)
        self.assertMatched(res)

    def test_whole_shapes_missing_from_the_middle(self):
        data = read(self.shp)
        with open(self.shp, "wb") as f:
            f.write(data[:self.offsets[8]] + data[self.offsets[10]:])
        res = self.repair()
        self.assertEqual(res["kept"], self.N - 2)
        self.assertTrue(res["attributes_certain"])
        self.assertMatched(res)

    def test_garbage_vertices(self):
        for i, junk in ((3, struct.pack("<2d", 6e131, -1e-38)), (9, struct.pack("<2d", float("nan"), 1.0)),
                        (12, struct.pack("<2d", 0.0, 0.0))):
            patch(self.shp, self.offsets[i] + 8 + 48 + 16, junk)
        rep = core.diagnose(self.shp)
        self.assertEqual([n for n, _ in rep["corrupt_shapes"]], [4, 10, 13])
        res = self.repair()
        self.assertEqual(res["kept"], self.N - 3)
        self.assertMatched(res)

    def test_corrupt_shape_can_keep_its_row(self):
        patch(self.shp, self.offsets[3] + 8 + 48, struct.pack("<2d", 6e131, 1.0))
        res = self.repair(drop_corrupt=False)
        self.assertEqual((res["kept"], res["emptied"]), (self.N, [4]))
        row, corner = self.output(res)[3]
        self.assertEqual((row["name"], corner), ("plot4", None))

    def test_null_shapes(self):
        self.shapes[4] = self.shapes[11] = NULL
        self.build()
        self.assertEqual(core.diagnose(self.shp)["null_shapes"], [5, 12])
        res = self.repair()
        self.assertEqual(res["kept"], self.N - 2)
        self.assertMatched(res)
        self.assertEqual(self.repair(drop_nulls=False)["kept"], self.N)

    def test_open_ring_is_closed(self):
        self.shapes[2] = polygon([square(2)[:-1], square(3)])
        self.build()
        self.assertEqual(core.diagnose(self.shp)["fixable_shapes"], [(3, "ring not closed")])
        res = self.repair()
        data = read(res["output"])
        self.assertIn(polygon([square(2), square(3)]), data)
        self.assertEqual(res["kept"], self.N)

    def test_open_ring_keeps_z(self):
        self.shapes = [polygon([square(i)], kind=15, z=[1.0, 2.0, 3.0, 4.0, 1.0]) for i in range(5)]
        self.shapes[2] = polygon([square(2)[:-1]], kind=15, z=[7.0, 8.0, 9.0, 10.0])
        write_shp(self.base, self.shapes, kind=15)
        write_dbf(self.dbf, self.rows[:5])
        data = read(self.repair()["output"])
        self.assertIn(polygon([square(2)], kind=15, z=[7.0, 8.0, 9.0, 10.0, 7.0]), data)
        self.assertEqual(struct.unpack_from("<2d", data, 68), (1.0, 10.0))

    def test_wrong_record_box_does_not_cost_a_parcel(self):
        self.shapes[6] = polygon([square(6)], box=(X0, Y0, X0 + 1, Y0 + 1))
        self.build()
        self.assertEqual(core.diagnose(self.shp)["corrupt_shapes"], [])
        res = self.repair()
        self.assertEqual(res["kept"], self.N)
        self.assertIn(polygon([square(6)]), read(res["output"]))

    def test_header_faults(self):
        patch(self.shp, 24, struct.pack(">i", 999999))
        self.assertProblem("header expects")
        patch(self.shp, 36, struct.pack("<4d", 0, 0, 1, 1))
        self.assertProblem("extent")
        patch(self.shp, 32, struct.pack("<i", 3))
        self.assertProblem("wrong shape type")
        patch(self.shp, 0, b"\0\0\0\0")
        self.assertProblem("signature")
        res = self.repair()
        self.assertEqual(res["remaining_problems"], [])
        self.assertEqual(read(res["output"])[:100][24:68], self.good_header()[24:68])

    def good_header(self):
        other = os.path.join(self.dir, "other")
        write_shp(other, self.shapes)
        return read(other + ".shp")[:100]

    def test_edited_shape_appended_at_the_end(self):
        # An edited shape 3 sits at the end and the index points to it; the old one is dead space.
        moved = square(2, size=80)
        contents = self.shapes + [polygon([moved])]
        offsets = write_shp(self.base, contents, numbers=list(range(1, self.N + 1)) + [3])
        shx = read(self.shx)
        entry = struct.pack(">2i", offsets[-1] // 2, len(contents[-1]) // 2)
        size = struct.pack(">i", (100 + 8 * self.N) // 2)
        shx = shx[:24] + size + shx[28:100 + 16] + entry + shx[100 + 24:100 + 8 * self.N]
        for index in (shx, None):       # with the index, and working from record numbers alone
            if index:
                with open(self.shx, "wb") as f:
                    f.write(index)
            else:
                os.remove(self.shx)
            rep = core.diagnose(self.shp)
            self.assertEqual(rep["shapes"], self.N)
            self.assertEqual(rep["ok"], bool(index))
            res = self.repair()
            self.assertMatched(res)
            self.assertIn(polygon([moved]), read(res["output"]))
            self.assertNotIn(self.shapes[2], read(res["output"]))

    def test_not_a_shapefile(self):
        for content in (b"", b"hello", b"x" * 500, b"\0" * 500):
            with open(self.shp, "wb") as f:
                f.write(content)
            with self.assertRaises(core.ShapefileError):
                core.diagnose(self.shp)


class ShxDamage(Case):
    def test_missing_wrong_or_unreadable(self):
        good = read(self.shx)
        cases = {
            "missing": None,
            "lists 21": good + struct.pack(">2i", 99999999, 5),
            "wrong places": good[:108] + struct.pack(">2i", 7, 7) + good[116:],
            "unreadable": b"junk",
        }
        for text, content in cases.items():
            os.remove(self.shx)
            if content is not None:
                with open(self.shx, "wb") as f:
                    f.write(content)
            self.assertProblem(text)
            res = self.repair()
            self.assertEqual(read(res["output"][:-4] + ".shx"), good)
            with open(self.shx, "wb") as f:
                f.write(good)


class DbfDamage(Case):
    def test_wrong_count_in_header(self):
        self.build(stated=7)
        self.assertProblem("header says 7 rows")
        res = self.repair()
        self.assertTrue(res["attributes_certain"])
        self.assertEqual(res["remaining_problems"], [])
        self.assertMatched(res)

    def test_eof_mark_over_a_row(self):
        patch(self.dbf, self.dbf_head + 8 * self.row, b"\x1a")
        self.assertProblem("first at row 9")
        res = self.repair()
        self.assertEqual(len([r for r, _ in self.output(res) if r["name"]]), self.N)
        self.assertMatched(res)

    def test_eof_mark_pushed_between_rows(self):
        data, at = read(self.dbf), self.dbf_head + 8 * self.row
        with open(self.dbf, "wb") as f:
            f.write(data[:at] + b"\x1a" + data[at:])
        res = self.repair()
        self.assertTrue(res["attributes_certain"])
        self.assertEqual([r["name"] for r, _ in self.output(res)], [n for _, n in self.rows])

    def test_leftover_rows_after_the_real_end(self):
        self.rows += [(900 + i, "old%d" % i) for i in range(6)]
        self.build(stated=self.N)
        patch(self.dbf, self.dbf_head + self.N * self.row, b"\x1a")
        res = self.repair()
        self.assertTrue(res["attributes_certain"])
        self.assertMatched(res)

    def test_bytes_added_or_lost_inside_never_shift_rows(self):
        good, at = read(self.dbf), self.dbf_head + 8 * self.row + 5
        for damaged in (good[:at] + b"xyz" + good[at:], good[:at] + good[at + 3:], good[:at] + good[at + 1:]):
            with open(self.dbf, "wb") as f:
                f.write(damaged)
            self.assertFalse(core.diagnose(self.shp)["attributes_match"])
            self.assertFalse(self.repair()["attributes_kept"])

    def test_whole_rows_added_or_lost_inside_never_shift_rows(self):
        good, at = read(self.dbf), self.dbf_head + 8 * self.row
        for damaged in (good[:at] + good[at + self.row:], good[:at] + good[at:at + self.row] + good[at:]):
            with open(self.dbf, "wb") as f:
                f.write(damaged)
            self.assertFalse(self.repair()["attributes_kept"])

    def test_cut_short(self):
        self.cut(self.dbf, self.dbf_head + 15 * self.row + 4)
        res = self.repair()
        self.assertEqual(res["blank_rows"], 5)
        self.assertTrue(res["attributes_certain"])
        self.assertMatched(res)

    def test_unexplained_counts_never_guess(self):
        # 23 rows, header says 11, 20 shapes: nothing says which rows are extra.
        self.rows.insert(4, (77, "intruder"))
        self.rows += [(78, "x"), (79, "y")]
        self.build(stated=11)
        rep = core.diagnose(self.shp)
        self.assertFalse(rep["attributes_match"])
        self.assertProblem("cannot be matched", rep)
        res = self.repair()
        self.assertFalse(res["attributes_kept"])
        self.assertEqual([(r["id"], r["orig_rec"]) for r, _ in self.output(res)],
                         [(str(i), str(i)) for i in range(1, self.N + 1)])
        self.assertEqual([r["name"] for r in read_dbf(res["side_table"])], [n for _, n in self.rows])
        # The user may still insist.
        res = self.repair(attributes=core.ATTR_KEEP)
        self.assertTrue(res["attributes_kept"])
        self.assertFalse(res["attributes_certain"])
        self.assertIn("may belong to other shapes", res["attributes"])

    def test_missing_or_unreadable(self):
        for content in (None, b"", b"\0" * 200):
            os.remove(self.dbf)
            if content is not None:
                with open(self.dbf, "wb") as f:
                    f.write(content)
            res = self.repair()
            self.assertFalse(res["attributes_kept"])
            self.assertIsNone(res["side_table"])
            self.assertEqual(self.output(res)[-1][0], {"id": str(self.N), "orig_rec": str(self.N)})
            if content is None:
                open(self.dbf, "wb").close()

    def test_overflow_gets_unused_numbers(self):
        self.rows[2] = ("******", "plot3")
        self.rows[7] = ("******", "plot8")
        self.build()
        rep = core.diagnose(self.shp)
        self.assertEqual(rep["overflow_fields"], {"id": 2})
        self.assertTrue(rep["ok"])      # QGIS writes empty numbers this way, so it is only a note
        self.assertEqual(self.repair()["renumbered"], 0)
        res = self.repair(renumber_field="ID")
        ids = [r["id"] for r, _ in self.output(res)]
        self.assertEqual((res["renumbered"], ids[2], ids[7]), (2, "21", "22"))
        self.assertEqual(len(set(ids)), self.N)
        self.assertMatched(res)

    def test_overflow_widens_a_narrow_column(self):
        self.rows = [("*", n) for _, n in self.rows]
        self.build(id_width=1)
        res = self.repair(renumber_field="id")
        self.assertEqual([r["id"] for r, _ in self.output(res)], [str(i) for i in range(1, self.N + 1)])
        self.assertMatched(res)

    def test_renumber_needs_a_numeric_column(self):
        for column in ("nope", "name"):
            with self.assertRaises(core.ShapefileError):
                core.repair(self.shp, renumber_field=column)
            self.assertFalse(os.path.exists(os.path.join(self.dir, "fixed")))


class Files(Case):
    def test_never_overwrites(self):
        first, second = self.repair(), self.repair()
        self.assertNotEqual(first["output"], second["output"])
        with self.assertRaises(core.ShapefileError):
            core.repair(self.shp, os.path.dirname(first["output"]))
        with self.assertRaises(core.ShapefileError):
            core.repair(self.shp, self.dir)

    def test_cancel_leaves_nothing_behind(self):
        for stop_at in (10, 60, 90):
            def progress(value, limit=stop_at):
                if value >= limit:
                    raise core.Cancelled()
            with self.assertRaises(core.Cancelled):
                core.repair(self.shp, progress=progress)
            self.assertFalse(os.path.exists(os.path.join(self.dir, "fixed")))

    def test_upper_case_extensions(self):
        for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            os.rename(self.base + ext, self.base + ext + "_")
            os.rename(self.base + ext + "_", self.base + ext.upper())
        self.assertTrue(core.diagnose(self.base + ".SHP")["ok"])

    def test_everything_at_once(self):
        """The kind of damage an interrupted save leaves behind."""
        self.shapes[4] = self.shapes[11] = NULL
        self.rows = [("******", n) for _, n in self.rows]
        self.build(stated=13)
        patch(self.dbf, self.dbf_head + 13 * self.row, b"\x1a")
        patch(self.shp, self.offsets[-2] + 8 + 48 + 16, struct.pack("<2d", 6e131, -1e-38))
        patch(self.shp, 36, struct.pack("<4d", 0, 0, 1, 1))
        self.cut(self.shp, self.offsets[-1] + 30)
        res = self.repair(renumber_field="id")
        self.assertEqual(res["kept"], self.N - 4)
        self.assertEqual(res["remaining_problems"], [])
        self.assertTrue(res["attributes_certain"])
        self.assertMatched(res)


if __name__ == "__main__":
    unittest.main()

# SPDX-FileCopyrightText: 2026 Kenneth Nondo
# SPDX-License-Identifier: GPL-2.0-or-later
"""Dr Shp: diagnose and repair engine.

Pure Python standard library, with no QGIS imports, so it can be tested and
reused outside QGIS. The two entry points are :func:`diagnose`, which never
writes anything, and :func:`repair`, which writes a new copy in another folder.

The hard part of a repair is keeping every attribute row with its own shape.
A shapefile has no key linking the two: row N simply belongs to shape N. So
each shape found in the .shp carries a *slot* (its original position), and the
table is only reused when the row counts show that slots and rows still agree.
"""

import mmap
import os
import shutil
import struct
from array import array
from contextlib import contextmanager
from math import isfinite

NULL = 0
POINTS = {1, 11, 21}
MULTIPOINTS = {8, 18, 28}
POLYGONS = {5, 15, 25}
MULTIPATCH = 31
PARTED = {3, 13, 23, MULTIPATCH} | POLYGONS
HAS_Z = {11, 13, 15, 18, MULTIPATCH}
HAS_M = {21, 23, 25, 28} | HAS_Z            # M is optional for the Z types
SHAPE_NAMES = {
    0: "Null", 1: "Point", 3: "Line", 5: "Polygon", 8: "MultiPoint",
    11: "PointZ", 13: "LineZ", 15: "PolygonZ", 18: "MultiPointZ",
    21: "PointM", 23: "LineM", 25: "PolygonM", 28: "MultiPointM", 31: "MultiPatch",
}

HUGE = 1e12          # no real coordinate system reaches this
TINY = 1e-30         # non-zero values below this are garbage bytes, not coordinates
M_NODATA = -1e38     # the format defines anything below this as "no M value"

# Values for the ``attributes`` argument of repair()
ATTR_AUTO = "auto"          # reuse the table only when it demonstrably lines up
ATTR_KEEP = "keep"          # reuse it by position, even if the counts disagree
ATTR_REBUILD = "rebuild"    # always write a fresh table

# Spatial indexes (.qix, .sbn, .sbx) are left out on purpose: they describe the
# broken file and would make the repaired one misbehave.
COPIED_SIDECARS = (".prj", ".cpg", ".qpj", ".qmd", ".qml", ".shp.xml")


class ShapefileError(Exception):
    """The file cannot be diagnosed or repaired; the message is for the user."""


class Cancelled(Exception):
    """The user cancelled the operation."""


def count_of(n, singular, plural=None):
    """'1 shape', '1,200 shapes'"""
    return "%s %s" % (format(n, ","), singular if n == 1 else plural or singular + "s")


# --------------------------------------------------------------------- files

@contextmanager
def _open_map(path):
    """Read-only view of a file, without loading it all into memory."""
    with open(path, "rb") as f:
        if os.fstat(f.fileno()).st_size == 0:
            yield b""
            return
        view = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            yield view
        finally:
            view.close()


def find_sidecar(shp_path, ext):
    """Path of the file next to *shp_path* with extension *ext*, in any letter case."""
    folder, filename = os.path.split(os.path.abspath(shp_path))
    wanted = os.path.splitext(filename)[0] + ext
    loose = None
    for name in sorted(os.listdir(folder)):
        if name.lower() != wanted.lower():
            continue
        if name[:-len(ext)] == wanted[:-len(ext)]:
            return os.path.join(folder, name)
        loose = loose or os.path.join(folder, name)
    return loose


def default_output_dir(shp_path):
    """First of fixed, fixed_2, fixed_3 ... that holds no earlier repair of this file."""
    folder, filename = os.path.split(os.path.abspath(shp_path))
    n = 1
    while True:
        out = os.path.join(folder, "fixed" if n == 1 else "fixed_%d" % n)
        if not os.path.exists(os.path.join(out, os.path.splitext(filename)[0] + ".shp")):
            return out
        n += 1


# ------------------------------------------------------------- .shp structure

def _expected_lengths(data, pos, shape_type):
    """Valid content lengths in bytes for the record content at *pos* (empty if nonsense)."""
    if shape_type == NULL:
        return (4,)
    if shape_type in POINTS:
        return {1: (20,), 21: (28,), 11: (28, 36)}[shape_type]
    if shape_type in MULTIPOINTS:
        if pos + 40 > len(data):
            return ()
        n_points, = struct.unpack_from("<i", data, pos + 36)
        n_parts, base = 0, 40
    else:
        if pos + 44 > len(data):
            return ()
        n_parts, n_points = struct.unpack_from("<2i", data, pos + 36)
        base = 44 + n_parts * (8 if shape_type == MULTIPATCH else 4)
    if n_points < 0 or n_parts < 0:
        return ()
    base += 16 * n_points
    extra = 16 + 8 * n_points
    if shape_type in HAS_Z:
        return (base + extra, base + 2 * extra)
    if shape_type in HAS_M:
        return (base, base + extra)
    return (base,)


class _Record:
    """One shape: where its content sits in the .shp, and what the checks found."""

    __slots__ = ("num", "pos", "size", "slot", "status", "reason", "bounds")

    def __init__(self, num, pos, size):
        self.num, self.pos, self.size = num, pos, size
        self.slot = None        # original position, i.e. the attribute row index
        self.status = "ok"      # ok | fixable | corrupt | null
        self.reason = None
        self.bounds = None


def _record_header(data, pos, shape_type):
    """(number, content size) if a believable record starts at *pos*, else None."""
    if pos + 12 > len(data):
        return None
    num, words = struct.unpack_from(">2i", data, pos)
    if words < 2 or pos + 8 + words * 2 > len(data):
        return None
    return (num, words * 2) if struct.unpack_from("<i", data, pos + 8)[0] in (NULL, shape_type) else None


def _resync(data, pos, shape_type, expected):
    """Find the next intact record after damage at *pos*. Returns its offset or None."""
    marker = struct.pack("<i", shape_type)
    limit = expected + 1 + (len(data) - pos) // 12
    hit = data.find(marker, pos + 8)
    while hit != -1:
        start = hit - 8
        head = _record_header(data, start, shape_type)
        if head and expected <= head[0] <= limit and head[1] in _expected_lengths(data, hit, shape_type):
            # One coincidence is possible, two in a row are not.
            after = start + 8 + head[1]
            if after == len(data):
                return start
            following = _record_header(data, after, shape_type)
            if following and following[0] == head[0] + 1:
                return start
        hit = data.find(marker, hit + 1)
    return None


def _walk(data, shape_type, tick):
    """Read records one after another, skipping over damaged stretches.

    Returns (records, gaps, cut_short); gaps are (byte offset, shapes lost or None).
    """
    records, gaps = [], []
    pos, slot, end = 100, 0, len(data)
    while pos + 8 <= end:
        tick(pos / end)
        num, words = struct.unpack_from(">2i", data, pos)
        size = words * 2
        fits = words >= 2 and pos + 8 + size <= end
        if fits:
            kind, = struct.unpack_from("<i", data, pos + 8)
            sound = kind in (NULL, shape_type) and size in _expected_lengths(data, pos + 8, kind)
            after = pos + 8 + size
            if sound or after == end or _record_header(data, after, shape_type):
                rec = _Record(num, pos + 8, size)
                rec.slot = slot
                records.append(rec)
                slot += 1
                pos = after
                continue
        # Record numbers are only trusted for measuring a gap if they were in step before it.
        expected = records[-1].num + 1 if records else 1
        found = _resync(data, pos, shape_type, expected)
        if found is None:
            return records, gaps, True
        lost = struct.unpack_from(">i", data, found)[0] - expected
        gaps.append((pos, lost))
        slot += lost
        pos = found
    return records, gaps, False


def _header_type(data):
    """Shape type of the file, taken from the records if the header is damaged."""
    stated = struct.unpack_from("<i", data, 32)[0]
    votes, pos = {}, 100
    while pos + 12 <= len(data) and sum(votes.values()) < 200:
        words, kind = struct.unpack_from(">i", data, pos + 4)[0], struct.unpack_from("<i", data, pos + 8)[0]
        if words < 2 or kind not in SHAPE_NAMES or words * 2 not in _expected_lengths(data, pos + 8, kind):
            break
        if kind != NULL:
            votes[kind] = votes.get(kind, 0) + 1
        pos += 8 + words * 2
    if votes and stated not in votes:
        return max(votes, key=votes.get), stated
    return stated, stated


def _read_shx(path):
    """(header length, [(offset, size), ...]) in bytes, or None if unreadable."""
    with open(path, "rb") as f:
        raw = f.read()
    if len(raw) < 100 or struct.unpack_from(">i", raw)[0] != 9994:
        return None
    n = (len(raw) - 100) // 8
    values = struct.unpack_from(">%di" % (2 * n), raw, 100)
    entries = [(values[i] * 2, values[i + 1] * 2) for i in range(0, 2 * n, 2)]
    return struct.unpack_from(">i", raw, 24)[0] * 2, entries


def _choose_order(records, gaps, shx):
    """Work out which records are current, and in which order.

    Software that edits a shapefile in place may append the new version of a
    shape to the end of the .shp and leave the old one behind. The index then
    points at the new version. Reading such a file from top to bottom would give
    the wrong order, so a healthy index wins over the physical order.

    Returns (records, number of superseded records, index is healthy).
    """
    by_pos = {rec.pos - 8: rec for rec in records}
    if shx and shx[1] and len(set(shx[1])) == len(shx[1]):
        indexed = [by_pos.get(offset) for offset, _ in shx[1]]
        if all(rec and rec.size == size for rec, (_, size) in zip(indexed, shx[1])):
            used = {rec.pos for rec in indexed}
            numbers = {rec.num for rec in indexed}
            unused = [rec for rec in records if rec.pos not in used]
            if not gaps and all(rec.num in numbers for rec in unused):
                for slot, rec in enumerate(indexed):
                    rec.slot = slot
                return indexed, len(unused), True

    # No usable index: recognise 1..n followed by newer versions of some of them.
    n = 0
    while n < len(records) and records[n].num == n + 1:
        n += 1
    tail = records[n:]
    if tail and len(tail) < n and not gaps and all(1 <= rec.num <= n for rec in tail):
        latest = {rec.num: rec for rec in records}
        ordered = [latest[num] for num in range(1, n + 1)]
        for slot, rec in enumerate(ordered):
            rec.slot = slot
        return ordered, len(tail), False
    return records, 0, False


# ----------------------------------------------------------- geometry checks

def _layout(data, rec, kind):
    """(part starts, number of points, offset of the points) or None if impossible."""
    if kind in MULTIPOINTS:
        n_points, = struct.unpack_from("<i", data, rec.pos + 36)
        parts, start = (0,), 40
    else:
        n_parts, n_points = struct.unpack_from("<2i", data, rec.pos + 36)
        if not 0 < n_parts <= n_points:
            return None
        start = 44 + 4 * n_parts * (2 if kind == MULTIPATCH else 1)
        if start > rec.size:
            return None
        parts = struct.unpack_from("<%di" % n_parts, data, rec.pos + 44)
    if n_points < 1 or start + 16 * n_points > rec.size:
        return None
    return parts, n_points, rec.pos + start


def _open_rings(parts, points):
    """Indexes of the rings whose last vertex is not their first."""
    found, n_points = [], len(points) // 2
    for k, first in enumerate(parts):
        last = (parts[k + 1] if k + 1 < len(parts) else n_points) - 1
        if points[2 * first] != points[2 * last] or points[2 * first + 1] != points[2 * last + 1]:
            found.append(k)
    return found


def _points(data, offset, n_points):
    return struct.unpack_from("<%dd" % (2 * n_points), data, offset)


def _check_record(data, rec, shape_type):
    """Set status, reason and bounds. Returns True if the record's own bounding box is wrong."""
    def corrupt(reason):
        rec.status, rec.reason = "corrupt", reason
        return False

    kind, = struct.unpack_from("<i", data, rec.pos)
    if kind == NULL:
        rec.status = "null"
        return False
    if kind != shape_type:
        return corrupt("shape type %d in a %s file" % (kind, SHAPE_NAMES[shape_type]))
    lengths = _expected_lengths(data, rec.pos, kind)
    if not lengths or rec.size < lengths[0]:
        return corrupt("record is shorter than its contents")

    if kind in POINTS:
        x, y = struct.unpack_from("<2d", data, rec.pos + 4)
        if not (isfinite(x) and isfinite(y)) or max(abs(x), abs(y)) > HUGE:
            return corrupt("impossible coordinates")
        rec.bounds = (x, y, x, y)
        return False

    layout = _layout(data, rec, kind)
    if layout is None:
        return corrupt("impossible number of parts or points")
    parts, n_points, offset = layout
    edges = tuple(parts) + (n_points,)
    if edges[0] != 0 or any(a >= b for a, b in zip(edges, edges[1:])):
        return corrupt("damaged list of parts")
    points = _points(data, offset, n_points)
    xs, ys = points[0::2], points[1::2]
    if not all(map(isfinite, points)):
        return corrupt("impossible coordinates")
    rec.bounds = (min(xs), min(ys), max(xs), max(ys))
    if max(map(abs, rec.bounds)) > HUGE:
        return corrupt("impossible coordinates")

    if kind in POLYGONS:
        rings = _open_rings(parts, points)
        if rings:
            if any(edges[k + 1] - edges[k] < 3 for k in rings):
                return corrupt("ring with fewer than three corners")
            rec.status, rec.reason = "fixable", "ring not closed"

    box = struct.unpack_from("<4d", data, rec.pos + 4)
    tol = max(1e-6, 1e-9 * max(map(abs, rec.bounds)))
    return not all(isfinite(a) and abs(a - b) <= tol for a, b in zip(box, rec.bounds))


def _check_all(data, records, shape_type, tick):
    """Check every record, then judge those whose bounding box disagrees with their vertices.

    Either the box is merely out of date or the vertices are garbage. Vertices
    that fall among the healthy shapes are believed; anything else is corrupt.
    """
    doubtful = []
    for i, rec in enumerate(records):
        tick(i / len(records))
        if _check_record(data, rec, shape_type):
            doubtful.append(rec)
    if not doubtful:
        return
    ids = set(map(id, doubtful))
    extent = _union(rec.bounds for rec in records
                    if id(rec) not in ids and rec.status in ("ok", "fixable"))
    for rec in doubtful:
        parts, n_points, offset = _layout(data, rec, shape_type)
        garbage = any(0 < abs(v) < TINY for v in _points(data, offset, n_points))
        if extent and not garbage:
            pad = 0.1 * max(extent[2] - extent[0], extent[3] - extent[1])
            garbage = not (extent[0] - pad <= rec.bounds[0] and extent[1] - pad <= rec.bounds[1]
                           and rec.bounds[2] <= extent[2] + pad and rec.bounds[3] <= extent[3] + pad)
        if garbage or not extent:
            rec.status, rec.reason, rec.bounds = "corrupt", "garbage coordinates", None
        else:
            also = " and " + rec.reason if rec.reason else ""
            rec.status, rec.reason = "fixable", "wrong bounding box" + also


def _union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


# --------------------------------------------------------------- .dbf table

class _Table:
    """The attribute table: its layout, and the offset of every row in the file."""

    def __init__(self, data):
        self.error = None
        self.stated = 0             # row count claimed by the header
        self.rows = []              # byte offset of each row
        self.stray_eof = []         # rows (1-based) hit by a misplaced end-of-file mark
        self.bad_flags = []         # rows (1-based) starting with neither ' ' nor '*'
        self.deleted = 0
        self.ends_with_mark = data[-1:] == b"\x1a"
        self.partial = False        # file ends in the middle of a row
        self.uncertain = False      # row boundaries could be read in two ways
        self.fields = []            # (name, type, offset in row, width, decimals)
        self._parse_header(data)
        if not self.error:
            self._find_rows(data)

    def _parse_header(self, data):
        if len(data) < 33:
            self.error = "the header is missing"
            return
        self.stated, self.header_size, self.row_size = struct.unpack_from("<IHH", data, 4)
        if not 33 <= self.header_size <= len(data) or self.row_size < 2:
            self.error = "the header is damaged"
            return
        pos, offset = 32, 1
        while pos + 32 <= self.header_size and data[pos] != 0x0D:
            raw = data[pos:pos + 32]
            name = raw[:11].split(b"\0")[0].decode("latin-1")
            kind, width, decimals = chr(raw[11]), raw[16], raw[17]
            if kind == "C" and decimals:        # some programs store widths over 255 this way
                width, decimals = width + 256 * decimals, 0
            self.fields.append((name, kind, offset, width, decimals))
            offset += width
            pos += 32
        if not self.fields or offset != self.row_size:
            self.error = "the column definitions are damaged"
        self.header = bytes(data[:self.header_size])

    def _plausible(self, data, pos):
        """Do the bytes at *pos* look like a row? The first (flag) byte is not judged."""
        if pos + self.row_size > len(data):
            return False
        for _, kind, offset, width, _ in self.fields:
            value = data[pos + offset:pos + offset + width]
            if kind in "NF" and value.strip(b"0123456789+-.eE* \0"):
                return False
            if kind == "D" and value.strip(b"0123456789 \0"):
                return False
            if kind == "L" and value.strip(b"YyNnTtFf? \0"):
                return False
        return True

    def _run_ok(self, data, pos, flag_known):
        """Are the row at *pos* and those after it (up to 20) all plausible?"""
        for k in range(20):
            start = pos + k * self.row_size
            if start + self.row_size > len(data):
                return k > 0
            if (k or flag_known) and data[start] not in b" *\x1a":
                return False
            if not self._plausible(data, start):
                return False
        return True

    def _neatness(self, data, pos, rows=20):
        """(-misplaced, well placed) values in the next rows; higher is better.

        Numbers are right-aligned and text is left-aligned in their columns, so
        reading the rows a few bytes out of step leaves values misplaced.
        """
        misplaced = placed = 0
        for start in range(pos, min(pos + rows * self.row_size, len(data) - self.row_size + 1), self.row_size):
            for _, kind, offset, width, _ in self.fields:
                value = data[start + offset:start + offset + width]
                if value.strip(b" \0"):
                    if (value[-1:] if kind in "NF" else value[:1]) == b" ":
                        misplaced += 1
                    else:
                        placed += 1
        return -misplaced, placed

    def _find_rows(self, data):
        pos, end, size = self.header_size, len(data), self.row_size
        while pos < end:
            index = len(self.rows)
            flag = data[pos]
            if flag == 0x1A:
                if pos + size > end:
                    break                                       # the normal end of the table
                # Did the mark replace a flag byte, or was it pushed in between two rows?
                replaced = self._run_ok(data, pos, False)
                inserted = self._run_ok(data, pos + 1, True)
                if not (replaced or inserted):
                    if index >= self.stated:
                        break                                   # leftovers after the real end
                    replaced = True
                if replaced and inserted:
                    here, shifted = self._neatness(data, pos), self._neatness(data, pos + 1)
                    self.uncertain = self.uncertain or here == shifted
                    inserted = shifted > here
                self.stray_eof.append(index + 1)
                if inserted:
                    pos += 1
                    flag = data[pos]
            elif flag not in b" *":
                if index >= self.stated:
                    break
                if pos + size <= end:
                    self.bad_flags.append(index + 1)
            if pos + size > end:
                self.partial = True
                break
            self.deleted += flag == 0x2A
            self.rows.append(pos)
            pos += size
        if self._slipped(data):
            self.uncertain = True

    def _slipped(self, data):
        """Were bytes added or lost inside the table, putting later rows out of step?"""
        if self.partial:
            # A plain cut leaves too few rows and no end-of-file mark.
            if len(self.rows) >= self.stated or self.ends_with_mark:
                return True
        last = self.rows[-20:]
        if len(last) < 2:
            return False
        if all(data[row] not in b" *\x1a" or not self._plausible(data, row) for row in last[-3:]):
            return True
        # Do the last rows read better a few bytes to one side, although the first one does not?
        here = self._neatness(data, last[0])
        if here[0] == 0 or self._neatness(data, self.rows[0], 1)[0] != 0:
            return False
        for shift in range(-min(self.row_size - 1, 64), min(self.row_size, 65)):
            if shift and self._run_ok(data, last[0] + shift, True):
                misplaced, placed = self._neatness(data, last[0] + shift)
                if misplaced == 0 and placed >= here[1]:
                    return True
        return False

    def overflowed(self, data):
        """{column name: number of values that are nothing but asterisks}

        Programs write these when a number does not fit its column, but GDAL and
        QGIS also use them for an empty (NULL) number, so they are not damage as such.
        """
        found = {}
        for name, kind, offset, width, _ in self.fields:
            if kind in "NF":
                n = sum(1 for row in self.rows if _is_overflow(data[row + offset:row + offset + width]))
                if n:
                    found[name] = n
        return found


def _is_overflow(value):
    value = value.strip(b" \0")
    return bool(value) and not value.strip(b"*")


def _judge_alignment(records, slots, cut_short, shx_count, table):
    """Can row N be trusted to belong to shape N? Returns (bool, plain-language reason).

    Counts that differ are only accepted together with a sign of where the
    difference lies, because rows missing from the middle shift all the others.
    """
    stated, present = table.stated, len(table.rows)
    if table.uncertain:
        return False, "the row boundaries in the .dbf are unclear"
    if slots == present:
        return True, "there is one table row for every shape"
    if slots == stated:
        if present > stated and stated + 1 in table.stray_eof:
            return True, "the .dbf ends where the shapes end; the rows after its end mark are leftovers"
        if present < stated and not table.ends_with_mark:
            return True, "the .dbf was cut short; the rows that survive match the first shapes"
    in_step = all(rec.num == rec.slot + 1 for rec in records)
    if cut_short and in_step and slots < present:
        if stated == present:
            return True, "the .dbf is complete; only the end of the .shp is missing"
        if shx_count == present:
            return True, "the .shx confirms the original number of shapes"
    return False, "the .shp has %d shapes but the .dbf has %d rows (its header says %d)" % (slots, present, stated)


def _slots_from_numbers(records, table):
    """Use the record numbers as positions when they explain why there are more rows than shapes."""
    numbers = [rec.num for rec in records]
    present = len(table.rows)
    if (records and len(records) < present == table.stated and not table.uncertain
            and numbers[0] >= 1 and numbers[-1] <= present and numbers[-1] > len(records)
            and all(a < b for a, b in zip(numbers, numbers[1:]))):
        for rec in records:
            rec.slot = rec.num - 1


# ----------------------------------------------------------------- analysis

class _Analysis:
    """Everything known about a shapefile set. Only valid while its files are open."""

    def __init__(self, shp_path, shp, dbf, progress):
        self.problems, self.notes = [], []
        self.shp, self.dbf = shp, dbf
        if len(shp) < 100:
            raise ShapefileError("This is not a shapefile: the .shp is too short to hold a header.")
        self.shape_type, stated_type = _header_type(shp)
        if self.shape_type not in SHAPE_NAMES or self.shape_type == NULL:
            raise ShapefileError("This is not a shapefile, or its header is damaged beyond reading.")
        if struct.unpack_from(">i", shp)[0] != 9994:
            if len(shp) < 112 or not _record_header(shp, 100, self.shape_type):
                raise ShapefileError("This is not a shapefile: the .shp signature is missing.")
            self.problems.append("The .shp signature is damaged.")
        if stated_type != self.shape_type:
            self.problems.append("The .shp header gives the wrong shape type; the shapes are %s."
                                 % SHAPE_NAMES[self.shape_type])

        self._read_shapes(shp_path, progress)
        self._read_table(shp_path)
        for ext, meaning in ((".prj", "the coordinate system is unknown"),
                             (".cpg", "the text encoding is unknown")):
            if not find_sidecar(shp_path, ext):
                self.notes.append("There is no %s file, so %s." % (ext, meaning))

    def _read_shapes(self, shp_path, progress):
        shp, say = self.shp, self.problems.append
        stated_size = struct.unpack_from(">i", shp, 24)[0] * 2
        if stated_size != len(shp):
            say("The .shp header expects %s bytes but the file has %s."
                % (format(stated_size, ","), format(len(shp), ",")))

        records, gaps, self.cut_short = _walk(shp, self.shape_type, lambda f: progress(40 * f))
        for pos, lost in gaps:
            say("The .shp is damaged at byte %s; %s."
                % (format(pos, ","), "%s there cannot be read" % count_of(lost, "shape")
                   if lost else "no shape was lost"))
        self.lost = sum(lost for _, lost in gaps)
        if self.cut_short:
            say("The .shp is cut short or damaged after shape %d; anything after it is lost."
                % (records[-1].slot + 1 if records else 0))

        shx_path = find_sidecar(shp_path, ".shx")
        shx = _read_shx(shx_path) if shx_path else None
        self.shx_count = len(shx[1]) if shx else None
        # A cut that falls exactly between two shapes shows up only in the header.
        header_wants_more = stated_size > len(shp)
        self.records, superseded, shx_ok = _choose_order(records, gaps, shx)
        self.slots = max((rec.slot for rec in self.records), default=-1) + 1
        self.cut_short = self.cut_short or header_wants_more
        if superseded:
            self.notes.append("The .shp still contains %s of edited shapes."
                              % count_of(superseded, "older version"))
        if not shx_path:
            say("The .shx index is missing.")
        elif shx is None:
            say("The .shx index is unreadable.")
        elif len(shx[1]) != len(self.records):
            say("The .shx index lists %d shapes but the .shp has %d." % (len(shx[1]), len(self.records)))
        elif not shx_ok and self.records:
            say("The .shx index points to the wrong places in the .shp.")
        elif shx[0] != 100 + 8 * len(shx[1]):
            say("The .shx header has the wrong file length.")
        if not superseded and not gaps and any(r.num != i for i, r in enumerate(self.records, 1)):
            say("The record numbers in the .shp are not 1, 2, 3 ...")

        _check_all(shp, self.records, self.shape_type, lambda f: progress(40 + 50 * f))
        self.null = [r for r in self.records if r.status == "null"]
        self.corrupt = [r for r in self.records if r.status == "corrupt"]
        self.fixable = [r for r in self.records if r.status == "fixable"]
        if self.null:
            say("%s empty." % count_of(len(self.null), "shape is", "shapes are"))
        if self.corrupt:
            say("%s corrupt." % count_of(len(self.corrupt), "shape is", "shapes are"))
        if self.fixable:
            say("%s a small fault that can be fixed." % count_of(len(self.fixable), "shape has", "shapes have"))

        extent = _union(r.bounds for r in self.records if r.status != "corrupt")
        stated = struct.unpack_from("<4d", shp, 36)
        if extent:
            tol = 1e-9 * max(map(abs, extent)) + 1e-6 * max(extent[2] - extent[0], extent[3] - extent[1])
            if not all(isfinite(a) and abs(a - b) <= tol for a, b in zip(stated, extent)):
                say("The extent in the .shp header does not match the shapes.")

    def _read_table(self, shp_path):
        say = self.problems.append
        self.table, self.overflow = None, {}
        self.aligned, self.align_reason = False, "there is no readable .dbf"
        if not find_sidecar(shp_path, ".dbf"):
            say("The .dbf attribute table is missing.")
            return
        table = _Table(self.dbf)
        if table.error:
            say("The .dbf attribute table is unreadable: %s." % table.error)
            return
        self.table = table
        if table.stated != len(table.rows):
            say("The .dbf header says %d rows but the file holds %d." % (table.stated, len(table.rows)))
        if table.partial:
            say("The .dbf ends in the middle of a row.")
        if table.stray_eof:
            say("The .dbf has %s in the middle of the table, first at row %d."
                % (count_of(len(table.stray_eof), "end-of-file mark"), table.stray_eof[0]))
        if table.bad_flags:
            say("The .dbf has %s, first at row %d."
                % (count_of(len(table.bad_flags), "damaged row"), table.bad_flags[0]))
        if table.deleted:
            self.notes.append("%s marked as deleted, so QGIS hides the shapes."
                              % count_of(table.deleted, "table row is", "table rows are"))
        _slots_from_numbers(self.records, table)
        self.slots = max((rec.slot for rec in self.records), default=-1) + 1
        self.aligned, self.align_reason = _judge_alignment(
            self.records, self.slots, self.cut_short, self.shx_count, table)
        if not self.aligned:
            say("Attributes cannot be matched to shapes with certainty: %s." % self.align_reason)
        self.overflow = table.overflowed(self.dbf)
        for name, n in self.overflow.items():
            self.notes.append("Column '%s' has %s stored as asterisks: either empty, or a number that did "
                              "not fit the column. A number lost this way cannot be recovered."
                              % (name, count_of(n, "value")))


@contextmanager
def _analyse(shp_path, progress):
    if not os.path.isfile(shp_path):
        raise ShapefileError("File not found: %s" % shp_path)
    dbf_path = find_sidecar(shp_path, ".dbf")
    with _open_map(shp_path) as shp:
        if dbf_path:
            with _open_map(dbf_path) as dbf:
                yield _Analysis(shp_path, shp, dbf, progress)
        else:
            yield _Analysis(shp_path, shp, b"", progress)


def _throttled(progress):
    """Forward progress (0-100) only when the whole percentage changes."""
    last = [-1]

    def report(value):
        if progress and int(value) != last[0]:
            last[0] = int(value)
            progress(value)
    return report


def diagnose(shp_path, progress=None):
    """Inspect a shapefile set without changing anything.

    *progress* is called with a percentage and may raise :class:`Cancelled`.
    Returns a dict; ``problems`` and ``notes`` are lists of plain sentences.
    """
    with _analyse(shp_path, _throttled(progress)) as a:
        return {
            "ok": not a.problems,
            "problems": a.problems,
            "notes": a.notes,
            "shape_type": SHAPE_NAMES[a.shape_type],
            "shapes": len(a.records),
            "shx_entries": a.shx_count,
            "dbf_rows": len(a.table.rows) if a.table else None,
            "dbf_header_rows": a.table.stated if a.table else None,
            "null_shapes": [r.slot + 1 for r in a.null],
            "corrupt_shapes": [(r.slot + 1, r.reason) for r in a.corrupt],
            "fixable_shapes": [(r.slot + 1, r.reason) for r in a.fixable],
            "lost_shapes": a.lost,
            "cut_short": a.cut_short,
            "attributes_match": a.aligned,
            "attributes_reason": a.align_reason,
            "overflow_fields": a.overflow,
        }


# ------------------------------------------------------------------- repair

def _rebuilt_content(data, rec, shape_type):
    """Record content with every ring closed and a correct bounding box."""
    parts, n_points, offset = _layout(data, rec, shape_type)
    points = _points(data, offset, n_points)
    # Z and M arrays follow the points; each is a min/max pair and one value per vertex.
    measures, pos = [], offset + 16 * n_points
    while pos + 16 + 8 * n_points <= rec.pos + rec.size and len(measures) < 2:
        measures.append(struct.unpack_from("<%dd" % n_points, data, pos + 16))
        pos += 16 + 8 * n_points

    to_close = set(_open_rings(parts, points)) if shape_type in POLYGONS else set()
    order, new_parts = [], []
    for k, first in enumerate(parts):
        last = parts[k + 1] if k + 1 < len(parts) else n_points
        new_parts.append(len(order))
        order.extend(range(first, last))
        if k in to_close:
            order.append(first)

    coords = array("d")
    for i in order:
        coords.append(points[2 * i])
        coords.append(points[2 * i + 1])
    out = [struct.pack("<i4d", shape_type, *rec.bounds)]
    if shape_type in MULTIPOINTS:
        out.append(struct.pack("<i", len(order)))
    else:
        out.append(struct.pack("<2i", len(parts), len(order)))
        out.append(struct.pack("<%di" % len(new_parts), *new_parts))
        if shape_type == MULTIPATCH:
            start = rec.pos + 44 + 4 * len(parts)
            out.append(bytes(data[start:start + 4 * len(parts)]))
    out.append(struct.pack("<%dd" % len(coords), *coords))
    for values in measures:
        low, high = _value_range(values) or (0.0, 0.0)
        out.append(struct.pack("<2d", low, high))
        out.append(struct.pack("<%dd" % len(order), *(values[i] for i in order)))
    return b"".join(out)


def _value_range(values):
    good = [v for v in values if isfinite(v) and v > M_NODATA]
    return (min(good), max(good)) if good else None


def _zm_ranges(content, shape_type):
    """[Z range or None, M range or None] of one record."""
    if shape_type not in HAS_M:
        return None, None
    if shape_type in POINTS:
        found = [_value_range((v,)) for v in struct.unpack_from("<%dd" % ((len(content) - 20) // 8), content, 20)]
    else:
        if shape_type in MULTIPOINTS:
            n_points, = struct.unpack_from("<i", content, 36)
            pos = 40 + 16 * n_points
        else:
            n_parts, n_points = struct.unpack_from("<2i", content, 36)
            pos = 44 + n_parts * (8 if shape_type == MULTIPATCH else 4) + 16 * n_points
        found = []
        while pos + 16 + 8 * n_points <= len(content) and len(found) < 2:
            found.append(_value_range(struct.unpack_from("<%dd" % n_points, content, pos + 16)))
            pos += 16 + 8 * n_points
    found += [None, None]
    return (found[0], found[1]) if shape_type in HAS_Z else (None, found[0])


def _merge_range(a, b):
    if a is None or b is None:
        return a or b
    return min(a[0], b[0]), max(a[1], b[1])


def _write_shapes(a, kept, shp_out, shx_out, tick):
    """Write the kept shapes, numbered 1..n, and an index with their real offsets."""
    null = struct.pack("<i", NULL)
    index, z_range, m_range = array("i"), None, None
    with open(shp_out, "wb") as f:
        f.write(b"\0" * 100)
        pos = 100
        for i, rec in enumerate(kept, 1):
            tick(i / len(kept))
            if rec.status in ("null", "corrupt"):
                content = null
            else:
                if rec.status == "fixable":
                    content = _rebuilt_content(a.shp, rec, a.shape_type)
                else:
                    content = a.shp[rec.pos:rec.pos + rec.size]
                z, m = _zm_ranges(content, a.shape_type)
                z_range, m_range = _merge_range(z_range, z), _merge_range(m_range, m)
            f.write(struct.pack(">2i", i, len(content) // 2))
            f.write(content)
            index.extend((pos // 2, len(content) // 2))
            pos += 8 + len(content)
            if pos // 2 > 0x7FFFFFFF:
                raise ShapefileError("The repaired file would exceed the size limit of the shapefile format.")

        bbox = _union(r.bounds for r in kept if r.status in ("ok", "fixable")) or (0.0,) * 4

        def header(size):
            return (struct.pack(">7i", 9994, 0, 0, 0, 0, 0, size // 2)
                    + struct.pack("<2i8d", 1000, a.shape_type, *bbox,
                                  *(z_range or (0.0, 0.0)), *(m_range or (0.0, 0.0))))
        f.seek(0)
        f.write(header(pos))
    with open(shx_out, "wb") as f:
        f.write(header(100 + 4 * len(index)))
        f.write(struct.pack(">%di" % len(index), *index))


def _table_header(source, n_rows):
    return source[:4] + struct.pack("<I", n_rows) + source[8:]


def _write_new_table(path, kept):
    """Fresh table: a new id, and the shape's position in the damaged file."""
    names = (b"id", b"orig_rec")
    header = struct.pack("<4BIHH", 3, 126, 1, 1, len(kept), 32 + 32 * len(names) + 1, 1 + 10 * len(names))
    header += b"\0" * 20
    for name in names:
        header += name.ljust(11, b"\0") + b"N" + b"\0" * 4 + bytes((10, 0)) + b"\0" * 14
    with open(path, "wb") as f:
        f.write(header + b"\x0d")
        for i, rec in enumerate(kept, 1):
            f.write(b" %10d%10d" % (i, rec.slot + 1))
        f.write(b"\x1a")


def _write_all_rows(a, path):
    """Save every surviving table row, untouched and in order, as a stand-alone table."""
    table = a.table
    with open(path, "wb") as f:
        f.write(_table_header(table.header, len(table.rows)))
        for row in table.rows:
            f.write(_clean_flag(a.dbf[row:row + table.row_size]))
        f.write(b"\x1a")


def _clean_flag(row):
    return row if row[:1] in (b" ", b"*") else b" " + row[1:]


def _write_matched_table(a, path, kept, renumber):
    """Write the original rows of the kept shapes. Returns (rows left blank, values renumbered)."""
    table, blanks, renumbered = a.table, 0, 0
    header, row_size, field = table.header, table.row_size, None
    if renumber:
        matches = [k for k, f in enumerate(table.fields) if f[0].lower() == renumber.lower()]
        if not matches:
            raise ShapefileError("There is no column called '%s'." % renumber)
        column = matches[0]
        field = table.fields[column]
        if field[1] not in "NF":
            raise ShapefileError("Column '%s' does not hold numbers." % renumber)

    rows = []
    for rec in kept:
        if rec.slot < len(table.rows):
            start = table.rows[rec.slot]
            rows.append(_clean_flag(a.dbf[start:start + row_size]))
        else:
            rows.append(b" " * row_size)
            blanks += 1

    if field:
        _, _, offset, width, decimals = field
        values = [r[offset:offset + width] for r in rows]
        targets = [i for i, v in enumerate(values) if _is_overflow(v)]
        # Start above the highest surviving number so that no value is used twice.
        highest = 0
        for v in values:
            try:
                number = float(v)
            except ValueError:
                continue
            if isfinite(number):
                highest = max(highest, int(number))
        fresh = {i: b"%.*f" % (decimals, highest + n) for n, i in enumerate(targets, 1)}
        renumbered = len(fresh)
        new_width = max([width] + [len(v) for v in fresh.values()])
        if new_width > 255 or row_size + new_width - width > 0xFFFF:
            raise ShapefileError("Column '%s' cannot be made wide enough." % renumber)
        rows = [r[:offset] + fresh.get(i, values[i]).rjust(new_width) + r[offset + width:]
                for i, r in enumerate(rows)]
        if new_width != width:
            row_size += new_width - width
            at = 32 + 32 * column + 16
            header = header[:at] + bytes((new_width,)) + header[at + 1:]
            header = header[:10] + struct.pack("<H", row_size) + header[12:]

    with open(path, "wb") as f:
        f.write(_table_header(header, len(rows)))
        f.writelines(rows)
        f.write(b"\x1a")
    return blanks, renumbered


def repair(shp_path, out_dir=None, drop_nulls=True, drop_corrupt=True,
           attributes=ATTR_AUTO, renumber_field=None, progress=None):
    """Write a repaired copy of a shapefile. The original is only ever read.

    out_dir         target folder; default is a new ``fixed`` folder beside the original
    drop_nulls      leave out shapes that are empty
    drop_corrupt    leave out corrupt shapes; if False they become empty shapes, so
                    their attribute rows survive (and drop_nulls does not remove them)
    attributes      ATTR_AUTO, ATTR_KEEP or ATTR_REBUILD
    renumber_field  numeric column whose ``*****`` values get new, unused numbers

    Returns a summary dict. The result is checked again before it is put in place.
    """
    if attributes not in (ATTR_AUTO, ATTR_KEEP, ATTR_REBUILD):
        raise ValueError("unknown attributes mode: %r" % (attributes,))
    progress = _throttled(progress)
    shp_path = os.path.abspath(shp_path)
    source_dir, filename = os.path.split(shp_path)
    name = os.path.splitext(filename)[0]
    out_dir = os.path.abspath(out_dir) if out_dir else default_output_dir(shp_path)
    if os.path.realpath(out_dir) == os.path.realpath(source_dir):
        raise ShapefileError("Choose a folder other than the one holding the original.")

    with _analyse(shp_path, lambda v: progress(0.5 * v)) as a:
        kept, dropped = [], []
        for rec in a.records:
            if rec.status == "null" and drop_nulls:
                dropped.append((rec.slot + 1, "empty shape"))
            elif rec.status == "corrupt" and drop_corrupt:
                dropped.append((rec.slot + 1, rec.reason))
            else:
                kept.append(rec)
        if not any(rec.status in ("ok", "fixable") for rec in kept):
            raise ShapefileError("No usable shapes are left in this file, so there is nothing to save.")
        reuse = a.table is not None and (
            attributes == ATTR_KEEP or (attributes == ATTR_AUTO and a.aligned))

        written = [".shp", ".shx", ".dbf"]
        side_table = None
        if a.table is not None and not reuse and a.table.rows:
            side_table = "_original_rows.dbf"
            written.append(side_table)
        sidecars = [(find_sidecar(shp_path, ext), ext) for ext in COPIED_SIDECARS]
        sidecars = [(src, ext) for src, ext in sidecars if src]
        cpg = next((src for src, ext in sidecars if ext == ".cpg"), None)
        if side_table and cpg:
            sidecars.append((cpg, "_original_rows.cpg"))
        targets = [name + ext for ext in written + [ext for _, ext in sidecars]]
        taken = [t for t in targets if os.path.exists(os.path.join(out_dir, t))]
        if taken:
            raise ShapefileError("%s already exists in %s. Choose another folder." % (taken[0], out_dir))

        # Work in a temporary folder so that a failure never leaves a half-written shapefile.
        created = not os.path.isdir(out_dir)
        os.makedirs(out_dir, exist_ok=True)
        work = os.path.join(out_dir, ".%s.part-%d" % (name, os.getpid()))
        moved = []
        try:
            os.mkdir(work)
            base = os.path.join(work, name)
            _write_shapes(a, kept, base + ".shp", base + ".shx", lambda f: progress(50 + 25 * f))
            blanks = renumbered = 0
            if reuse:
                blanks, renumbered = _write_matched_table(a, base + ".dbf", kept, renumber_field)
            else:
                _write_new_table(base + ".dbf", kept)
                if side_table:
                    _write_all_rows(a, base + side_table)
            for src, ext in sidecars:
                shutil.copyfile(src, base + ext)
            check = diagnose(base + ".shp", lambda v: progress(75 + 0.25 * v))
            if (check["shapes"] != len(kept) or check["shx_entries"] != len(kept)
                    or check["dbf_rows"] != len(kept) or check["dbf_header_rows"] != len(kept)
                    or check["corrupt_shapes"] or check["fixable_shapes"] or check["cut_short"]):
                raise ShapefileError("The repaired copy did not pass its own check, so nothing was saved.")
            for target in targets:
                os.replace(os.path.join(work, target), os.path.join(out_dir, target))
                moved.append(os.path.join(out_dir, target))
        except BaseException:
            for path in moved:
                os.remove(path)
            shutil.rmtree(work, ignore_errors=True)
            if created and not os.listdir(out_dir):
                os.rmdir(out_dir)
            raise
        os.rmdir(work)

        if reuse:
            note = "Original attributes kept: %s." % a.align_reason if a.aligned else (
                "Original attributes kept in file order as you asked, but they may belong to other shapes: %s."
                % a.align_reason)
        else:
            note = "New attribute table with 'id' and 'orig_rec' (position in the damaged file)"
            note += "." if attributes == ATTR_REBUILD else ": %s." % a.align_reason
        return {
            "output": os.path.join(out_dir, name + ".shp"),
            "kept": len(kept),
            "dropped": dropped,
            "fixed": [(r.slot + 1, r.reason) for r in kept if r.status == "fixable"],
            "emptied": [r.slot + 1 for r in kept if r.status == "corrupt"],
            "lost_shapes": a.lost,
            "cut_short": a.cut_short,
            "attributes_kept": reuse,
            "attributes_certain": reuse and a.aligned,
            "attributes": note,
            "side_table": os.path.join(out_dir, name + side_table) if side_table else None,
            "blank_rows": blanks,
            "renumbered": renumbered,
            "remaining_problems": check["problems"],
        }

# Dr Shp

**Broken shapefile? Let the doctor see it.** Dr Shp finds what is wrong, fixes the
damage, and removes empty shapes and corrupt geometry. Your original file stays
untouched.

A shapefile is really several files that must agree shape for shape: `.shp`
(geometry), `.shx` (index) and `.dbf` (attributes). An interrupted save, a USB
stick pulled out early or a sync program can break that agreement, and then the
layer opens wrongly or not at all.

## Install

From QGIS (once it is published):

1. *Plugins → Manage and Install Plugins → All*.
2. Search for **Dr Shp** and click *Install Plugin*.

From a ZIP file: *Plugins → Manage and Install Plugins → Install from ZIP*.

QGIS 3.22 or newer is needed, including QGIS 4. No extra Python packages are
needed.

## Usage

Open it with its toolbar button or from *Vector → Dr Shp*.

1. Choose the `.shp` file.
2. **Diagnose** lists the problems in plain language. It changes nothing.
3. **Repair** writes a new copy, by default in a `fixed` folder beside the
   original, and can add it to the map. The original is never changed and
   earlier repairs are never overwritten.

## What it finds and what Repair does

| Problem | Repair |
|---|---|
| `.shp` cut short | Keeps every complete shape |
| Damaged stretch inside the `.shp` | Skips it and carries on with the next intact shape |
| Wrong file length, shape type or extent in the header | Rewritten from the shapes |
| `.shx` missing, unreadable or wrong | Rebuilt |
| Garbage coordinates, impossible part lists | Shape removed, or emptied so its row is kept |
| Empty shapes | Removed, unless you untick the option |
| Ring not closed, wrong bounding box on a shape | Fixed |
| Wrong row count or misplaced end-of-file mark in the `.dbf` | Fixed |
| Numbers stored as `*****` | Optional: new numbers that are not already in use |

## Attributes

A shapefile links rows to shapes only by their order, so one missing row can put
every later row on the wrong shape. By default the plugin keeps the original
rows only when the row counts, record numbers and end-of-file marks explain any
difference. If they do not, it writes a new table with two columns: `id`, and
`orig_rec`, the shape's position in the damaged file. The original rows are
saved as `<name>_original_rows.dbf` so that you can match them yourself. You can
also tell it to keep the rows in file order anyway.

## Limits

* Shapes and numbers that are no longer in the file cannot be recovered.
* No check can prove that every row belongs to its shape in a file damaged in
  several places. Compare a few features with a source you trust.
* A ring is closed with a straight line. Check the shapes listed as fixed.
* It repairs the file structure. For self-intersections and similar faults, run
  *Fix geometries* in QGIS on the repaired layer.
* Many programs, QGIS included, store an empty number as `*****`, so asterisks
  do not always mean that a number was lost.

## Use without QGIS

`core.py` needs only Python 3.9 or newer:

```python
from dr_shp import core
print(core.diagnose("parcels.shp"))
print(core.repair("parcels.shp", renumber_field="id"))
```

## Author and contact

**Kenneth Nondo**, Zambia

* Email: kennethnondo@gmail.com
* Phone: +260 978 848 337
* Issues and suggestions: https://github.com/keinny/dr-shp/issues

## License

Copyright © 2026 Kenneth Nondo. This program is free software. You can
redistribute it and/or modify it under the terms of the GNU General Public
License as published by the Free Software Foundation, either version 2 of the
License or (at your option) any later version. See `LICENSE`.

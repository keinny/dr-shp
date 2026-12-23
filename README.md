# Dr Shp

**Broken shapefile? Let the doctor see it.** Dr Shp finds what is wrong, fixes the
damage, and removes empty shapes and corrupt geometry. Your original file stays
untouched.

A free plugin for QGIS 3.22 and newer, including QGIS 4.

![The Dr Shp window](docs/screenshot.png)

The plugin is in [`dr_shp/`](dr_shp/). Its
[README](dr_shp/README.md) covers installation, usage and limits.

## Build the release ZIP

```bash
./make_zip.sh
```

This writes `dr_shp-<version>.zip`, with the plugin folder at the zip
root, ready to upload to https://plugins.qgis.org.

## Tests

```bash
python3 -m unittest dr_shp.test.test_core
QT_QPA_PLATFORM=offscreen python3 -m unittest dr_shp.test.test_dialog
```

The first needs only Python. The second needs the Python that QGIS uses. All
test files are made up and are created while the tests run.

## Author

Kenneth Nondo (kennethnondo@gmail.com, +260 978 848 337).
Licensed under GPL-2.0-or-later; see [LICENSE](LICENSE).

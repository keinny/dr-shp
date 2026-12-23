#!/bin/sh
# SPDX-FileCopyrightText: 2026 Kenneth Nondo
# SPDX-License-Identifier: GPL-2.0-or-later
# Build dr_shp-<version>.zip for plugins.qgis.org (plugin folder at the zip root).
set -e
cd "$(dirname "$0")"
VERSION=$(sed -n 's/^version=//p' dr_shp/metadata.txt)
OUT="dr_shp-$VERSION.zip"
rm -f "$OUT"
find dr_shp -name __pycache__ -prune -exec rm -rf {} +
zip -rqX "$OUT" dr_shp -x '*/__pycache__/*' '*.pyc' '*/.*' '*~' '*.bak'
echo "Wrote $OUT"

#!/usr/bin/env bash
# The zip is byte-identical for the same sources: files are sorted and share one timestamp.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
stage="$root/dist/relay-api"
wheels="$root/dist/wheels"
zip_path="$root/dist/relay-api.zip"

rm -rf "$stage" "$wheels" "$zip_path"
mkdir -p "$stage" "$wheels"

for package in domain store api; do
  uv build --wheel --out-dir "$wheels" "$root/packages/$package" >/dev/null
done

uv pip install -q \
  --python-platform aarch64-manylinux2014 \
  --python-version 3.13 \
  --target "$stage" \
  --no-compile \
  "$wheels"/*.whl

rm -rf "$stage/bin"
find "$stage" -name uv_cache.json -delete
find "$stage" -name RECORD -exec sed -i.bak '/uv_cache.json/d' {} +
find "$stage" -name RECORD.bak -delete
find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$stage" -exec touch -t 202001010000 {} +

(cd "$stage" && find . -type f | LC_ALL=C sort | zip -q -X -@ "$zip_path")

echo "$zip_path"
du -h "$zip_path" | cut -f1

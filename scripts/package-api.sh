#!/usr/bin/env bash
# Dependencies come from uv.lock, so the zip is byte-identical for the same sources and lock.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
stage="$root/dist/relay-api"
wheels="$root/dist/wheels"
zip_path="$root/dist/relay-api.zip"
requirements="$root/dist/requirements.txt"

rm -rf "$stage" "$wheels" "$zip_path" "$requirements"
mkdir -p "$stage" "$wheels"

for package in domain routing store lifecycle notify api; do
  uv build --wheel --out-dir "$wheels" "$root/packages/$package" >/dev/null
done

uv export --frozen --package relay-api --no-dev --no-emit-workspace --no-header \
  --project "$root" --output-file "$requirements" >/dev/null

uv pip install -q \
  --python-platform aarch64-manylinux2014 \
  --python-version 3.13 \
  --target "$stage" \
  --no-compile \
  --require-hashes \
  --requirements "$requirements"

uv pip install -q \
  --python-platform aarch64-manylinux2014 \
  --python-version 3.13 \
  --target "$stage" \
  --no-compile \
  --no-deps \
  "$wheels"/*.whl

rm -rf "$stage/bin"
find "$stage" -name uv_cache.json -delete
find "$stage" -name RECORD -exec sed -i.bak '/uv_cache.json/d' {} +
find "$stage" -name RECORD.bak -delete
find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$stage" -type d -exec chmod 755 {} +
find "$stage" -type f ! -perm -u+x -exec chmod 644 {} +
find "$stage" -type f -perm -u+x -exec chmod 755 {} +
find "$stage" -exec touch -t 202001010000 {} +

# An installed relay asks for no zip program, so its interpreter stands in for one.
(
  cd "$stage"
  find . -type f | LC_ALL=C sort |
    if command -v zip >/dev/null; then
      zip -q -X -@ "$zip_path"
    else
      "${PYTHON:-python3}" -c 'import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as archive:
    for name in sys.stdin.read().splitlines():
        archive.write(name)' "$zip_path"
    fi
)

limit=$((45 * 1024 * 1024))
bytes="$(wc -c <"$zip_path" | tr -d ' ')"
echo "$zip_path"
awk -v b="$bytes" 'BEGIN { printf "%d bytes, %.1f MB\n", b, b / 1048576 }'
if [ "$bytes" -gt "$limit" ]; then
  echo "relay-api.zip is over the 45 MB limit (Lambda's direct upload cap is 50 MB)" >&2
  exit 1
fi

#!/usr/bin/env bash
# Package the files the simulator instance downloads at boot into
# isaac-sim-assets.zip, print its SHA-256, and optionally upload it.
#
#   ./build-assets.sh                         # writes ../dist/isaac-sim-assets.zip
#   ./build-assets.sh s3://bucket/prefix/     # also uploads it (prefix must end in /)
#
# Pass the printed SHA-256 to the stack as HelperBundleSha256. The instance runs
# the bundle as root and refuses a file with a different checksum.
# The zip is reproducible: the same files always give the same SHA-256.
#
# The zip unpacks into /opt/pai-sim on the instance:
#   sim/      Isaac Sim app and the MCAP episode writer
#   scripts/  bootstrap, start/stop, idle-stop, upload and check helpers
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
OUT=$HERE/dist/isaac-sim-assets.zip
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$HERE/dist" "$STAGE"
rm -f "$OUT"
(cd "$HERE" && tar -cf - --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' \
  --exclude='scripts/build-assets.sh' --exclude='scripts/deploy-stack.sh' sim scripts) | tar -xf - -C "$STAGE"
# Same files -> same zip: fixed timestamps, permissions and file order.
find "$STAGE" -exec touch -h -t 202001010000 {} +
find "$STAGE" -type d -exec chmod 755 {} + && find "$STAGE" -type f -exec chmod 644 {} +
find "$STAGE/scripts" -type f \( -name '*.sh' \) -exec chmod 755 {} +
(cd "$STAGE" && find sim scripts | LC_ALL=C sort | zip -q -X -D "$OUT" -@)
unzip -l "$OUT"
echo "SHA-256 $(shasum -a 256 "$OUT" | cut -d' ' -f1)"
if [ -n "${1:-}" ]; then
  case "$1" in s3://*/) ;; *) echo "destination must look like s3://bucket/prefix/" >&2; exit 2 ;; esac
  aws s3 cp "$OUT" "${1}isaac-sim-assets.zip"
fi

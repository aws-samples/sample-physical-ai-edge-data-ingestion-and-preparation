#!/usr/bin/env bash
# Build dist/workshop-assets.zip: the files the stack needs in the participant's
# account (Greengrass component artifacts + recipes, processing image source).
# The stack's WorkshopAssets custom resource reads it from AssetsBucketName/AssetsBucketPrefix.
#
# Usage:  scripts/build-assets.sh
# Upload: attach it to a GitHub release (set AssetsUrl) or upload it to your own bucket (see the comment below).
#         Own test bucket: aws s3 cp dist/workshop-assets.zip s3://<bucket>/<prefix>workshop-assets.zip
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/dist/workshop-assets.zip"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

for c in teleop-recorder episode-uploader; do
  mkdir -p "$STAGE/components/$c/artifacts"
  cp "$ROOT/components/$c/recipe.yaml" "$STAGE/components/$c/"
  cp "$ROOT/components/$c/artifacts/"*.py "$STAGE/components/$c/artifacts/"
done
# Simulator (B.2, digital twin): the stack template and the files the instance reads at boot.
SIM="$ROOT/simulation/isaac-sim"
mkdir -p "$STAGE/simulator/sim" "$STAGE/simulator/scripts"
cp "$SIM/infra/isaac-sim-stack.yaml" "$STAGE/simulator/"
cp "$SIM/sim/"*.py "$STAGE/simulator/sim/"
for f in "$SIM/scripts/"*; do
  case "$(basename "$f")" in build-assets.sh|deploy-stack.sh) ;; *) cp "$f" "$STAGE/simulator/scripts/" ;; esac
done
mkdir -p "$STAGE/processing"
cp "$ROOT/processing/Dockerfile" "$ROOT/processing/requirements.txt" \
   "$ROOT/processing/convert_mcap_to_lerobot.py" "$STAGE/processing/"

mkdir -p "$ROOT/dist"
rm -f "$OUT"
# Same files -> same zip -> same SHA-256 (the template checks it): fixed timestamps,
# permissions and file order.
find "$STAGE" -exec touch -h -t 202001010000 {} +
find "$STAGE" -type d -exec chmod 755 {} + && find "$STAGE" -type f -exec chmod 644 {} +
(cd "$STAGE" && find components processing simulator | LC_ALL=C sort | zip -q -X -D "$OUT" -@)
SHA=$(shasum -a 256 "$OUT" | cut -d' ' -f1)
echo "Built $OUT"
echo "SHA-256 $SHA"
# Keep the template's Mappings.Assets.Bundle.Sha256 in sync with the bundle.
TEMPLATE="$ROOT/template.yaml"
python3 - "$TEMPLATE" "$SHA" <<'PY'
import re, sys
p, sha = sys.argv[1], sys.argv[2]
s = open(p).read()
s2 = re.sub(r"(  Assets:\n    Bundle:\n      Sha256: )[0-9a-f]+", r"\g<1>" + sha, s)
if s2 != s:
    open(p, "w").write(s2)
    print("Updated the bundle SHA-256 in template.yaml")
PY
unzip -l "$OUT" | tail -n +4 | sed '$d' | sed '$d' | awk '{print "  " $4}'

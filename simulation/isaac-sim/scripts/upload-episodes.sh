#!/usr/bin/env bash
# Check and upload recorded episodes, then announce each one on IoT Core.
#
#   sudo /opt/pai-sim/scripts/upload-episodes.sh            # upload all new episodes
#   sudo /opt/pai-sim/scripts/upload-episodes.sh --dry-run  # only check them
#   sudo /opt/pai-sim/scripts/upload-episodes.sh --no-iot   # skip the metadata message
#
# For each finished episode in /opt/pai-sim/episodes/*.mcap:
#   1. check-episode.py confirms the Part C converter can read it
#   2. upload to s3://$EPISODE_BUCKET/raw-episodes/<file>
#   3. publish {"episode_id", "task", "num_frames", "s3_uri"} to
#      physical-ai/episodes/<IoTThingName>/<episode_id> (IoTThingName: output of the
#      Part A stack WORKSHOP_STACK), which the Part A IoT rule stores
#      under metadata/ in the same bucket
#   4. move the file to episodes/uploaded/ so it is not uploaded twice
# Files still being recorded end in .mcap.part and are ignored.
set -euo pipefail

ROOT=${PAI_SIM_ROOT:-/opt/pai-sim}
# shellcheck disable=SC1091
source "$ROOT/sim.env"
REGION=${WORKSHOP_REGION:-$AWS_REGION}
PY=$ROOT/venv/bin/python
EP=$ROOT/episodes
DRY=0; IOT=1
for a in "$@"; do
  case "$a" in --dry-run) DRY=1 ;; --no-iot) IOT=0 ;; *) echo "unknown option $a" >&2; exit 2 ;; esac
done

shopt -s nullglob
files=("$EP"/*.mcap)
if [ ${#files[@]} -eq 0 ]; then
  echo "No finished episodes in $EP. Record one in the simulator (Enter to start, Enter to save)."
  exit 0
fi

"$PY" "$ROOT/scripts/check-episode.py" "${files[@]}"
[ "$DRY" -eq 1 ] && { echo "Dry run: nothing uploaded."; exit 0; }

ENDPOINT=""
if [ "$IOT" -eq 1 ]; then
  ENDPOINT=$(aws iot describe-endpoint --region "$REGION" --endpoint-type iot:Data-ATS \
    --query endpointAddress --output text 2>/dev/null) || { echo "IoT endpoint not found; skipping metadata"; IOT=0; }
fi
THING=""
if [ "$IOT" -eq 1 ]; then
  STACK=${WORKSHOP_STACK:-pai-edge-workshop}
  THING=$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='IoTThingName'].OutputValue | [0]" --output text 2>/dev/null) || THING=""
  if [ -z "$THING" ] || [ "$THING" = None ]; then
    echo "No IoTThingName output on stack $STACK in $REGION; skipping metadata (episodes are still uploaded)"
    IOT=0
  fi
fi

mkdir -p "$EP/uploaded"
for f in "${files[@]}"; do
  name=$(basename "$f")
  uri="s3://$EPISODE_BUCKET/raw-episodes/$name"
  aws s3 cp --region "$REGION" --only-show-errors "$f" "$uri"
  echo "uploaded  $uri"
  if [ "$IOT" -eq 1 ]; then
    payload=$("$PY" - "$f" "$uri" <<'PY'
import json, sys
from mcap.reader import make_reader
meta = {}
with open(sys.argv[1], "rb") as fh:
    for _s, ch, msg in make_reader(fh).iter_messages(topics=["/episode/metadata"]):
        meta = json.loads(msg.data)
print(json.dumps({"episode_id": meta.get("episode_id"), "task": meta.get("task"),
                  "num_frames": meta.get("num_frames"), "robot_type": meta.get("robot_type"),
                  "s3_uri": sys.argv[2]}))
PY
)
    id=$(printf '%s' "$payload" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["episode_id"])')
    aws iot-data publish --region "$REGION" --endpoint-url "https://$ENDPOINT" \
      --topic "physical-ai/episodes/$THING/$id" --cli-binary-format raw-in-base64-out --payload "$payload"
    echo "announced physical-ai/episodes/$THING/$id"
  fi
  mv "$f" "$EP/uploaded/"
done
echo "Done. List them with: aws s3 ls s3://$EPISODE_BUCKET/raw-episodes/ --region $REGION"

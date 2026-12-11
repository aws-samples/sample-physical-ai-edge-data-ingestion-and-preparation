#!/usr/bin/env bash
# Run sim/replay_episodes.py in the Isaac Sim image (stops the teleop app while it runs).
#   sudo /opt/pai-sim/scripts/replay.sh --camera-check
#   sudo /opt/pai-sim/scripts/replay.sh episodes/uploaded/a.mcap episodes/uploaded/b.mcap
set -euo pipefail
ROOT=/opt/pai-sim
# shellcheck disable=SC1091
source "$ROOT/compose.env"
OUT=$ROOT/episodes/replayed
mkdir -p "$OUT"; chown 1234:1234 "$OUT"
"$ROOT/scripts/start-sim.sh" down >/dev/null 2>&1 || true
# Keep the idle-stop timer from stopping the instance during a long replay.
( while sleep 120; do date +%s > /var/lib/pai-sim/last-active; done ) &
KEEPALIVE=$!
trap 'kill $KEEPALIVE 2>/dev/null' EXIT
ARGS=(); for a in "$@"; do case "$a" in episodes/*) ARGS+=("/pai-sim/$a") ;; *) ARGS+=("$a") ;; esac; done
docker run --rm --gpus all --network=host -u 1234:1234 -e ACCEPT_EULA=Y -e PRIVACY_CONSENT=Y \
  -e PAI_ROBOT_DIR=/pai-sim/robot -e PAI_USD_DIR=/pai-sim/usd \
  -v "$ISAAC_SIM_DATA/cache/main:/isaac-sim/.cache:rw" -v "$ISAAC_SIM_DATA/cache/computecache:/isaac-sim/.nv/ComputeCache:rw" \
  -v "$ISAAC_SIM_DATA/cache/kit:/isaac-sim/kit/cache:rw" -v "$ISAAC_SIM_DATA/logs:/isaac-sim/.nvidia-omniverse/logs:rw" \
  -v "$ISAAC_SIM_DATA/config:/isaac-sim/.nvidia-omniverse/config:rw" -v "$ISAAC_SIM_DATA/data:/isaac-sim/.local/share/ov/data:rw" \
  -v "$ROOT/sim:/pai-sim/sim:ro" -v "$ROOT/vendor/SO-ARM100/Simulation/SO101:/pai-sim/robot:ro" \
  -v "$ROOT/usd:/pai-sim/usd:rw" -v "$ROOT/episodes:/pai-sim/episodes:rw" \
  --entrypoint /isaac-sim/python.sh "$ISAAC_SIM_IMAGE" /pai-sim/sim/replay_episodes.py "${ARGS[@]}" --out /pai-sim/episodes/replayed 2>&1 \
  | grep -E "^\[replay\]|Traceback|Error:|File \"/pai-sim" || true
"$ROOT/scripts/start-sim.sh" up >/dev/null 2>&1 || true
# Copy results to s3://<bucket>/replayed-episodes/ (episodes, preview frames, summary).
# shellcheck disable=SC1091
source "$ROOT/sim.env"
aws s3 cp --region "${WORKSHOP_REGION:-$AWS_REGION}" --recursive --only-show-errors "$OUT" "s3://$EPISODE_BUCKET/replayed-episodes/" \
  && echo "[replay] copied to s3://$EPISODE_BUCKET/replayed-episodes/"

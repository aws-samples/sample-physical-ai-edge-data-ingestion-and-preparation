#!/usr/bin/env bash
# Start, stop, restart or check the Isaac Sim + web viewer containers.
#
#   sudo /opt/pai-sim/scripts/start-sim.sh up        # start (used by pai-sim.service)
#   sudo /opt/pai-sim/scripts/start-sim.sh down      # stop
#   sudo /opt/pai-sim/scripts/start-sim.sh restart   # restart Isaac Sim (e.g. after a crash)
#   sudo /opt/pai-sim/scripts/start-sim.sh wait [N]  # wait up to N minutes until the stream is ready
#   sudo /opt/pai-sim/scripts/start-sim.sh status
#   sudo /opt/pai-sim/scripts/start-sim.sh logs      # follow the Isaac Sim log
#
# Mode: if /opt/pai-sim/sim/so101_teleop.py exists, Isaac Sim runs the SO-101
# teleop app. Otherwise (or with SIM_MODE=stock) it runs the stock Isaac Sim
# streaming app, which is useful to test the stream on its own.
set -euo pipefail

ROOT=/opt/pai-sim
# shellcheck disable=SC1091
source "$ROOT/sim.env"
APP=$ROOT/sim/so101_teleop.py
MODE=${SIM_MODE:-$([ -f "$APP" ] && echo teleop || echo stock)}
OVERRIDE=$ROOT/compose.override.yml

write_override() {
  if [ "$MODE" = teleop ]; then
    cat > "$OVERRIDE" <<EOF
services:
  isaac-sim:
    entrypoint: ["/isaac-sim/python.sh", "/pai-sim/sim/so101_teleop.py"]
    environment:
      - PAI_ROBOT_DIR=/pai-sim/robot
      - PAI_USD_DIR=/pai-sim/usd
      - PAI_EPISODE_DIR=/pai-sim/episodes
    volumes:
      - $ROOT/sim:/pai-sim/sim:ro
      - $ROOT/vendor/SO-ARM100/Simulation/SO101:/pai-sim/robot:ro
      - $ROOT/usd:/pai-sim/usd:rw
      - $ROOT/episodes:/pai-sim/episodes:rw
    healthcheck:
      test: ["CMD-SHELL", "test -f /tmp/pai-sim-ready"]
      interval: 15s
      timeout: 5s
      start_period: 180s
      retries: 3
EOF
  else
    printf 'services:\n  isaac-sim: {}\n' > "$OVERRIDE"
  fi
}

compose() {
  docker compose --env-file "$ROOT/compose.env" -p pai-sim \
    -f "$ROOT/vendor/IsaacSim/tools/docker/docker-compose.yml" -f "$OVERRIDE" "$@"
}

health() { docker inspect --format '{{.State.Health.Status}}' pai-sim-isaac-sim-1 2>/dev/null || echo missing; }

case "${1:-status}" in
  up)
    write_override
    echo "Starting Isaac Sim in '$MODE' mode"
    # Start only Isaac Sim here. The web viewer depends on Isaac Sim being
    # healthy, which takes minutes on first start; 'wait' starts it once ready.
    compose up -d --no-deps isaac-sim
    if [ "$(health)" = healthy ]; then compose up -d --no-deps web-viewer; fi
    ;;
  diagnose)
    echo "--- container state"; docker ps -a --format '{{.Names}}  {{.Status}}' || true
    echo "--- isaac-sim log (last 80 lines)"; docker logs --tail 80 pai-sim-isaac-sim-1 2>&1 || true
    latest=$(ls -t "$ROOT"/data/logs/Kit/*/*/kit_*.log 2>/dev/null | head -1)
    [ -n "$latest" ] && { echo "--- $latest (errors)"; grep -E "\[Error\]|Traceback|Error:" "$latest" | tail -30; }
    ;;
  down)
    write_override
    compose down
    ;;
  restart)
    write_override
    compose up -d --force-recreate isaac-sim
    ;;
  wait)
    now=$(date +%s)
    wait_min="${2:-30}"
    deadline=$(( now + wait_min * 60 ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
      state=$(health)
      if [ "$state" = healthy ]; then
        write_override
        compose up -d --no-deps web-viewer
        for _ in $(seq 1 30); do curl -fsS -o /dev/null http://localhost:8210/ && { echo "Stream ready"; exit 0; }; sleep 5; done
        echo "Isaac Sim is ready but the web viewer is not answering on port 8210" >&2
        exit 1
      fi
      if [ "$(docker inspect --format '{{.RestartCount}}' pai-sim-isaac-sim-1 2>/dev/null || echo 0)" -ge 3 ]; then
        echo "Isaac Sim has crashed 3 times; giving up" >&2
        "$0" diagnose >&2
        exit 1
      fi
      sleep 30
    done
    echo "Timed out waiting for Isaac Sim (state: $(health))" >&2
    docker logs --tail 50 pai-sim-isaac-sim-1 >&2 || true
    exit 1
    ;;
  status)
    echo "Mode: $MODE   Isaac Sim: $(health)   Desktop: http://localhost:8080 (through the TunnelCommand tunnel)"
    compose ps
    ;;
  logs)
    docker logs -f --tail 100 pai-sim-isaac-sim-1
    ;;
  *)
    echo "usage: $0 up|down|restart|wait [minutes]|status|logs|diagnose" >&2
    exit 2
    ;;
esac

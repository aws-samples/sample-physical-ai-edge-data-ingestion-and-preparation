#!/usr/bin/env bash
# Create (start) or close (stop) the simulator's remote desktop session.
# Run by pai-sim-desktop.service at boot, after the Amazon DCV server.
#
#   desktop.sh start | stop | status
set -uo pipefail
SESSION=pai-sim
case "${1:-status}" in
  start)
    for _ in $(seq 1 60); do
      dcv list-sessions 2>/dev/null | grep -q "'$SESSION'" && { echo "Session $SESSION is running"; exit 0; }
      dcv create-session --type virtual --owner ubuntu --name "Isaac Sim" \
        --init /opt/pai-sim/scripts/desktop-session.sh "$SESSION" 2>/dev/null && { echo "Created session $SESSION"; exit 0; }
      sleep 5   # the DCV server takes a moment to accept requests after it starts
    done
    echo "Could not create the remote desktop session" >&2
    exit 1
    ;;
  stop) dcv close-session "$SESSION" 2>/dev/null || true ;;
  status) dcv list-sessions; dcv list-connections "$SESSION" 2>/dev/null || true ;;
  *) echo "usage: desktop.sh start|stop|status" >&2; exit 2 ;;
esac

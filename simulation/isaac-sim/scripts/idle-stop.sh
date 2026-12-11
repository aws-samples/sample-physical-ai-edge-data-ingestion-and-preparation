#!/usr/bin/env bash
# Stop this instance when no browser has been connected to the simulator for
# IDLE_STOP_MINUTES (from /opt/pai-sim/sim.env). Run every 5 minutes by
# pai-sim-idle.timer. The instance is stopped, not terminated, so you can start
# it again from the EC2 console and continue where you left off.
#
# "In use" means: someone is connected to the remote desktop (port 8080, the proxy in
# front of Amazon DCV on 8443, reached through the Session Manager tunnel), or a Session
# Manager session (shell or tunnel) is open. The viewer's own connections are local and
# don't count.
set -euo pipefail

# shellcheck disable=SC1091
source /opt/pai-sim/sim.env
STATE=/var/lib/pai-sim/last-active
LIMIT_MIN=${IDLE_STOP_MINUTES:-60}

[ "$LIMIT_MIN" -eq 0 ] && exit 0
mkdir -p "$(dirname "$STATE")"
now=$(date +%s)
[ -f "$STATE" ] || echo "$now" > "$STATE"
# The idle clock starts no earlier than this boot: after a stop/start, the time
# saved before the stop must not count (it would stop the instance right away).
boot=$(date -d "$(uptime -s)" +%s)
[ "$(cat "$STATE")" -lt "$boot" ] && echo "$boot" > "$STATE"

# The tunnel arrives through the local Session Manager agent, so count every DCV connection.
# (Chrome on the desktop keeps local connections to the viewer around the clock: not counted.)
viewers=$(ss -Htn state established '( sport = :8080 or sport = :8443 )' | wc -l)
shells=$(pgrep -fc 'ssm-session-worker' || true)

if [ "$viewers" -gt 0 ] || [ "${shells:-0}" -gt 0 ]; then
  echo "$now" > "$STATE"
  exit 0
fi

last_active=$(cat "$STATE")
idle_min=$(( (now - last_active) / 60 ))
if [ "$idle_min" -ge "$LIMIT_MIN" ]; then
  logger -t pai-sim "No simulator activity for ${idle_min} min; stopping the instance to save cost"
  echo "$now" > "$STATE"   # fresh idle clock after the next start
  systemctl stop pai-sim.service || true
  shutdown -h now
fi

#!/usr/bin/env bash
# Runs inside the Amazon DCV remote desktop session (user ubuntu): starts the desktop
# and opens the Isaac Sim web viewer in a Chrome app window. The viewer runs on this
# instance, so its WebRTC stream (TCP 49100, UDP 47998) never leaves the machine; you
# only see the remote desktop, over the Session Manager tunnel.
#
# Chrome waits until the viewer answers (Isaac Sim takes a few minutes after a start),
# and opens again if you close it.
(
  until curl -fsS -o /dev/null http://localhost:8210/; do sleep 10; done
  while true; do
    google-chrome --no-first-run --no-default-browser-check --password-store=basic \
      --disable-features=Translate --user-data-dir="$HOME/.pai-sim-chrome" \
      --start-maximized --app=http://localhost:8210 >/dev/null 2>&1
    sleep 3
  done
) &
exec startxfce4

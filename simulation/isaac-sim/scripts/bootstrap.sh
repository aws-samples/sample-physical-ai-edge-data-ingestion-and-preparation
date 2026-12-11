#!/usr/bin/env bash
# One-time setup of the Isaac Sim instance. Run by EC2 user data as root, after
# the helper bundle has been unzipped into /opt/pai-sim and /opt/pai-sim/sim.env
# has been written. Safe to re-run.
#
# Steps:
#   1. Check the GPU, NVENC, Docker, Compose and the NVIDIA container runtime
#   2. Fetch the SO-101 robot model and NVIDIA's web-viewer build files (pinned)
#   3. Pull the Isaac Sim image and build the web viewer
#   4. Install the remote desktop: Amazon DCV, a small desktop and Chrome
#   5. Install the pai-sim services and the idle-stop timer
#   6. Start Isaac Sim, wait until the stream is ready (shader warm-up), open the desktop
set -euo pipefail

ROOT=/opt/pai-sim
# shellcheck disable=SC1091
source "$ROOT/sim.env"

ISAAC_SIM_IMAGE=nvcr.io/nvidia/isaac-sim:6.2.0
# Commit of the IsaacSim tag v6.2.0 (a tag can be moved; a commit can't).
ISAACSIM_REF=74a9356b20250dd60337d90b4b4d913c9454d32b
SO101_REPO=https://github.com/TheRobotStudio/SO-ARM100.git
SO101_COMMIT=5f6d2b876a53a4872e405b991dd925556c9e38a4
RECOMMENDED_DRIVER=595.58.03
COMPOSE_VERSION=v2.40.3
DCV_PACKAGE=nice-dcv-ubuntu2404-x86_64
READY_TIMEOUT_MIN=55
SIM_UID=1234

log() { printf '[%(%H:%M:%S)T] %s\n' -1 "$*"; }
# On failure, print container logs: this output also goes to the EC2 console
# log, which survives even if the instance is terminated.
on_error() { log "bootstrap step failed (line $1); diagnostics follow"; [ -x "$ROOT/scripts/start-sim.sh" ] && "$ROOT/scripts/start-sim.sh" diagnose || true; }
trap 'on_error $LINENO' ERR
retry() { local n=0; until "$@"; do n=$((n + 1)); [ $n -ge 5 ] && return 1; log "retry $n: $*"; sleep $((n * 15)); done; }
version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }

# ---------------------------------------------------------------- 1. host
log "== 1/6 Checking GPU, Docker and the NVIDIA container runtime"
export DEBIAN_FRONTEND=noninteractive
# On first boot unattended-upgrades often holds the dpkg lock; wait for it instead of failing.
apt-get() { command apt-get -o DPkg::Lock::Timeout=900 "$@"; }
retry apt-get update -y
retry apt-get install -y --no-install-recommends git acl ca-certificates curl python3-venv
# Small venv for the host-side helpers (check-episode.py, upload-episodes.sh).
python3 -m venv "$ROOT/venv"
retry "$ROOT/venv/bin/pip" install --quiet "mcap==1.1.1" "defusedxml==0.7.1"

nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader
DRIVER=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1)
if version_ge "$DRIVER" "$RECOMMENDED_DRIVER"; then
  log "NVIDIA driver $DRIVER (Isaac Sim 6.2 recommends $RECOMMENDED_DRIVER)"
else
  log "WARNING: NVIDIA driver $DRIVER is older than the $RECOMMENDED_DRIVER that Isaac Sim 6.2 recommends."
fi
if ! ldconfig -p | grep -c libnvidia-encode >/dev/null; then  # not grep -q: early exit + pipefail = false failure
  log "ERROR: libnvidia-encode (NVENC) not found. Streaming needs an NVENC-capable GPU and driver."
  exit 1
fi

if ! command -v docker >/dev/null; then
  log "Installing Docker"
  curl -fsSL https://get.docker.com -o /tmp/get-docker.sh
  sh /tmp/get-docker.sh
fi
if ! docker compose version >/dev/null 2>&1; then
  log "Installing Docker Compose $COMPOSE_VERSION"
  mkdir -p /usr/local/lib/docker/cli-plugins
  curl -fsSL "https://github.com/docker/compose/releases/download/$COMPOSE_VERSION/docker-compose-linux-x86_64" \
    -o /usr/local/lib/docker/cli-plugins/docker-compose
  chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
fi
if ! command -v nvidia-ctk >/dev/null; then
  log "Installing the NVIDIA Container Toolkit"
  curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
    | gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
  curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
    | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
    > /etc/apt/sources.list.d/nvidia-container-toolkit.list
  retry apt-get update -y
  retry apt-get install -y nvidia-container-toolkit
fi
nvidia-ctk runtime configure --runtime=docker
systemctl restart docker
docker --version; docker compose version; nvidia-ctk --version | head -1

# ---------------------------------------------------------------- 2. sources
log "== 2/6 Fetching the SO-101 model ($SO101_COMMIT) and the Isaac Sim web viewer ($ISAACSIM_REF)"
sparse_clone() { # repo ref dest path
  rm -rf "$3"; mkdir -p "$3"
  git -C "$3" init -q
  git -C "$3" remote add origin "$1"
  git -C "$3" sparse-checkout set "$4"
  retry git -C "$3" fetch -q --depth 1 origin "$2"
  git -C "$3" checkout -q FETCH_HEAD
}
sparse_clone "$SO101_REPO" "$SO101_COMMIT" "$ROOT/vendor/SO-ARM100" Simulation/SO101
sparse_clone https://github.com/isaac-sim/IsaacSim.git "$ISAACSIM_REF" "$ROOT/vendor/IsaacSim" tools/docker
test -f "$ROOT/vendor/SO-ARM100/Simulation/SO101/so101_new_calib.urdf"
test -f "$ROOT/vendor/IsaacSim/tools/docker/docker-compose.yml"
# The STL meshes are stored in Git LFS in some revisions; make sure we got real files.
if head -c 40 "$ROOT/vendor/SO-ARM100/Simulation/SO101/assets/base_so101_v2.stl" | grep -q "git-lfs"; then
  log "ERROR: SO-101 meshes are Git LFS pointers, not mesh files."
  exit 1
fi

# Writable data for the container user (uid 1234), readable by participants.
DATA=$ROOT/data
mkdir -p "$DATA"/{cache/main,cache/computecache,cache/kit,config,data,logs,pkg} "$ROOT/hub-cache" \
  "$ROOT/episodes" "$ROOT/usd"
chown -R "$SIM_UID:$SIM_UID" "$DATA" "$ROOT/hub-cache" "$ROOT/usd"
# Episodes: written by the container (uid 1234), uploaded by participants as root/ssm-user.
EP=$ROOT/episodes
chown root:root "$EP"; chmod 0775 "$EP"
setfacl -m "u:$SIM_UID:rwx" -m g::rwx "$EP"
setfacl -d -m "u:$SIM_UID:rwx" -d -m g::rwx -d -m o::rx "$EP"
chmod -R a+rX "$ROOT/vendor" "$ROOT/sim" "$ROOT/scripts" "$ROOT/venv"

# ---------------------------------------------------------------- 3. images
log "== 3/6 Pulling $ISAAC_SIM_IMAGE and building the web viewer (this takes a while)"
retry docker pull -q "$ISAAC_SIM_IMAGE"
cat > "$ROOT/compose.env" <<EOF
ISAAC_SIM_IMAGE=$ISAAC_SIM_IMAGE
# The web viewer runs in Chrome on this instance (remote desktop), so the stream is local.
ISAACSIM_HOST=127.0.0.1
ISAACSIM_SIGNAL_PORT=49100
ISAACSIM_STREAM_PORT=47998
WEB_VIEWER_PORT=8210
ISAAC_SIM_DATA=$DATA
ISAACSIM_HUB_CACHE_PATH=$ROOT/hub-cache
EOF
retry docker compose --env-file "$ROOT/compose.env" -p pai-sim \
  -f "$ROOT/vendor/IsaacSim/tools/docker/docker-compose.yml" build -q web-viewer

# ---------------------------------------------------------------- 4. remote desktop
# The instance has no public IP and no open ports. You see the simulator through an
# Amazon DCV remote desktop, over a Session Manager tunnel to port 8080. There, a small
# nginx proxy (loopback only) forwards to DCV on 8443. DCV only serves HTTPS with its own
# certificate, which browsers don't trust: the proxy lets you open http://localhost:8080
# without a warning. The tunnel itself is encrypted. The desktop runs Chrome with the web
# viewer on this machine, so the WebRTC stream stays local.
log "== 4/6 Installing the remote desktop (Amazon DCV $DCV_PACKAGE, a small desktop and Google Chrome)"
retry apt-get install -y --no-install-recommends xfce4 xfce4-terminal dbus-x11 x11-xserver-utils \
  fonts-dejavu-core fonts-liberation nginx
retry curl -fsSL "https://d1uj6qtbmh3dt5.cloudfront.net/$DCV_PACKAGE.tgz" -o /tmp/dcv.tgz
rm -rf /tmp/dcv && mkdir -p /tmp/dcv && tar -xzf /tmp/dcv.tgz -C /tmp/dcv --strip-components 1
retry apt-get install -y /tmp/dcv/nice-dcv-server_*.deb /tmp/dcv/nice-dcv-web-viewer_*.deb /tmp/dcv/nice-xdcv_*.deb
retry curl -fsSL https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -o /tmp/chrome.deb
retry apt-get install -y /tmp/chrome.deb
cat > /etc/dcv/dcv.conf <<EOF
[license]
[log]
[session-management]
[session-management/defaults]
[session-management/automatic-console-session]
[display]
[connectivity]
web-port=8443
# The Session Manager tunnel carries TCP only.
enable-quic-frontend=false
[security]
authentication="system"
# The browser comes through the nginx proxy on http://localhost:8080.
allowed-ws-origin-regex='^https?://localhost(:[0-9]+)?$'
EOF
cat > /etc/nginx/sites-available/default <<'EOF'
# Loopback only: reached through the Session Manager tunnel, never from the network.
server {
  listen 127.0.0.1:8080;
  listen [::1]:8080;
  location / {
    proxy_pass https://127.0.0.1:8443;
    proxy_ssl_verify off;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_buffering off;
    proxy_read_timeout 1d;
  }
}
EOF
nginx -t
systemctl enable nginx
systemctl restart nginx
# The desktop user is "ubuntu"; its password is the DesktopPasswordSecret of the stack.
PASSWORD=$(aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$DESKTOP_SECRET" \
  --query SecretString --output text)
printf 'ubuntu:%s\n' "$PASSWORD" | chpasswd
unset PASSWORD
systemctl enable dcvserver
systemctl restart dcvserver

# ---------------------------------------------------------------- 5. services
log "== 5/6 Installing the pai-sim services and idle-stop timer"
chmod +x "$ROOT"/scripts/*.sh
cat > /etc/systemd/system/pai-sim.service <<EOF
[Unit]
Description=Physical AI Workshop - Isaac Sim with web viewer
After=docker.service network-online.target
Requires=docker.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$ROOT/scripts/start-sim.sh up
ExecStop=$ROOT/scripts/start-sim.sh down
TimeoutStartSec=600

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/pai-sim-desktop.service <<EOF
[Unit]
Description=Physical AI Workshop - remote desktop session with the simulator viewer
After=dcvserver.service pai-sim.service
Requires=dcvserver.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$ROOT/scripts/desktop.sh start
ExecStop=$ROOT/scripts/desktop.sh stop

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/pai-sim-idle.service <<EOF
[Unit]
Description=Stop this instance when nobody has used the simulator for a while

[Service]
Type=oneshot
ExecStart=$ROOT/scripts/idle-stop.sh
EOF
cat > /etc/systemd/system/pai-sim-idle.timer <<EOF
[Unit]
Description=Check every 5 minutes whether the simulator is idle

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable pai-sim.service

# ---------------------------------------------------------------- 6. start
log "== 6/6 Starting Isaac Sim; first start compiles shaders (up to $READY_TIMEOUT_MIN min)"
systemctl restart pai-sim.service
"$ROOT/scripts/start-sim.sh" wait "$READY_TIMEOUT_MIN"

# Start the idle clock only now that the simulator is ready.
mkdir -p /var/lib/pai-sim && date +%s > /var/lib/pai-sim/last-active
systemctl enable --now pai-sim-idle.timer
systemctl enable --now pai-sim-desktop.service
log "Ready: start the tunnel (TunnelCommand output), then open http://localhost:8080 and sign in as ubuntu"

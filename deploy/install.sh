#!/usr/bin/env bash
# PatchForge agent installer. Served by the API at /install.sh and invoked by the
# one-liner shown in the UI:
#   curl -fsSL https://patchforge.example/install.sh | PF_SERVER=… PF_TOKEN=… bash
set -euo pipefail

: "${PF_SERVER:?PF_SERVER is required}"
: "${PF_TOKEN:?PF_TOKEN is required}"
if [[ "${#PF_TOKEN}" -lt 16 ]]; then
  echo "!! PF_TOKEN looks truncated (${#PF_TOKEN} character(s))." >&2
  echo "   Copy the whole command from the console's 'Re-enrol agent' dialog." >&2
  exit 1
fi
PF_INTERVAL="${PF_INTERVAL:-3600}"
# automatic package-metadata refresh; 0 disables it
PF_METADATA_INTERVAL="${PF_METADATA_INTERVAL:-21600}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi

# --- prerequisites ----------------------------------------------------------
# An agent that cannot start is worse than no agent: the host looks enrolled
# while nothing ever reports, and every refresh or patch job waits forever.
# Install what is missing rather than failing the operator mid-way.
ensure_python() {
  local v
  if command -v python3 >/dev/null 2>&1; then
    v="$(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null || echo 0.0)"
    echo "==> python3 present ($v)"
  else
    echo "==> python3 not found — installing it"
    if command -v apt-get >/dev/null 2>&1; then
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -qq 2>/dev/null || true
      apt-get install -y -qq python3 >/dev/null || true
    elif command -v dnf >/dev/null 2>&1; then
      dnf install -y -q python3 >/dev/null || true
    elif command -v yum >/dev/null 2>&1; then
      yum install -y -q python3 >/dev/null || true
    elif command -v zypper >/dev/null 2>&1; then
      zypper --non-interactive --quiet install python3 >/dev/null || true
    elif command -v apk >/dev/null 2>&1; then
      apk add --no-cache python3 >/dev/null || true
    else
      echo "!! no supported package manager (apt/dnf/yum/zypper/apk)" >&2
    fi
    if ! command -v python3 >/dev/null 2>&1; then
      echo "!! python3 could not be installed automatically." >&2
      echo "   install it (e.g. apt-get install -y python3) and re-run." >&2
      exit 1
    fi
    echo "==> python3 installed ($(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])'))"
  fi
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' || {
    echo "!! python3 >= 3.8 is required, found $(python3 -V 2>&1)" >&2
    exit 1
  }
}

fetch() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$2" "$1"
  else
    echo "!! need curl or wget to download the agent" >&2
    return 1
  fi
}

ensure_python
PY="$(command -v python3)"

# Verify TLS roots when the server is https:// — a minimal image without
# ca-certificates fails every request with an opaque certificate error.
if [[ "${PF_SERVER}" == https://* ]] && [ ! -e /etc/ssl/certs/ca-certificates.crt ]; then
  echo "==> https server — installing ca-certificates"
  { apt-get install -y -qq ca-certificates \
    || dnf install -y -q ca-certificates \
    || apk add --no-cache ca-certificates; } >/dev/null 2>&1 || true
fi

echo "==> installing agent binary"
install -d -m 0755 /usr/local/lib/patchforge /var/lib/patchforge
# PF_AGENT_URL takes a full URL; PF_AGENT_BASE takes a directory (e.g. GitHub raw). Without
# either, the agent comes from the PatchForge server itself.
PF_AGENT_URL="${PF_AGENT_URL:-${PF_AGENT_BASE:-${PF_SERVER}/agent}/patchforge-agent.py}"
fetch "$PF_AGENT_URL" /usr/local/lib/patchforge/agent.py || {
  echo "!! could not download the agent from ${PF_AGENT_URL}" >&2
  exit 1
}
[ -s /usr/local/lib/patchforge/agent.py ] || {
  echo "!! the downloaded agent is empty — is ${PF_SERVER} serving /agent/patchforge-agent.py ?" >&2
  exit 1
}
chmod 0755 /usr/local/lib/patchforge/agent.py

echo "==> enrolling"
PF_SERVER="$PF_SERVER" "$PY" /usr/local/lib/patchforge/agent.py enroll --token "$PF_TOKEN"

echo "==> installing service"
if [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null 2>&1; then
  cat >/etc/systemd/system/patchforge-agent.service <<UNIT
[Unit]
Description=PatchForge agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=PF_SERVER=${PF_SERVER}
Environment=PF_STATE=/var/lib/patchforge/agent.json
Environment=PF_INTERVAL=${PF_INTERVAL}
Environment=PF_METADATA_INTERVAL=${PF_METADATA_INTERVAL}
Environment=PYTHONUNBUFFERED=1
ExecStart=${PY} -u /usr/local/lib/patchforge/agent.py run
Restart=always
RestartSec=30
# A patching agent must write to /usr and /etc (dpkg unpacks there), so
# ProtectSystem would break its only job. LXC silently ignores the sandbox,
# which hides the failure until the agent runs on a real VM or bare metal.
ProtectSystem=false
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=no

[Install]
WantedBy=multi-user.target
UNIT

  systemctl daemon-reload
  systemctl enable --now patchforge-agent.service
  echo "==> done: $(systemctl is-active patchforge-agent.service)"
else
  # Containers and minimal images frequently have no init system. A cron
  # @reboot entry keeps the agent alive across restarts instead of installing a
  # unit that could never start — the host reports either way.
  echo "!! systemd is not running here — using a cron @reboot entry instead"
  cat >/etc/cron.d/patchforge-agent <<CRON
SHELL=/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
@reboot root PF_SERVER=${PF_SERVER} PF_STATE=/var/lib/patchforge/agent.json PF_INTERVAL=${PF_INTERVAL} PF_METADATA_INTERVAL=${PF_METADATA_INTERVAL} PYTHONUNBUFFERED=1 ${PY} -u /usr/local/lib/patchforge/agent.py run >>/var/log/patchforge-agent.log 2>&1
CRON
  chmod 0644 /etc/cron.d/patchforge-agent 2>/dev/null || true
  nohup env PF_SERVER="${PF_SERVER}" PF_STATE=/var/lib/patchforge/agent.json \
    PF_INTERVAL="${PF_INTERVAL}" "${PY}" /usr/local/lib/patchforge/agent.py run \
    >>/var/log/patchforge-agent.log 2>&1 &
  echo "==> started in the background — log: /var/log/patchforge-agent.log"
  echo "!! no supervisor: it will not restart itself if it crashes"
fi

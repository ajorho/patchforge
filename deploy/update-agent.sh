#!/usr/bin/env bash
# Update the PatchForge agent in place on an already-enrolled host.
#
# Runs ON A MANAGED HOST. It refuses to run on the PatchForge server, because the
# server hosts the API and has no agent — which is exactly the mistake this guard
# exists to stop: curl writing to a directory that does not exist, then a grep on
# a missing file, then systemctl failing on a unit that was never installed.
#
#   curl -fsS http://patchforge.example.com/update-agent.sh | PF_SERVER=http://patchforge.example.com bash
#
# Credentials are untouched: the API key in the state file is reused, so no
# re-enrolment and no new token are needed.
set -euo pipefail

PF_SERVER="${PF_SERVER:-}"
if [ -z "$PF_SERVER" ]; then
  printf '%s\n' "!! set PF_SERVER, e.g. PF_SERVER=https://patchforge.example.com"; exit 1
fi
STATE="${PF_STATE:-/var/lib/patchforge/agent.json}"
DEST="${PF_AGENT:-/usr/local/lib/patchforge/agent.py}"
UNIT="patchforge-agent"

say() { printf '%s\n' "$*"; }

if [ "$(id -u)" -ne 0 ]; then
  say "!! run as root"; exit 1
fi

if [ ! -s "$STATE" ]; then
  say "!! this host is not enrolled: no agent state at $STATE"
  say ""
  say "   This script belongs on a MANAGED host (host1.example.com, host2.example.com, ...)."
  say "   If you are on the PatchForge server (patchforge.example.com), stop: it runs the API"
  say "   and has no agent. Nothing to update here."
  exit 2
fi

fetch() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time 60 "$1" -o "$2"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$2" --timeout=60 "$1"
  else
    say "!! neither curl nor wget is available"; return 1
  fi
}

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT

say "==> downloading agent from $PF_SERVER"
PF_AGENT_URL="${PF_AGENT_URL:-${PF_AGENT_BASE:-${PF_SERVER}/agent}/patchforge-agent.py}"
say "==> downloading agent from $PF_AGENT_URL"
fetch "$PF_AGENT_URL" "$tmp" || { say "!! download failed"; exit 1; }
if ! grep -q '^AGENT_VERSION' "$tmp" || [ ! -s "$tmp" ]; then
  say "!! the downloaded file is not the agent (empty or wrong content)"
  exit 1
fi

old_version=""
if [ -f "$DEST" ]; then
  old_version="$(grep -m1 '^AGENT_VERSION' "$DEST" | cut -d'"' -f2 || true)"
fi
new_version="$(grep -m1 '^AGENT_VERSION' "$tmp" | cut -d'"' -f2)"

mkdir -p "$(dirname "$DEST")"
install -m 0755 "$tmp" "$DEST"
say "==> agent ${old_version:-absent} -> ${new_version} at $DEST"

if systemctl restart "$UNIT" 2>/dev/null; then
  sleep 1
  state="$(systemctl is-active "$UNIT" 2>/dev/null || true)"
  say "==> $UNIT: ${state:-unknown}"
  [ "$state" = "active" ] || { say "!! unit did not come back up — check journalctl -u $UNIT -n 40"; exit 1; }
else
  say "!! no systemd unit named $UNIT on this host."
  say "   Re-enrol the host from the console (Hosts -> Re-enrol agent) so it gets a proper unit."
  exit 1
fi

say ""
say "Done. The agent reuses its existing API key; the next check-in will report"
say "agent_version=$new_version."

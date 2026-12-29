#!/usr/bin/env bash
# Restart the PatchForge API so it survives your SSH session ending, and prove
# it is actually serving.
#
#   bash scripts/restart.sh
#   PF_PORT=8100 bash scripts/restart.sh
#
# Why systemd-run instead of nohup: Ubuntu's systemd-logind runs with
# KillUserProcesses=yes, so ending an SSH session tears down that session's
# whole cgroup — nohup'd children included. A transient systemd unit lives in
# its own scope and keeps running (and is restartable) after you disconnect.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PORT="${PF_PORT:-8099}"
LOG="${PF_LOG:-/tmp/pf.log}"
UNIT="patchforge-api"

echo "==> stopping any running instance"
systemctl stop "$UNIT" 2>/dev/null
pkill -f "uvicorn app.main" 2>/dev/null
sleep 1

if ss -ltn 2>/dev/null | grep -q ":${PORT} "; then
  echo "!! port ${PORT} is still held by another process:" >&2
  ss -ltnp 2>/dev/null | grep ":${PORT} " >&2
  echo "   stop it, or run with PF_PORT=8100 bash scripts/restart.sh" >&2
  exit 1
fi

echo "==> import check (catches route/model errors before serving)"
if ! PF_CHECK_ONLY=1 PF_PORT="$PORT" bash scripts/dev-run.sh >/tmp/pf-import.log 2>&1; then
  echo "!! the app does not import — nothing will serve until this is fixed:" >&2
  tail -15 /tmp/pf-import.log >&2
  exit 1
fi

echo "==> starting (log: ${LOG})"
: > "$LOG"

if command -v systemd-run >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  systemctl reset-failed "$UNIT" 2>/dev/null
  systemd-run --unit="$UNIT" --collect \
    --property=WorkingDirectory="$PWD" \
    --property=Restart=on-failure \
    --property=RestartSec=5 \
    /bin/bash -c "exec bash scripts/dev-run.sh >>'$LOG' 2>&1" >/dev/null
else
  echo "   (systemd-run unavailable — falling back to nohup; this may not survive logout)"
  nohup bash scripts/dev-run.sh >>"$LOG" 2>&1 &
fi

for _ in $(seq 1 40); do
  code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/api/v1/healthz" 2>/dev/null)
  if [ "$code" = "200" ]; then
    echo "==> healthy on port ${PORT}"
    echo "    survives logout: $(systemctl is-active "$UNIT" 2>/dev/null || echo 'nohup (session-bound)')"
    exit 0
  fi
  sleep 1
done

echo "!! not healthy after 40s — last 30 lines of ${LOG}:" >&2
tail -30 "$LOG" >&2
echo >&2
echo "   unit status: systemctl status ${UNIT} --no-pager" >&2
exit 1

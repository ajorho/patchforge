#!/usr/bin/env bash
# PatchForge doctor — one command, one paste-able report.
# Runs read-only checks and the single most informative test (importing the app).
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT/server" || exit 1

hr() { printf '%s\n' "──────────────────────────────────────────────"; }
say() { printf '%s\n' "$*"; }

say "PatchForge doctor   $(date -Is)"
hr
say "host    : $(hostname)  $(uname -sr)"
say "distro  : $( (. /etc/os-release 2>/dev/null; printf '%s' "${PRETTY_NAME:-unknown}") )"
say "python3 : $(command -v python3) $(python3 -V 2>&1)  (prefix: $(python3 -c 'import sys;print(sys.prefix)' 2>&1))"
say "venv    : $(python3 -c 'import venv; print("module ok")' 2>&1 | tail -1)"
say "ensurepip: $(python3 -c 'import ensurepip; print("module ok")' 2>&1 | tail -1)"
say "outer VIRTUAL_ENV: ${VIRTUAL_ENV:-none}"
say "project : $ROOT"
hr

mods() { # $1 = interpreter
  "$1" - <<'PY' 2>&1
import importlib
for name in ("fastapi","uvicorn","sqlalchemy","pydantic","jwt","argon2","email_validator"):
    try:
        m = importlib.import_module(name)
        print(f"  {name:16} {getattr(m, '__version__', 'ok')}")
    except Exception as exc:
        print(f"  {name:16} MISSING ({type(exc).__name__})")
PY
}

say "modules — system python3:"
mods python3
hr
if [ -x .venv/bin/python ]; then
  say "modules — project venv:"
  mods .venv/bin/python
else
  say "project venv: NOT PRESENT (server/.venv)"
fi
hr

say "network — pypi.org:443:"
python3 - <<'PY' 2>&1
import socket
try:
    s = socket.create_connection(("pypi.org", 443), timeout=6); s.close(); print("  reachable")
except Exception as exc:
    print(f"  NOT reachable ({exc})")
PY
hr

say "import test — importing app.main (the real answer):"
PYRUN="python3"; [ -x .venv/bin/python ] && PYRUN=".venv/bin/python"
PF_ENV=dev \
PF_DATABASE_URL="sqlite:///$PWD/pf.db" \
PF_SECRET_KEY="doctor-only-not-a-real-secret" \
PF_REPO_ROOT="$ROOT/data/repo" \
"$PYRUN" -c "import app.main; print('  OK — app imports cleanly')" 2>&1 | tail -20
hr

say "port 8099:"
if command -v ss >/dev/null && ss -ltn 2>/dev/null | grep -q ':8099'; then
  say "  LISTENING"; ss -ltn 2>/dev/null | grep ':8099'
else
  say "  nothing listening on 8099"
fi
hr

say "HTTP probe:"
python3 - <<'PY' 2>&1
import urllib.request
try:
    r = urllib.request.urlopen("http://127.0.0.1:8099/api/v1/healthz", timeout=4)
    print("  healthz", r.status, r.read().decode()[:120])
except Exception as exc:
    print(f"  healthz failed: {exc}")
PY
hr

say "last 30 lines of /tmp/pf.log:"
if [ -f /tmp/pf.log ]; then tail -30 /tmp/pf.log; else say "  (no /tmp/pf.log)"; fi
hr
say "If the import test printed ModuleNotFoundError, install that one module."
say "If the port is LISTENING, run:  bash scripts/smoke-test.sh http://127.0.0.1:8099"

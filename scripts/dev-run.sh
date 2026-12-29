#!/usr/bin/env bash
# Dev runner: virtualenv, dependencies, generated secret, SQLite, and uvicorn.
# No inline $(openssl …), no literal passwords on the command line — the secret is
# generated with python and written to server/.dev-secret (0600, git-ignored).
#
#   bash scripts/dev-run.sh              # foreground on :8099
#   PORT=9000 bash scripts/dev-run.sh    # different port
#
# Ctrl-C to stop. Data lives in server/pf.db; delete it to reset.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT/server" || exit 1

PY="${PYTHON:-python3}"
PORT="${PORT:-8099}"
START=$SECONDS

step() { printf '\n==> %s\n' "$*"; }

command -v "$PY" >/dev/null || { echo "python3 not found"; exit 1; }

# --- virtualenv -------------------------------------------------------------
# --system-site-packages lets the venv reuse distro-installed packages, so a box
# without pip network access can still boot if the distro already ships FastAPI.
if [ ! -d .venv ]; then
  step "creating .venv (reusing system packages when present)"
  "$PY" -m venv --system-site-packages .venv || {
    echo "python3-venv is missing: apt-get install -y python3-venv"; exit 1; }
fi
# shellcheck disable=SC1091
. .venv/bin/activate

# --- environment (shared by the server, the checks, and scripts/restart.sh) --
setup_env() {
  if [ ! -s .dev-secret ]; then
    python - <<'PY' > .dev-secret
import secrets
print(secrets.token_hex(48))
PY
    chmod 600 .dev-secret
    echo "==> generated server/.dev-secret"
  fi
  export PF_ENV="dev"
  export PF_DATABASE_URL="sqlite:///$PWD/pf.db"
  export PF_SECRET_KEY="$(cat .dev-secret)"
  export PF_BOOTSTRAP_ADMIN="${PF_BOOTSTRAP_ADMIN:-admin@patchforge.lab}"
  export PF_BOOTSTRAP_PASSWORD="${PF_BOOTSTRAP_PASSWORD:-ChangeMe-2026}"
  export PF_REPO_ROOT="$ROOT/data/repo"
  export PF_REPO_PUBLIC_BASE="http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT/repo"
  mkdir -p "$PF_REPO_ROOT"
}

# PF_CHECK_ONLY=1 proves the app imports, with the real environment, without
# installing anything or binding a port. scripts/restart.sh uses it as a pre-flight.
if [ "${PF_CHECK_ONLY:-0}" = "1" ]; then
  setup_env
  python -c "import app.main" && echo "import ok"
  exit $?
fi

step "installing dependencies (pip is verbose on purpose — this can take a minute)"
python -m pip install --disable-pip-version-check --progress-bar off --upgrade pip 2>&1 | tail -2 || true
if ! python -m pip install --disable-pip-version-check --progress-bar off -r requirements.txt 2>&1 | tail -15; then
  echo "!! pip install failed — offline? The import check below decides whether we can boot anyway."
fi

step "dependency check"
if ! python - <<'PY'
import importlib, sys
missing = []
for mod in ("fastapi", "uvicorn", "sqlalchemy", "pydantic", "jwt", "argon2", "email_validator"):
    try:
        importlib.import_module(mod)
    except Exception:
        missing.append(mod)
if missing:
    print("MISSING: " + ", ".join(missing)); sys.exit(1)
print("deps ok")
PY
then
  echo "!! dependencies are incomplete. If this box is offline, install them with:"
  echo "   apt-get install -y python3-fastapi python3-sqlalchemy python3-jwt python3-argon2 python3-pydantic"
  echo "   or enable outbound HTTPS so pip can reach pypi.org."
  exit 1
fi

# --- environment ------------------------------------------------------------
setup_env

cat <<EOF
────────────────────────────────────────────────────────────
 PatchForge — dev mode
   console  http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT/
   API docs http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT/api-docs
   login    $PF_BOOTSTRAP_ADMIN  /  $PF_BOOTSTRAP_PASSWORD
   database $PWD/pf.db      repo root $PF_REPO_ROOT
 Run the checks in another shell:
   bash scripts/smoke-test.sh http://127.0.0.1:$PORT
────────────────────────────────────────────────────────────
EOF

step "starting uvicorn on 0.0.0.0:$PORT (setup took $((SECONDS-START))s)"
exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT"

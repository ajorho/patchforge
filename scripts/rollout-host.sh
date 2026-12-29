#!/usr/bin/env bash
# One command per host: install the helper scripts and point this host's apt at PatchForge.
#
#   sudo bash rollout-host.sh --dry-run     # show the plan, change nothing
#   sudo bash rollout-host.sh               # cut over, then verify independently
#   sudo bash rollout-host.sh --check       # verify only (no config change)
#   sudo bash rollout-host.sh --rollback    # undo the last cutover
#
# The helper scripts are taken from, in this order:
#   1. the directory this script lives in  (three files copied together)
#   2. $PF_TOOLS_BASE/<name>   (default: <server>/tools; point it at GitHub raw to
#      take the scripts from the repository instead)
#
# Exit 0 means: the host now resolves distribution packages from PatchForge and the
# independent verifier agrees. Anything else is a failure with the reason printed.
set -uo pipefail

# Precedence: environment, then the file rollout-host wrote on first install, then an
# error. A public repository cannot carry one lab's hostname, so there is no default.
if [ -z "${PF_PUBLIC_URL:-}" ] && [ -r /etc/patchforge/tools.env ]; then
  . /etc/patchforge/tools.env
fi
PUBLIC="${PF_PUBLIC_URL:-}"
# Where the two helper scripts come from when they are not beside this one.
#   default : <your server>/tools      (no internet needed, works on a locked-down host)
#   GitHub  : https://raw.githubusercontent.com/ajorho/patchforge/main/scripts
PF_TOOLS_BASE="${PF_TOOLS_BASE:-${PUBLIC:+$PUBLIC/tools}}"
SBIN="/usr/local/sbin"
HELPERS="point-host-at-repo check-host-repo"
MODE="apply"

for arg in "$@"; do
  case "$arg" in
    --dry-run)  MODE="dry" ;;
    --check)    MODE="check" ;;
    --rollback) MODE="rollback" ;;
    -h|--help)  sed -n '2,16p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
ok()   { printf '   OK    %s\n' "$*"; }
bad()  { printf '   FAIL  %s\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { say "run as root:  sudo bash $0"; exit 1; }
if [ -z "$PUBLIC" ]; then
  say "PF_PUBLIC_URL is not set — it decides where this host will fetch packages from."
  say "  sudo PF_PUBLIC_URL=https://your-server bash $0"
  exit 1
fi

# When piped into bash (curl ... | sudo bash) there is no file to take helpers from;
# /nonexistent makes that explicit instead of silently using the caller's cwd.
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
else
  here="/nonexistent"
fi

step "helpers"
for name in $HELPERS; do
  local_src=""
  for candidate in "$here/$name" "$here/$name.sh"; do
    [ -f "$candidate" ] && { local_src="$candidate"; break; }
  done
  if [ -n "$local_src" ]; then
    install -m 0755 "$local_src" "$SBIN/$name" && ok "$name (local copy)"
  elif [ -x "$SBIN/$name" ]; then
    ok "$name (already installed)"
  else
    fetched=""
    for candidate in "$PF_TOOLS_BASE/$name" "$PF_TOOLS_BASE/$name.sh"; do
      if curl -fsSL --max-time 30 "$candidate" -o "/tmp/$name.$$" 2>/dev/null && [ -s "/tmp/$name.$$" ]; then
        fetched="$candidate"
        break
      fi
    done
    if [ -n "$fetched" ]; then
      install -m 0755 "/tmp/$name.$$" "$SBIN/$name" && ok "$name (fetched from $PF_TOOLS_BASE)"
      rm -f "/tmp/$name.$$"
    else
      bad "$name not found locally and not fetchable from $PF_TOOLS_BASE"
      say "        copy the file next to this script, or set PF_TOOLS_BASE to where it lives"
      exit 1
    fi
  fi
done

if [ "$MODE" != "dry" ]; then
  mkdir -p /etc/patchforge
  printf 'PF_PUBLIC_URL=%s\nPF_TOOLS_BASE=%s\n' "$PUBLIC" "$PF_TOOLS_BASE" > /etc/patchforge/tools.env
  chmod 0644 /etc/patchforge/tools.env
  ok "recorded /etc/patchforge/tools.env — later runs need no environment"
fi

case "$MODE" in
  rollback)
    step "rollback"
    "$SBIN/point-host-at-repo" --rollback
    exit $?
    ;;
  check)
    step "verify only"
    "$SBIN/check-host-repo"
    exit $?
    ;;
  dry)
    step "plan"
    "$SBIN/point-host-at-repo" --dry-run
    exit $?
    ;;
esac

step "cut over"
"$SBIN/point-host-at-repo" --yes
cutover_rc=$?

step "independent verification"
"$SBIN/check-host-repo"
check_rc=$?

step "summary"
if [ "$cutover_rc" -eq 0 ] && [ "$check_rc" -eq 0 ]; then
  say "HOST READY — this host patches from $PUBLIC"
  say "undo:  sudo bash $0 --rollback"
  exit 0
fi
bad "cutover exit $cutover_rc, verification exit $check_rc"
say "read the FAIL lines above; the configuration is reversible with"
say "  sudo bash $0 --rollback"
exit 1

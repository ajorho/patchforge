#!/usr/bin/env bash
# Point this managed host's apt at a PatchForge repository, safely and reversibly.
#
#   bash point-host-at-repo.sh --dry-run      # show what it would do, change nothing
#   bash point-host-at-repo.sh                # apply (asks for confirmation)
#   bash point-host-at-repo.sh --yes          # apply without asking (for a fleet loop)
#   bash point-host-at-repo.sh --rollback     # restore the previous apt sources
#
# Run it with sudo: it writes /etc/apt and calls apt-get. Hosts here are reached as a
# normal user with sudo, so it is installed as /usr/local/sbin/point-host-at-repo.
#
# Environment (optional):
#   PF_PUBLIC_URL   the PatchForge base URL; kept in /etc/patchforge/tools.env after
#                   rollout-host records it, so later runs need no environment
#   PF_COMPONENTS   default "main universe". Add "restricted multiverse" only if the
#                   PatchForge repositories were created with those components too,
#                   otherwise apt-get update reports 404 for components that are not
#                   present in the repository.
#
# What counts as "the distribution", and is therefore disabled:
#   a deb/deb-src line that satisfies all three
#     1. its suite is "<codename>" or starts with "<codename>-"
#     2. it has no signed-by= in its options (vendor repos sign with their own key)
#     3. its components include main/restricted/universe/multiverse
#   Docker uses suite "noble" with component "stable", and GitHub uses suite "stable":
#   both survive, which is the point — disabling them would stop Docker and gh updates.
#   deb822 files (ubuntu.sources on 24.04) are moved aside when they declare our suites.
#
# Design rules, each learned from a real failure:
#   * only suites whose Release answers 200 are written — a guessed suite breaks
#     apt-get update for every command afterwards on that host
#   * the previous configuration is copied, not moved, and a restore script is written
#     beside it, so --rollback cannot fail because the backup was half-taken
#   * every change is followed immediately by the command that proves it
set -uo pipefail

# Precedence: environment, then the file rollout-host wrote on first install, then an
# error. A public repository cannot carry one lab's hostname, so there is no default.
if [ -z "${PF_PUBLIC_URL:-}" ] && [ -r /etc/patchforge/tools.env ]; then
  . /etc/patchforge/tools.env
fi
PUBLIC="${PF_PUBLIC_URL:-}"
COMPONENTS="${PF_COMPONENTS:-main universe}"
BACKUP_ROOT="${PF_BACKUP_ROOT:-/var/backups/patchforge-cutover}"
LIST_FILE="/etc/apt/sources.list.d/00-patchforge.list"
MARKER="disabled by point-host-at-repo"
DRY_RUN=0
ASSUME_YES=0
ROLLBACK=0

for arg in "$@"; do
  case "$arg" in
    --dry-run)  DRY_RUN=1 ;;
    --yes|-y)   ASSUME_YES=1 ;;
    --rollback) ROLLBACK=1 ;;
    -h|--help)  sed -n '2,31p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

say()  { printf '%s\n' "$*"; }
ok()   { printf '   OK    %s\n' "$*"; }
warn() { printf '   WARN  %s\n' "$*"; }
bad()  { printf '   FAIL  %s\n' "$*"; }

if [ -z "$PUBLIC" ]; then
  say "PF_PUBLIC_URL is not set and /etc/patchforge/tools.env does not exist."
  say "  pass it once:  sudo PF_PUBLIC_URL=https://your-server $0"
  say "  or install through rollout-host, which records it for later runs"
  exit 1
fi
[ "$(id -u)" -eq 0 ] || { say "run as root (sudo point-host-at-repo ...)"; exit 1; }
command -v apt-get >/dev/null 2>&1 || { say "this host is not deb-based (no apt-get)"; exit 1; }

# ------------------------------------------------------------------ rollback --
if [ "$ROLLBACK" = 1 ]; then
  latest=$(ls -1dt "$BACKUP_ROOT"/* 2>/dev/null | head -1)
  [ -n "$latest" ] || { say "no backup found under $BACKUP_ROOT"; exit 1; }
  say "restoring from $latest"
  [ -x "$latest/restore.sh" ] || { bad "restore.sh missing in $latest"; exit 1; }
  bash "$latest/restore.sh"
  apt-get update
  say "rollback done"
  exit 0
fi

# -------------------------------------------------------------------- detect --
codename=""
pretty="${PRETTY_NAME:-unknown}"
if [ -r /etc/os-release ]; then
  pretty=$( . /etc/os-release 2>/dev/null; printf '%s' "${PRETTY_NAME:-unknown}" )
  codename=$( . /etc/os-release 2>/dev/null; printf '%s' "${VERSION_CODENAME:-}" )
fi
if [ -z "$codename" ] && command -v lsb_release >/dev/null 2>&1; then
  codename=$(lsb_release -cs 2>/dev/null)
fi
[ -n "$codename" ] || { bad "cannot determine the distribution codename"; exit 1; }

host_only="${PUBLIC#*://}"          # host[:port], used to match apt's own output
host_only="${host_only%%/*}"
host_name="${host_only%%:*}"        # DNS knows hosts, not host:port

CONFIG_FILES="/etc/apt/sources.list"
for f in /etc/apt/sources.list.d/*.list; do
  [ -f "$f" ] || continue
  case "$(basename "$f")" in 00-patchforge.list) continue ;; esac
  CONFIG_FILES="$CONFIG_FILES $f"
done

# One implementation of "is this line a distribution source?", used for counting,
# for editing and for the final verification. mode=print lists, mode=mark rewrites.
filter_lines() {
  local mode="$1"; shift
  awk -v code="$codename" -v stamp="${stamp:-pending}" -v mark="$MARKER" -v mode="$mode" '
    /^[[:space:]]*(#|$)/ { if (mode == "mark") print; next }
    {
      keep = 1
      if ($1 == "deb" || $1 == "deb-src") {
        opts = ""; i = 2
        if ($i ~ /^\[/) { while (i <= NF && $i !~ /\]/) { opts = opts " " $i; i++ } opts = opts " " $i; i++ }
        suite = $(i + 1); comps = ""
        for (j = i + 2; j <= NF; j++) comps = comps " " $j
        if (index(opts, "signed-by") == 0 &&
            comps ~ /(^| )(main|restricted|universe|multiverse)( |$)/ &&
            (suite == code || index(suite, code "-") == 1)) {
          keep = 0
          if (mode == "mark") { printf "# %s %s (PatchForge cutover): %s\n", mark, stamp, $0 } else { print }
        }
      }
      if (keep && mode == "mark") print
    }' "$@"
}

distro_line_count() {
  # shellcheck disable=SC2086
  filter_lines print $CONFIG_FILES 2>/dev/null | wc -l
}

say "== host =================================================================="
printf '   release    : %s\n' "$pretty"
printf '   codename   : %s\n' "$codename"
printf '   repository : %s\n' "$PUBLIC"
printf '   components : %s\n' "$COMPONENTS"

say ""
say "== 1. apt sources before ================================================="
# shellcheck disable=SC2086
grep -hE "^[[:space:]]*deb |^URIs:|^Suites:" $CONFIG_FILES /etc/apt/sources.list.d/*.sources 2>/dev/null \
  | sed 's/^/   /' || true

say ""
say "== 2. reachability ======================================================="
resolved=$(getent hosts "$host_name" 2>/dev/null | awk '{print $1; exit}')
if [ -n "$resolved" ]; then
  printf '   resolves to : %s\n' "$resolved"
else
  printf '   resolves to : (nothing — DNS has no record for %s)\n' "$host_name"
fi

probe_out=$(curl -fsS --max-time 10 "$PUBLIC/api/v1/healthz" 2>&1)
probe_rc=$?
if [ "$probe_rc" -eq 0 ]; then
  ok "HTTPS to $host_only works (certificate trusted on this host)"
else
  bad "cannot reach $PUBLIC/api/v1/healthz (curl exit $probe_rc)"
  printf '        curl said: %s\n' "$(printf '%s' "$probe_out" | tail -1)"
  case "$probe_rc" in
     6) say "        exit 6 = DNS: no record for $host_only from this host" ;;
     7) say "        exit 7 = refused/unreachable: firewall, wrong port, or no NAT hairpin to the proxy" ;;
    28) say "        exit 28 = timeout: packets dropped on the way to the proxy" ;;
    22) say "        exit 22 = the proxy answered an error — check its upstream host/port/scheme" ;;
    35|51|60) say "        TLS: certificate not trusted here — install the issuing CA, or use http://" ;;
  esac
  say "        test the server directly over http, e.g.:"
  say "          sudo PF_PUBLIC_URL=http://SERVER-LAN-IP:8080 $0 --dry-run"
  exit 1
fi

say ""
say "== 3. which suites exist ================================================="
suites=""
for suffix in "" "-updates" "-security" "-backports"; do
  suite="${codename}${suffix}"
  url="${PUBLIC}/repo/ubuntu-${suite}/dists/${suite}/Release"
  if curl -fsS --max-time 15 -o /dev/null "$url" 2>/dev/null; then
    ok "ubuntu-${suite} answers 200"
    suites="$suites $suite"
  else
    if [ "$suffix" = "-backports" ]; then
      warn "ubuntu-${suite} not available (optional — create it only if you use backports)"
    else
      warn "ubuntu-${suite} not available (repository not created, or a different slug)"
    fi
  fi
done

if [ -z "$suites" ]; then
  say ""
  bad "no usable suite found"
  say "      create them in the console: Repositories -> Add repository, mode proxy-cache,"
  say "      publish slug ubuntu-${codename} (and -updates, -security)"
  exit 1
fi

say ""
say "== 4. proposed $LIST_FILE ================================================="
proposed=""
for suite in $suites; do
  line="deb ${PUBLIC}/repo/ubuntu-${suite}/ ${suite} ${COMPONENTS}"
  proposed="${proposed}${line}
"
  printf '   %s\n' "$line"
done

# which existing lines will be commented out, which are kept
# shellcheck disable=SC2086
will_disable=$(distro_line_count)
# shellcheck disable=SC2086
kept=$(filter_lines print $CONFIG_FILES 2>/dev/null | grep -cE "^[[:space:]]*deb(-src)? " || true)

say ""
say "== 5. other sources ======================================================"
printf '   distribution lines to disable : %s\n' "$will_disable"
printf '   vendor / other lines kept     : %s\n' "$kept"
if [ "$will_disable" -gt 0 ]; then
  # shellcheck disable=SC2086
  filter_lines mark $CONFIG_FILES 2>/dev/null | grep -F "$MARKER" | sed 's/^/     - /'
fi
if [ "$kept" -gt 0 ]; then
  say "   kept, not touched:"
  # shellcheck disable=SC2086
  filter_lines print $CONFIG_FILES 2>/dev/null | sed 's/^/     + /'
fi

if [ "$DRY_RUN" = 1 ]; then
  say ""
  say "dry run — nothing was written. Re-run without --dry-run to apply."
  exit 0
fi

if [ "$ASSUME_YES" != 1 ]; then
  say ""
  printf 'Apply this? Distribution sources will be commented out. [y/N] '
  read -r answer
  case "$answer" in y|Y|yes|YES) : ;; *) say "aborted"; exit 1 ;; esac
fi

say ""
say "== 6. backup ============================================================="
stamp=$(date +%Y%m%d-%H%M%S)
backup_dir="${BACKUP_ROOT}/${stamp}"
mkdir -p "$backup_dir"
# shellcheck disable=SC2086
for f in $CONFIG_FILES /etc/apt/sources.list.d/*.sources "$LIST_FILE"; do
  [ -f "$f" ] || continue
  cp -a "$f" "$backup_dir/" && ok "saved $f"
done
cat > "$backup_dir/restore.sh" <<'RESTORE'
#!/usr/bin/env bash
# restore the apt configuration captured before the PatchForge cutover
set -uo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
rm -f /etc/apt/sources.list.d/00-patchforge.list
if [ -f "$dir/sources.list" ]; then cp -a "$dir/sources.list" /etc/apt/sources.list; fi
for f in "$dir"/*; do
  name=$(basename "$f")
  case "$name" in
    restore.sh|sources.list) continue ;;
    *.disabled) cp -a "$f" /etc/apt/sources.list.d/"${name%.disabled}" ;;
    *) cp -a "$f" /etc/apt/sources.list.d/"$name" ;;
  esac
done
printf 'restored from %s\n' "$dir"
RESTORE
chmod +x "$backup_dir/restore.sh"
ok "restore script: $backup_dir/restore.sh"

say ""
say "== 7. apply =============================================================="
printf '%s' "$proposed" > "$LIST_FILE"
chmod 644 "$LIST_FILE"
ok "wrote $LIST_FILE"

# deb822 files that declare our suites are moved aside entirely
for f in /etc/apt/sources.list.d/*.sources; do
  [ -f "$f" ] || continue
  # never touch a deb822 file that already points at us: `apt modernize-sources` rewrites
  # 00-patchforge.list into a .sources file, and disabling it would remove the repository
  if grep -qF "$host_only" "$f" 2>/dev/null; then
    ok "kept $(basename "$f") — it already points at $host_only"
    continue
  fi
  if grep -qE "^Suites:.*${codename}" "$f" 2>/dev/null; then
    mv "$f" "$backup_dir/$(basename "$f").disabled" && ok "disabled $(basename "$f")"
  fi
done

# one-line deb sources: comment out the distribution ones, keep vendor repos
changed=0
# shellcheck disable=SC2086
for f in $CONFIG_FILES; do
  [ -f "$f" ] || continue
  tmp=$(mktemp)
  filter_lines mark "$f" > "$tmp"
  if ! cmp -s "$f" "$tmp"; then
    cat "$tmp" > "$f"
    changed=$((changed + 1))
    ok "commented distribution lines in $f"
  fi
  rm -f "$tmp"
done
[ "$changed" -eq 0 ] && say "   nothing to comment — no other distribution source present"

say ""
say "== 8. prove it ==========================================================="
apt-get clean >/dev/null 2>&1
update_out=$(apt-get update 2>&1 || true)
printf '%s\n' "$update_out" | grep -E "^(Get|Hit|Err)" | head -25 | sed 's/^/   /'

rc=0
all_errors=$(printf '%s\n' "$update_out" | grep -cE "^Err:|Failed to fetch" || true)
ours_errors=$(printf '%s\n' "$update_out" | grep -E "^Err:|Failed to fetch" | grep -cF "$host_only" || true)
other_errors=$((all_errors - ours_errors))
remaining=$(distro_line_count)

# only PatchForge's own errors change the verdict; a vendor repo failing is its own problem
if [ "$ours_errors" -gt 0 ]; then
  bad "$ours_errors fetch error(s) from $host_only — usually a component the repository does not carry"
  printf '%s\n' "$update_out" | grep -E "^Err:|Failed to fetch" | grep -F "$host_only" | head -5 | sed 's/^/        /'
  say "        retry with:  sudo PF_COMPONENTS=\"main universe\" $0 --yes"
  rc=1
fi
if [ "$other_errors" -gt 0 ]; then
  warn "$other_errors fetch error(s) on other repositories (not PatchForge) — those are separate problems"
fi
if [ "$remaining" -gt 0 ]; then
  bad "$remaining distribution source line(s) are still active"
  say "        inspect:  sudo grep -rn '${codename}' /etc/apt/sources.list /etc/apt/sources.list.d/"
  rc=1
fi

# the decisive test: where does a distro package come from now?
pkg=""
for candidate in sudo bash apt coreutils; do
  if dpkg-query -W -f='${Status}' "$candidate" 2>/dev/null | grep -q "install ok installed"; then
    pkg="$candidate"
    break
  fi
done

if [ -n "$pkg" ]; then
  candidate=$(apt-cache policy "$pkg" 2>/dev/null | awk '/Candidate:/ {print $2; exit}')
  origin=$(apt-cache policy "$pkg" 2>/dev/null | grep -A1 "500 " | grep -m1 "$host_only" || true)
  if [ -z "$candidate" ] || [ "$candidate" = "(none)" ]; then
    warn "apt has no candidate for $pkg — this suite has no Packages index in the repository yet"
    say "        run a sync for it in the console, then re-run this script"
  elif [ -n "$origin" ]; then
    ok "apt resolves $pkg from ${PUBLIC}/repo/"
    printf '        %s\n' "$origin"
  else
    bad "apt still resolves $pkg from another source:"
    apt-cache policy "$pkg" 2>/dev/null | grep -A1 "500 " | head -4 | sed 's/^/        /'
    rc=1
  fi

  if [ "$rc" -eq 0 ] && [ -n "$candidate" ] && [ "$candidate" != "(none)" ]; then
    payload_out=$(apt-get install --reinstall -y "$pkg" 2>&1 || true)
    printf '%s\n' "$payload_out" | grep -E "^(Get|Need to get|Fetched)" | sed 's/^/   /'
    if printf '%s\n' "$payload_out" | grep -q "Need to get 0 B"; then
      warn "apt answered from its own archive cache — no download took place; rerun later for a clean proof"
    elif printf '%s\n' "$payload_out" | grep -qE "^Get:[0-9]+ ${PUBLIC}/repo/"; then
      ok "payload for $pkg came from the PatchForge repository"
    else
      bad "payload for $pkg did not come from the PatchForge repository"
      rc=1
    fi
  fi
fi

say ""
say "== result ================================================================"
if [ "$rc" -eq 0 ]; then
  say "this host now patches from ${PUBLIC}"
  say "undo:  sudo $0 --rollback"
  exit 0
fi
say "some checks failed — read the FAIL lines above"
say "undo:  sudo $0 --rollback"
exit 1

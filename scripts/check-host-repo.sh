#!/usr/bin/env bash
# Prove that this host really fetches packages from a PatchForge repository.
#
#   sudo check-host-repo                                      # uses /etc/patchforge/tools.env
#   sudo PF_PUBLIC_URL=https://patch.example.com check-host-repo
#   bash check-host-repo.sh bash                              # different package for the payload proof
#
# Runs on a MANAGED host as root. Exits 1 if any check fails, so it can be used in a
# cron job or an Ansible task.
set -uo pipefail

# Precedence: environment, then the file rollout-host wrote on first install, then an
# error. A public repository cannot carry one lab's hostname, so there is no default.
if [ -z "${PF_PUBLIC_URL:-}" ] && [ -r /etc/patchforge/tools.env ]; then
  . /etc/patchforge/tools.env
fi
PUBLIC="${PF_PUBLIC_URL:-}"
codename=""
if [ -r /etc/os-release ]; then
  codename=$( . /etc/os-release 2>/dev/null; printf '%s' "${VERSION_CODENAME:-}" )
fi
host_only="${PUBLIC#*://}"          # strip scheme
host_only="${host_only%%/*}"        # strip any path
package="${1:-sudo}"
failures=0

say() { printf '%s\n' "$*"; }
ok()  { printf '   OK    %s\n' "$*"; }
bad() { printf '   FAIL  %s\n' "$*"; failures=$((failures + 1)); }

say "== 1. configured sources ==============================================="
srcs=$(grep -rhE "^[[:space:]]*deb |^URIs:" \
  /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources \
  2>/dev/null || true)
if [ -n "$srcs" ]; then printf '%s\n' "$srcs" | sed 's/^/   /'; else say "   (no sources found)"; fi
[ -s /etc/apt/sources.list.d/00-patchforge.list ] && ok "patchforge list present" \
  || say "   note: /etc/apt/sources.list.d/00-patchforge.list is absent"

say ""
say "== 2. is upstream still enabled? ======================================="
# only files apt actually reads: *.list, *.sources and sources.list. A ".bak" or ".disabled"
# copy is inert, and reporting it as live is a false alarm the operator cannot act on.
upstream=$(grep -lE "archive\.ubuntu\.com|security\.ubuntu\.com|deb\.debian\.org|download\.docker\.com" \
  /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true)
if [ -n "$upstream" ]; then
  say "   these files still point at the public internet:"
  printf '%s\n' "$upstream" | sed 's/^/     /'
  say "   (fine for a vendor repo like docker, not fine for the distro suites)"
else
  ok "no public distro mirror left — patching cannot fall back to the internet"
fi

say ""
say "== 3. where did the indexes come from? ================================="
update_out=$(apt-get update 2>&1 || true)
printf '%s\n' "$update_out" | grep -E "^(Get|Hit|Ign|Err):" | sed 's/^/   /'
# A vendor index (crowdsec, elastic, zeek, docker) is meant to keep coming from its own
# host. What must never happen is a *distribution* index arriving from an outside mirror,
# so the test is the suite name, not the host name.
distro_outside=$(printf '%s\n' "$update_out" | grep -E "^(Get|Hit):" \
  | grep -v "$host_only" | grep -cE "(^|[^a-z])${codename}(-|/| |$)" || true)
vendor_outside=$(printf '%s\n' "$update_out" | grep -E "^(Get|Hit):" \
  | grep -v "$host_only" | wc -l)
if [ "$distro_outside" -gt 0 ]; then
  bad "$distro_outside distribution index line(s) came from an outside mirror"
  printf '%s\n' "$update_out" | grep -E "^(Get|Hit):" | grep -v "$host_only" \
    | grep -E "(^|[^a-z])${codename}(-|/| |$)" | sed 's/^/        /'
elif [ "$vendor_outside" -gt 0 ]; then
  ok "no ${codename} index came from outside $host_only"
  say "         $vendor_outside vendor index line(s) kept (their own repositories, as intended)"
else
  ok "every index came from $host_only"
fi

say ""
say "== 4. does a real package come from the repository? ===================="
say "   (clearing apt's own archive cache first, or this proves nothing)"
apt-get clean >/dev/null 2>&1
payload_out=$(apt-get install --reinstall -y "$package" 2>&1 || true)
printf '%s\n' "$payload_out" | grep -E "^(Get|Need to get|Fetched)" | sed 's/^/   /'
if printf '%s\n' "$payload_out" | grep -q "Need to get 0 B"; then
  bad "apt answered from /var/cache/apt/archives — nothing was downloaded"
elif printf '%s\n' "$payload_out" | grep -qE "^Get:[0-9]+ $PUBLIC/repo/"; then
  ok "payload served by $PUBLIC/repo/"
else
  bad "payload did not come from the PatchForge repository"
fi

say ""
say "== 5. transport ======================================================="
case "$PUBLIC" in
  https://*)
    if curl -fsS --max-time 10 "$PUBLIC/api/v1/healthz" >/dev/null 2>&1; then
      ok "HTTPS to $host_only works (certificate trusted)"
    else
      bad "HTTPS failed — install the issuing CA in /usr/local/share/ca-certificates, then update-ca-certificates"
    fi ;;
  *) say "   plain HTTP, no certificate to check" ;;
esac

say ""
if [ "$failures" -eq 0 ]; then
  say "RESULT: this host patches from $PUBLIC"
  exit 0
fi
say "RESULT: $failures check(s) failed — see above"
exit 1

#!/usr/bin/env bash
# PatchForge smoke test — exercises the parts that matter, against a running API.
#
#   ./scripts/smoke-test.sh [base-url]        # default http://127.0.0.1:8099
#
# What it proves, in order:
#   1. the API boots and answers /healthz
#   2. admin login returns a JWT with the right permissions
#   3. a host can be enrolled with a single-use token and gets its own API key
#   4. an inventory report is ingested and updates are detected
#   5. a policy run materialises a patch job with a frozen plan
#   6. the two-person rule REFUSES self-approval on a production group (must 403)
#   7. a second approver is allowed (must 200)
#   8. the hash-chained audit log verifies
#
# Exit code 0 = all checks passed. 1 = at least one failure. 2 = missing tooling.
# Requires: curl, python3. Leaves test data in the database (names carry a timestamp
# suffix); delete the dev SQLite file to reset.
set -uo pipefail

BASE="${1:-http://127.0.0.1:8099}"
SUF="$(date +%s)"
PASS=0
FAIL=0
BODY="$(mktemp)"
BODY2="$(mktemp)"
trap 'rm -f "$BODY" "$BODY2"' EXIT

c_pass=$'\033[32m'; c_fail=$'\033[31m'; c_dim=$'\033[2m'; c_off=$'\033[0m'
ok()  { PASS=$((PASS+1)); printf '  %sPASS%s %s\n' "$c_pass" "$c_off" "$1"; }
no()  { FAIL=$((FAIL+1)); printf '  %sFAIL%s %s\n' "$c_fail" "$c_off" "$1"; [ -n "${2:-}" ] && printf '       %s%s%s\n' "$c_dim" "$2" "$c_off"; return 0; }
head_() { printf '\n%s\n' "$1"; }

need() { command -v "$1" >/dev/null 2>&1 || { printf 'missing dependency: %s\n' "$1"; exit 2; }; }
need curl
need python3

req() { # method path [token|-] [json-body]
  local m="$1" p="$2" t="${3:--}" b="${4:-}"
  local args=(-sS -o "$BODY" -w '%{http_code}' -X "$m" "$BASE$p" -H 'Content-Type: application/json')
  [ "$t" != "-" ] && args+=(-H "Authorization: Bearer $t")
  [ -n "$b" ] && args+=(-d "$b")
  curl "${args[@]}"
}

jget() { # top-level key of the last response body
  python3 - "$BODY" "$1" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    print(""); raise SystemExit
print(d.get(sys.argv[2], "") if isinstance(d, dict) else "")
PY
}

jpath() { # dotted path, supports a[0] indexing
  python3 - "$BODY" "$1" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    print(""); raise SystemExit
cur = d
for part in sys.argv[2].split("."):
    try:
        if part.endswith("]"):
            k, i = part[:-1].split("[")
            cur = cur[k][int(i)] if k else cur[int(i)]
        else:
            cur = cur[part]
    except Exception:
        print(""); raise SystemExit
print(cur if isinstance(cur, (str, int, float)) else json.dumps(cur))
PY
}

printf 'PatchForge smoke test → %s\n' "$BASE"

# ---------------------------------------------------------------- 1. health
head_ "1. API reachable"
code="$(req GET /api/v1/healthz)"
if [ "$code" = "200" ]; then ok "GET /api/v1/healthz → 200"; else no "GET /api/v1/healthz → $code" "is the API running on $BASE ?"; printf '\nAborting: nothing else can pass without the API.\n'; exit 1; fi

# ---------------------------------------------------------------- 2. login
head_ "2. Admin login"
code="$(req POST /api/v1/auth/login - "{\"email\":\"${PF_ADMIN_EMAIL:-admin@patchforge.lab}\",\"password\":\"${PF_ADMIN_PASSWORD:-ChangeMe-2026}\"}")"
if [ "$code" = "200" ]; then
  TOKEN="$(jget access_token)"
  ok "login → 200 (token ${#TOKEN} chars)"
else
  no "login → $code" "$(head -c 300 "$BODY")"
  printf '\nAborting: cannot continue without a token.\n'; exit 1
fi

code="$(req GET /api/v1/auth/me "$TOKEN")"
if [ "$code" = "200" ] && jget email >/dev/null; then ok "GET /auth/me → $(jget role)"; else no "GET /auth/me → $code"; fi

# ---------------------------------------------------------------- 3. group + host
head_ "3. Production group and host enrolment"
code="$(req POST /api/v1/groups "$TOKEN" "{\"name\":\"prod-$SUF\",\"description\":\"smoke test\",\"is_production\":true}")"
if [ "$code" = "201" ]; then GID="$(jget id)"; ok "group created (is_production=true)"; else no "group create → $code" "$(cat "$BODY")"; GID=""; fi

code="$(req POST /api/v1/hosts "$TOKEN" "{\"hostname\":\"smoke-$SUF\",\"group_id\":\"$GID\",\"labels\":{\"env\":\"test\"}}")"
if [ "$code" = "201" ]; then
  HID="$(jget id)"; ETOK="$(jget enrollment_token)"
  ok "host created + enrollment token issued"
  printf '       %s\n' "$(jget install_command)"
else
  no "host create → $code" "$(cat "$BODY")"; HID=""; ETOK=""
fi

# ---------------------------------------------------------------- 4. agent
head_ "4. Agent enrol + inventory report"
code="$(curl -sS -o "$BODY" -w '%{http_code}' -X POST "$BASE/api/v1/agent/enroll" -H 'Content-Type: application/json' \
  -d "{\"token\":\"$ETOK\",\"host\":{\"hostname\":\"smoke-$SUF\",\"os_family\":\"deb\",\"os_version\":\"24.04\",\"kernel\":\"6.8.0\",\"arch\":\"x86_64\",\"agent_version\":\"0.1.0\"}}")"
if [ "$code" = "200" ]; then AKEY="$(jget api_key)"; ok "agent enrolled, per-host API key issued"; else no "agent enroll → $code" "$(cat "$BODY")"; AKEY=""; fi

# Replaying the same single-use token must fail.
code="$(curl -sS -o "$BODY" -w '%{http_code}' -X POST "$BASE/api/v1/agent/enroll" -H 'Content-Type: application/json' \
  -d "{\"token\":\"$ETOK\",\"host\":{\"hostname\":\"smoke-$SUF\",\"os_family\":\"deb\"}}")"
if [ "$code" = "401" ]; then ok "enrollment token replay rejected (401)"; else no "token replay returned $code (expected 401)"; fi

code="$(curl -sS -o "$BODY" -w '%{http_code}' -X POST "$BASE/api/v1/agent/report" -H "Authorization: Bearer $AKEY" -H 'Content-Type: application/json' \
  -d "{\"host\":{\"hostname\":\"smoke-$SUF\",\"os_family\":\"deb\",\"os_version\":\"24.04\",\"kernel\":\"6.8.0\",\"arch\":\"x86_64\",\"agent_version\":\"0.1.0\",\"reboot_required\":false},
       \"packages\":[
         {\"name\":\"libssl3\",\"arch\":\"amd64\",\"installed\":\"3.0.13-0ubuntu3.4\",\"available\":\"3.0.13-0ubuntu3.5\",\"is_security\":true,\"repo\":\"noble-security\"},
         {\"name\":\"openssl\",\"arch\":\"amd64\",\"installed\":\"3.0.13-0ubuntu3.4\",\"available\":\"3.0.13-0ubuntu3.5\",\"is_security\":true,\"repo\":\"noble-security\"},
         {\"name\":\"bash\",\"arch\":\"amd64\",\"installed\":\"5.2.21-2ubuntu4\",\"available\":null,\"is_security\":false,\"repo\":\"noble\"}
       ],\"repos\":[]}")"
if [ "$code" = "200" ]; then ok "report ingested ($(jget packages) packages)"; else no "report → $code" "$(cat "$BODY")"; fi

code="$(req GET "/api/v1/hosts/$HID" "$TOKEN")"
if [ "$code" = "200" ]; then
  upd="$(python3 - "$BODY" <<'PY'
import json,sys
d=json.load(open(sys.argv[1]))
print(sum(1 for p in d.get("packages",[]) if p.get("needs_update")))
PY
)"
  if [ "${upd:-0}" -ge 2 ]; then ok "inventory shows $upd pending update(s)"; else no "expected ≥2 pending updates, got ${upd:-0}"; fi
else no "host detail → $code"; fi

# ---------------------------------------------------------------- 5. plan
head_ "5. Policy run materialises a pinned plan"
code="$(req POST /api/v1/policies "$TOKEN" "{\"name\":\"smoke-policy-$SUF\",\"group_id\":\"$GID\",\"security_only\":true,\"require_approval\":true}")"
if [ "$code" = "201" ]; then PID="$(jget id)"; ok "policy created"; else no "policy create → $code" "$(cat "$BODY")"; PID=""; fi

code="$(req POST /api/v1/patch-runs "$TOKEN" "{\"policy_id\":\"$PID\",\"host_ids\":[\"$HID\"]}")"
if [ "$code" = "201" ]; then
  JID="$(jpath jobs[0].id)"
  NPKG="$(jpath jobs[0].packages)"
  if [ "${NPKG:-0}" -ge 1 ]; then ok "job $JID created with $NPKG package(s) in the plan"; else no "job created but plan is empty" "inventory had no pending updates — fix step 4 first"; fi
else no "patch run → $code" "$(cat "$BODY")"; JID=""; fi

if [ -z "${JID:-}" ]; then
  head_ "6. Two-person rule — SKIPPED"
  no "cannot test approval without a job" "the planner produced no job; steps 4/5 failed first"
  printf '\n────────────────────────────────────────\n %d passed, %d failed — stopping before approval checks\n' "$PASS" "$FAIL"
  exit 1
fi

# ---------------------------------------------------------------- 6. 2-person rule
head_ "6. Two-person rule (the security gate)"
code="$(req POST "/api/v1/jobs/$JID/approve" "$TOKEN")"
if [ "$code" = "403" ]; then ok "self-approval on a production group refused (403)"; else no "self-approval returned $code (expected 403)" "$(cat "$BODY")"; fi

# ---------------------------------------------------------------- 7. second approver
head_ "7. Independent approver is allowed"
code="$(req POST /api/v1/users "$TOKEN" "{\"email\":\"approver-$SUF@patchforge.lab\",\"password\":\"ApproveMe-2026\",\"role\":\"approver\",\"display_name\":\"Smoke Approver\"}")"
if [ "$code" = "201" ]; then ok "second user created with role=approver"; else no "user create → $code" "$(cat "$BODY")"; fi

code="$(req POST /api/v1/auth/login - "{\"email\":\"approver-$SUF@patchforge.lab\",\"password\":\"ApproveMe-2026\"}")"
if [ "$code" = "200" ]; then TOKEN2="$(jget access_token)"; ok "approver login → 200"; else no "approver login → $code"; TOKEN2=""; fi

code="$(req POST "/api/v1/jobs/$JID/approve" "${TOKEN2:--}")"
if [ "$code" = "200" ]; then ok "approval by a second person accepted"; else no "approval → $code" "$(cat "$BODY")"; fi

# The agent contract. An annotation/response mismatch here returns 500 and the
# agent can only report "poll failed", so a human sees nothing until jobs pile up.
code="$(req GET /api/v1/agent/jobs "${AKEY:--}")"
if [ "$code" = "200" ] && grep -q '"jobs"' "$BODY"; then
  ok "agent job queue readable (200 with jobs[] shape)"
else
  no "agent job queue → $code (expected 200 with a jobs array)" "$(cat "$BODY")"
fi

# ---------------------------------------------------------------- 8. audit
head_ "8. Tamper-evident audit chain"
code="$(req GET /api/v1/audit/verify "$TOKEN")"
if [ "$code" = "200" ] && [ "$(jget ok)" = "True" ]; then
  ok "hash chain verified ($(jget checked) entries)"
else
  no "audit verify → $code ok=$(jget ok)" "$(cat "$BODY")"
fi

code="$(req GET "/api/v1/audit?limit=5" "$TOKEN")"
if [ "$code" = "200" ] && grep -q '"entry_hash"' "$BODY"; then ok "audit entries returned with hashes"; else no "audit list → $code"; fi

# ---------------------------------------------------------------- 9. cleanup
head_ "9. Cleanup"
code="$(req DELETE "/api/v1/hosts/$HID?force=true" "$TOKEN")"
if [ "$code" = "200" ]; then
  ok "smoke host removed (no junk left in the inventory)"
else
  no "host cleanup → $code" "$(cat "$BODY")"
fi

# ---------------------------------------------------------------- summary
printf '\n────────────────────────────────────────\n'
printf ' %d passed, %d failed\n' "$PASS" "$FAIL"
printf '────────────────────────────────────────\n'
if [ "$FAIL" -gt 0 ]; then
  printf 'Fix list: send the FAIL lines above (and the bracketed detail) back to Hermes.\n'
  exit 1
fi
printf 'Core control plane behaves as designed. Next: repositories (see TESTING.md, tier 3).\n'
exit 0

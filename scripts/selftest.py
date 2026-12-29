#!/usr/bin/env python3
"""Exercise every PatchForge path an operator touches and print a status table.

    python3 scripts/selftest.py host1.example.com
    python3 scripts/selftest.py host1.example.com --server http://patchforge.example.com

Read-only except for three deliberately harmless probes: a refresh request, an
alias rewrite to its current value, and a DELETE aimed at a random id that must
come back 404 (a 403 there means permissions are still wrong).

The password is read with getpass, so it never appears in your shell history.
"""
from __future__ import annotations

import argparse
import datetime
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

OK, WARN, BAD = "ok  ", "warn", "FAIL"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("hostname", nargs="?", help="host to probe (default: first in inventory)")
    ap.add_argument("--server", default="http://127.0.0.1:8099")
    ap.add_argument("--email", default="admin@patchforge.lab")
    args = ap.parse_args()
    base = args.server.rstrip("/")
    token: str | None = None

    def call(method: str, path: str, payload: dict | None = None) -> tuple[int, str]:
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()
        except urllib.error.URLError as exc:
            return 0, f"cannot reach {base}: {exc.reason}"

    print(f"\nPatchForge self-test → {base}\n" + "─" * 62)

    status, _ = call("GET", "/api/v1/healthz")
    print(f"{OK if status == 200 else BAD}  GET   /healthz                      {status}")
    if status != 200:
        print("\nThis script runs ON the PatchForge server — the machine where the API")
        print("listens. On a managed host the only command is the install one-liner.")
        return 1

    password = os.environ.get("PF_PASSWORD") or getpass.getpass(f"password for {args.email} (hidden, then Enter): ")
    status, body = call("POST", "/api/v1/auth/login", {"email": args.email, "password": password})
    print(f"{OK if status == 200 else BAD}  POST  /auth/login                   {status}")
    if status != 200:
        print("      " + body[:300])
        return 1
    token = json.loads(body)["access_token"]

    status, body = call("GET", "/api/v1/auth/me")
    perms: list[str] = []
    if status == 200:
        me = json.loads(body)
        perms = me.get("permissions") or []
        print(f"{OK}  GET   /auth/me                      {status}  role={me.get('role')}")
        print(f"       permissions: {', '.join(perms) or '(none)'}")
        for need in ("host:write", "patch:approve", "patch:request"):
            mark = OK if need in perms else BAD
            print(f"       {mark} {need}")

    status, body = call("GET", "/api/v1/hosts")
    hosts = json.loads(body) if status == 200 else []
    print(f"\n{OK if status == 200 else BAD}  GET   /hosts                        {status}  ({len(hosts)} host(s))")
    if status != 200:
        print("      " + body[:300])
        return 1

    for h in hosts:
        seen = h.get("last_seen_at")
        age = "never"
        if seen:
            try:
                age = f"{int(time.time() - float(seen))}s ago"
            except (TypeError, ValueError):
                try:
                    age = f"{int(time.time() - datetime.datetime.fromisoformat(str(seen).replace('Z', '+00:00')).timestamp())}s ago"
                except ValueError:
                    age = str(seen)[:19]
        verdict = OK if seen and not h.get("stale") else WARN
        alias = (h.get("labels") or {}).get("alias")
        label = f"{h.get('hostname')}{' (' + alias + ')' if alias else ''}"
        print(f"       {verdict} {label:26} agent={h.get('agent_version') or '—':8} "
              f"seen={age:12} pkgs={h.get('installed', 0)} upd={h.get('updates', 0)}")

    target = None
    if args.hostname:
        target = next((h for h in hosts if h.get("hostname") == args.hostname), None)
    elif hosts:
        target = hosts[0]
    if target is None:
        print(f"\n{BAD}  no host matching {args.hostname!r}")
        return 1

    hid, name = target["id"], target.get("hostname")
    print(f"\ntarget: {name}  ({hid})")

    status, body = call("POST", f"/api/v1/hosts/{hid}/refresh")
    print(f"{OK if status == 200 else BAD}  POST  /hosts/{name}/refresh           {status}")
    if status != 200:
        print("      " + body[:300])

    status, body = call("PATCH", f"/api/v1/hosts/{hid}",
                        {"alias": (target.get("labels") or {}).get("alias") or ""})
    print(f"{OK if status == 200 else BAD}  PATCH /hosts/{name}                   {status}")
    if status != 200:
        print("      " + body[:300])

    status, body = call("DELETE", f"/api/v1/hosts/does-not-exist-{uuid.uuid4().hex[:8]}")
    ok = status in (404, 400)
    print(f"{OK if ok else BAD}  DELETE /hosts/<random id>            {status}  "
          f"{'(permission passes)' if ok else '(permission still refused!)'}")
    if not ok:
        print("      " + body[:300])

    status, body = call("GET", "/api/v1/jobs?limit=50")
    jobs = json.loads(body) if status == 200 else []
    counts: dict[str, int] = {}
    for j in jobs:
        counts[j.get("state", "?")] = counts.get(j.get("state", "?"), 0) + 1
    print(f"\n{OK if status == 200 else BAD}  GET   /jobs                        {status}  "
          f"{ {k: v for k, v in sorted(counts.items())} }")
    mine = [j for j in jobs if j.get("host_id") == hid or j.get("host") == name]
    for j in mine[:5]:
        print(f"       {j.get('state'):16} {j.get('id', '')[:8]}  "
              f"{len(j.get('plan') or [])} pkgs  {j.get('failure_reason') or ''}"[:110])

    status, body = call("GET", "/api/v1/audit?limit=5")
    print(f"{OK if status == 200 else BAD}  GET   /audit                       {status}")
    if status == 200:
        payload = json.loads(body)
        rows = payload if isinstance(payload, list) else payload.get("entries", [])
        for row in rows[:5]:
            when = str(row.get("ts") or row.get("at"))[:19]
            print(f"       {when}  {str(row.get('severity', 'info')):8} "
                  f"{str(row.get('action')):26} {(row.get('entity') or row.get('object_id') or '')[:24]}")

    print("\n" + "─" * 62)
    print("If a host shows seen=never, its agent is not installed — no refresh or")
    print("patch job can complete until it is. Re-enrol it:")
    print(f"  python3 scripts/reissue-token.py {name} --public {base}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

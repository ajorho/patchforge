#!/usr/bin/env python3
"""Print a ready-to-run enrolment command for a host that already exists.

Use this when an agent was uninstalled, its machine was rebuilt, or its key was
lost. The host record — inventory, job history, audit trail — is kept; only the
credential is reissued. The previous key stops working the moment the new agent
enrols.

    python3 scripts/reissue-token.py host1.example.com
    python3 scripts/reissue-token.py host1.example.com --public http://patchforge.example.com

Credentials are read interactively (getpass), so no password is ever printed,
logged, or left in shell history.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    ap = argparse.ArgumentParser(description="Reissue an enrolment token for an existing host")
    ap.add_argument("hostname", help="host name as shown in the console")
    ap.add_argument("--server", default="http://127.0.0.1:8099",
                    help="API base URL (default: %(default)s)")
    ap.add_argument("--public", default=None,
                    help="URL the agent should use; defaults to --server")
    ap.add_argument("--email", default="admin@patchforge.lab", help="account to authenticate as")
    ap.add_argument("--token-only", action="store_true",
                    help="print just the token (for shell capture); nothing else")
    args = ap.parse_args()

    def call(path: str, payload: dict | None = None, token: str | None = None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            args.server + path, data=data,
            method="POST" if data is not None else "GET",
        )
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read()
            return json.loads(body) if body else None

    password = os.environ.get("PF_PASSWORD") or getpass.getpass(f"password for {args.email}: ")
    try:
        auth = call("/api/v1/auth/login", {"email": args.email, "password": password})
    except urllib.error.HTTPError as exc:
        print(f"login failed: {exc.code} {exc.reason}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"cannot reach {args.server}: {exc.reason}", file=sys.stderr)
        print("This script runs ON the PatchForge server (where the API listens).", file=sys.stderr)
        print("A managed host only ever runs the install one-liner.", file=sys.stderr)
        return 1

    token = (auth or {}).get("access_token")
    if not token:
        print("login returned no token", file=sys.stderr)
        return 1

    hosts = call("/api/v1/hosts", token=token) or []
    matches = [h for h in hosts if h.get("hostname") == args.hostname]
    if not matches:
        print(f"no host named {args.hostname!r}; known hosts:", file=sys.stderr)
        for h in hosts:
            print(f"  {h.get('hostname', '?'):24} {h.get('id')}", file=sys.stderr)
        return 1

    host = matches[0]
    issued = call(f"/api/v1/hosts/{host['id']}/enroll-token", {}, token)
    public = (args.public or args.server).rstrip("/")

    if args.token_only:
        print(issued["enrollment_token"])
        return 0

    print()
    print("Run this as root on the target:")
    print()
    print(f"curl -fsSL {public}/install.sh | PF_SERVER={public} PF_TOKEN={issued['enrollment_token']} bash")
    print()
    print(f"token: {issued['enrollment_token']}")
    print(f"  {len(issued['enrollment_token'])} characters · single use · "
          f"expires in {issued.get('expires_in', 900) // 60} minutes")
    print("  the current agent key stops working as soon as the new one enrols")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Create or repair an on-demand cache repository and verify it end to end.

Run this ON THE PATCHFORGE SERVER (patchforge.example.com), not on a managed host.

    python3 scripts/setup-cache-repo.py

It is idempotent: if a repository with the requested slug exists it is updated to
proxy-cache with the given upstream; otherwise it is created. Finally it fetches
Release through the public URL, which both proves the path works and puts the
first entry in the cache.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULTS = {
    "slug": "ubuntu-noble-security",
    "name": "Ubuntu Noble Security (cache)",
    "ecosystem": "deb",
    "upstream": "https://security.ubuntu.com/ubuntu",
    "dist": "noble-security",
    "components": "main universe",
    "archs": "amd64",
    "mode": "proxy-cache",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="http://127.0.0.1:8099", help="API base (local)")
    ap.add_argument("--public", default=os.environ.get("PF_PUBLIC_URL", ""),
                    help="URL hosts will use to reach this server")
    ap.add_argument("--email", default="admin@patchforge.lab")
    ap.add_argument("--slug", default=DEFAULTS["slug"])
    ap.add_argument("--name", default=None, help="display name (default: derived from slug)")
    ap.add_argument("--upstream", default=DEFAULTS["upstream"])
    ap.add_argument("--dist", default=DEFAULTS["dist"])
    ap.add_argument("--components", default=DEFAULTS["components"])
    ap.add_argument("--archs", default=DEFAULTS["archs"])
    ap.add_argument("--max-gib", type=int, default=30, help="cache ceiling to report")
    args = ap.parse_args()
    if not args.public:
        print("set --public http://host[:port] or PF_PUBLIC_URL — the printed deb line "
              "needs an absolute URL", file=sys.stderr)
        return 2

    token: str | None = None

    def call(method: str, path: str, payload: dict | None = None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(args.server + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                return resp.status, (json.loads(body) if body else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, raw

    password = os.environ.get("PF_PASSWORD") or getpass.getpass(
        f"password for {args.email} (hidden, then Enter): "
    )
    status, body = call("POST", "/api/v1/auth/login",
                        {"email": args.email, "password": password})
    if status != 200:
        print(f"login failed: {status} {body}", file=sys.stderr)
        return 1
    token = body["access_token"]

    status, repos = call("GET", "/api/v1/repositories")
    if status != 200:
        print(f"cannot list repositories: {status} {repos}", file=sys.stderr)
        return 1

    existing = next((r for r in repos if r.get("publish_slug") == args.slug), None)
    if existing:
        print(f"repository exists: {args.slug} (mode={existing.get('mode')})")
        patch = {
            "mode": DEFAULTS["mode"],
            "upstream_url": args.upstream,
            "dist": args.dist,
            "components": args.components,
            "archs": args.archs,
        }
        status, body = call("PATCH", f"/api/v1/repositories/{existing['id']}", patch)
        if status != 200:
            print(f"update failed: {status} {body}", file=sys.stderr)
            return 1
        print(f"updated → mode={body.get('mode')} upstream={body.get('upstream_url')} "
              f"dist={body.get('dist')}")
    else:
        payload = {
            "name": args.name or f"{args.slug} (cache)",
            "ecosystem": DEFAULTS["ecosystem"],
            "upstream_url": args.upstream,
            "dist": args.dist,
            "components": args.components,
            "archs": args.archs,
            "mode": DEFAULTS["mode"],
            "publish_slug": args.slug,
            "trust_mode": "signed",
            "schedule_cron": "0 3 * * *",
        }
        status, body = call("POST", "/api/v1/repositories", payload)
        if status not in (200, 201):
            print(f"create failed: {status} {body}", file=sys.stderr)
            return 1
        print(f"created: {args.slug} (mode={body.get('mode')})")

    public = args.public.rstrip("/")
    probe = f"{public}/repo/{args.slug}/dists/{args.dist}/Release"
    print(f"\nprobing {probe}")
    try:
        req = urllib.request.Request(probe, method="GET")
        with urllib.request.urlopen(req, timeout=180) as resp:
            head = resp.read(200).decode(errors="replace").splitlines()[:1]
            print(f"  {resp.status} OK — first line: {head[0] if head else '(empty)'}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        print(f"  {exc.code} {detail}", file=sys.stderr)
        print("\nThe repository is configured but the fetch failed. The detail above "
              "names the cause:\n  'unknown repository'  → slug mismatch (should not "
              "happen here)\n  'upstream returned 403/404' → upstream_url or dist is wrong\n"
              "  'upstream fetch failed: …TLS…' → interception still in the path",
              file=sys.stderr)
        return 1

    print("\n" + "─" * 68)
    print("On every MANAGED HOST (e.g. host1.example.com), as root:")
    print()
    print(f"  echo 'deb {public}/repo/{args.slug}/ {args.dist} {args.components}' \\")
    print("    >> /etc/apt/sources.list.d/00-patchforge.list")
    print("  apt-get update")
    print()
    print("  # append rather than overwrite: each cache repo is one more deb line in the")
    print("  # same file. The 00- prefix makes it load before ubuntu.sources, which is")
    print("  # what makes apt read from the cache for a version both carry.")
    print()
    print(f"Cache ceiling: {args.max_gib} GiB, LRU-evicted.")
    print(f"Watch it fill on the server: du -sh /opt/hermes/workspace/patchforge/data/repo/_cache/*")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

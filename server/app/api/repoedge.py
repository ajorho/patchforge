"""Public repository edge: published mirrors plus an on-demand caching proxy.

Two modes share one URL space, ``/repo/<slug>/…``, so a host's sources.list never
changes when a repository switches mode:

* ``mirror``      — serves the immutable snapshot published under ``published/<slug>``.
* ``proxy-cache`` — fetches from upstream on first request, stores it under
                    ``_cache/<slug>``, and serves later requests locally until the
                    entry ages out or LRU eviction reclaims space.

The cache exists because a full Ubuntu mirror is 60-80 GB per architecture while a
fleet typically installs a few hundred packages. ``PF_CACHE_MAX_BYTES`` is a hard
ceiling: every write is followed by an eviction pass that removes the least
recently used entries until the tree fits again.

This route is intentionally unauthenticated — it is what apt clients talk to.
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..models import Repository

router = APIRouter(prefix="/repo", tags=["repository-edge"])

CHUNK = 256 * 1024
# Per-slug counters: the difference between "bytes served to hosts" and "bytes
# fetched from upstream" is the bandwidth this cache actually saved.
STATS: dict[str, dict[str, int]] = {}


def _stat(slug: str, key: str, amount: int = 1) -> None:
    row = STATS.setdefault(slug, {"hits": 0, "misses": 0, "served_bytes": 0, "fetched_bytes": 0})
    row[key] = row.get(key, 0) + amount


def stats_snapshot(slug: str) -> dict:
    row = STATS.get(slug, {"hits": 0, "misses": 0, "served_bytes": 0, "fetched_bytes": 0})
    saved = max(0, row["served_bytes"] - row["fetched_bytes"])
    total = row["hits"] + row["misses"]
    return {
        **row,
        "requests": total,
        "hit_ratio": round(row["hits"] / total * 100, 1) if total else 0.0,
        "saved_bytes": saved,
    }
# Index files apt revalidates constantly; packages are immutable once released.
METADATA_HINTS = ("Release", "InRelease", "Packages", "Sources", "Contents",
                  "by-hash", "Translation", "Release.gpg", "Packages.gz", "Packages.xz")


def _cache_root(slug: str) -> Path:
    return Path(settings.repo_root) / "_cache" / slug


def _published_root(slug: str) -> Path:
    return Path(settings.repo_root) / "published" / slug


def _safe_rel(path: str) -> str:
    """Reject traversal, absolute paths and NULs before touching the filesystem."""
    clean = path.strip("/")
    if not clean or "\x00" in clean:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid path")
    parts = [p for p in clean.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "path traversal refused")
    return "/".join(parts)


def _is_metadata(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(hint in name for hint in METADATA_HINTS) or "/by-hash/" in rel


def tree_usage(root: Path) -> dict:
    """Files, bytes and the age of the oldest entry in a cache tree."""
    files = 0
    total = 0
    oldest = None
    if not root.is_dir():
        return {"files": 0, "bytes": 0, "oldest_days": None}
    now = time.time()
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            files += 1
            total += st.st_size
            if oldest is None or st.st_mtime < oldest:
                oldest = st.st_mtime
    return {
        "files": files,
        "bytes": total,
        "oldest_days": round((now - oldest) / 86400, 1) if oldest else None,
    }


def evict_to_fit(root: Path, max_bytes: int | None = None) -> dict:
    """Delete least-recently-used files until the tree fits under the ceiling.

    Eviction is by access time, which the serve path refreshes on every hit — so
    what survives is what the fleet actually installs, not what was fetched first.
    """
    limit = settings.cache_max_bytes if max_bytes is None else max_bytes
    if not root.is_dir():
        return {"removed": 0, "freed": 0, "bytes": 0}

    entries: list[tuple[float, int, str]] = []
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            entries.append((st.st_atime, st.st_size, full))
            total += st.st_size

    removed = 0
    freed = 0
    if total > limit:
        entries.sort(key=lambda e: e[0])
        for _atime, size, full in entries:
            if total <= limit:
                break
            try:
                os.unlink(full)
            except OSError:
                continue
            total -= size
            freed += size
            removed += 1
        # prune directories that became empty
        for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
            try:
                if dirpath != str(root) and not os.listdir(dirpath):
                    os.rmdir(dirpath)
            except OSError:
                pass

    return {"removed": removed, "freed": freed, "bytes": total}


def _tls_verify() -> bool | str:
    """httpx `verify` value for upstream fetches.

    True  — normal public PKI (works for archive.ubuntu.com over https)
    path  — a PEM bundle with the firewall's interception CA (preferred)
    False — no verification; apt still checks Ubuntu's/vendor GPG signatures on
            the client, so integrity survives, but do not use this on a network
            you do not control
    """
    if settings.upstream_insecure:
        return False
    if settings.upstream_ca_bundle:
        return settings.upstream_ca_bundle
    return True


async def _fetch_to_cache(repo: Repository, rel: str, target: Path) -> Path:
    url = repo.upstream_url.rstrip("/") + "/" + rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=120.0, verify=_tls_verify()) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise HTTPException(
                        status.HTTP_502_BAD_GATEWAY,
                        f"upstream returned {resp.status_code} for {rel}",
                    )
                with open(tmp, "wb") as fh:
                    async for chunk in resp.aiter_bytes(CHUNK):
                        fh.write(chunk)
    except httpx.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"upstream fetch failed: {exc}") from exc
    finally:
        if tmp.exists() and tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)

    tmp.replace(target)
    return target


# HEAD is here on purpose: apt sends it for a few probes, and some proxies and
# monitoring tools only HEAD. A GET-only route answers 405/404 to those, which reads
# as "repository broken" even though every real download works.
@router.api_route("/{slug}/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_repo_file(
    slug: str, path: str, db: Session = Depends(get_db)
) -> FileResponse:
    rel = _safe_rel(path)
    repo = db.execute(
        select(Repository).where(Repository.publish_slug == slug)
    ).scalar_one_or_none()
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown repository {slug!r}")

    if repo.mode != "proxy-cache":
        base = _published_root(slug)
        candidate = (base / rel).resolve()
        if base.resolve() not in candidate.parents and candidate != base.resolve():
            raise HTTPException(status.HTTP_403_FORBIDDEN, "path traversal refused")
        if candidate.is_file():
            return FileResponse(candidate)
        published = base.is_dir() and any(base.iterdir())
        detail = (
            f"{rel} is not part of the current snapshot"
            if published
            else "this repository has no published content — run a sync, or set "
                 "mode=proxy-cache to serve packages on demand"
        )
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail)

    root = _cache_root(slug)
    target = root / rel
    ttl = settings.cache_metadata_ttl_s if _is_metadata(rel) else settings.cache_package_ttl_s

    if target.is_file():
        age = time.time() - target.stat().st_mtime
        if age <= ttl:
            os.utime(target)          # refresh LRU position
            _stat(slug, "hits")
            _stat(slug, "served_bytes", target.stat().st_size)
            return FileResponse(target)

    await _fetch_to_cache(repo, rel, target)
    _stat(slug, "misses")
    _stat(slug, "served_bytes", target.stat().st_size)
    _stat(slug, "fetched_bytes", target.stat().st_size)
    evict_to_fit(root)
    return FileResponse(target)


def purge_cache(slug: str) -> dict:
    root = _cache_root(slug)
    usage = tree_usage(root)
    if root.is_dir():
        shutil.rmtree(root, ignore_errors=True)
    return {"removed_files": usage["files"], "freed": usage["bytes"]}

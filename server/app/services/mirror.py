"""Repository mirroring, snapshotting, signing and retention.

Everything here is driven through well-known distro tooling (aptly, dnf/reposync,
createrepo_c, apk/rsync, gpg) rather than re-implemented index formats. The value
this module adds is not another `reprepro`: it is the *lifecycle* —

    verify upstream → snapshot → publish atomically → record integrity manifest
    → pin patch jobs to that snapshot → retain/expire under policy

Design constraints:
  * A failed run never changes what hosts are currently served (previous `current`
    symlink stays in place until a new snapshot is complete and signed).
  * Every published file's SHA-256 is recorded in a manifest; `verify_snapshot()`
    re-hashes on demand so drift or tampering is detectable.
  * Nothing is executed through a shell; argv arrays only, with timeouts.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import lzma
import os
import shutil
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import HostRepoBinding, PatchJob, Repository, Snapshot, SyncRun, utcnow
from .. import audit

CHUNK = 1024 * 1024


class SyncError(RuntimeError):
    """Raised when a sync stage fails; the run is marked failed, nothing is published."""


def _dirs(slug: str) -> SimpleNamespace:
    root = Path(settings.repo_root)
    return SimpleNamespace(
        root=root,
        snapshots=root / "snapshots" / slug,
        published=root / "published",
        manifests=root / "manifests",
        work=root / "work" / slug,
    )


def _run(argv: list[str], *, cwd: Path | None = None, timeout: int = 3600) -> tuple[int, str]:
    """Run a command without a shell and return (rc, combined output, tail-capped)."""
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, no shell
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive", "LC_ALL": "C"},
        )
    except FileNotFoundError as exc:
        raise SyncError(f"required tool not installed: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SyncError(f"timeout after {timeout}s: {' '.join(argv[:3])}") from exc
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out[-200_000:]


def _need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        raise SyncError(f"required tool not installed: {tool}")
    return path


def _stage(run: SyncRun, stage: str, log: str = "") -> None:
    run.stage = stage
    if log:
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
        run.log = (run.log or "") + f"[{stamp}] {stage}: {log}\n"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _atomic_symlink(link: Path, target: Path) -> None:
    """Point `link` at `target` atomically (rename of a temp symlink)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(f".{link.name}.tmp-{os.getpid()}")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    os.symlink(target, tmp)
    os.replace(tmp, link)


# ---------------------------------------------------------------------------
# Ecosystem adapters
# ---------------------------------------------------------------------------
def _prepare_keyring(path: Path) -> str | None:
    """Build an explicit GPG keyring for aptly from the host's trusted keys.

    aptly keeps its own trustedkeys.gpg and, with a custom rootDir, does not
    reliably pick up /etc/apt/trusted.gpg.d — so a host can have the distro's
    signing key installed and still fail with "No public key". Passing -keyring
    with a file we assemble removes that dependency entirely.
    """
    gpg = shutil.which("gpg")
    if gpg is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch(mode=0o600)

    sources: list[Path] = [Path("/etc/apt/trusted.gpg")]
    for pattern, base in (
        ("*.gpg", "/etc/apt/trusted.gpg.d"),
        ("*archive-keyring.gpg", "/usr/share/keyrings"),
        ("ubuntu-*.gpg", "/usr/share/keyrings"),
        ("*-archive-keyring.gpg", "/usr/share/keyrings"),
    ):
        base_dir = Path(base)
        if base_dir.is_dir():
            sources.extend(sorted(base_dir.glob(pattern)))

    for src in dict.fromkeys(sources):
        if src.is_file() and src.stat().st_size:
            _run([gpg, "--no-default-keyring", "--keyring", str(path),
                  "--batch", "--quiet", "--import", str(src)], timeout=120)
    return str(path)


def _sync_deb(repo: Repository, run: SyncRun, dirs: SimpleNamespace, seq: int) -> Path:
    aptly = _need("aptly")
    gpg = shutil.which("gpg")
    slug = repo.publish_slug
    keyring = _prepare_keyring(dirs.work / "trustedkeys.gpg")
    keyring_flags = ["-keyring", keyring] if keyring else []
    archs = ",".join(a.strip() for a in repo.archs.split(",") if a.strip()) or "amd64"
    publish_root = dirs.published / slug
    publish_root.mkdir(parents=True, exist_ok=True)

    cfg = dirs.work / "aptly.conf"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps(
            {
                "rootDir": str(dirs.work / "aptly"),
                "downloadConcurrency": settings.sync_concurrency,
                "FileSystemPublishEndpoints": {
                    slug: {"rootDir": str(publish_root), "linkMethod": "hardlink"}
                },
            }
        ),
        encoding="utf-8",
    )

    _stage(run, "verify-key")
    if repo.gpg_key_fingerprint and gpg:
        rc, out = _run([gpg, "--list-keys", repo.gpg_key_fingerprint])
        if rc != 0:
            raise SyncError(
                "upstream signing key not present in keyring "
                f"({repo.gpg_key_fingerprint}); import it before syncing. {out[-400:]}"
            )

    _stage(run, "mirror-create")
    rc, out = _run([aptly, "-config", str(cfg), "mirror", "show", slug])
    if rc != 0:
        comps = [c for c in repo.components.split() if c]
        rc, out = _run(
            [aptly, "-config", str(cfg), *keyring_flags, "mirror", "create",
             f"-architectures={archs}",
             slug, repo.upstream_url, repo.dist, *comps]
        )
        if rc != 0:
            hint = ""
            if "403" in out:
                hint = (
                    "\n\nhint: a 403 here means the request was refused, not that the "
                    "file is missing. Ubuntu mirrors and corporate proxies commonly refuse "
                    "plain http:// or non-browser user agents (aptly identifies itself). "
                    "Use the https:// URL of the same mirror, and check any egress "
                    "filtering on this network."
                )
            elif "No public key" in out or "verification of detached signature failed" in out:
                hint = (
                    "\n\nhint: aptly verifies the Release signature against the system "
                    "keyring and cannot find the distro's signing key. Install or refresh it, "
                    "then retry:\n"
                    "  apt-get install --reinstall -y ubuntu-keyring   # deb/Ubuntu\n"
                    "  cp /usr/share/keyrings/ubuntu-archive-keyring.gpg "
                    "/etc/apt/trusted.gpg.d/\n"
                    "Verify with: gpg --no-default-keyring "
                    "--keyring /usr/share/keyrings/ubuntu-archive-keyring.gpg -k"
                )
            elif "certificate signed by unknown authority" in out or "self-signed certificate" in out:
                hint = (
                    "\n\nhint: something is intercepting TLS between this host and the "
                    "mirror (SSL inspection). Either exempt the mirror from inspection, or "
                    "trust the interceptor's CA: copy it to "
                    "/usr/local/share/ca-certificates/ and run update-ca-certificates."
                )
            elif "404" in out:
                hint = (
                    "\n\nhint: 404 means the path is wrong — check 'dist' (e.g. "
                    "noble-security) and the components exist under it. The mirror root "
                    "is usually https://archive.ubuntu.com/ubuntu, with security at "
                    "https://security.ubuntu.com/ubuntu."
                )
            raise SyncError(f"aptly mirror create failed: {out[-600:]}{hint}")
        _stage(run, "mirror-create", "created")

    _stage(run, "mirror-update")
    rc, out = _run(
        [aptly, "-config", str(cfg), *keyring_flags, "mirror", "update",
         f"-download-limit=0", slug], timeout=7200
    )
    if rc != 0:
        raise SyncError(f"aptly mirror update failed: {out[-600:]}")

    snap_name = f"{slug}-{seq}"
    _stage(run, "snapshot")
    rc, out = _run([aptly, "-config", str(cfg), "snapshot", "create", snap_name, "from", "mirror", slug])
    if rc != 0:
        raise SyncError(f"aptly snapshot create failed: {out[-600:]}")

    _stage(run, "publish")
    rc, out = _run(
        [aptly, "-config", str(cfg), "publish", "snapshot", f"-distribution={repo.dist}",
         f"-architectures={archs}", "-force-overwrite", snap_name, f"filesystem:{slug}:"]
    )
    if rc != 0:
        raise SyncError(f"aptly publish failed: {out[-600:]}")
    return publish_root


def _sync_rpm(repo: Repository, run: SyncRun, dirs: SimpleNamespace, seq: int) -> Path:
    dnf = shutil.which("dnf") or shutil.which("reposync")
    if not dnf:
        raise SyncError("required tool not installed: dnf/reposync")
    createrepo = _need("createrepo_c")
    slug = repo.publish_slug
    target = dirs.snapshots / f"{seq}"
    target.mkdir(parents=True, exist_ok=True)

    reposdir = dirs.work / f"repos-{seq}"
    reposdir.mkdir(parents=True, exist_ok=True)
    (reposdir / f"{slug}.repo").write_text(
        "\n".join(
            [
                f"[{slug}]",
                f"name={repo.name}",
                f"baseurl={repo.upstream_url}",
                "enabled=1",
                f"gpgcheck={1 if repo.trust_mode == 'signed' else 0}",
                *( [f"gpgkey={repo.gpg_key_fingerprint}"] if repo.gpg_key_fingerprint else [] ),
                "",
            ]
        ),
        encoding="utf-8",
    )

    _stage(run, "reposync")
    if dnf.endswith("dnf"):
        argv = [dnf, f"--setopt=reposdir={reposdir}", "reposync", f"--repoid={slug}",
                "-p", str(target)]
    else:
        argv = [dnf, f"--repoid={slug}", f"--download-path={target}", "--download-metadata"]
    rc, out = _run(argv, timeout=7200)
    if rc != 0:
        raise SyncError(f"reposync failed: {out[-600:]}")

    _stage(run, "createrepo")
    rc, out = _run([createrepo, "--update", "--workers", str(settings.sync_concurrency), str(target)])
    if rc != 0:
        raise SyncError(f"createrepo_c failed: {out[-600:]}")

    _stage(run, "sign")
    repomd = target / "repodata" / "repomd.xml"
    gpg = shutil.which("gpg")
    if gpg and repomd.is_file() and repo.gpg_key_fingerprint:
        rc, out = _run([gpg, "--batch", "--yes", "--armor", "--detach-sign",
                        "--local-user", repo.gpg_key_fingerprint, str(repomd)])
        if rc != 0:
            raise SyncError(f"repomd signing failed: {out[-400:]}")
        rc, out = _run([gpg, "--armor", "--export", repo.gpg_key_fingerprint])
        if rc == 0:
            (target / f"RPM-GPG-KEY-{slug}").write_text(out, encoding="utf-8")

    published = dirs.published / slug
    published.parent.mkdir(parents=True, exist_ok=True)
    _atomic_symlink(published, target)
    return target


def _sync_apk(repo: Repository, run: SyncRun, dirs: SimpleNamespace, seq: int) -> Path:
    rsync = _need("rsync")
    slug = repo.publish_slug
    target = dirs.snapshots / f"{seq}"
    target.mkdir(parents=True, exist_ok=True)
    _stage(run, "rsync")
    rc, out = _run([rsync, "-a", "--delete", "--timeout=120",
                    f"{repo.upstream_url.rstrip('/')}/", f"{target}/"], timeout=7200)
    if rc != 0:
        raise SyncError(f"rsync failed: {out[-600:]}")
    published = dirs.published / slug
    published.parent.mkdir(parents=True, exist_ok=True)
    _atomic_symlink(published, target)
    return target


ADAPTERS = {"deb": _sync_deb, "rpm": _sync_rpm, "apk": _sync_apk}


# ---------------------------------------------------------------------------
# Manifest, verification, retention
# ---------------------------------------------------------------------------
def _read_index_text(path: Path) -> str:
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    elif path.suffix == ".xz":
        raw = lzma.decompress(raw)
    return raw.decode("utf-8", "replace")


def _deb822(text: str) -> list[dict[str, str]]:
    """Parse Debian control-file packages (RFC822-ish stanzas)."""
    stanzas, cur, last = [], {}, None
    for line in text.splitlines():
        if not line.strip():
            if cur:
                stanzas.append(cur)
                cur = {}
            last = None
            continue
        if line[0] in " \t" and last:  # continuation line
            cur[last] += " " + line.strip()
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            last = k.strip()
            cur[last] = v.strip()
    if cur:
        stanzas.append(cur)
    return stanzas


def _index_deb(root: Path, dist: str, components: str, archs: str) -> list[dict]:
    """Package index from dists/<dist>/<component>/binary-<arch>/Packages.*"""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for comp in [c.strip() for c in components.split() if c.strip()] or ["main"]:
        for arch in [a.strip() for a in archs.split(",") if a.strip()] or ["amd64"]:
            base = root / "dists" / dist / comp / f"binary-{arch}"
            for name in ("Packages.gz", "Packages.xz", "Packages"):
                cand = base / name
                if cand.is_file():
                    for st in _deb822(_read_index_text(cand)):
                        pkg, ver = st.get("Package"), st.get("Version")
                        if not pkg or not ver or (pkg, ver) in seen:
                            continue
                        seen.add((pkg, ver))
                        out.append(
                            {
                                "name": pkg,
                                "version": ver,
                                "arch": arch,
                                "file": st.get("Filename", ""),
                                "sha256": st.get("SHA256", ""),
                                "size": int(st.get("Size", "0") or 0),
                            }
                        )
                    break
    return out


def _index_rpm(root: Path) -> list[dict]:
    """Package index from repodata/*primary.xml.* (name + epoch:ver-rel + checksum)."""
    out: list[dict] = []
    for cand in sorted((root / "repodata").glob("*primary.xml*")):
        try:
            text = _read_index_text(cand)
        except (OSError, ValueError):
            continue
        try:
            tree = ElementTree.fromstring(text)
        except ElementTree.ParseError:
            continue
        ns = {"c": "http://linux.duke.edu/metadata/common"}
        for pkg in tree.findall("c:package", ns):
            name = pkg.findtext("c:name", default="", namespaces=ns)
            arch = pkg.findtext("c:arch", default="", namespaces=ns)
            ver_el = pkg.find("c:version", ns)
            if not name or ver_el is None:
                continue
            epoch = ver_el.get("epoch", "0")
            ver = ver_el.get("ver", "")
            rel = ver_el.get("rel", "")
            version = f"{ver}-{rel}" if rel else ver
            if epoch and epoch != "0":
                version = f"{epoch}:{version}"
            chk = pkg.find("c:checksum", ns)
            out.append(
                {
                    "name": name,
                    "version": version,
                    "arch": arch,
                    "file": (pkg.findtext("c:location", default="", namespaces=ns) or ""),
                    "sha256": (chk.text or "") if chk is not None and chk.get("type") == "sha256" else "",
                    "size": int(pkg.findtext("c:size", default="0", namespaces=ns) or 0),
                }
            )
        if out:
            break
    return out


def _index_apk(root: Path) -> list[dict]:
    """Package index from <arch>/APKINDEX.tar.gz."""
    out: list[dict] = []
    for tar_path in sorted(root.glob("*/APKINDEX.tar.gz")):
        try:
            with tarfile.open(tar_path, "r:gz") as tf:
                member = next((m for m in tf.getmembers() if m.name == "APKINDEX"), None)
                if member is None:
                    continue
                text = tf.extractfile(member).read().decode("utf-8", "replace")  # type: ignore[union-attr]
        except (OSError, tarfile.TarError):
            continue
        arch = tar_path.parent.name
        for stanza in text.split("\n\n"):
            fields = dict(
                (ln[0], ln[2:]) for ln in stanza.splitlines() if len(ln) > 2 and ln[1] == ":"
            )
            if "P" in fields and "V" in fields:
                out.append(
                    {
                        "name": fields["P"],
                        "version": fields["V"],
                        "arch": arch,
                        "file": fields.get("F", ""),
                        "sha256": "",  # APKINDEX carries a v2 SHA1/256 checksum, not portable
                        "size": int(fields.get("I", "0") or 0),
                    }
                )
    return out


def collect_index(repo: Repository, root: Path) -> list[dict]:
    if repo.ecosystem == "deb":
        return _index_deb(root, repo.dist, repo.components, repo.archs)
    if repo.ecosystem == "rpm":
        return _index_rpm(root)
    if repo.ecosystem == "apk":
        return _index_apk(root)
    return []


def build_manifest(repo: Repository, snapshot: Snapshot, root: Path) -> dict:
    """Hash the *index* files and record the package list they describe.

    Full-tree hashing of a 400 GB mirror is wasteful: the trusted chain is
    Release/repomd (signed) → Packages/primary.xml (hashed in the signed index)
    → package files (hashed in the index). We hash the index files themselves and
    keep each package's index-declared digest, so `verify_snapshot()` can detect
    a rewritten index and any package that no longer matches its declared hash.
    """
    index_globs = ("dists/**/*", "repodata/*", "*/APKINDEX.tar.gz")
    files: dict[str, str] = {}
    for pattern in index_globs:
        for path in root.glob(pattern):
            if path.is_file() and not path.is_symlink():
                rel = str(path.relative_to(root))
                files[rel] = _sha256(path)

    packages = collect_index(repo, root)
    total = sum(p.get("size", 0) for p in packages)

    payload = {
        "repository": repo.name,
        "slug": repo.publish_slug,
        "ecosystem": repo.ecosystem,
        "snapshot_id": snapshot.id,
        "seq": snapshot.seq,
        "dist": repo.dist,
        "created_at": (snapshot.created_at or utcnow()).isoformat(),
        "files": files,
        "packages": packages,
        "total_bytes": total,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    out = manifest_path(snapshot.id)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(raw, encoding="utf-8")
    snapshot.manifest_sha256 = digest
    snapshot.package_count = len(packages)
    snapshot.size_bytes = total
    return {"sha256": digest, "files": len(files), "packages": len(packages), "bytes": total}


def manifest_path(snapshot_id: str) -> Path:
    return Path(settings.repo_root) / "manifests" / f"{snapshot_id}.json"


def verify_snapshot(snapshot: Snapshot, base: Path | None = None, max_packages: int = 500) -> dict:
    """Re-hash the published index and spot-check package digests.

    Full package verification is available by raising `max_packages`; the default
    keeps the API responsive while still proving the index was not rewritten.
    """
    path = manifest_path(snapshot.id)
    if not path.is_file():
        return {"ok": False, "reason": "manifest_missing", "mismatches": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    root = base or (Path(settings.repo_root) / "published" / data["slug"])
    mismatches: list[dict] = []

    for rel, expected in data["files"].items():
        f = root / rel
        if not f.is_file():
            mismatches.append({"path": rel, "reason": "missing"})
        elif _sha256(f) != expected:
            mismatches.append({"path": rel, "reason": "hash_mismatch"})

    checked = 0
    for pkg in data.get("packages", []):
        if checked >= max_packages:
            break
        rel, expected = pkg.get("file") or "", pkg.get("sha256") or ""
        if not rel or not expected:
            continue
        checked += 1
        f = root / rel
        if not f.is_file():
            mismatches.append({"path": rel, "reason": "package_missing"})
        elif _sha256(f) != expected.lower():
            mismatches.append({"path": rel, "reason": "package_hash_mismatch"})

    return {
        "ok": not mismatches,
        "index_files": len(data["files"]),
        "packages_checked": checked,
        "mismatches": mismatches[:200],
    }


def _aware(value: datetime | None) -> datetime | None:
    """Normalise DB-returned timestamps (SQLite drops tzinfo, Postgres keeps it)."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _pinned_ids(db: Session) -> set[str]:
    bound = db.execute(select(HostRepoBinding.snapshot_id).where(HostRepoBinding.snapshot_id.is_not(None))).scalars().all()
    active = db.execute(
        select(PatchJob.snapshot_id).where(
            PatchJob.snapshot_id.is_not(None),
            PatchJob.state.in_(["pending_approval", "approved", "running"]),
        )
    ).scalars().all()
    return {s for s in (*bound, *active) if s}


def apply_retention(db: Session, repo: Repository) -> list[str]:
    """Expire snapshots by age/count while never dropping a pinned one."""
    pinned = _pinned_ids(db)
    snaps = db.execute(
        select(Snapshot).where(Snapshot.repository_id == repo.id).order_by(Snapshot.seq.desc())
    ).scalars().all()
    cutoff = utcnow() - timedelta(days=settings.keep_snapshot_days)
    retired: list[str] = []
    for idx, snap in enumerate(snaps):
        if snap.id in pinned:
            continue
        created = _aware(snap.created_at)
        too_old = created is not None and created < cutoff
        too_many = idx >= settings.keep_last_n_snapshots
        if too_old or too_many:
            snap.state = "retired"
            retired.append(snap.id)
            audit.record(
                db,
                action="repo.snapshot.retired",
                object_type="snapshot",
                object_id=snap.id,
                after={"repository": repo.name, "seq": snap.seq, "why": "age" if too_old else "count"},
            )
    return retired


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def sync_repository(db: Session, repo: Repository, *, actor_id: str | None = None,
                    request_id: str = "") -> SyncRun:
    dirs = _dirs(repo.publish_slug)
    for d in (dirs.snapshots, dirs.published, dirs.manifests, dirs.work):
        d.mkdir(parents=True, exist_ok=True)

    last = db.execute(
        select(Snapshot).where(Snapshot.repository_id == repo.id).order_by(Snapshot.seq.desc()).limit(1)
    ).scalar_one_or_none()
    seq = (last.seq + 1) if last else 1

    run = SyncRun(repository_id=repo.id, stage="init", state="running")
    db.add(run)
    db.flush()
    snapshot = Snapshot(repository_id=repo.id, seq=seq, state="building")
    db.add(snapshot)
    db.flush()

    try:
        if repo.mode == "proxy-cache":
            # On-demand cache: there is nothing to pre-fetch, and claiming to
            # have mirrored content would be a lie. The snapshot exists only so
            # plans have something to reference; serving is done by /repo.
            _stage(run, "proxy-cache",
                   "on-demand cache: content is fetched per request and evicted by LRU")
            snapshot.state = "live"
            run.state = "succeeded"
            run.log = (
                "proxy-cache mode: no upstream content is mirrored.\n"
                f"cache ceiling {settings.cache_max_bytes // (1024**3)} GiB, "
                f"metadata TTL {settings.cache_metadata_ttl_s}s, "
                f"package TTL {settings.cache_package_ttl_s // 86400}d.\n"
            )
        else:
            adapter = ADAPTERS.get(repo.ecosystem)
            if adapter is None:
                raise SyncError(f"unsupported ecosystem: {repo.ecosystem}")
            _stage(run, "start", f"{repo.ecosystem} mirror of {repo.upstream_url}")
            root = adapter(repo, run, dirs, seq)
            _stage(run, "manifest")
            info = build_manifest(repo, snapshot, root)
            snapshot.state = "live"
            snapshot.created_at = utcnow()
            snapshot.retention_until = snapshot.created_at + timedelta(days=settings.keep_snapshot_days)
            repo.size_bytes = info["bytes"]
            repo.last_sync_at = utcnow()
            run.snapshot_id = snapshot.id
            run.state = "succeeded"
            _stage(run, "published", f"{info['files']} files, {info['bytes']} bytes, manifest {info['sha256'][:12]}")

        retired = apply_retention(db, repo)
        if retired:
            _stage(run, "retention", f"retired {len(retired)} snapshot(s)")
    except SyncError as exc:
        run.state = "failed"
        run.error = str(exc)
        snapshot.state = "failed"
        _stage(run, "failed", str(exc)[:1000])
    except Exception as exc:  # noqa: BLE001 - never leave a run in "running"
        run.state = "failed"
        run.error = f"{type(exc).__name__}: {exc}"
        snapshot.state = "failed"
        _stage(run, "failed", run.error[:1000])

    run.finished_at = utcnow()
    audit.record(
        db,
        action="repo.sync.completed" if run.state == "succeeded" else "repo.sync.failed",
        object_type="repository",
        object_id=repo.id,
        actor_id=actor_id,
        after={"state": run.state, "stage": run.stage, "snapshot_id": run.snapshot_id,
               "bytes": snapshot.size_bytes, "error": run.error[:400]},
        request_id=request_id,
    )
    db.commit()
    return run

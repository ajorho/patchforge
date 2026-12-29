#!/usr/bin/env python3
"""Prove that this host can execute a downgrade — the agent half of rollback.

Run as root on a deb host, on the PatchForge server or a managed host. It builds
two versions of a throwaway package, publishes the older one in a local file:
repository, installs the newer one, then calls the agent's own _execute() with
direction="downgrade". Nothing outside the throwaway package and one temporary
apt source is touched, and both are removed at the end.

    python3 scripts/rollback-selftest.py

Exit 0 means: a rollback job approved on this host would really downgrade.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "agent", "patchforge-agent.py")
REPO = "/var/tmp/pf-rollback-repo"
WORK = "/var/tmp/pf-rollback-build"
SOURCE = "/etc/apt/sources.list.d/pf-rollback-selftest.list"
PKG = "patchforge-rollback-selftest"


def sh(cmd: str) -> tuple[int, str]:
    p = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return p.returncode, (p.stdout + p.stderr).strip()


def build(version: str) -> None:
    root = f"{WORK}/{PKG}-{version}"
    os.makedirs(f"{root}/DEBIAN", exist_ok=True)
    os.makedirs(f"{root}/usr/share/{PKG}", exist_ok=True)
    with open(f"{root}/usr/share/{PKG}/VERSION", "w") as f:
        f.write(version + "\n")
    with open(f"{root}/DEBIAN/control", "w") as f:
        f.write(
            f"Package: {PKG}\nVersion: {version}\nArchitecture: all\n"
            "Maintainer: PatchForge selftest <selftest@patchforge.invalid>\n"
            "Section: misc\nPriority: optional\nInstalled-Size: 8\n"
            "Description: throwaway package used to verify downgrades\n"
        )
    sh(f"dpkg-deb --build --root-owner-group {root} {REPO}/{PKG}_{version}_all.deb")


def main() -> int:
    if shutil.which("dpkg-deb") is None or shutil.which("apt-cache") is None:
        print("this host is not deb-based — nothing to verify here")
        return 1
    if os.geteuid() != 0:
        print("run as root")
        return 1

    shutil.rmtree(REPO, ignore_errors=True)
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(REPO)
    shutil.rmtree(f"{WORK}/{PKG}-1.0", ignore_errors=True)
    shutil.rmtree(f"{WORK}/{PKG}-2.0", ignore_errors=True)

    build("1.0")
    build("2.0")
    older = f"{REPO}/{PKG}_1.0_all.deb"
    blob = open(older, "rb").read()
    with open(f"{REPO}/Packages", "w") as f:
        f.write(
            f"Package: {PKG}\nVersion: 1.0\nArchitecture: all\n"
            "Maintainer: PatchForge selftest <selftest@patchforge.invalid>\n"
            "Installed-Size: 8\n"
            f"Filename: {PKG}_1.0_all.deb\nSize: {len(blob)}\n"
            f"SHA256: {hashlib.sha256(blob).hexdigest()}\n"
            "Description: throwaway package used to verify downgrades\n"
        )
    with open(SOURCE, "w") as f:
        f.write(f"deb [trusted=yes] file:{REPO} ./\n")

    rc, out = sh(f"dpkg -i {REPO}/{PKG}_2.0_all.deb && apt-get update -o Acquire::Retries=0")
    print(f"install 2.0: rc={rc}")
    if rc != 0:
        print(out[-600:])
        return 1

    os.environ.setdefault("PF_STATE", "/var/tmp/pf-rollback-agent.json")
    spec = importlib.util.spec_from_file_location("pfagent", AGENT)
    agent = importlib.util.module_from_spec(spec)      # type: ignore[arg-type]
    spec.loader.exec_module(agent)                      # type: ignore[union-attr]

    rc, log, err = agent._execute(
        {"id": "selftest-rollback", "direction": "downgrade",
         "packages": [{"name": PKG, "to_version": "1.0"}]}
    )
    _, version = sh(f"dpkg-query -W -f='${{Version}}' {PKG}")
    ok = rc == 0 and version.strip() == "1.0"
    print(f"downgrade 2.0 → 1.0: rc={rc} installed={version.strip()} {'OK' if ok else 'FAILED'}")
    if not ok:
        print(err[:400] or log[-800:])

    rc2, _l2, err2 = agent._execute(
        {"id": "selftest-rollback-missing", "direction": "downgrade",
         "packages": [{"name": PKG, "to_version": "0.9"}]}
    )
    loud = rc2 == 4 and "no longer offered" in err2
    print(f"missing version refused loudly: rc={rc2} {'OK' if loud else 'FAILED'}")

    sh(f"dpkg -r {PKG}")
    sh(f"rm -f {SOURCE}")
    shutil.rmtree(REPO, ignore_errors=True)
    shutil.rmtree(WORK, ignore_errors=True)
    sh("apt-get update -o Acquire::Retries=0 >/dev/null 2>&1")

    return 0 if (ok and loud) else 1


if __name__ == "__main__":
    sys.exit(main())

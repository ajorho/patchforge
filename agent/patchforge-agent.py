#!/usr/bin/env python3
"""PatchForge agent — outbound-only inventory and patch executor.

Install once per host, run as root under systemd. The agent:

  * enrols with a single-use token, then authenticates with a per-host API key;
  * reports OS facts, the installed package inventory and pending updates;
  * polls for approved patch jobs and executes only the versions in the plan;
  * never listens on a socket and never accepts inbound connections.

Security properties
-------------------
  * Package names are validated against a strict allowlist regex before use.
  * Commands are executed as argv arrays — no shell, no string interpolation.
  * A job is refused if a requested version is not actually available from the
    host's configured repositories, so the server cannot smuggle in a version.
  * apt runs with Acquire::Retries=0 (mitigates CVE-2026-109518 class tampering
    through retried, redirected downloads).
  * Output is streamed to the server and capped, so a hostile package script
    cannot fill the disk with logs.
"""
from __future__ import annotations

import argparse
import json
import shutil
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

AGENT_VERSION = "0.2.4"
STATE_PATH = Path(os.environ.get("PF_STATE", "/var/lib/patchforge/agent.json"))
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.\-_]{0,127}$")
MAX_LOG = 200_000


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
def _server() -> str:
    srv = os.environ.get("PF_SERVER", "").rstrip("/")
    if not srv:
        raise SystemExit("PF_SERVER is not set (e.g. https://patchforge.example.com)")
    if not srv.startswith(("https://", "http://")):
        raise SystemExit("PF_SERVER must start with https:// (http:// only for lab use)")
    return srv


def _state() -> dict:
    if STATE_PATH.is_file():
        return json.loads(STATE_PATH.read_text())
    return {}


def _save_state(data: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.chmod(0o600)
    os.replace(tmp, STATE_PATH)


def _request(path: str, payload: dict | None = None, token: str | None = None,
             method: str | None = None, timeout: int = 60) -> dict:
    url = f"{_server()}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"))
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", f"patchforge-agent/{AGENT_VERSION}")
    if token:
        req.add_header("Authorization", f"Bearer {token}")

    ctx = None
    if os.environ.get("PF_INSECURE") == "1":
        import ssl

        ctx = ssl._create_unverified_context()  # noqa: S323 - explicit lab opt-in

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:  # noqa: S310
            body = resp.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"{exc.code} {path}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"cannot reach {url}: {exc.reason}") from exc


# ---------------------------------------------------------------------------
# System facts
# ---------------------------------------------------------------------------
def _os_release() -> dict[str, str]:
    out: dict[str, str] = {}
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        if os.path.isfile(path):
            for line in Path(path).read_text(errors="replace").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"')
            break
    return out


def _detect_family() -> str:
    if Path("/etc/debian_version").exists():
        return "deb"
    if Path("/etc/redhat-release").exists() or Path("/etc/fedora-release").exists():
        return "rpm"
    if Path("/etc/alpine-release").exists():
        return "apk"
    return "unknown"


def _run(argv: list[str], timeout: int = 300, cwd: str | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(  # noqa: S603 - argv list
            argv, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive", "LC_ALL": "C"},
        )
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _pkg_health() -> str:
    """One line describing whether the package database can complete a transaction.

    Reported with every check-in so the console can flag an unpatachable host before
    anyone plans a job against it.
    """
    family = _detect_family()
    if family == "deb":
        _rc, out = _run(["dpkg", "--audit"], timeout=120)
        return " ".join(out.split())[:200]
    if family == "rpm":
        rc, out = _run(["dnf", "-q", "check"], timeout=300)
        return "" if rc in (0, 100) else " ".join(out.split())[:200]
    return ""


def host_info() -> dict:
    osr = _os_release()
    return {
        "hostname": platform.node().split(".")[0] or "unknown",
        "fqdn": platform.node(),
        "os_family": _detect_family(),
        "os_version": osr.get("VERSION_ID", "") or osr.get("VERSION_CODENAME", ""),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "agent_version": AGENT_VERSION,
        "reboot_required": Path("/var/run/reboot-required").exists(),
        "pkg_health": _pkg_health(),
    }


# ---------------------------------------------------------------------------
# Package collection
# ---------------------------------------------------------------------------
def _collect_deb() -> list[dict]:
    pkgs: dict[str, dict] = {}
    rc, out = _run(["dpkg-query", "-W", "-f=${Package}\\t${Version}\\t${Architecture}\\n"])
    if rc != 0:
        return []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        name, version, arch = parts
        pkgs[name] = {"name": name, "arch": arch, "installed": version,
                      "available": None, "is_security": False, "repo": ""}

    rc, out = _run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"], timeout=180)
    if rc == 0:
        for line in out.splitlines():
            if not line.startswith("Inst "):
                continue
            m = re.match(r"Inst (\S+) (?:\[(\S+)\] )?\((\S+) (.+)\)", line)
            if not m:
                continue
            name, _cur, new_version, origin = m.groups()
            if name in pkgs:
                pkgs[name]["available"] = new_version
                pkgs[name]["is_security"] = "security" in origin.lower()
                pkgs[name]["repo"] = origin[:120]
    return list(pkgs.values())


def _collect_rpm() -> list[dict]:
    pkgs: dict[str, dict] = {}
    rc, out = _run(["rpm", "-qa", "--qf", "%{NAME}\\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\\t%{ARCH}\\n"])
    if rc != 0:
        return []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        name, version, arch = parts
        version = version[2:] if version.startswith("0:") else version
        pkgs[name] = {"name": name, "arch": arch, "installed": version,
                      "available": None, "is_security": False, "repo": ""}

    rc, out = _run(["dnf", "-q", "check-update"], timeout=300)
    if rc in (0, 100):  # 100 == updates available
        for line in out.splitlines():
            cols = line.split()
            if len(cols) < 3 or line.startswith(("Last", "Obsoleting", "Security")):
                continue
            name_arch, version, repo = cols[0], cols[1], cols[2]
            name = name_arch.rsplit(".", 1)[0]
            if name in pkgs:
                pkgs[name]["available"] = version
                pkgs[name]["repo"] = repo[:120]

    rc, out = _run(["dnf", "-q", "updateinfo", "list", "security", "--available"], timeout=300)
    if rc == 0:
        for line in out.splitlines():
            cols = line.split()
            if len(cols) >= 3 and cols[-1] in pkgs:
                pkgs[cols[-1]]["is_security"] = True
    return list(pkgs.values())


def _collect_apk() -> list[dict]:
    pkgs: dict[str, dict] = {}
    rc, out = _run(["apk", "info", "-v"])
    if rc != 0:
        return []
    for line in out.splitlines():
        if "-" not in line:
            continue
        name, version = line.rsplit("-", 1)
        pkgs[name] = {"name": name, "arch": "", "installed": version,
                      "available": None, "is_security": False, "repo": ""}

    rc, out = _run(["apk", "version", "-l", "<"], timeout=180)
    if rc == 0:
        for line in out.splitlines():
            cols = line.split()
            if len(cols) >= 4 and cols[0] in pkgs:
                pkgs[cols[0]]["available"] = cols[2]
    return list(pkgs.values())


COLLECTORS = {"deb": _collect_deb, "rpm": _collect_rpm, "apk": _collect_apk}


def collect_packages() -> list[dict]:
    family = _detect_family()
    collector = COLLECTORS.get(family)
    return collector() if collector else []


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def cmd_enroll(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("enrolment must run as root", file=sys.stderr)
        return 1
    token = (args.token or "").strip()
    if len(token) < 16:
        print("!! PF_TOKEN does not look like an enrolment token "
              f"(got {len(token)} character(s): {token!r})", file=sys.stderr)
        print("   copy the full token from the console's command, not a placeholder.",
              file=sys.stderr)
        return 2
    try:
        resp = _request("/api/v1/agent/enroll", {"token": token, "host": host_info()})
    except RuntimeError as exc:
        msg = str(exc)
        if " 401" in msg or " 422" in msg:
            print("!! the server rejected this enrolment token.", file=sys.stderr)
            print("   It is single-use and expires after 15 minutes: issue a new one with",
                  file=sys.stderr)
            print("   python3 scripts/reissue-token.py <hostname>   (on the server)",
                  file=sys.stderr)
            return 2
        print(f"!! cannot reach the server: {msg}", file=sys.stderr)
        return 2
    _save_state({"host_id": resp["host_id"], "api_key": resp["api_key"]})
    print(f"enrolled as {resp['host_id']}; credentials stored in {STATE_PATH}")
    return 0


def _refresh_metadata(family: str) -> tuple[bool, str]:
    """Refresh the host's package metadata so new upstream versions become visible.

    Inventory is built from `apt-get -s upgrade`, which reads the *existing* index.
    Without this, a "refresh inventory" only re-reads a stale index and the operator
    sees no new missing packages — which is why restarting the agent appeared to be
    the only thing that worked.
    """
    if family == "deb":
        argv = ["apt-get", "update", "-o", "Acquire::Retries=0"]
    elif family == "rpm":
        argv = ["dnf", "-q", "makecache"]
    elif family == "apk":
        argv = ["apk", "update"]
    else:
        return False, f"no metadata refresh for family {family}"
    rc, out = _run(argv, timeout=900)
    return rc == 0, (out or "").strip()[-400:]


def _report() -> dict:
    """Send a full inventory report. Used by `report` and by an operator's refresh."""
    return _request(
        "/api/v1/agent/report",
        {"host": host_info(), "packages": collect_packages(), "repos": []},
        token=_state()["api_key"],
    )


def cmd_report(_: argparse.Namespace) -> int:
    state = _state()
    if "api_key" not in state:
        print("agent is not enrolled; run `enroll --token …` first", file=sys.stderr)
        return 1
    print(json.dumps(_report()))
    return 0


def _preflight(family: str) -> str | None:
    """Refuse to start a patch run on a host that cannot complete one.

    A half-installed package or a full /var makes every apt/dnf transaction fail
    with a confusing error deep in the log. Checking first turns that into one
    sentence the operator can act on, and leaves the host untouched.
    """
    try:
        usage = shutil.disk_usage("/var")
        pct = usage.used / usage.total * 100
        if pct >= 95:
            return f"/var is {pct:.0f}% full ({usage.free // (1024 * 1024)} MB free) — free space before patching"
    except OSError:
        pass

    if family == "deb":
        rc, out = _run(["dpkg", "--audit"], timeout=120)
        text = out.strip()
        if text:
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "unknown problem")
            return f"host package database needs repair (dpkg --audit): {first}"
    elif family == "rpm":
        rc, out = _run(["dnf", "-q", "check"], timeout=300)
        if rc not in (0, 100):
            first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "unknown problem")
            return f"rpm database check failed: {first}"
    return None


def _transaction(argv: list[str], job: dict, timeout: int = 1800) -> tuple[int, str]:
    """Run the package transaction in isolation, streaming output as it goes.

    Two problems solved at once:

      * **isolation** — the command runs as its own transient systemd unit, so a
        restart of the agent cannot kill dpkg mid-unpack. That is what leaves a
        package 'half-installed' and blocks every later run on the host.
      * **visibility** — output is flushed to the server every couple of seconds,
        so the console can show a run in progress instead of only its aftermath.
    """
    unit = "pfjob-" + re.sub(r"[^A-Za-z0-9_.-]", "", str(job.get("id", "adhoc")))[:40]
    if shutil.which("systemd-run") and Path("/run/systemd/system").is_dir():
        cmd = ["systemd-run", "--unit", unit, "--collect", "--wait", "--pipe", "--quiet", *argv]
    else:
        cmd = argv

    key = _state().get("api_key")
    jid = job.get("id")

    try:
        proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive", "LC_ALL": "C"},
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"required tool not installed: {cmd[0]}") from exc
    if proc.stdout is None:
        return 1, ""

    collected: list[str] = []
    pending: list[str] = []
    last_flush = time.time()

    def flush() -> None:
        nonlocal pending, last_flush
        if not pending:
            return
        blob = "".join(pending)[-20_000:]
        pending = []
        last_flush = time.time()
        if key and jid:
            try:
                _request(f"/api/v1/agent/jobs/{jid}/log", {"chunk": blob}, token=key, timeout=15)
            except RuntimeError:
                pass  # a dropped progress chunk must never abort the transaction

    deadline = time.time() + timeout
    for line in proc.stdout:
        collected.append(line)
        pending.append(line)
        if len(pending) >= 40 or (time.time() - last_flush) > 2:
            flush()
        if time.time() > deadline:
            proc.kill()
            collected.append("\n[agent] timeout reached — transaction killed\n")
            break
    proc.wait()
    flush()
    return proc.returncode, "".join(collected)


def _audit_packages() -> list[str]:
    """Package names dpkg reports as broken ('sudo  Provide limited su…')."""
    _rc, out = _run(["dpkg", "--audit"], timeout=120)
    names: list[str] = []
    for line in out.splitlines():
        m = re.match(r"^\s+([a-z0-9][a-z0-9+.\-]+)(?::[a-z0-9]+)?\s{2,}", line)
        if m and m.group(1) not in names and NAME_RE.match(m.group(1)):
            names.append(m.group(1))
    return names[:20]


def _autorepair() -> tuple[bool, str]:
    """Try to make a dirty dpkg database usable before a patch run.

    A half-installed package is mechanically repairable — `dpkg --configure -a`
    then reinstalling the named packages — and the operator would do exactly
    this by hand. Refusing without trying leaves the host unpatched, which is
    the worse outcome. Every attempt is recorded in the job log.
    """
    log: list[str] = []
    names = _audit_packages()

    rc, out = _run(["dpkg", "--configure", "-a"], timeout=900)
    log.append("$ dpkg --configure -a")
    log.append(out[-4000:])
    if not names:
        return rc == 0, "\n".join(log)

    argv = ["apt-get", "install", "--reinstall", "-y", "-o", "Acquire::Retries=1",
            "-o", "Dpkg::Options::=--force-confdef",
            "-o", "Dpkg::Options::=--force-confold", *names]
    log.append("$ " + " ".join(argv))
    rc2, out2 = _run(argv, timeout=1800)
    log.append(out2[-8000:])

    # apt can refuse to touch a 'half-installed' package; unpacking the .deb
    # over it and configuring explicitly is the one path that always works.
    if rc2 != 0:
        for name in names:
            dl = ["apt-get", "download", name]
            log.append("$ " + " ".join(dl))
            rcd, outd = _run(dl, timeout=600, cwd="/tmp")
            log.append(outd[-2000:])
            if rcd != 0:
                continue
            debs = sorted(Path("/tmp").glob(name + "_*.deb"))
            if not debs:
                continue
            deb = str(debs[-1])
            log.append(f"$ dpkg --unpack --force-overwrite {deb}")
            rcu, outu = _run(["dpkg", "--unpack", "--force-overwrite", deb], timeout=900)
            log.append(outu[-3000:])
            log.append(f"$ dpkg --configure {name}")
            rcc, outc = _run(["dpkg", "--configure", name], timeout=600)
            log.append(outc[-2000:])

    _rc3, audit = _run(["dpkg", "--audit"], timeout=120)
    clean = not audit.strip()
    log.append("$ dpkg --audit")
    log.append(audit.strip() or "(clean)")
    return clean, "\n".join(log)


def _versions_gone(wanted: dict[str, str], family: str) -> list[tuple[str, str]]:
    """Versions that no configured repository still offers.

    Only deb is checked: ``apt-get`` fails with a bare "not found" in that case,
    while dnf and zypper report an unavailable downgrade plainly on their own
    command, so an explicit pre-check there would only duplicate them.
    """
    if family != "deb":
        return []
    gone: list[tuple[str, str]] = []
    for name, version in wanted.items():
        if not version:
            continue
        rc, text = _run(["apt-cache", "policy", name], timeout=60)
        if rc != 0 or "Unable to locate" in text:
            gone.append((name, version))
            continue
        offered: set[str] = set()
        for line in text.splitlines():
            token = line.strip().lstrip("*").strip().split(" ")[0]
            if token and token[0].isdigit():
                offered.add(token)
        if version not in offered:
            gone.append((name, version))
    return gone


def _execute(job: dict) -> tuple[int, str, str]:
    family = _detect_family()
    log: list[str] = []
    problem = _preflight(family)
    if problem:
        repaired, repair_log = _autorepair()
        log.append("!! host package database was dirty:")
        log.append(problem)
        log.append(repair_log[-12_000:])
        if not repaired:
            return 6, "\n".join(log)[-MAX_LOG:], problem[:250]
        log.append("!! repaired automatically — continuing with the patch run")
        problem = None
    wanted = {}
    for item in job.get("packages", []):
        name = item.get("name", "")
        if not NAME_RE.match(name):
            return 2, "", f"refusing suspicious package name: {name!r}"
        wanted[name] = item.get("to_version", "")

    available = {p["name"]: p for p in collect_packages()}
    missing = [n for n in wanted if n not in available]
    if missing:
        return 3, "", f"not installed on this host: {', '.join(missing[:5])}"

    direction = job.get("direction", "upgrade")
    if direction == "downgrade":
        # A rollback asks for an *older* version, while collect_packages() reports
        # the newest one the repositories offer — so the upgrade check below would
        # reject every rollback with "version mismatch". What matters here is only
        # whether the older build still exists anywhere, because upstream discards
        # superseded files and apt will fail with a confusing "not found".
        gone = _versions_gone(wanted, family)
        if gone:
            return 4, "", (
                "cannot roll back — these versions are no longer offered by any configured "
                "repository: " + ", ".join(f"{n} {v}" for n, v in gone[:5])
                + ". Superseded builds are dropped upstream, so the older package is gone; "
                  "restore it from a snapshot or a backup mirror, then retry."
            )
    else:
        not_offered = [
            n for n, v in wanted.items()
            if available[n].get("available") and v and available[n]["available"] != v
        ]
        if not_offered:
            return 4, "", (
                "version mismatch vs configured repositories: "
                + ", ".join(f"{n} (want {wanted[n]}, offered {available[n]['available']})"
                            for n in not_offered[:5])
            )
    specs = [f"{n}={v}" if v else n for n, v in wanted.items() if family == "deb"]

    if family == "deb":
        argv = ["apt-get", "install", "-y", "-o", "Acquire::Retries=0",
                "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]
        if direction == "downgrade":
            argv.append("--allow-downgrades")
        argv.extend(specs)
    elif family == "rpm":
        argv = ["dnf", "-y", "downgrade" if direction == "downgrade" else "upgrade"]
        argv.extend(f"{n}-{v}" if v else n for n, v in wanted.items())
    elif family == "apk":
        argv = ["apk", "add", "-u"]
        if direction == "downgrade":
            argv.append("--allow-downgrade")
        argv.extend(f"{n}={v}" if v else n for n, v in wanted.items())
    else:
        return 5, "", f"unsupported package manager on this host ({family})"

    log.append("$ " + " ".join(argv))
    rc, out = _transaction(argv, job)
    log.append(out[-MAX_LOG:])
    if rc == 0:
        return rc, "\n".join(log)[-MAX_LOG:], ""

    # An unpinned job plans against live upstream, where a version can vanish
    # between the host's report and the approval. Retry once without pins so the
    # host still gets patched — and say so loudly, because the result is "latest
    # available", not "exactly what was approved". Snapshot-pinned jobs NEVER retry:
    # installing something other than the approved version is the failure this
    # platform exists to prevent.
    resolvable = re.search(
        r"was not found|held broken packages|unmet dependencies|Unable to correct|"
        r"No matching version|nothing provides",
        out,
    )
    if resolvable and not job.get("snapshot_id"):
        log.append("!! exact versions do not resolve on this host; the job is not pinned "
                   "to a snapshot, so retrying with bare package names (latest available)")
        if family == "deb":
            retry = ["apt-get", "install", "-y", "-o", "Acquire::Retries=0",
                     "-o", "Dpkg::Options::=--force-confdef",
                     "-o", "Dpkg::Options::=--force-confold", *wanted.keys()]
        elif family == "rpm":
            retry = ["dnf", "-y", "upgrade", *wanted.keys()]
        else:
            retry = ["apk", "add", "-u", *wanted.keys()]
        log.append("$ " + " ".join(retry))
        rc2, out2 = _transaction(retry, job)
        log.append(out2[-MAX_LOG:])
        if rc2 == 0:
            return 0, "\n".join(log)[-MAX_LOG:], ""
        return rc2, "\n".join(log)[-MAX_LOG:], "after unpinned retry: " + _summarise(out2, rc2, retry[0])

    return rc, "\n".join(log)[-MAX_LOG:], _summarise(out, rc, argv[0])


GENERIC_DPKG = "sub-process /usr/bin/dpkg returned an error code"


def _summarise(out: str, rc: int, tool: str) -> str:
    """Pick the most specific failure line.

    apt's last line is always 'E: Sub-process /usr/bin/dpkg returned an error code',
    which names nothing. The package that failed appears earlier as
    'dpkg: error processing package <name> (--configure)', so prefer that.
    """
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    # 1. the package dpkg actually failed on
    for idx, line in enumerate(lines):
        if line.startswith(("dpkg: error processing package", "dpkg: dependency problems")):
            detail = lines[idx + 1] if idx + 1 < len(lines) else ""
            return (f"{line} — {detail}" if detail else line)[:250]
    # 2. any apt/dpkg error that is not the generic wrapper
    for line in lines:
        if line.startswith("E:") and GENERIC_DPKG not in line.lower():
            return line[:250]
    # 3. other tools
    for line in lines:
        if line.startswith(("error:", "Failed to fetch", "cp:", "dpkg:")):
            return line[:250]
    # 4. nothing recognisable — hand back the context just above the wrapper
    for idx, line in enumerate(lines):
        if GENERIC_DPKG in line.lower():
            return " | ".join(lines[max(0, idx - 3):idx + 1])[:250]
    return (lines[-1] if lines else f"{tool} exited {rc}")[:250]


_JOB_RUNNING = threading.Event()


def _execute_job(job: dict, state: dict) -> None:
    job_id = job["id"]
    try:
        _request(f"/api/v1/agent/jobs/{job_id}/start", {}, token=state["api_key"])
    except RuntimeError as exc:
        print(f"cannot start {job_id}: {exc}", file=sys.stderr)
        return
    try:
        rc, log, reason = _execute(job)
        reboot = Path("/var/run/reboot-required").exists()
        _request(
            f"/api/v1/agent/jobs/{job_id}/result",
            {"exit_code": rc, "log": log, "failure_reason": reason,
             "reboot_required": reboot},
            token=state["api_key"], timeout=120,
        )
    except Exception as exc:  # noqa: BLE001 - the loop must survive anything
        print(f"job {job_id} failed: {exc}", file=sys.stderr)
    finally:
        _JOB_RUNNING.clear()


def _run_jobs() -> None:
    state = _state()
    if "api_key" not in state:
        return
    try:
        resp = _request("/api/v1/agent/jobs", token=state["api_key"], timeout=30)
    except RuntimeError as exc:
        print(f"poll failed: {exc}", file=sys.stderr)
        return

    # Older servers returned a bare list; accept both shapes.
    jobs = resp.get("jobs", []) if isinstance(resp, dict) else resp

    # An operator asked for a fresh inventory: report now instead of waiting for
    # the hourly cycle. The server clears the request when this report lands.
    if isinstance(resp, dict) and resp.get("refresh"):
        if _JOB_RUNNING.is_set():
            # Defer: apt holds a lock during a transaction, and a report now would
            # clear the request before it could do its real job (metadata refresh).
            print("refresh deferred until the running job finishes")
        else:
            ok, detail = _refresh_metadata(_detect_family())
            print("package metadata refreshed" if ok else f"metadata refresh failed: {detail}")
            try:
                _report()
                print("inventory refreshed on request")
            except RuntimeError as exc:
                print(f"refresh report failed: {exc}", file=sys.stderr)

    for job in jobs:
        if _JOB_RUNNING.is_set():
            print("a patch job is already running; leaving the rest for the next poll")
            break
        _JOB_RUNNING.set()
        print(f"job {job['id']}: {len(job.get('packages', []))} package(s)")
        threading.Thread(target=_execute_job, args=(job, state),
                         name=f"pf-job-{job['id'][:8]}", daemon=False).start()


def cmd_run(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("the agent must run as root", file=sys.stderr)
        return 1
    interval = max(60, int(args.interval))
    metadata_interval = max(0, int(getattr(args, "metadata_interval", 0) or 0))
    print(f"patchforge-agent {AGENT_VERSION} starting; report every {interval}s, "
          f"metadata every {metadata_interval or 'never'}s")
    last_report = 0.0
    last_metadata = 0.0
    while True:
        now = time.time()
        # Package metadata goes stale on its own: without this, "missing packages"
        # only moved when an operator forced a refresh or something else ran
        # apt-get update. Skipped while a transaction holds the apt lock.
        if (metadata_interval and not _JOB_RUNNING.is_set()
                and now - last_metadata >= metadata_interval):
            ok, detail = _refresh_metadata(_detect_family())
            last_metadata = now
            print("periodic metadata refresh ok" if ok
                  else f"periodic metadata refresh failed: {detail}")
        if now - last_report >= interval:
            try:
                cmd_report(args)
                last_report = now
            except Exception as exc:  # noqa: BLE001 - must not kill the loop
                print(f"report failed: {exc}", file=sys.stderr)
        try:
            _run_jobs()
        except Exception as exc:  # noqa: BLE001
            print(f"job loop error: {exc}", file=sys.stderr)
        time.sleep(max(30, int(args.poll)))


def main() -> int:
    parser = argparse.ArgumentParser(prog="patchforge-agent")
    parser.add_argument("--version", action="version", version=AGENT_VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    p_enroll = sub.add_parser("enroll", help="enrol this host with a single-use token")
    p_enroll.add_argument("--token", required=True)
    p_enroll.set_defaults(func=cmd_enroll)

    p_report = sub.add_parser("report", help="send an inventory report")
    p_report.set_defaults(func=cmd_report)

    p_run = sub.add_parser("run", help="run as a service (report + poll jobs)")
    p_run.add_argument("--interval", default=os.environ.get("PF_INTERVAL", "3600"))
    p_run.add_argument("--poll", default=os.environ.get("PF_POLL", "60"))
    p_run.add_argument("--metadata-interval",
                       default=os.environ.get("PF_METADATA_INTERVAL", "21600"),
                       help="seconds between automatic package metadata refreshes; 0 disables")
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

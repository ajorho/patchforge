"""Package version comparison.

These comparison helpers exist to *sort and sanity-check* versions server-side
(e.g. "is the available version actually newer than the installed one?"). The
authoritative comparison always remains the target host's package manager; the
agent reports the result of a real `apt-get -s upgrade` / `dnf check-update`,
and the planner never invents an upgrade the host did not report.

Debian rules follow dpkg's `verrevcmp` (epoch > upstream > revision, `~` sorts
before empty, digits compare numerically). RPM rules follow `rpmvercmp`
(alphanumeric segments, `~` sorts first, numeric segments beat alpha).
"""
from __future__ import annotations


def _order(ch: str) -> int:
    if ch.isdigit():
        return 0
    if ch.isalpha():
        return ord(ch)
    if ch == "~":
        return -1
    if ch:
        return ord(ch) + 256
    return 0


def _deb_verrevcmp(a: str, b: str) -> int:
    i = j = 0
    la, lb = len(a), len(b)
    while i < la or j < lb:
        first_diff = 0
        while (i < la and not a[i].isdigit()) or (j < lb and not b[j].isdigit()):
            ac = _order(a[i]) if i < la else 0
            bc = _order(b[j]) if j < lb else 0
            if ac != bc:
                return ac - bc
            i += 1
            j += 1
        while i < la and a[i] == "0":
            i += 1
        while j < lb and b[j] == "0":
            j += 1
        while i < la and j < lb and a[i].isdigit() and b[j].isdigit():
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < la and a[i].isdigit():
            return 1
        if j < lb and b[j].isdigit():
            return -1
        if first_diff:
            return first_diff
    return 0


def _parse_deb(v: str) -> tuple[int, str, str]:
    epoch, rest = (v.split(":", 1) + [""])[:2] if ":" in v else ("0", v)
    try:
        e = int(epoch)
    except ValueError:
        e = 0
    if "-" in rest:
        upstream, revision = rest.rsplit("-", 1)
    else:
        upstream, revision = rest, ""
    return e, upstream, revision


def compare_deb(a: str, b: str) -> int:
    ea, ua, ra = _parse_deb(a)
    eb, ub, rb = _parse_deb(b)
    if ea != eb:
        return -1 if ea < eb else 1
    rc = _deb_verrevcmp(ua, ub)
    if rc:
        return -1 if rc < 0 else 1
    rc = _deb_verrevcmp(ra, rb)
    return 0 if rc == 0 else (-1 if rc < 0 else 1)


def compare_rpm(a: str, b: str) -> int:
    i = j = 0
    la, lb = len(a), len(b)
    while i < la or j < lb:
        while i < la and not (a[i].isalnum() or a[i] in "~^"):
            i += 1
        while j < lb and not (b[j].isalnum() or b[j] in "~^"):
            j += 1
        if (i < la and a[i] == "~") or (j < lb and b[j] == "~"):
            if i >= la or a[i] != "~":
                return 1
            if j >= lb or b[j] != "~":
                return -1
            i += 1
            j += 1
            continue
        if (i < la and a[i] == "^") or (j < lb and b[j] == "^"):
            if i >= la:
                return -1
            if j >= lb:
                return 1
            if a[i] != "^":
                return 1
            if b[j] != "^":
                return -1
            i += 1
            j += 1
            continue
        if i >= la or j >= lb:
            break
        sa, sb = "", ""
        while i < la and a[i].isalnum():
            sa += a[i]
            i += 1
        while j < lb and b[j].isalnum():
            sb += b[j]
            j += 1
        if sa.isdigit() and sb.isdigit():
            ia, ib = int(sa), int(sb)
            if ia != ib:
                return 1 if ia > ib else -1
        elif sa.isdigit():
            return 1
        elif sb.isdigit():
            return -1
        elif sa != sb:
            return 1 if sa > sb else -1
    if i < la:
        return 1
    if j < lb:
        return -1
    return 0


def is_newer(candidate: str, current: str, ecosystem: str) -> bool:
    """True when `candidate` is strictly newer than `current`."""
    if not candidate or not current:
        return False
    if ecosystem in {"rpm", "dnf", "yum"}:
        return compare_rpm(candidate, current) > 0
    return compare_deb(candidate, current) > 0

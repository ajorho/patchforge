"""Planner and version-comparison tests.

These cover the logic that decides *what* gets installed, which is where a patch
platform can do the most damage if it is wrong: version ordering, snapshot
pinning and the two-person rule.
"""
from __future__ import annotations

import pytest

from app import versioning
from app.models import Host, HostPackage, PatchPolicy
from app.services import planner


# --------------------------------------------------------------------------
# version comparison
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "new,old",
    [
        ("3.0.13-0ubuntu3.5", "3.0.13-0ubuntu3.4"),
        ("1:1.0-1", "2.0-1"),            # epoch wins over a higher upstream
        ("2.0-1", "2.0-1~bpo1"),         # release outranks a backport (~ sorts first)
        ("2.0-10", "2.0-9"),             # numeric, not lexical
        ("2.0-1ubuntu1", "2.0-1"),
    ],
)
def test_deb_newer(new, old):
    assert versioning.compare_deb(new, old) > 0
    assert not versioning.is_newer(old, new, "deb")


def test_deb_equal_is_not_newer():
    assert versioning.compare_deb("2.0-1", "2.0-1") == 0
    assert not versioning.is_newer("2.0-1", "2.0-1", "deb")


@pytest.mark.parametrize(
    "new,old",
    [
        ("5.14.0-427.31.1.el9_4", "5.14.0-427.28.1.el9_4"),
        ("1.9.15-2.el9_4", "1.9.15-1.el9_4"),
        ("2.34-100.el9_4.4", "2.34-100.el9_4.3"),
    ],
)
def test_rpm_newer(new, old):
    assert versioning.compare_rpm(new, old) > 0
    assert not versioning.is_newer(old, new, "rpm")


def test_rpm_alpha_segment_sorts_before_number():
    assert versioning.compare_rpm("1.0-1", "1.0-1.el9") < 0


# --------------------------------------------------------------------------
# planner
# --------------------------------------------------------------------------
def _host(family="deb"):
    return Host(id="h1", hostname="ct-test01", os_family=family)


def test_plan_only_includes_actual_updates():
    host = _host()
    host.packages = [
        # a real pending security update
        HostPackage(installed_version="3.0.13-0ubuntu3.4",
                    available_version="3.0.13-0ubuntu3.5", is_security=True),
        # no update offered
        HostPackage(installed_version="2.0-1", available_version=None, is_security=False),
        # "available" is older than installed: must not be planned
        HostPackage(installed_version="5.0-1", available_version="4.9-1", is_security=True),
    ]
    for hp in host.packages:
        hp.package = type("P", (), {"name": "pkg"})()
    # simulate the DB query result without a database
    class _FakeDB:
        def execute(self, *_a, **_k):
            class _R:
                def scalars(self_):
                    return self_
                def all(self_):
                    return host.packages
            return _R()
    plan, blocked = planner.build_plan(_FakeDB(), host, snapshot_id=None, security_only=False)
    assert len(plan) == 1
    assert plan[0]["to_version"] == "3.0.13-0ubuntu3.5"
    assert blocked == []


def test_plan_blocks_versions_missing_from_snapshot():
    host = _host()
    hp = HostPackage(installed_version="1.0-1", available_version="1.1-1", is_security=True)
    hp.package = type("P", (), {"name": "libssl3"})()
    host.packages = [hp]

    class _FakeDB:
        def execute(self, *_a, **_k):
            class _R:
                def scalars(self_):
                    return self_
                def all(self_):
                    return host.packages
            return _R()

    plan, blocked = planner.build_plan(
        _FakeDB(), host, snapshot_id="snap-1",
        manifest_index={("libssl3", "1.2-1")},   # snapshot moved past the plan
    )
    assert plan == []
    assert blocked[0]["reason"] == "not_in_snapshot"


def test_plan_blocks_when_manifest_is_absent():
    host = _host()
    hp = HostPackage(installed_version="1.0-1", available_version="1.1-1", is_security=True)
    hp.package = type("P", (), {"name": "openssl"})()
    host.packages = [hp]

    class _FakeDB:
        def execute(self, *_a, **_k):
            class _R:
                def scalars(self_):
                    return self_
                def all(self_):
                    return host.packages
            return _R()

    plan, blocked = planner.build_plan(_FakeDB(), host, snapshot_id="snap-1", manifest_index=None)
    assert plan == []
    assert blocked[0]["reason"] == "manifest_missing"


def test_two_person_rule_rejects_self_approval():
    from app.models import PatchJob

    job = PatchJob(host_id="h1", requested_by="user-a", state="pending_approval", plan=[])
    policy = PatchPolicy(name="p")

    class _DB:
        def add(self, *_a, **_k): ...
        def flush(self): ...
        def execute(self, *_a, **_k):
            class _R:
                def scalar_one_or_none(self_):
                    return None
            return _R()

    with pytest.raises(PermissionError):
        planner.approve(_DB(), job=job, approver_id="user-a", group_is_production=True)

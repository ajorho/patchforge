"""Upstream TLS for proxy-cache.

The firewall on this network intercepts TLS, so an https vendor repository
(docker, wazuh) presents a chain the container cannot verify. These three tests
pin the precedence: insecure beats bundle, bundle beats the default.
"""
from dataclasses import replace

import pytest

import app.api.repoedge as repoedge
from app.config import settings


def _with(monkeypatch, **kwargs):
    monkeypatch.setattr(repoedge, "settings", replace(settings, **kwargs))


def test_default_verifies_against_public_pki(monkeypatch):
    _with(monkeypatch, upstream_ca_bundle="", upstream_insecure=False)
    assert repoedge._tls_verify() is True


def test_ca_bundle_is_a_path(monkeypatch):
    _with(monkeypatch, upstream_ca_bundle="/etc/pki/sophos-ca.pem", upstream_insecure=False)
    assert repoedge._tls_verify() == "/etc/pki/sophos-ca.pem"


def test_insecure_overrides_the_bundle(monkeypatch):
    _with(monkeypatch, upstream_ca_bundle="/etc/pki/sophos-ca.pem", upstream_insecure=True)
    assert repoedge._tls_verify() is False


def test_fetch_uses_the_override(monkeypatch):
    """The client must be constructed with our verify value, not httpx's default."""
    seen = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    _with(monkeypatch, upstream_ca_bundle="/etc/pki/sophos-ca.pem", upstream_insecure=False)
    monkeypatch.setattr(repoedge.httpx, "AsyncClient", FakeClient)

    class Repo:
        upstream_url = "https://download.docker.com/linux/ubuntu"

    import asyncio

    with pytest.raises(Exception):
        # the fake client has no stream(); we only care that verify was passed
        asyncio.get_event_loop().run_until_complete(
            repoedge._fetch_to_cache(Repo(), "dists/noble/InRelease", repoedge.Path("/tmp/pf-tls-test"))
        )
    assert seen.get("verify") == "/etc/pki/sophos-ca.pem"

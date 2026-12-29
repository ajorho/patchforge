"""Runtime configuration.

Deliberately dependency-free (os.environ + dataclass) so the API can boot in a
minimal container without pydantic-settings, and so misconfiguration fails loudly
at import time rather than at first use.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    app_name: str = "PatchForge"
    env: str = os.environ.get("PF_ENV", "production")

    # --- persistence -------------------------------------------------------
    database_url: str = os.environ.get("PF_DATABASE_URL", "sqlite:///./patchforge.db")
    db_echo: bool = _bool("PF_DB_ECHO", False)

    # --- crypto / auth -----------------------------------------------------
    # A generated secret is valid for a single process only; production must set
    # PF_SECRET_KEY so tokens survive restarts and work across replicas.
    secret_key: str = os.environ.get("PF_SECRET_KEY") or secrets.token_urlsafe(48)
    jwt_algorithm: str = "HS256"
    access_token_ttl_s: int = _int("PF_ACCESS_TTL", 15 * 60)
    refresh_token_ttl_s: int = _int("PF_REFRESH_TTL", 7 * 24 * 3600)
    enrollment_token_ttl_s: int = _int("PF_ENROLL_TTL", 15 * 60)

    # --- bootstrap ---------------------------------------------------------
    bootstrap_admin_email: str = os.environ.get("PF_BOOTSTRAP_ADMIN", "")
    bootstrap_admin_password: str = os.environ.get("PF_BOOTSTRAP_PASSWORD", "")

    # --- content plane -----------------------------------------------------
    repo_root: str = os.environ.get("PF_REPO_ROOT", "/srv/repo")
    repo_public_base: str = os.environ.get("PF_REPO_PUBLIC_BASE", "http://localhost:8080/repo")
    sync_concurrency: int = _int("PF_SYNC_CONCURRENCY", 4)
    keep_last_n_snapshots: int = _int("PF_KEEP_LAST_N", 8)
    keep_snapshot_days: int = _int("PF_KEEP_DAYS", 60)

    # --- on-demand cache (proxy-cache mode) --------------------------------
    # A mirror costs tens of GB per distro; a cache stores only what the fleet
    # actually installs. The cap is enforced by LRU eviction, so the ceiling is
    # a hard number rather than a hope.
    cache_max_bytes: int = _int("PF_CACHE_MAX_BYTES", 30 * 1024**3)   # 30 GiB
    cache_metadata_ttl_s: int = _int("PF_CACHE_METADATA_TTL", 600)    # Release/Packages
    cache_package_ttl_s: int = _int("PF_CACHE_PACKAGE_TTL", 30 * 24 * 3600)
    cache_inactive_days: int = _int("PF_CACHE_INACTIVE_DAYS", 30)

    # --- upstream TLS (proxy-cache fetching an https repository) -----------
    # Vendor repositories (download.docker.com, packages.wazuh.com) are https and
    # this network intercepts TLS at the firewall, so their chain is unknown to the
    # container. Prefer pinning the interception CA; PF_UPSTREAM_INSECURE is the
    # blunt fallback and logs a warning at startup.
    upstream_ca_bundle: str = os.environ.get("PF_UPSTREAM_CA_BUNDLE", "")
    upstream_insecure: bool = _bool("PF_UPSTREAM_INSECURE", False)

    # --- policy ------------------------------------------------------------
    two_person_rule: bool = _bool("PF_TWO_PERSON_RULE", True)
    cors_origins: tuple[str, ...] = tuple(
        o.strip() for o in os.environ.get("PF_CORS_ORIGINS", "").split(",") if o.strip()
    )
    gpg_home: str = os.environ.get("PF_GPG_HOME", "/run/secrets/gnupg")

    extra: dict = field(default_factory=dict)

    @property
    def is_dev(self) -> bool:
        return self.env in {"dev", "development", "local"}


settings = Settings()

if not settings.is_dev and not os.environ.get("PF_SECRET_KEY"):
    raise RuntimeError(
        "PF_SECRET_KEY must be set outside development: "
        "generate with `openssl rand -hex 48`."
    )

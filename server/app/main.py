"""PatchForge API application factory."""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from . import audit
from .api import auth, hosts, insights, patches, repoedge, repos, settings as api_settings
from .config import settings
from .db import SessionLocal, init_db
from .models import User
from .services import scheduler
from .security import PERMISSIONS, ensure_role, hash_password, password_policy_errors

log = logging.getLogger("patchforge")


def bootstrap_admin() -> None:
    """Create the built-in roles and the first admin from env, if configured."""
    db = SessionLocal()
    try:
        for name in PERMISSIONS:
            ensure_role(db, name)
        db.commit()

        if not settings.bootstrap_admin_email or not settings.bootstrap_admin_password:
            log.info("bootstrap admin not configured (PF_BOOTSTRAP_ADMIN / PF_BOOTSTRAP_PASSWORD)")
            return
        if db.execute(select(User)).scalars().first() is not None:
            return

        # A masked command substitution pasted from a chat or a wiki lands here as
        # literal text ('*** openssl rand -hex 24'), which fails the policy with a
        # message that does not explain itself. Name the real cause instead.
        raw = settings.bootstrap_admin_password
        if any(mark in raw for mark in ("***", "$(", "-hex", "-base64", "openssl rand")):
            raise RuntimeError(
                "PF_BOOTSTRAP_PASSWORD looks like an unexpanded shell command "
                f"({raw[:40]!r}) — it contains shell syntax, not a password. "
                "Regenerate .env with scripts/gen-env.sh and run docker compose up -d again."
            )
        errs = password_policy_errors(raw)
        if errs:
            raise RuntimeError(f"PF_BOOTSTRAP_PASSWORD rejected: {'; '.join(errs)}")

        admin_role = ensure_role(db, "admin")
        user = User(
            email=settings.bootstrap_admin_email.lower(),
            display_name="Administrator",
            password_hash=hash_password(settings.bootstrap_admin_password),
            role_id=admin_role.id,
        )
        db.add(user)
        db.flush()
        audit.record(
            db, action="user.bootstrap_admin", object_type="user", object_id=user.id,
            after={"email": user.email},
        )
        db.commit()
        log.warning("bootstrap admin created: %s — change this password", user.email)
    finally:
        db.close()


def create_app() -> FastAPI:
    app = FastAPI(
        title="PatchForge",
        version="0.1.0",
        description=(
            "Centralised Linux patch management with an integrated package "
            "repository, snapshot pinning and tamper-evident audit."
        ),
        docs_url="/api-docs",
        openapi_url="/api/v1/openapi.json",
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    for module in (auth, hosts, patches, repos, repoedge, insights, api_settings):
        app.include_router(module.router)

    root = Path(__file__).resolve().parents[2]

    @app.get("/install.sh", include_in_schema=False)
    def install_script():
        path = root / "deploy" / "install.sh"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="installer not bundled")
        return FileResponse(str(path), media_type="text/x-shellscript",
                            filename="install.sh")

    @app.get("/update-agent.sh", include_in_schema=False)
    def update_agent_script():
        """Served so a managed host can refresh its agent with one line."""
        path = root / "deploy" / "update-agent.sh"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="updater not bundled")
        return FileResponse(str(path), media_type="text/x-shellscript",
                            filename="update-agent.sh")

    @app.get("/agent/patchforge-agent.py", include_in_schema=False)
    def agent_binary():
        path = root / "agent" / "patchforge-agent.py"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="agent not bundled")
        return FileResponse(str(path), media_type="text/x-python",
                            filename="patchforge-agent.py")

    # Operator scripts, so a host can install them with curl instead of scp. Names are
    # whitelisted: this must never become a file browser over the tree.
    tools = {
        "point-host-at-repo": "point-host-at-repo.sh",
        "check-host-repo": "check-host-repo.sh",
        "rollout-host": "rollout-host.sh",
    }

    @app.get("/tools/{name}", include_in_schema=False)
    def operator_tool(name: str):
        filename = tools.get(name)
        if not filename:
            raise HTTPException(status_code=404, detail=f"unknown tool '{name}'")
        path = root / "scripts" / filename
        if not path.is_file():
            raise HTTPException(status_code=404, detail=f"tool not bundled: {name}")
        return FileResponse(str(path), media_type="text/x-shellscript", filename=name)

    @app.middleware("http")
    async def _audit_context(request: Request, call_next):
        """Record where a change came from; cleared per request so nothing leaks."""
        audit.begin(
            method=request.method,
            path=request.url.path,
            actor_ip=(request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                      or (request.client.host if request.client else "")),
            request_id=request.headers.get("x-request-id", ""),
        )
        try:
            return await call_next(request)
        finally:
            audit.clear_context()

    @app.on_event("startup")
    def _startup() -> None:
        try:
            init_db()
            bootstrap_admin()
        except Exception as exc:  # noqa: BLE001 - re-raised, but legibly first
            # A config error otherwise appears as a wall of lifespan/contextlib
            # frames with the real message buried in the middle. Say it once, plainly.
            log.error("FATAL startup: %s", exc)
            log.error("the API cannot start; fix the configuration and restart "
                      "(docker compose logs api, then docker compose up -d)")
            raise
        try:
            scheduler.start()
        except Exception:  # noqa: BLE001 - never block startup on the scheduler
            log.exception("scheduler failed to start; manual patching is unaffected")

    @app.on_event("shutdown")
    def _shutdown() -> None:
        scheduler.stop()

    ui_dir = Path(__file__).resolve().parents[2] / "ui"
    if ui_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(ui_dir), html=True), name="ui")

    return app


app = create_app()

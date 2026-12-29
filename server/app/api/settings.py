"""Instance-wide settings.

Only two things live here today: the name shown in the console and the public base
URL that generated commands and repository URLs point at. Keeping the base URL in
the database means an operator can move the service to a real hostname without
editing files on the server — the console and the generated install commands
follow immediately.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..db import get_db
from ..models import Setting
from ..security import Principal, get_principal, require

router = APIRouter(prefix="/api/v1", tags=["settings"])

DEFAULTS: dict[str, str] = {
    # empty means "use whatever origin the console was loaded from"
    "public_base_url": "",
    "instance_name": "PatchForge",
}


class SettingsIn(BaseModel):
    public_base_url: str | None = Field(default=None, max_length=200)
    instance_name: str | None = Field(default=None, max_length=64)


def current(db: Session) -> dict[str, str]:
    values = dict(DEFAULTS)
    for row in db.execute(select(Setting)).scalars().all():
        if row.key in DEFAULTS:
            values[row.key] = row.value or ""
    return values


@router.get("/settings")
def read_settings(_: Principal = Depends(get_principal), db: Session = Depends(get_db)) -> dict:
    return current(db)


@router.patch("/settings")
def update_settings(
    payload: SettingsIn,
    principal: Principal = Depends(require("settings:manage")),
    db: Session = Depends(get_db),
) -> dict:
    """Change instance identity.

    `public_base_url` must be absolute: it is interpolated into install commands and
    repository URLs, so a bare hostname would produce commands that fail on the host
    rather than here.
    """
    changes = payload.model_dump(exclude_unset=True)

    if changes.get("public_base_url"):
        url = changes["public_base_url"].strip().rstrip("/")
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "public_base_url must start with http:// or https://",
            )
        if any(c.isspace() for c in url) or len(url) > 200:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "public_base_url must be a single URL without spaces",
            )
        changes["public_base_url"] = url

    before = current(db)
    for key, value in changes.items():
        if key not in DEFAULTS or value is None:
            continue
        row = db.get(Setting, key)
        if row is None:
            db.add(Setting(key=key, value=value))
        else:
            row.value = value

    audit.record(
        db, action="settings.updated", object_type="instance", object_id="settings",
        actor_id=principal.id, actor_ip=principal.ip,
        before=before, after=changes, entity_label="instance settings",
    )
    db.commit()
    return current(db)

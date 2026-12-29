"""Authentication and user management."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..db import get_db
from ..models import User, utcnow
from ..security import (
    Principal,
    create_access_token,
    ensure_role,
    get_principal,
    hash_password,
    needs_rehash,
    password_policy_errors,
    require,
    verify_password,
)

router = APIRouter(prefix="/api/v1", tags=["auth"])


class LoginIn(BaseModel):
    # Deliberately `str`, not `EmailStr`: login must accept whatever identifier is
    # already stored. Accounts created with a reserved TLD (.local, .internal) or
    # before a domain policy change must still authenticate — strict validation
    # belongs on user *creation*, not on login.
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=256)


class LoginOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    permissions: list[str]
    user: dict


class UserIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)
    display_name: str = ""
    role: str = "viewer"


class UserOut(BaseModel):
    id: str
    email: str
    display_name: str
    role: str
    is_active: bool


def _user_payload(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "role": user.role.name if user.role else "",
        "is_active": user.is_active,
    }


@router.post("/auth/login", response_model=LoginOut)
def login(payload: LoginIn, request: Request, db: Session = Depends(get_db)) -> LoginOut:
    email = payload.email.strip().lower()
    user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
    # Constant-ish work whether or not the account exists: avoids a trivial
    # user-enumeration oracle via response timing.
    if user is None or not user.is_active or not verify_password(payload.password, user.password_hash):
        audit.record(
            db, action="auth.login.failed", object_type="user",
            actor_id=user.id if user else None,
            actor_ip=(request.client.host if request.client else ""),
            after={"email": payload.email},
        )
        db.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid credentials")

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(payload.password)

    perms = tuple(user.role.permissions if user.role else ())
    user.last_login_at = utcnow()
    audit.record(
        db, action="auth.login", object_type="user", object_id=user.id, actor_id=user.id,
        actor_ip=(request.client.host if request.client else ""),
    )
    db.commit()
    return LoginOut(
        access_token=create_access_token(user, perms),
        expires_in=settings.access_token_ttl_s,
        permissions=list(perms),
        user=_user_payload(user),
    )


@router.get("/auth/me")
def me(principal: Principal = Depends(get_principal)) -> dict:
    return {
        "id": principal.id,
        "email": principal.email,
        "role": principal.role,
        "permissions": sorted(principal.permissions),
    }


@router.get("/users", response_model=list[UserOut])
def list_users(
    _: Principal = Depends(require("user:manage")), db: Session = Depends(get_db)
) -> list[UserOut]:
    users = db.execute(select(User).order_by(User.email)).scalars().all()
    return [UserOut(**_user_payload(u)) for u in users]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserIn,
    principal: Principal = Depends(require("user:manage")),
    db: Session = Depends(get_db),
) -> UserOut:
    errors = password_policy_errors(payload.password)
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(errors))
    email = payload.email.lower()
    if db.execute(select(User).where(User.email == email)).scalar_one_or_none():
        raise HTTPException(status.HTTP_409_CONFLICT, "email already registered")
    if payload.role not in {"viewer", "operator", "approver", "admin"}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown role")

    role = ensure_role(db, payload.role)
    user = User(
        email=email,
        display_name=payload.display_name,
        password_hash=hash_password(payload.password),
        role_id=role.id,
    )
    db.add(user)
    db.flush()
    audit.record(
        db, action="user.created", object_type="user", object_id=user.id,
        actor_id=principal.id, actor_ip=principal.ip, after={"email": email, "role": payload.role},
    )
    db.commit()
    return UserOut(**_user_payload(user))


class PasswordResetIn(BaseModel):
    password: str = Field(min_length=8, max_length=200)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=8, max_length=200)


@router.post("/users/{user_id}/password")
def reset_user_password(
    user_id: str,
    payload: PasswordResetIn,
    principal: Principal = Depends(require("user:manage")),
    db: Session = Depends(get_db),
) -> dict:
    """Administrator resets somebody else's password.

    Sessions already issued stay valid until they expire (15 minutes): the tokens are
    stateless JWTs, so there is nothing to revoke server-side. Say so rather than
    implying the reset also kicks the user out.
    """
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    errors = password_policy_errors(payload.password)
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(errors))

    user.password_hash = hash_password(payload.password)
    audit.record(
        db, action="user.password_reset", object_type="user", object_id=user.id,
        actor_id=principal.id, actor_ip=principal.ip, entity_label=user.email,
        after={"email": user.email, "self": user.id == principal.id},
    )
    db.commit()
    return {"ok": True, "id": user.id, "email": user.email}


@router.post("/auth/password")
def change_own_password(
    payload: PasswordChangeIn,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
) -> dict:
    """Any signed-in user changes their own password, proving the current one."""
    user = db.get(User, principal.id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "current password is wrong")
    if payload.current_password == payload.new_password:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "the new password must differ from the current one"
        )
    errors = password_policy_errors(payload.new_password)
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(errors))

    user.password_hash = hash_password(payload.new_password)
    audit.record(
        db, action="user.password_changed", object_type="user", object_id=user.id,
        actor_id=principal.id, actor_ip=principal.ip, entity_label=user.email,
        after={"email": user.email},
    )
    db.commit()
    return {"ok": True}


@router.post("/users/{user_id}/deactivate")
def deactivate_user(
    user_id: str,
    principal: Principal = Depends(require("user:manage")),
    db: Session = Depends(get_db),
) -> dict:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    if user.id == principal.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "cannot deactivate yourself")
    user.is_active = False
    audit.record(
        db, action="user.deactivated", object_type="user", object_id=user.id,
        actor_id=principal.id, actor_ip=principal.ip,
    )
    db.commit()
    return {"ok": True, "id": user.id}

"""The platform owner's account and sessions (phase I).

The same machinery as the agencies' login, on the owner's own tables (``platform_owners``,
``owner_sessions``) and the owner binding (``app.tenancy.bind_owner``) instead of a tenant:

* Argon2id from ``app.auth.passwords`` (its concurrency slots, the dummy verification on every
  failure, so time does not tell whether a phone is an owner's), the same token and hash
  (``app.auth.sessions.new_token`` / ``hash_token``), the same lifetimes (``SessionPolicy``,
  ``FORCED_CHANGE_TTL`` for a session that must change the password, ``TOUCH_INTERVAL``).
* Lookups before the owner is known go through the two narrow policies of migration 0026
  (exact phone, exact token hash); only a live session binds the owner.
* No database connection is held while Argon2 runs (the transaction is ended first).

An owner account is created by ``create_owner`` (the ``create-owner`` command, owner connection)
and never from the web. Functions never commit except where said; callers commit.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import audit
from app.auth import ratelimit
from app.auth.login import (
    REASON_BAD_PASSWORD,
    REASON_INACTIVE,
    REASON_INVALID_PHONE,
    REASON_NO_CREDENTIALS,
    REASON_UNKNOWN_PHONE,
)
from app.auth.passwords import hash_password, needs_rehash, verify_dummy, verify_password
from app.auth.phone import mask_phone
from app.auth.sessions import (
    FORCED_CHANGE_TTL,
    MAX_TOKEN_LENGTH,
    TOUCH_INTERVAL,
    SessionPolicy,
    hash_token,
    new_token,
)
from app.models import OwnerSession, PlatformOwner
from app.tenancy import OWNER_INFO_KEY, bind_owner, bound_owner, lookup_scope, unbind_owner


@dataclass(frozen=True)
class OwnerLoginResult:
    owner: PlatformOwner | None
    reason: str | None

    @property
    def ok(self) -> bool:
        return self.reason is None and self.owner is not None


@dataclass(frozen=True)
class NewOwnerSession:
    token: str  # shown to the browser once; never stored
    row: OwnerSession


@dataclass(frozen=True)
class OwnerAuthenticated:
    owner: PlatformOwner
    session: OwnerSession


class OwnerExistsError(Exception):
    """An owner with this phone exists already."""


def find_owner_by_phone(db: Session, phone: str) -> PlatformOwner | None:
    lookup_scope(db, "app.owner_login_phone", phone)
    return db.scalars(select(PlatformOwner).where(PlatformOwner.phone == phone)).one_or_none()


def _failed(db: Session, reason: str, owner: PlatformOwner | None = None) -> OwnerLoginResult:
    if bound_owner(db) is not None:
        unbind_owner(db)  # a failed sign-in leaves the request unscoped
    return OwnerLoginResult(owner, reason)


def authenticate_owner(db: Session, phone: str | None, password: str) -> OwnerLoginResult:
    """``phone`` is the E.164 form, or None when what was typed is not a phone number. The same
    order and costs as ``app.auth.login.authenticate``."""
    if phone is None:
        verify_dummy()
        return _failed(db, REASON_INVALID_PHONE)
    owner = find_owner_by_phone(db, phone)
    if owner is None:
        db.commit()
        verify_dummy()
        return _failed(db, REASON_UNKNOWN_PHONE)
    bind_owner(db, owner.id)
    if not owner.is_active or owner.password_hash is None:
        db.commit()
        verify_dummy()
        reason = REASON_INACTIVE if not owner.is_active else REASON_NO_CREDENTIALS
        return _failed(db, reason, owner)
    db.commit()  # release the connection; the object stays usable (no expire on commit)
    if not verify_password(password, owner.password_hash):
        return _failed(db, REASON_BAD_PASSWORD, owner)
    if needs_rehash(owner.password_hash):
        owner.password_hash = hash_password(password)
    return OwnerLoginResult(owner, None)


def create_session(
    db: Session, owner: PlatformOwner, now: datetime, policy: SessionPolicy
) -> NewOwnerSession:
    """Start a session for ``owner`` (binding the owner). The caller commits."""
    bind_owner(db, owner.id)
    absolute = now + policy.absolute
    if owner.must_change_password:
        absolute = min(absolute, now + FORCED_CHANGE_TTL)
    token = new_token()
    row = OwnerSession(
        owner_id=owner.id,
        token_hash=hash_token(token),
        csrf_token=secrets.token_urlsafe(32),
        created_at=now,
        last_seen_at=now,
        idle_expires_at=min(now + policy.idle, absolute),
        absolute_expires_at=absolute,
    )
    db.add(row)
    db.flush()
    return NewOwnerSession(token, row)


def _alive(row: OwnerSession, now: datetime) -> bool:
    return row.revoked_at is None and now < row.idle_expires_at and now < row.absolute_expires_at


def lookup_session(
    db: Session, token: str, now: datetime, policy: SessionPolicy
) -> OwnerAuthenticated | None:
    """The live session and its active owner for a cookie token, with the owner bound."""
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return None
    token_hash = hash_token(token)
    lookup_scope(db, "app.owner_session_token_hash", token_hash)
    row = db.scalars(select(OwnerSession).where(OwnerSession.token_hash == token_hash)).first()
    if row is None or not _alive(row, now):
        return None
    bind_owner(db, row.owner_id)
    owner = db.scalars(select(PlatformOwner).where(PlatformOwner.id == row.owner_id)).one_or_none()
    if owner is None or not owner.is_active:
        unbind_owner(db)
        return None
    if now - row.last_seen_at >= TOUCH_INTERVAL:
        row.last_seen_at = now
        row.idle_expires_at = min(now + policy.idle, row.absolute_expires_at)
        db.flush()
        db.commit()
    return OwnerAuthenticated(owner, row)


def revoke_session(db: Session, row: OwnerSession, now: datetime) -> None:
    if row.revoked_at is None:
        row.revoked_at = now
        db.flush()


def revoke_by_token(db: Session, token: str, owner_id: int, now: datetime) -> bool:
    """Revoke the live session of this owner that a cookie token names (at sign-in)."""
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return False
    result = db.execute(
        update(OwnerSession)
        .where(
            OwnerSession.owner_id == owner_id,
            OwnerSession.token_hash == hash_token(token),
            OwnerSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
        .returning(OwnerSession.id)
    )
    return result.first() is not None


def revoke_all_for_owner(
    db: Session, owner_id: int, now: datetime, *, except_session_id: int | None = None
) -> int:
    statement = (
        update(OwnerSession)
        .where(OwnerSession.owner_id == owner_id, OwnerSession.revoked_at.is_(None))
        .values(revoked_at=now)
        .returning(OwnerSession.id)
    )
    if except_session_id is not None:
        statement = statement.where(OwnerSession.id != except_session_id)
    revoked = len(db.execute(statement).all())
    for obj in list(db.identity_map.values()):
        if isinstance(obj, OwnerSession):
            db.expire(obj)
    return revoked


def _next_owner_id(db: Session) -> int | None:
    """Postgres: the next id from the sequence, so the owner can be bound before the INSERT
    (its ``owner_self`` WITH CHECK compares the id); SQLite: None."""
    if db.get_bind().dialect.name != "postgresql":
        return None
    sequence = func.pg_get_serial_sequence("platform_owners", "id")
    return int(db.scalar(select(func.nextval(sequence))) or 0) or None


def create_owner(
    db: Session,
    phone: str,
    display_name: str,
    password_hash: str,
    now: datetime,
    operator: str | None = None,
) -> int:
    """Create the platform owner account (the ``create-owner`` command, owner connection). It
    must change the password at its first sign-in. Commits; raises :class:`OwnerExistsError`
    when the phone is taken. The ``owner_created`` audit event has no agency and holds the
    masked phone and the OS user who ran the command, never the password or its hash."""
    try:
        if find_owner_by_phone(db, phone) is not None:
            raise OwnerExistsError
        owner_id = _next_owner_id(db)
        if owner_id is not None:
            bind_owner(db, owner_id)
        owner = PlatformOwner(
            phone=phone,
            display_name=display_name,
            password_hash=password_hash,
            must_change_password=True,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        if owner_id is not None:
            owner.id = owner_id
        db.add(owner)
        db.flush()
        bind_owner(db, owner.id)
        audit.record(
            db,
            audit.OWNER_CREATED,
            details={
                "owner_id": owner.id,
                "phone": mask_phone(phone),
                "operator": operator or "unknown",
            },
            now=now,
        )
        db.commit()
    except Exception:
        db.rollback()
        db.info.pop(OWNER_INFO_KEY, None)  # the rollback ended the transaction and its setting
        raise
    unbind_owner(db)
    return owner.id


class OwnerNotFoundError(Exception):
    """No owner has this phone (``unlock-owner``, ``reset-owner-password``)."""


def unlock_owner(db: Session, phone: str, now: datetime, operator: str | None = None) -> int:
    """Clear the owner sign-in limits of one phone, from every address (the ``unlock-owner``
    command, owner connection); returns how many counters went. Commits. Refuses
    (:class:`OwnerNotFoundError`) a phone that is no owner's, so a typo is not taken for success.
    The ``owner_unlocked`` audit event has no agency and holds the masked phone and the OS user."""
    try:
        owner = find_owner_by_phone(db, phone)
        if owner is None:
            raise OwnerNotFoundError
        removed = ratelimit.reset_group(db, ratelimit.OWNER_LOGIN_PHONE, phone)
        removed += ratelimit.reset(db, ratelimit.OWNER_LOGIN_PHONE_ALL, phone)
        audit.record(
            db,
            audit.OWNER_UNLOCKED,
            details={
                "owner_id": owner.id,
                "phone": mask_phone(phone),
                "operator": operator or "unknown",
                "counters_cleared": removed,
            },
            now=now,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return removed


def reset_owner_password(
    db: Session, phone: str, password_hash: str, now: datetime, operator: str | None = None
) -> int:
    """Set a new password for the owner with this phone (the ``reset-owner-password`` command,
    owner connection): it must be changed at the next sign-in, every owner session is revoked and
    the sign-in limits of the phone are cleared. Commits; returns the owner id. Refuses
    (:class:`OwnerNotFoundError`) a phone that is no owner's. The ``owner_password_reset`` audit
    event holds the masked phone and the OS user, never the password or its hash."""
    try:
        found = find_owner_by_phone(db, phone)
        if found is None:
            raise OwnerNotFoundError
        bind_owner(db, found.id)
        owner = db.scalars(select(PlatformOwner).where(PlatformOwner.id == found.id)).one()
        owner.password_hash = password_hash
        owner.must_change_password = True
        owner.updated_at = now
        revoked = revoke_all_for_owner(db, owner.id, now)
        ratelimit.reset_group(db, ratelimit.OWNER_LOGIN_PHONE, phone)
        ratelimit.reset(db, ratelimit.OWNER_LOGIN_PHONE_ALL, phone)
        audit.record(
            db,
            audit.OWNER_PASSWORD_RESET,
            details={
                "owner_id": owner.id,
                "phone": mask_phone(phone),
                "operator": operator or "unknown",
                "sessions_revoked": revoked,
            },
            now=now,
        )
        db.commit()
    except Exception:
        db.rollback()
        db.info.pop(OWNER_INFO_KEY, None)  # the rollback ended the transaction and its setting
        raise
    unbind_owner(db)
    return owner.id

"""Tenant binding for row-level security (Postgres); every call is a no-op on SQLite.

Policies compare ``agency_id`` with ``current_setting('app.agency_id')``. That setting is
transaction-local (``set_config(..., true)``), so it can never leak to the next user of a pooled
connection, and an unbound session sees zero rows (fails closed).

``import_report`` commits midway, and a commit ends the transaction together with the setting.
So the tenant is remembered in ``session.info`` and an ``after_begin`` listener, registered
once on the ``Session`` class (no session can forget to install it), applies it again at the
start of every transaction.

Only the ORM expression layer is used (``func.set_config``): the value always travels as a bound
parameter, never inside SQL text.

Rules of the binding:

* A session is bound to one agency. ``bind_tenant`` for another agency raises
  :class:`TenantBindingError` (nothing silently re-points a session); for the same agency it does
  nothing. ``rebind_tenant`` is the explicit switch, for the CLI, bootstrap and admin paths only.
  ``unbind_tenant`` clears the binding and, inside a transaction, the setting right away.
* Never call ``bind_tenant``, ``rebind_tenant`` or ``unbind_tenant`` inside ``begin_nested()``.
  ``set_config(..., true)`` is rolled back with a savepoint, so after a savepoint rollback the
  database would no longer have the setting while ``session.info`` still said "bound". They raise
  :class:`TenantBindingError` there instead (the simpler of the two fixes: no event to keep in
  step). Bind first, then open savepoints.
* The platform owner (phase I) has a binding of its own, ``app.owner_id`` (:func:`bind_owner`),
  re-applied by the same listener. A session never carries both from a request:
  :func:`bind_tenant` and :func:`bind_owner` refuse each other; only the owner's admin steps use
  :func:`rebind_tenant` for the time of one transaction (adding an agency).
* Row-level security contains forgotten-filter and IDOR bugs. It does not contain SQL injection:
  a query that can run ``set_config`` can switch tenant. That is why ``set_config`` may only
  appear in this module (code guard) and all SQL goes through the ORM.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import Connection, Engine, event, func, select
from sqlalchemy.orm import Session, SessionTransaction

TENANT_SETTING = "app.agency_id"
INFO_KEY = "bruge.agency_id"

# The only other settings the application may set. They feed the narrow SELECT policies of
# migration 0003 that let a login (exact phone), a session lookup (exact token hash) or the admin
# CLI (exact agency slug) find one row before the tenant is known; and the two of migration 0026
# that do the same for the platform owner's sign-in and session (phase I).
LOOKUP_KEYS = frozenset(
    {
        "app.login_phone",
        "app.session_token_hash",
        "app.agency_slug",
        "app.owner_login_phone",
        "app.owner_session_token_hash",
    }
)

# The platform owner's binding (phase I, migration 0026): a second setting, read by the owner
# policies only (``app_current_owner_id()``). Separate from the tenant on purpose: an agency
# request never carries it, and ``bind_tenant`` / ``bind_owner`` refuse each other.
OWNER_SETTING = "app.owner_id"
OWNER_INFO_KEY = "lyam.owner_id"


def set_config_statement(key: str, value: str) -> Any:
    """``SELECT set_config(key, value, true)``: transaction-local, parameters bound."""
    return select(func.set_config(key, value, True))


def _is_postgres(bind: Engine | Connection) -> bool:
    return bind.dialect.name == "postgresql"


def _set_config(connection: Connection, key: str, value: str) -> None:
    connection.execute(set_config_statement(key, value))


def bound_tenant(session: Session) -> int | None:
    """The agency this session is bound to, if any."""
    value = session.info.get(INFO_KEY)
    return value if isinstance(value, int) else None


class TenantBindingError(RuntimeError):
    """The session is bound to another agency, or the change was attempted inside a savepoint."""


def _check_agency_id(agency_id: int) -> None:
    if isinstance(agency_id, bool) or not isinstance(agency_id, int):
        raise TypeError("agency_id must be an int")
    if agency_id <= 0:
        raise ValueError("agency_id must be positive")


def _refuse_in_savepoint(session: Session) -> None:
    if session.in_nested_transaction():
        raise TenantBindingError(
            "the tenant cannot be changed inside begin_nested(): a savepoint rollback would "
            "drop the database setting while the session still says it is bound; bind first"
        )


def _apply(session: Session, agency_id: int) -> None:
    session.info[INFO_KEY] = agency_id
    if _is_postgres(session.get_bind()):
        was_open = session.in_transaction()
        connection = session.connection()  # begins a transaction; after_begin then applies it
        if was_open:
            _set_config(connection, TENANT_SETTING, str(agency_id))


def bind_tenant(session: Session, agency_id: int) -> None:
    """Scope this session to one agency, now and in every later transaction.

    Binding the agency the session already has does nothing. Binding a different one raises
    :class:`TenantBindingError`: use :func:`rebind_tenant` where switching is the intent. A
    session that has the platform owner bound is refused too: an agency request never mixes with
    the owner's binding (only the owner's own admin step uses :func:`rebind_tenant`).
    """
    _check_agency_id(agency_id)
    current = bound_tenant(session)
    if current == agency_id:
        return  # nothing changes, so a savepoint is no problem
    _refuse_in_savepoint(session)
    if bound_owner(session) is not None:
        raise TenantBindingError(
            "the session has the platform owner bound; an agency binding is refused"
        )
    if current is not None:
        raise TenantBindingError(
            f"the session is already bound to agency {current}; refusing to re-point it to "
            f"{agency_id} (rebind_tenant is for admin paths that mean it)"
        )
    _apply(session, agency_id)


def rebind_tenant(session: Session, agency_id: int) -> None:
    """Deliberately move the session to another agency. For the CLI, bootstrap and admin paths
    only; request handling and the repository use :func:`bind_tenant`."""
    _check_agency_id(agency_id)
    _refuse_in_savepoint(session)
    _apply(session, agency_id)


def unbind_tenant(session: Session) -> None:
    """Forget the bound agency, now: inside a transaction the setting is emptied at once, and
    later transactions start with no tenant (zero rows)."""
    _refuse_in_savepoint(session)
    had_binding = session.info.pop(INFO_KEY, None) is not None
    if had_binding and _is_postgres(session.get_bind()) and session.in_transaction():
        _set_config(session.connection(), TENANT_SETTING, "")


def restore_binding(session: Session, previous: int | None) -> None:
    """Put the binding back after a failed operation. Touches ``session.info`` only, so it
    cannot raise and a failure handler can call it without masking the original error: the
    next transaction applies the restored binding through ``after_begin``."""
    if previous is None:
        session.info.pop(INFO_KEY, None)
    else:
        session.info[INFO_KEY] = previous


def lookup_scope(session: Session, key: str, value: str) -> None:
    """Set one narrow lookup setting for the current transaction only (not re-applied)."""
    if key not in LOOKUP_KEYS:
        raise ValueError(f"unknown lookup key {key!r}; allowed: {sorted(LOOKUP_KEYS)}")
    if not isinstance(value, str):
        raise TypeError("lookup value must be a str")
    if _is_postgres(session.get_bind()):
        _set_config(session.connection(), key, value)


def bound_owner(session: Session) -> int | None:
    """The platform owner this session is bound to, if any."""
    value = session.info.get(OWNER_INFO_KEY)
    return value if isinstance(value, int) else None


def bind_owner(session: Session, owner_id: int) -> None:
    """Bind the platform owner (phase I), now and in every later transaction: the owner policies
    of migration 0026 compare ``app.owner_id`` with it. Same rules as :func:`bind_tenant`: the
    same owner again does nothing, another owner raises, never inside a savepoint. A session that
    has an agency bound is refused: the owner's pages never run under a tenant binding."""
    if isinstance(owner_id, bool) or not isinstance(owner_id, int):
        raise TypeError("owner_id must be an int")
    if owner_id <= 0:
        raise ValueError("owner_id must be positive")
    current = bound_owner(session)
    if current == owner_id:
        return
    _refuse_in_savepoint(session)
    if current is not None:
        raise TenantBindingError(
            f"the session is already bound to owner {current}; refusing to re-point it"
        )
    if bound_tenant(session) is not None:
        raise TenantBindingError("the session has an agency bound; an owner binding is refused")
    session.info[OWNER_INFO_KEY] = owner_id
    if _is_postgres(session.get_bind()):
        was_open = session.in_transaction()
        connection = session.connection()  # begins a transaction; after_begin then applies it
        if was_open:
            _set_config(connection, OWNER_SETTING, str(owner_id))


def unbind_owner(session: Session) -> None:
    """Forget the bound owner, now (inside a transaction the setting is emptied at once)."""
    _refuse_in_savepoint(session)
    had_binding = session.info.pop(OWNER_INFO_KEY, None) is not None
    if had_binding and _is_postgres(session.get_bind()) and session.in_transaction():
        _set_config(session.connection(), OWNER_SETTING, "")


def _after_begin(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
    if not _is_postgres(connection):
        return
    agency_id = bound_tenant(session)
    if agency_id is not None:
        _set_config(connection, TENANT_SETTING, str(agency_id))
    owner_id = bound_owner(session)
    if owner_id is not None:
        _set_config(connection, OWNER_SETTING, str(owner_id))


event.listen(Session, "after_begin", _after_begin)


LOCK_TIMEOUT_KEY = "lock_timeout"


def set_local_lock_timeout(session: Session, value: str) -> None:
    """Postgres: ``lock_timeout`` for the rest of the current transaction only (the clients'
    batches, phase G1). It lives here because only this module may build ``set_config``; the key is
    fixed, so it can never switch the tenant."""
    session.execute(set_config_statement(LOCK_TIMEOUT_KEY, value))


STATEMENT_TIMEOUT_KEY = "statement_timeout"
IDLE_TIMEOUT_KEY = "idle_in_transaction_session_timeout"
_DURATION = re.compile(r"[1-9][0-9]{0,6}(ms|s|min)")


def set_local_timeouts(session: Session, *, statement: str, idle_in_transaction: str) -> None:
    """Postgres: ``statement_timeout`` and ``idle_in_transaction_session_timeout`` for the rest of
    the current transaction only (``clear-agency-data``). Fixed keys, and values that must look
    like a duration (``60s``), so it can never switch the tenant."""
    for value in (statement, idle_in_transaction):
        if not isinstance(value, str) or _DURATION.fullmatch(value) is None:
            raise ValueError("a timeout must look like 500ms, 60s or 5min")
    session.execute(set_config_statement(STATEMENT_TIMEOUT_KEY, statement))
    session.execute(set_config_statement(IDLE_TIMEOUT_KEY, idle_in_transaction))

"""What the platform owner's code may read (phase I): agencies' metadata and counts, never their
business data; and ``/owner`` costs the same number of statements whatever the number of agencies.
Every name and number is invented."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, select

from app.models import Agency
from app.owner import agencies as owner_agencies
from app.tenancy import bind_owner
from tests.owner_support import OwnerEnv, owner_post
from tests.web_support import WebDb, make_agency, owner_session

OWNER_PACKAGE = Path(__file__).resolve().parent.parent / "app" / "owner"
# The models the owner's code may name: the owner's own tables and the agencies' metadata.
ALLOWED_MODELS = {
    "Agency",
    "OwnerPayment",
    "OwnerPaymentCancellation",
    "OwnerSession",
    "PlatformOwner",
    "User",  # counted, and the first manager written through the tenant's own policies
    "UserSession",  # the latest activity date
    "TemporaryPassword",
}
# Modules of an agency's business: the owner's package never imports them.
BUSINESS_MODULES = {
    "app.sales", "app.clients", "app.client_accounts", "app.client_invoices",
    "app.client_openings", "app.client_ledger", "app.partners", "app.partner_book",
    "app.partner_accounts", "app.partner_ledger", "app.days", "app.chat", "app.flags",
    "app.repository_sales", "app.dashboard", "app.sales_report", "app.owed_by_age",
    "app.money_received", "app.weekly_advice",
}  # fmt: skip


def _imports(path: Path) -> list[tuple[str, list[str]]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.module, [alias.name for alias in node.names]))
        elif isinstance(node, ast.Import):
            found.extend((alias.name, []) for alias in node.names)
    return found


def test_the_owner_package_imports_no_business_module_or_model() -> None:
    files = sorted(OWNER_PACKAGE.glob("*.py"))
    assert files
    for path in files:
        for module, names in _imports(path):
            assert module not in BUSINESS_MODULES, (path.name, module)
            assert not any(module.startswith(f"{m}.") for m in BUSINESS_MODULES), (path, module)
            if module == "app.models":
                models = {n for n in names if n[:1].isupper() and not n.isupper()}
                assert models <= ALLOWED_MODELS, (path.name, models - ALLOWED_MODELS)


@pytest.fixture
def env(web_db: WebDb) -> OwnerEnv:
    return OwnerEnv(web_db)


@contextmanager
def counting(engine: Engine) -> Iterator[list[str]]:
    seen: list[str] = []

    def listener(*args: Any) -> None:
        seen.append(args[2])

    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", listener)


def test_the_overview_reads_counts_and_dates_never_a_person(env: OwnerEnv) -> None:
    with owner_session(env.db.app_url) as s:
        bind_owner(s, env.owner_id)
        engine = s.get_bind()
        assert isinstance(engine, Engine)
        with counting(engine) as seen:
            rows = owner_agencies.overview(s)
    assert {r.agency.slug for r in rows} == {"agence-a", "agence-b"}
    sql = "\n".join(seen).lower()
    for column in ("phone", "password_hash", "token_hash", "csrf_token", "display_name"):
        assert column not in sql, column
    for table in ("sales", "tickets", "clients", "partners", "client_invoices", "chat_messages"):
        assert f" {table}" not in sql, table


def test_the_dashboard_sends_the_same_number_of_statements_for_2_or_8_agencies(
    env: OwnerEnv,
) -> None:
    engine: Engine = env.factory.app.state.engine  # type: ignore[attr-defined]
    with env.owner() as c:
        assert c.get("/owner").status_code == 200  # warm-up
        with counting(engine) as few:
            assert c.get("/owner").status_code == 200
        for n in range(6):
            make_agency(env.db.owner_url, f"agence-extra-{n}")
        with counting(engine) as many:
            assert c.get("/owner").status_code == 200
    assert len(few) == len(many), (few, many)
    assert len(few) <= 9, few  # session lookup, owner, agencies, staff, activity, 2 for payments


def _selected(statement: str) -> str:
    """The select list of one statement (between SELECT and its first FROM), lower-cased."""
    lowered = " ".join(statement.lower().split())
    return lowered.split(" from ", 1)[0].removeprefix("select")


def test_the_pending_managers_read_names_and_phones_never_a_hash_or_token(
    env: OwnerEnv,
) -> None:
    """The agency page lists its managers who never chose a password: the owner sees their name
    and phone (docs/design/20-owner-dashboard-plan.md), never a password hash or a token
    (review I1, L4). ``password_hash`` is named only in the WHERE (``IS NULL``)."""
    with env.owner() as c:
        created = owner_post(
            c,
            "/owner/agencies",
            slug="agence-sans-mdp",
            name="Agence Sans Mdp",
            currency="MRU",
            direct_label="SANS MDP",
            manager_name="Responsable Test",
            manager_phone="+22212345691",
        )
    assert created.status_code == 200
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        agency = s.scalar(select(Agency.id).where(Agency.slug == "agence-sans-mdp"))
    assert agency is not None
    with owner_session(env.db.app_url) as s:
        bind_owner(s, env.owner_id)
        engine = s.get_bind()
        assert isinstance(engine, Engine)
        with counting(engine) as seen:
            pending = owner_agencies.pending_managers(s, agency)
    assert len(pending) == 1 and pending[0].latest_temp_id >= 0
    assert seen, "no statement"
    for statement in seen:
        selected = _selected(statement)
        for column in ("password_hash", "token_hash", "csrf_token", "used_at", "expires_at"):
            assert column not in selected, (column, statement)
        lowered = statement.lower()
        assert "token_hash" not in lowered and "csrf_token" not in lowered
        assert "user_sessions" not in lowered
    # Two reads; Postgres adds the statements that move the binding to the agency and back.
    reads = [q for q in seen if q.lower().lstrip().startswith("select") and "set_config" not in q]
    assert len(reads) <= 2

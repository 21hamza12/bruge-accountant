"""``python -m app clear-agency-data --agency <slug>``: the trials of one agency wiped, the agency,
its people and its partners kept (the owner's decision, December 2026). A dry run by default; with
``--delete`` the operator must type the slug back. Every name, phone and figure is invented."""

from __future__ import annotations

import io
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import (
    agency_data,
    audit,
    client_links,
    clients,
    days,
    flags,
    partner_book,
    partner_opening,
    sales,
)
from app import client_accounts as ca
from app import client_invoices as ci
from app import client_openings as co
from app.auth import sessions
from app.cli import main
from app.db import Base, make_engine, make_session_factory
from app.ingest import ingest_report
from app.models import (
    AgencyAiSettings,
    AgencyDetails,
    AiUsage,
    AuditEvent,
    ChatMessage,
    Client,
    User,
    WeeklyAdvice,
)
from app.settings import Settings
from app.tenancy import rebind_tenant
from tests.client_support import NOW, P1, P2, Office, sale_data
from tests.conftest import RlsDatabase
from tests.fixtures import synthetic_20oct as fx
from tests.web_support import (
    FakeClock,
    WebDb,
    hashed,
    login,
    make_client,
)

SLUG, OTHER = "agence-essai", "agence-voisine"
PASSWORD = "Essai-pass-2026!"  # noqa: S105
D20 = date(2026, 10, 20)
OCT_22 = datetime(2026, 10, 22, 9, 0, tzinfo=UTC)


def key() -> str:
    return secrets.token_urlsafe(24)


# --- building two agencies full of trials ------------------------------------------------------


@contextmanager
def opened(url: str) -> Iterator[Session]:
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as s:
            yield s
    finally:
        engine.dispose()


def invoice(w: Office, client_id: int, *sale_ids: int) -> Any:
    written = ci.create_invoice(
        w.db, w.accountant, client_id, sale_ids=sale_ids, request_key=key(), now=NOW
    )
    w.db.commit()
    return written


def credit_sale(w: Office, name: str, phone: str, pb: str) -> int:
    return w.swept(name, phone, pb=pb)


def fill(url: str, slug: str, tail: int, *, everything: bool) -> tuple[int, str]:
    """An agency used for trials: its manager (with a password), staff, a partner with a fee, and
    activity of every kind. Returns the agency id and the manager's phone."""
    with opened(url) as s:
        w = Office(s, slug, tail)
        w.manager.password_hash = hashed(PASSWORD)
        w.manager.must_change_password = False
        s.commit()
        a = credit_sale(w, "Alpha Synth", P1, "10000")
        alpha = w.client_of(a)
        assert alpha is not None
        pay = ca.record_payment(
            s, w.accountant, alpha.id, amount="4000", method="cash",
            received_by_user_id=w.accountant.id, request_key=key(), now=NOW,
        )  # fmt: skip
        assert pay is not None
        s.commit()
        first = invoice(w, alpha.id, a)
        assert first.row.number == "FA2612-0001"
        if everything:
            b = credit_sale(w, "Beta Synth", P2, "5000")
            beta = w.client_of(b)
            assert beta is not None
            co.enter_opening(
                s, w.accountant, beta.id, amount="700", as_of="2026-01-01",
                request_key=key(), now=NOW,
            )  # fmt: skip
            s.commit()
            clients.merge_clients(s, w.manager, keep_id=alpha.id, merge_id=beta.id, now=NOW)
            s.commit()
            ci.request_credit_note(
                s, w.accountant, first.row.id, reason="essai", request_key=key(), now=NOW
            )
            s.commit()
            w.save(w.partner_data())
            partner_opening.enter_opening(
                s, w.manager, w.partner.id, amount="5000",
                sign=partner_opening.SIGN_PARTNER_OWES, reason="solde d'essai",
                request_key=key(), switch_date="2026-12-01", confirmed=True, now=NOW,
            )  # fmt: skip
            s.commit()
            partner_book.record_payment(
                s, w.accountant, w.partner.id, amount="1000", method="cash",
                received_by_user_id=w.accountant.id, request_key=key(), paid_on="2026-12-02",
                now=NOW,
            )  # fmt: skip
            partner_book.close_period(
                s, w.accountant, w.partner.id, date(2026, 12, 1), request_key=key(), now=NOW
            )
            s.commit()
            ingest_report(
                s, w.agency_id, fx.build_synthetic_20oct(), "20OCT.xlsx", uploaded_by=w.manager.id
            )
            s.commit()
            report_day = days.get_or_open_day(s, w.manager, D20, now=OCT_22)
            flags.run_comparison(s, w.manager, report_day, now=OCT_22)
            s.commit()
            s.add_all(
                [
                    ChatMessage(agency_id=w.agency_id, user_id=w.manager.id, role="user",
                                text="Bonjour, essai"),
                    AiUsage(agency_id=w.agency_id, user_id=w.manager.id, purpose="chat",
                            model="essai-model", input_tokens=10, output_tokens=5,
                            cost_micro_usd=7, outcome="ok"),
                    WeeklyAdvice(agency_id=w.agency_id, week_start=date(2026, 12, 7), attempt=1,
                                 text="Conseil d'essai", provisional=False, model="essai-model",
                                 created_by_user_id=w.manager.id),
                    AgencyDetails(agency_id=w.agency_id, name_fr="Agence Essai",
                                  updated_by_user_id=w.manager.id),
                    AgencyAiSettings(agency_id=w.agency_id, enabled=False,
                                     monthly_budget_micro_usd=3_000_000),
                ]
            )  # fmt: skip
            s.commit()
            sessions.create_session(
                s, w.manager, datetime.now(UTC), sessions.SessionPolicy.from_settings(Settings())
            )
            s.commit()
        return w.agency_id, w.manager.phone


def counts(url: str, agency_id: int) -> dict[str, int]:
    """Rows of the agency in every table that has an agency (SQLite: no row-level security)."""
    out: dict[str, int] = {}
    with opened(url) as s:
        rebind_tenant(s, agency_id)
        for name, table in sorted(Base.metadata.tables.items()):
            column = table.c.get("agency_id") if name != "agencies" else table.c.id
            if column is None or name in agency_data.OWNER_SIDE_TABLES:
                continue
            out[name] = int(
                s.scalar(select(func.count()).select_from(table).where(column == agency_id)) or 0
            )
    return out


@pytest.fixture
def world(db_url: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, int]:
    if make_url(db_url).get_backend_name() != "sqlite":
        pytest.skip("the Postgres variants below run in CI")
    assert main(["init-db", "--db", db_url]) == 0  # the migrations: the SQLite triggers too
    target, _ = fill(db_url, SLUG, 1, everything=True)
    other, _ = fill(db_url, OTHER, 2, everything=False)
    capsys.readouterr()
    return target, other


def outputs(text: str) -> list[dict[str, Any]]:
    """The JSON documents printed one after the other on standard output."""
    decoder, found, at = json.JSONDecoder(), [], 0
    text = text.strip()
    while at < len(text):
        doc, end = decoder.raw_decode(text, at)
        found.append(doc)
        at = end
        while at < len(text) and text[at].isspace():
            at += 1
    return found


def run(
    url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    *extra: str,
    typed: str | None = None,
    slug: str = SLUG,
) -> tuple[int, list[dict[str, Any]], str]:
    if typed is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    code = main(["clear-agency-data", "--agency", slug, "--db", url, *extra])
    captured = capsys.readouterr()
    return code, outputs(captured.out), captured.err


# --- the classification --------------------------------------------------------------------------


def test_every_table_is_classified_once() -> None:
    tables = set(Base.metadata.tables)
    groups = (agency_data.KEPT_TABLES, agency_data.CLEARED_TABLES, agency_data.NO_AGENCY_TABLES)
    unclassified = tables - set().union(*groups)
    assert not unclassified, f"classify these tables in app/agency_data.py: {sorted(unclassified)}"
    assert sum(len(g) for g in groups) == len(set().union(*groups)), "a table is in two groups"
    assert set().union(*groups) <= tables, "a classified table no longer exists"


def test_the_classification_is_consistent_with_the_schema() -> None:
    tables = Base.metadata.tables
    for name in agency_data.CLEARED_TABLES:
        assert "agency_id" in tables[name].c, f"{name} is cleared by agency_id but has none"
    for name in agency_data.NO_AGENCY_TABLES:
        assert "agency_id" not in tables[name].c, f"{name} has an agency_id: kept or cleared?"
    for name in agency_data.KEPT_TABLES:
        for fk in tables[name].foreign_keys:
            assert fk.column.table.name not in agency_data.CLEARED_TABLES, (
                f"kept {name} points at cleared {fk.column.table.name}"
            )
    assert agency_data.OWNER_SIDE_TABLES <= agency_data.KEPT_TABLES
    # The owner's decision: the agency, its people and its partners stay.
    assert {"agencies", "users", "staff_sign_links", "partners", "partner_fees",
            "partner_aliases", "owner_payments"} <= agency_data.KEPT_TABLES  # fmt: skip
    assert {"sales", "sale_versions", "uploads", "amadeus_lines", "clients", "client_invoices",
            "audit_events", "user_sessions", "partner_entries", "chat_messages"} <= (
        agency_data.CLEARED_TABLES
    )  # fmt: skip


def test_the_deletion_order_puts_every_child_before_its_parent() -> None:
    order = [t.name for t in agency_data.deletion_order()]
    assert sorted(order) == sorted(agency_data.CLEARED_TABLES)
    position = {name: i for i, name in enumerate(order)}
    for name in order:
        for fk in Base.metadata.tables[name].foreign_keys:
            parent = fk.column.table.name
            if parent in position and parent != name:
                assert position[name] < position[parent], f"{name} must go before {parent}"


# --- the command ---------------------------------------------------------------------------------


def test_the_dry_run_counts_and_deletes_nothing(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _ = world
    before = counts(db_url, target)
    code, [plan], err = run(db_url, capsys, monkeypatch)
    assert code == 0 and "dry run" in err.lower()
    assert plan["agency"] == SLUG and plan["mode"] == "dry-run"
    assert set(plan["delete"]) == agency_data.CLEARED_TABLES
    assert plan["delete"] == {t: before[t] for t in agency_data.CLEARED_TABLES}
    assert plan["total_to_delete"] == sum(plan["delete"].values()) > 0
    assert plan["keep"]["users"] == 3 and plan["keep"]["partners"] == 1
    # Trials of every kind were made, so the test proves something.
    filled = {t for t, n in plan["delete"].items() if n}
    assert {
        "sales", "sale_versions", "sale_tickets", "report_days", "clients", "sale_clients",
        "client_merges", "client_payments", "client_invoices", "client_invoice_lines",
        "client_invoice_sales", "client_credit_note_requests", "client_opening_balances",
        "uploads", "tickets", "amadeus_lines", "comparison_runs", "partner_entries",
        "partner_periods", "partner_payments", "chat_messages", "ai_usage", "weekly_advice",
        "audit_events", "user_sessions",
    } <= filled  # fmt: skip
    assert counts(db_url, target) == before


def test_a_wrong_slug_typed_deletes_nothing(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _ = world
    before = counts(db_url, target)
    for typed in ("agence-voisine\n", "AGENCE-ESSAI\n", " agence-essai\n", "\n", ""):
        code, docs, err = run(db_url, capsys, monkeypatch, "--delete", typed=typed)
        assert code == 2, typed
        assert len(docs) == 1 and docs[0]["mode"] == "plan"
        assert "nothing was deleted" in err
    assert counts(db_url, target) == before


def test_an_unknown_agency_is_refused(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, other = world
    before = (counts(db_url, target), counts(db_url, other))
    code, docs, err = run(db_url, capsys, monkeypatch, "--delete", typed="nulle-part\n",
                          slug="nulle-part")  # fmt: skip
    assert (code, docs) == (2, []) and "unknown agency" in err
    assert (counts(db_url, target), counts(db_url, other)) == before


def test_typing_the_slug_clears_the_activity_and_keeps_the_agency(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, other = world
    before, other_before = counts(db_url, target), counts(db_url, other)
    with opened(db_url) as s:
        kept_users = {u.id: (u.password_hash, u.role, u.phone) for u in s.scalars(select(User))}
    code, [plan, done], err = run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")
    assert code == 0, err
    assert plan["mode"] == "plan" and done["mode"] == "deleted"
    assert done["deleted"] == plan["delete"]
    assert set(done["remaining"].values()) == {0}
    after = counts(db_url, target)
    for table in agency_data.CLEARED_TABLES:
        expected = 1 if table == "audit_events" else 0  # the event of the clear itself
        assert after[table] == expected, table
    for table in agency_data.KEPT_TABLES - agency_data.OWNER_SIDE_TABLES:
        assert after[table] == before[table], table
    assert after["agency_ai_settings"] == after["agency_details"] == 1
    assert counts(db_url, other) == other_before  # the other agency is untouched
    with opened(db_url) as s:
        assert {u.id: (u.password_hash, u.role, u.phone) for u in s.scalars(select(User))} == (
            kept_users
        )
        settings = s.get(AgencyAiSettings, target)
        assert settings is not None and not settings.enabled
        assert settings.monthly_budget_micro_usd == 3_000_000


def sqlite_triggers(url: str) -> list[tuple[str, str]]:
    from sqlalchemy import column, table

    master = table("sqlite_master", column("type"), column("name"), column("sql"))
    with opened(url) as s:
        rows = s.execute(
            select(master.c.name, master.c.sql)
            .where(master.c.type == "trigger")
            .order_by(master.c.name)
        )
        return [(str(name), str(sql)) for name, sql in rows]


def test_the_guards_are_back_after_a_clear(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    triggers = sqlite_triggers(db_url)
    assert len([n for n, sql in triggers if "BEFORE DELETE" in sql.upper()]) > 30
    assert run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")[0] == 0
    assert sqlite_triggers(db_url) == triggers
    with opened(db_url) as s, pytest.raises(Exception, match="append-only"):
        s.execute(delete(Base.metadata.tables["sale_versions"]))


def test_a_failure_halfway_deletes_nothing_and_keeps_every_guard(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, other = world
    before, other_before, triggers = (
        counts(db_url, target),
        counts(db_url, other),
        (sqlite_triggers(db_url)),
    )
    real = agency_data._delete

    def failing(db: Session, table: Any, agency_id: int) -> int:
        if table.name == "sales":
            raise agency_data.ClearError("simulated failure")
        return real(db, table, agency_id)

    monkeypatch.setattr(agency_data, "_delete", failing)
    code, docs, err = run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")
    assert code == 1 and "nothing was deleted" in err and len(docs) == 1
    assert counts(db_url, target) == before and counts(db_url, other) == other_before
    assert sqlite_triggers(db_url) == triggers


def test_the_clear_is_audited_without_personal_data(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _ = world
    monkeypatch.setattr("app.cli._operator", lambda: "operateur-essai")
    code, [plan, _done], _ = run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")
    assert code == 0
    with opened(db_url) as s:
        events = list(s.scalars(select(AuditEvent).where(AuditEvent.agency_id == target)))
    [event] = events
    assert event.event_type == audit.AGENCY_DATA_CLEARED and event.actor_user_id is None
    assert event.details == {"operator": "operateur-essai", "deleted": plan["delete"]}
    text = json.dumps(event.details)
    assert "Alpha" not in text and P1 not in text and "Synth" not in text


def test_running_it_twice_is_harmless(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, other = world
    assert run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")[0] == 0
    first, other_first = counts(db_url, target), counts(db_url, other)
    code, [plan, done], _ = run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")
    assert code == 0
    # Only the event of the first clear is left, and it is kept: the history of clears stays.
    assert plan["total_to_delete"] == 0 and set(done["deleted"].values()) == {0}
    second = counts(db_url, target)
    assert second == {**first, "audit_events": 2}
    assert counts(db_url, other) == other_first


def test_the_numbering_restarts_and_the_agency_works_again(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _ = world
    assert run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")[0] == 0
    with opened(db_url) as s:
        manager, accountant = (
            s.scalars(select(User).where(User.agency_id == target, User.role == role)).one()
            for role in ("manager", "accountant")
        )
        rebind_tenant(s, target)
        sale = sales.create_sale(s, manager, sale_data("Gamma Synth", P1, pb="3000"), now=NOW)
        s.commit()
        assert client_links.sweep(s, target, NOW) == 0
        s.commit()
        client = s.scalars(select(Client).where(Client.agency_id == target)).one()
        assert client.code == "CU2612-0001"
        paid = ca.record_payment(
            s, accountant, client.id, amount="1000", method="cash",
            received_by_user_id=accountant.id, request_key=key(), now=NOW,
        )  # fmt: skip
        s.commit()
        assert paid.row.number == "RG2612-0001"
        written = ci.create_invoice(
            s, accountant, client.id, sale_ids=(sale.sale.id,), request_key=key(), now=NOW
        )
        s.commit()
        assert written.row.number == "FA2612-0001"
        assert written.row.total == Decimal("3000")


def test_the_manager_signs_in_with_the_same_password_and_the_home_page_loads(
    world: tuple[int, int],
    db_url: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _ = world
    factory = make_client(WebDb("sqlite", db_url, db_url), FakeClock(datetime.now(UTC)))
    with opened(db_url) as s:
        phone = s.scalars(
            select(User.phone).where(User.agency_id == target, User.role == "manager")
        ).one()
    before = factory()
    assert login(before, phone, PASSWORD).status_code == 303
    assert before.get("/", follow_redirects=False).status_code == 200
    assert run(db_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")[0] == 0
    # The sessions are gone: the browser that was signed in must sign in again.
    assert before.get("/", follow_redirects=False).status_code in (302, 303)
    after = factory()
    assert login(after, phone, PASSWORD).status_code == 303
    home = after.get("/", follow_redirects=False)
    assert home.status_code == 200
    factory.app.state.engine.dispose()  # type: ignore[attr-defined]


def test_the_web_application_has_no_route_for_it() -> None:
    from app.web.main import create_app

    paths = {getattr(r, "path", "") for r in create_app(Settings()).routes}
    assert not [p for p in paths if "clear" in p and "agency" in p]


# --- Postgres (CI): the owner connection clears, the application role cannot --------------------


def test_postgres_owner_clears_and_the_guards_are_back(
    rls_db: RlsDatabase, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _ = fill(rls_db.owner_url, SLUG, 1, everything=True)
    other, _ = fill(rls_db.owner_url, OTHER, 2, everything=False)
    other_before = counts(rls_db.owner_url, other)
    guards = guard_state(rls_db.owner_url)
    capsys.readouterr()
    code, [plan, done], err = run(
        rls_db.owner_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n"
    )
    assert code == 0, err
    assert plan["total_to_delete"] > 0 and set(done["remaining"].values()) == {0}
    after = counts(rls_db.owner_url, target)
    assert {t: n for t, n in after.items() if t in agency_data.CLEARED_TABLES and n} == {
        "audit_events": 1
    }
    assert counts(rls_db.owner_url, other) == other_before
    assert guard_state(rls_db.owner_url) == guards  # policies and triggers exactly as before


def test_postgres_the_application_role_cannot_clear(
    rls_db: RlsDatabase, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    if rls_db.mode != "app-role":
        pytest.skip("the owner is the application connection in single-role mode")
    target, _ = fill(rls_db.owner_url, SLUG, 1, everything=True)
    before = counts(rls_db.owner_url, target)
    capsys.readouterr()
    code, _docs, err = run(rls_db.app_url, capsys, monkeypatch, "--delete", typed=SLUG + "\n")
    assert code == 1 and "MIGRATION_DATABASE_URL" in err
    assert counts(rls_db.owner_url, target) == before


def guard_state(url: str) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    """Every row-level policy and every user trigger of the schema, with its state."""
    from sqlalchemy import column, table

    policies = table("pg_policies", column("tablename"), column("policyname"))
    triggers = table(
        "pg_trigger", column("tgname"), column("tgenabled"), column("tgisinternal"),
        column("tgrelid"), schema="pg_catalog",
    )  # fmt: skip
    with opened(url) as s:
        found_policies = [
            (str(a), str(b))
            for a, b in s.execute(
                select(policies.c.tablename, policies.c.policyname).order_by(
                    policies.c.tablename, policies.c.policyname
                )
            )
        ]
        found_triggers = [
            (str(a), str(b), str(c))
            for a, b, c in s.execute(
                select(
                    triggers.c.tgrelid,
                    triggers.c.tgname,
                    triggers.c.tgenabled,
                )
                .where(triggers.c.tgisinternal.is_(False))
                .order_by(triggers.c.tgname)
            )
        ]
    return found_policies, found_triggers

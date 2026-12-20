"""Helpers for the row-level security tests: seeded tenants and catalogue queries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import cast

from sqlalchemy import Connection, Table, insert, select, text
from sqlalchemy.orm import Session, make_transient_to_detached

from app.db import make_engine, make_session_factory
from app.models import (
    Agency,
    AgencyAiSettings,
    AgencyDetails,
    AiUsage,
    AuditEvent,
    ChatMessage,
    Client,
    ClientAlias,
    ClientAliasEvent,
    ClientMerge,
    ComparisonFlag,
    ComparisonRun,
    DayAcknowledgement,
    DayEvent,
    FlagDecision,
    Partner,
    PartnerAlias,
    PartnerEntry,
    PartnerEntryDecision,
    PartnerFee,
    PartnerPayment,
    PartnerPeriod,
    ReportDay,
    Sale,
    SaleClient,
    SaleClientEvent,
    SaleTicket,
    SaleVersion,
    StaffSignLink,
    TemporaryPassword,
    Upload,
    User,
    UserSession,
)
from app.parsing.amadeus import parse_report
from app.repository import _next_agency_id, import_report
from app.tenancy import lookup_scope, rebind_tenant
from tests.builders import build_workbook, ticket_row
from tests.conftest import SHA

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)

# The agencies columns every revision has (0001). Later migrations add columns to the model
# (0026: suspended_at, 0027: direct_label); an ORM insert names every mapped column, so it fails
# on a database migrated only to an older revision.
_FIRST_AGENCY_COLUMNS = ("id", "slug", "name", "currency", "created_at")


def create_agency_at_any_revision(
    session: Session, slug: str, name: str, currency: str = "MRU"
) -> int:
    """``app.repository.create_agency`` for the tests that seed a database at an older revision:
    the same steps (Postgres takes the id first and binds the tenant to it, so the row passes
    the row-level security of 0003), but a Core insert of the first columns only. Returns the
    id and leaves the session bound to the new agency, holding the agency, like
    ``create_agency``."""
    agency_id = _next_agency_id(session)
    values: dict[str, object] = {"slug": slug, "name": name, "currency": currency}
    values["created_at"] = datetime.now(UTC)
    if agency_id is not None:
        rebind_tenant(session, agency_id)  # before the INSERT: its WITH CHECK compares the id
        values["id"] = agency_id
    assert set(values) <= set(_FIRST_AGENCY_COLUMNS)
    agencies = cast(Table, Agency.__table__)
    new_id = int(
        session.execute(insert(agencies).values(values).returning(agencies.c.id)).scalar_one()
    )
    session.commit()
    # The agency is put in the session as a loaded object: ``session.get(Agency, id)``
    # (``import_report``) then finds it without a SELECT naming the newer columns.
    known = Agency(
        id=new_id,
        suspended_at=None,
        direct_label=None,
        **{k: v for k, v in values.items() if k != "id"},
    )
    make_transient_to_detached(known)
    session.add(known)
    # The identity map holds clean objects weakly: keep this one alive as long as the session.
    session.info.setdefault("tests_seeded_agencies", []).append(known)
    rebind_tenant(session, new_id)
    return new_id


def agency_exists_at_any_revision(session: Session, slug: str) -> bool:
    """``get_agency_by_slug(...) is not None`` without loading the whole (newer) model."""
    lookup_scope(session, "app.agency_slug", slug)
    return session.scalar(select(Agency.id).where(Agency.slug == slug)) is not None


# Not agency-scoped on purpose: the migration bookkeeping and the shared rate-limit counters.
UNSCOPED_TABLES = frozenset({"alembic_version", "rate_limit_buckets"})


@dataclass(frozen=True)
class Tenant:
    agency_id: int
    slug: str
    phone: str
    token_hash: str
    user_id: int
    partner_id: int = 0
    report_day_id: int = 0
    sale_id: int = 0
    run_id: int = 0  # a comparison run of the seeded day (it also has one flag)
    upload_id: int = 0
    flag_id: int = 0  # the flag of that run (it also has a decision)
    period_id: int = 0  # an open partner period (phase F, ``ledger=True``)
    entry_id: int = 0  # an AJUSTEMENT still waiting for its decision (another one has one)
    client_id: int = 0  # the client kept (phase G1, ``ledger=True``); the seeded sale is its own
    merged_client_id: int = 0  # the client merged into it
    alias_id: int = 0  # a remembered pair of the client kept


def seed_tenant(
    owner_url: str,
    slug: str,
    phone: str,
    token_hash: str,
    doc_base: int,
    *,
    ai: bool = True,
    chat: bool | None = None,
    ledger: bool = False,
) -> Tenant:
    """One agency with a row in every agency-scoped table, written through its own tenant
    (``ai=False`` leaves out the phase D tables, for a database older than migration 0014;
    ``chat=False`` leaves out the chat, older than 0015; it follows ``ai`` by default;
    ``ledger=True`` adds the partner account tables of 0017, the agency details of 0018 and the
    clients of 0021, off
    by default so the tests of the
    older migrations can keep seeding at their own revision)."""
    chat = ai if chat is None else chat
    engine = make_engine(owner_url)
    try:
        with make_session_factory(engine)() as s:
            agency_id = create_agency_at_any_revision(s, slug, slug.upper())
            user = User(agency_id=agency_id, phone=phone, role="manager")
            s.add(user)
            s.commit()
            s.add(StaffSignLink(agency_id=agency_id, user_id=user.id, staff_sign="SV"))
            s.add(
                UserSession(
                    agency_id=agency_id,
                    user_id=user.id,
                    token_hash=token_hash,
                    csrf_token="c" * 43,
                    last_seen_at=NOW,
                    idle_expires_at=NOW + timedelta(hours=12),
                    # Far ahead of the real clock: the purge policy lets a DELETE see expired
                    # sessions of every agency, so an aged seed would turn "1 row of my tenant"
                    # into 2 (failed on 26 Oct 2026, 7 days after NOW + 7 days ran out).
                    absolute_expires_at=NOW + timedelta(days=36500),
                )
            )
            s.add(
                TemporaryPassword(
                    agency_id=agency_id,
                    user_id=user.id,
                    password_hash="x",  # noqa: S106
                    expires_at=NOW + timedelta(minutes=30),
                )
            )
            s.add(AuditEvent(agency_id=agency_id, event_type="seed", details={}))
            if chat:
                s.add(ChatMessage(agency_id=agency_id, user_id=user.id, role="user", text="aide"))
            partner = Partner(agency_id=agency_id, name="BADI", name_key="badi")
            s.add(partner)
            s.commit()
            s.add(
                PartnerFee(
                    agency_id=agency_id,
                    partner_id=partner.id,
                    fee=Decimal("500"),
                    valid_from=date(2026, 1, 1),
                    set_by_user_id=user.id,
                )
            )
            s.add(
                PartnerAlias(
                    agency_id=agency_id,
                    partner_id=partner.id,
                    alias="BADI VOYAGES",
                    alias_key="badi voyages",
                    proposed_by_user_id=user.id,
                )
            )
            s.commit()
            rows = [ticket_row(doc=f"{doc_base + n}") for n in range(2)]
            import_report(s, agency_id, parse_report(build_workbook(rows)), "seed.xlsx", SHA)
            day_id, sale_id = _seed_sale(s, agency_id, user.id, partner.id, doc_base)
            upload_id, run_id, flag_id = _seed_comparison(s, agency_id, user.id, day_id, sale_id)
            if ai:
                _seed_ai(s, agency_id, user.id)
            period_id, entry_id = (
                _seed_ledger(s, agency_id, user.id, partner.id) if ledger else (0, 0)
            )
            clients = _seed_clients(s, agency_id, user.id, sale_id) if ledger else (0, 0, 0)
            return Tenant(
                agency_id, slug, phone, token_hash, user.id, partner.id, day_id, sale_id,
                run_id, upload_id, flag_id, period_id, entry_id, *clients,
            )  # fmt: skip
    finally:
        engine.dispose()


def _seed_sale(
    s: Session, agency_id: int, user_id: int, partner_id: int, doc_base: int
) -> tuple[int, int]:
    """A report day (with its event), and a partner sale with one version and one ticket."""
    day = ReportDay(agency_id=agency_id, day=date(2026, 10, 18), status="open")
    s.add(day)
    s.commit()
    s.add(
        DayEvent(
            agency_id=agency_id,
            report_day_id=day.id,
            to_status="open",
            kind="open",
            actor_user_id=user_id,
        )
    )
    sale = Sale(
        agency_id=agency_id,
        report_day_id=day.id,
        staff_sign="0004SV",
        created_by_user_id=user_id,
        current_version=1,
        status="active",
    )
    s.add(sale)
    s.commit()
    s.add(
        SaleVersion(
            agency_id=agency_id,
            sale_id=sale.id,
            version_no=1,
            report_day_id=day.id,
            staff_sign="0004SV",
            ag_kind="partner",
            partner_id=partner_id,
            ag_label="BADI",
            fee_applied=Decimal("500"),
            pb=Decimal("1500"),
            cost_total=Decimal("1000"),
            payment_method="credit",
            tickets=[],
            source="form",
            actor_user_id=user_id,
        )
    )
    s.add(SaleTicket(agency_id=agency_id, sale_id=sale.id, doc_number=f"{doc_base}", position=1))
    s.commit()
    return day.id, sale.id


def _seed_comparison(
    s: Session, agency_id: int, user_id: int, day_id: int, sale_id: int
) -> tuple[int, int, int]:
    """A comparison run of the seeded day on the seeded upload, with one flag, one decision on it
    and one acknowledgement."""
    upload_id = s.scalars(select(Upload.id).where(Upload.agency_id == agency_id)).first()
    assert upload_id is not None
    run = ComparisonRun(
        agency_id=agency_id,
        report_day_id=day_id,
        upload_id=upload_id,
        started_by_user_id=user_id,
        matched_count=0,
        flag_count=1,
        blocking_count=1,
        cancelled_count=0,
        move_count=0,
        partner_missing_count=0,
    )
    s.add(run)
    s.commit()
    flag = ComparisonFlag(
        agency_id=agency_id,
        report_day_id=day_id,
        run_id=run.id,
        doc_number="3999999999",
        fingerprint="f" * 16,
        kind="not_sent",
        sale_id=sale_id,
        responsible_sign="0004SV",
    )
    s.add(flag)
    s.commit()
    s.add(
        FlagDecision(
            agency_id=agency_id,
            flag_id=flag.id,
            stage="agent",
            choice="acknowledged",
            actor_user_id=user_id,
        )
    )
    s.add(
        DayAcknowledgement(
            agency_id=agency_id,
            report_day_id=day_id,
            kind="partner_list",
            run_id=run.id,
            digest="d" * 16,
            actor_user_id=user_id,
        )
    )
    s.commit()
    return upload_id, run.id, flag.id


def _seed_ai(s: Session, agency_id: int, user_id: int) -> None:
    """One usage row and the AI settings of the agency (phase D)."""
    s.add(
        AiUsage(
            agency_id=agency_id,
            user_id=user_id,
            purpose="screenshot",
            model="claude-haiku-5-5",
            input_tokens=650,
            output_tokens=400,
            cost_micro_usd=795,
            outcome="ok",
        )
    )
    s.add(AgencyAiSettings(agency_id=agency_id, enabled=True, monthly_budget_micro_usd=5_000_000))
    s.commit()


def _seed_ledger(s: Session, agency_id: int, user_id: int, partner_id: int) -> tuple[int, int]:
    """Phase F: an open period of the partner, an approved AJUSTEMENT, a pending one (its id is
    returned) and a payment."""
    period = PartnerPeriod(
        agency_id=agency_id,
        partner_id=partner_id,
        start_date=date(2026, 10, 16),
        end_date=date(2026, 10, 31),
        status="open",
    )
    line = PartnerEntry(
        agency_id=agency_id,
        partner_id=partner_id,
        entry_date=date(2026, 10, 18),
        kind="AJUSTEMENT",
        amount=Decimal("250.00"),
        reason="geste commercial",
        source="manual",
        created_by_user_id=user_id,
    )
    pending = PartnerEntry(
        agency_id=agency_id,
        partner_id=partner_id,
        entry_date=date(2026, 10, 19),
        kind="AJUSTEMENT",
        amount=Decimal("-100.00"),
        reason="en attente du gérant",
        source="manual",
        created_by_user_id=user_id,
    )
    s.add_all([period, line, pending])
    s.commit()
    s.add(
        PartnerEntryDecision(
            agency_id=agency_id,
            entry_id=line.id,
            entry_kind="AJUSTEMENT",
            entry_source="manual",
            decision="approve",
            decided_by_user_id=user_id,
        )
    )
    s.add(
        PartnerPayment(
            agency_id=agency_id,
            partner_id=partner_id,
            paid_on=date(2026, 10, 20),
            amount=Decimal("20000.00"),
            method="cash",
            received_by_user_id=user_id,
            recorded_by_user_id=user_id,
        )
    )
    # Phase F3 (migration 0018): the agency's details printed on the statements.
    s.add(
        AgencyDetails(
            agency_id=agency_id,
            name_fr="Agence Test",
            nif="00000000",
            updated_by_user_id=user_id,
        )
    )
    s.commit()
    return period.id, pending.id


def _seed_clients(s: Session, agency_id: int, user_id: int, sale_id: int) -> tuple[int, int, int]:
    """Phase G1: a client holding the seeded sale, another one merged into it, and a remembered
    pair (with its history row)."""
    kept, merged = (
        Client(agency_id=agency_id, seq=n, code=f"CU2610-{n:04d}", name=name, name_key=name.lower())
        for n, name in ((1, "Client Un"), (2, "Client Deux"))
    )
    s.add_all([kept, merged])
    s.commit()
    merged.merged_into_id = kept.id
    s.add(
        ClientMerge(
            agency_id=agency_id,
            merged_client_id=merged.id,
            kept_client_id=kept.id,
            merged_by_user_id=user_id,
        )
    )
    s.add(
        SaleClient(
            agency_id=agency_id, sale_id=sale_id, client_id=kept.id, status="linked", sale_version=1
        )
    )
    alias = ClientAlias(
        agency_id=agency_id, client_id=kept.id, name="Client Un Bis", name_key="client un bis",
        phone="+22230009999", confirmed_by_user_id=user_id,
    )  # fmt: skip
    s.add(alias)
    s.flush()
    s.add(
        ClientAliasEvent(
            agency_id=agency_id, alias_id=alias.id, client_id=kept.id, action="remembered",
            by_user_id=user_id,
        )
    )  # fmt: skip
    s.add(
        SaleClientEvent(
            agency_id=agency_id, sale_id=sale_id, sale_version=1, status="linked",
            client_id=kept.id, reason="first",
        )
    )  # fmt: skip
    s.commit()
    return kept.id, merged.id, alias.id


def insert_unscoped_audit_event(session: Session, event_type: str = "login_failed") -> None:
    """An audit row with no agency (a failed login for an unknown phone)."""
    session.add(AuditEvent(event_type=event_type, details={}))
    session.flush()


def tables_missing_rls(conn: Connection) -> list[str]:
    """Tables that hold tenant data (an ``agency_id`` column, or ``agencies``) without a
    forced row-level security policy; plus any other table nobody declared unscoped."""
    rows = conn.execute(
        text(
            """
            SELECT c.relname,
                   c.relrowsecurity AND c.relforcerowsecurity AS forced,
                   (SELECT count(*) FROM pg_policies p
                     WHERE p.schemaname = n.nspname AND p.tablename = c.relname) AS policies
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
            """
        )
    ).all()
    problems = []
    for name, forced, policies in rows:
        if name in UNSCOPED_TABLES:
            continue
        if not forced or policies < 1:
            problems.append(name)
    return sorted(problems)

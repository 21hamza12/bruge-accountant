"""A small agency for the client tests (phase G1): a manager, an accountant, two agents, a partner,
and one-line helpers to write sales through the real service. Every name is invented."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import client_links, partners, sales
from app.models import Client, SaleClient, StaffSignLink, User
from app.repository import create_agency
from app.sales import SaleInput, TicketInput
from app.tenancy import rebind_tenant

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
TODAY = NOW.date()
P1, P2, P3 = "+22230000001", "+22230000002", "+22230000003"
REASON = "corrigé pour le test"
_DOCS = count(3940000001)


def sale_data(name: str | None, phone: str | None = None, **kw: Any) -> SaleInput:
    fields: dict[str, Any] = {
        "ag_kind": "direct",
        "pb": "24000",
        "clt": name,
        "ap": phone,
        "payment_method": "credit",
        "staff_sign": "0004SV",
        "tickets": (
            TicketInput(
                doc_number=str(next(_DOCS)), airline="199", total_doc="21368",
                pax_name="SYNTH01/PAX", pax_type="ADT", rloc="ABC123", trnc="TKTT",
            ),
        ),
    }  # fmt: skip
    fields.update(kw)
    return SaleInput(**fields)


class Office:
    def __init__(
        self, db: Session, slug: str = "agence-g", tail: int = 1, *, apart: bool = False
    ) -> None:
        """``apart``: each edit is saved one day after the one before (G2: only the price that
        stood at the end of a day counts for the till); else every edit is saved at ``NOW``."""
        self.db = db
        self.apart = apart
        self.edits = 0
        self.agency_id = create_agency(db, slug, slug.upper()).id
        rebind_tenant(db, self.agency_id)
        self.manager, self.accountant, self.staff = (
            User(agency_id=self.agency_id, phone=f"+2221238{tail}{n:03d}", role=role)
            for n, role in enumerate(("manager", "accountant", "staff"))
        )
        db.add_all([self.manager, self.accountant, self.staff])
        db.commit()
        db.add(StaffSignLink(agency_id=self.agency_id, user_id=self.staff.id, staff_sign="0004SV"))
        self.partner = partners.create_partner(db, self.manager, "Partenaire Test", now=NOW)
        partners.set_fee(db, self.partner, Decimal("300"), date(2026, 1, 1), self.manager, now=NOW)
        db.commit()

    def partner_data(self) -> SaleInput:
        return sale_data(None, ag_kind="partner", partner_id=self.partner.id, pb=None)

    def save(self, data: SaleInput) -> int:
        """A sale saved as the app saved it before phase G: nothing looks for its client."""
        sale = sales.create_sale(self.db, self.manager, data, now=NOW)
        self.db.commit()
        return sale.sale.id

    def sell(self, name: str | None, phone: str | None = None, **kw: Any) -> int:
        return self.save(sale_data(name, phone, **kw))

    def edit(self, sale_id: int, data: SaleInput, *, same_day: bool = False) -> None:
        """Edit as the manager; ``same_day``: on the day of the edit before (with ``apart``)."""
        if self.apart and not same_day:
            self.edits += 1
        moment = NOW + timedelta(days=self.edits)
        sales.edit_sale(self.db, self.manager, sale_id, data, REASON, now=moment)
        self.db.commit()

    def sweep(self) -> int:
        return client_links.sweep(self.db, self.agency_id, NOW)

    def swept(self, name: str | None, phone: str | None = None, **kw: Any) -> int:
        sale_id = self.sell(name, phone, **kw)
        assert self.sweep() == 0
        return sale_id

    def found(self, name: str | None, phone: str | None = None, **kw: Any) -> Client:
        """Sell, sweep, and return the client found or created."""
        client = self.client_of(self.swept(name, phone, **kw))
        assert client is not None
        return client

    def link(self, sale_id: int) -> SaleClient:
        return self.db.scalars(
            select(SaleClient)
            .where(SaleClient.agency_id == self.agency_id, SaleClient.sale_id == sale_id)
            .execution_options(populate_existing=True)
        ).one()

    def client(self, client_id: int) -> Client:
        return next(c for c in self.clients() if c.id == client_id)

    def client_of(self, sale_id: int) -> Client | None:
        """The active client the sale belongs to."""
        link = self.link(sale_id)
        if link.client_id is None:
            return None
        client = self.client(link.client_id)
        return client if client.merged_into_id is None else self.client(client.merged_into_id)

    def clients(self) -> list[Client]:
        return list(
            self.db.scalars(
                select(Client)
                .where(Client.agency_id == self.agency_id)
                .order_by(Client.seq)
                .execution_options(populate_existing=True)
            )
        )

"""Partner accounts: reading what the database holds for one partner (phase F).

F1 has one read: ``partner_sale_lines`` (``partner_sale_lines_many`` for several partners in
one query), the ticket lines of one partner over a date range, which
``app.partner_ledger.compute_period`` sums. A line is the CURRENT version of an ACTIVE sale whose
current version names this partner (``ag_kind = 'partner'``), filed under a report day inside the
range, both ends included (owner's answer 2: a sale belongs to the period of the day it is filed
under, the ticket's issue day since PR #38). A voided sale, a direct sale and another partner's sale
are left out; an edited sale counts with its latest content, and a sale moved to another day or
partner follows it.

G0 adds ``report_seq_numbers``: the SEQ NO of the Amadeus report line of each ticket of those
sales, for the partner's Excel sheet.

Every query filters on the agency explicitly, on top of row-level security (SQLite has none, and a
forgotten filter must not become an IDOR there either): a partner id of another agency finds
nothing. ORM only; nothing here writes.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session, aliased

from app.comparison import NEVER_MOVES, normalise_doc
from app.models import (
    AG_PARTNER,
    SALE_ACTIVE,
    AmadeusLine,
    ReportDay,
    Sale,
    SaleVersion,
    Upload,
)
from app.sales_rules import TicketLine, lines_from_json

BAD_RANGE = "the date range is reversed: start must be on or before end"


@dataclass(frozen=True)
class PartnerSaleLine:
    """One partner sale as it stands now: its tickets (numbers and costs), the fee applied per
    ticket, its P.B (Σ cost + fee × tickets, decision 22) and the agent sign it is under."""

    sale_id: int
    version_no: int
    day: date
    tickets: tuple[TicketLine, ...]
    fee: Decimal
    cost_total: Decimal
    pb: Decimal
    staff_sign: str


def partner_sale_lines(
    db: Session, agency_id: int, partner_id: int, start: date, end: date
) -> list[PartnerSaleLine]:
    """The lines of ``partner_id`` (of ``agency_id``) filed from ``start`` to ``end`` included,
    by day then sale id. One query; uses ``ix_sale_versions_agency_partner``."""
    return partner_sale_lines_many(db, agency_id, [partner_id], start, end).get(partner_id, [])


def partner_sale_lines_many(
    db: Session, agency_id: int, partner_ids: Collection[int], start: date, end: date
) -> dict[int, list[PartnerSaleLine]]:
    """``partner_sale_lines`` for several partners of one agency in ONE query (the list of every
    partner account): partner id to its lines, by day then sale id. A partner without a line is
    absent from the result."""
    if start > end:
        raise ValueError(BAD_RANGE)
    lines: dict[int, list[PartnerSaleLine]] = {}
    if not partner_ids:
        return lines
    query = (
        select(Sale.id, Sale.staff_sign, SaleVersion, ReportDay.day)
        .join(
            SaleVersion,
            and_(
                SaleVersion.agency_id == Sale.agency_id,
                SaleVersion.sale_id == Sale.id,
                SaleVersion.version_no == Sale.current_version,
            ),
        )
        .join(
            ReportDay,
            and_(ReportDay.agency_id == Sale.agency_id, ReportDay.id == Sale.report_day_id),
        )
        .where(
            Sale.agency_id == agency_id,
            SaleVersion.agency_id == agency_id,
            Sale.status == SALE_ACTIVE,
            SaleVersion.voided.is_(False),
            SaleVersion.ag_kind == AG_PARTNER,
            SaleVersion.partner_id.in_(sorted(set(partner_ids))),
            ReportDay.day >= start,
            ReportDay.day <= end,
        )
        .order_by(ReportDay.day, Sale.id)
    )
    for sale_id, staff_sign, version, day in db.execute(query):
        if version.fee_applied is None:  # the CHECK partner_sale_has_fee makes this impossible
            raise RuntimeError(f"partner sale {sale_id} has no fee")
        if version.partner_id is None:  # pragma: no cover - the WHERE above
            continue
        lines.setdefault(version.partner_id, []).append(
            PartnerSaleLine(
                sale_id=sale_id,
                version_no=version.version_no,
                day=day,
                tickets=lines_from_json(version.tickets),
                fee=version.fee_applied,
                cost_total=version.cost_total,
                pb=version.pb,
                staff_sign=staff_sign,
            )
        )
    return lines


def report_seq_numbers(
    db: Session, agency_id: int, sale_lines: Iterable[PartnerSaleLine]
) -> dict[tuple[date, str], str]:
    """The SEQ NO of each ticket of ``sale_lines`` in the Amadeus report: ``(the sale's day, the
    ticket number as normalise_doc gives it)`` to the number as the report writes it.

    The report is the latest one uploaded for the sale's day, the one the day is compared with.
    A ticket it does not hold (partner tickets are often issued by another office) is absent
    from the result, and so is one it only holds as a refund or a cancellation: that number is
    not the sale's. One query whatever the number of days; a report sent again byte for byte
    stores no second set of lines, so the lines are found by the file's hash
    (``repository.lines_upload_for``)."""
    wanted = {
        (line.day, doc)
        for line in sale_lines
        for t in line.tickets
        if (doc := normalise_doc(t.doc_number, t.airline))
    }
    found: dict[tuple[date, str], str] = {}
    if not wanted:
        return found
    latest = aliased(Upload)
    newest = (
        select(func.max(Upload.id))
        .where(
            Upload.agency_id == agency_id,
            Upload.report_date.in_(sorted({day for day, _ in wanted})),
        )
        .group_by(Upload.report_date)
    )
    query = (
        select(
            latest.report_date,
            AmadeusLine.seq_no,
            AmadeusLine.doc_number,
            AmadeusLine.airline,
            AmadeusLine.trnc,
        )
        .join(
            Upload,
            and_(Upload.agency_id == AmadeusLine.agency_id, Upload.id == AmadeusLine.upload_id),
        )
        .join(
            latest,
            and_(
                latest.agency_id == Upload.agency_id,
                latest.sha256 == Upload.sha256,
                latest.report_date == Upload.report_date,
            ),
        )
        .where(AmadeusLine.agency_id == agency_id, latest.id.in_(newest))
        .order_by(AmadeusLine.upload_id, AmadeusLine.seq_order)
    )
    for day, seq_no, doc_number, airline, trnc in db.execute(query):
        key = (day, normalise_doc(doc_number, airline))
        if key in wanted and trnc.strip().upper() not in NEVER_MOVES:
            found.setdefault(key, seq_no)
    return found


def seq_of(seq_numbers: dict[tuple[date, str], str], day: date, ticket: TicketLine) -> str:
    """The SEQ NO of one ticket of a sale of ``day``, "" when the report has none."""
    return seq_numbers.get((day, normalise_doc(ticket.doc_number, ticket.airline)), "")


def sale_doc_numbers(
    db: Session, agency_id: int, sale_ids: Iterable[int]
) -> dict[int, tuple[str, ...]]:
    """The ticket numbers of each sale of ``sale_ids``, from its latest version that has tickets
    (a voided version may hold none): what a correction line names instead of the sale's internal
    id on the partner's sheet. One query; a sale of another agency, or without any ticket, is
    absent."""
    ids = sorted(set(sale_ids))
    found: dict[int, tuple[str, ...]] = {}
    if not ids:
        return found
    query = (
        select(SaleVersion.sale_id, SaleVersion.tickets)
        .where(SaleVersion.agency_id == agency_id, SaleVersion.sale_id.in_(ids))
        .order_by(SaleVersion.sale_id, SaleVersion.version_no.desc())
    )
    for sale_id, tickets in db.execute(query):
        if sale_id in found:
            continue
        docs = tuple(t.doc_number for t in lines_from_json(tickets) if t.doc_number)
        if docs:
            found[sale_id] = docs
    return found

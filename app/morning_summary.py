"""« Résumé du matin » on the home page (phase H, slice H3): yesterday's figures, late payments,
days not closed and flags waiting. docs/design/18-reports-plan.md §1 and « H3 as built ».

* **Yesterday** is the calendar day before the application clock's day (the clock the app already
  uses for days, UTC = Nouakchott time); on a Monday it is the Sunday. It is compared with the day
  before it.
* **The manager** gets yesterday's figures from « Bilan des ventes » (``sales_report.build_report``
  over that one day with ``totals_only``, and its own comparison rows): sales, tickets, refunds,
  P.B, cost, profit, margin, « provisoire » by the report's own rule. Nothing is recomputed here.
  The sales to correct of yesterday (left out of the figures) and the refunds without an amount
  are said apart, as the report says them: a day whose only sale is to correct is not « no sale ».
* **The accountant** gets the counts of sales and the « P.B total » of the two days, as the list
  of days shows them to her (the active sales the day list counts, their P.B summed; she may see
  totals, ``permissions.can_see_totals``, never the profit, decisions 24 and 26). No cost, no
  profit, no margin: no cost is even summed for her.
* **Both** get the client invoices overdue and the partners late (the alerts the home page already
  read, ``client_alerts`` and ``partner_alerts``: no statement more), the days not closed (count and
  oldest) and the flags waiting (open or answered), in one statement of counts.
* **Agents** get nothing (None): what they may see is already on their home page.
* **« Aujourd'hui »** (``TodayFigures``, above the summary): the sales filed under today as the
  day page counts them (``sales.day_totals``), the page it links to. The manager gets sales,
  tickets, P.B total, cost, profit and margin (one statement more); the accountant the counts and
  the P.B total, read in the statement of her yesterday's sales (no statement more, no cost).

A fixed number of statements whatever the data: the manager adds the report's totals (five at
most), one of counts and today's sales; the accountant adds two; an agent none. When a statement
fails the home page opens without the block, as for the client alerts: rolled back, the tenant
binding put back, logged by the error's type and the agency's id only.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from sqlalchemy import ScalarSelect, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import flags, permissions, sales, sales_report
from app.client_alerts import ClientAlerts
from app.formatting import money_fr
from app.models import (
    DAY_CLOSED,
    SALE_VOIDED,
    ReportDay,
    User,
)
from app.partner_alerts import PartnerAlerts
from app.partner_ledger import ZERO
from app.sales_report import CUSTOM, CompareRow, Period, ReportError, percent_fr
from app.tenancy import bound_tenant, restore_binding

log = logging.getLogger(__name__)

SALES_LABEL: Final = "Ventes"
PB_TOTAL_LABEL: Final = "P.B total"  # the accountant's word for it on the list of days


@dataclass(frozen=True)
class Waiting:
    """What waits, for manager and accountant alike. ``None`` for a part whose alerts could not be
    read (the home page then shows nothing of it)."""

    client_overdue: int | None
    client_overdue_amount: Decimal
    partner_overdue: int | None
    partner_overdue_amount: Decimal  # the oldest period still owed of each late partner
    open_days: int
    oldest_open: date | None
    flags_waiting: int


@dataclass(frozen=True)
class TodayFigures:
    """« Aujourd'hui »: the sales filed under today, as the day page counts them (the active
    sales, ``sales.day_totals``). ``cost``, ``profit`` and ``margin`` are the manager's only
    (``permissions.can_see_profit``): None for the accountant, whose cost is never even summed."""

    day: date
    sales: int
    tickets: int
    pb: Decimal
    cost: Decimal | None = None
    profit: Decimal | None = None
    margin: str | None = None  # « 30,2 % », or « — » when the P.B total is zero

    @property
    def link(self) -> str:
        return f"/days/{self.day.isoformat()}"


@dataclass(frozen=True)
class MorningSummary:
    yesterday: date
    day_before: date
    with_profit: bool  # the manager's figures (cost, profit, margin); never for the accountant
    has_sales: bool  # a sale or a refund counted yesterday
    provisional: bool  # yesterday is not closed
    previous_provisional: bool  # the day before is not closed
    rows: tuple[CompareRow, ...]  # yesterday next to the day before
    waiting: Waiting
    to_correct: int = 0  # the manager's: yesterday's sales to correct, out of the figures
    refunds_without_amount: int = 0  # the manager's: yesterday's RFND lines with no amount
    today: TodayFigures | None = None  # « Aujourd'hui », shown above the summary

    @property
    def figures_link(self) -> str:
        if self.with_profit:
            day = self.yesterday.isoformat()
            return f"/sales-report?period={CUSTOM}&start={day}&end={day}"
        return f"/days/{self.yesterday.isoformat()}"


def yesterday_of(today: date) -> date:
    """The calendar day before ``today``: no business days are guessed (a Monday gives Sunday)."""
    return today - timedelta(days=1)


def _row(label: str, now: Decimal, before: Decimal, *, count: bool = False) -> CompareRow:
    diff = now - before
    sign = "+" if diff > 0 else ""
    # As « Bilan des ventes »: a change from zero or from a loss has no meaningful percentage.
    percent = (diff / before).quantize(Decimal("0.001"), ROUND_HALF_UP) if before > 0 else None

    def shown(value: Decimal) -> str:
        return str(int(value)) if count else money_fr(value)

    return CompareRow(
        label, shown(now), shown(before), sign + shown(diff), percent_fr(percent, signed=True)
    )


def _manager_today(db: Session, actor: User, today: date) -> TodayFigures:
    """The day page's totals of today (``sales.day_totals``, with the profit): one statement."""
    totals = sales.day_totals(sales.sales_for_days_for(db, actor, [today]), with_profit=True)
    pb, cost = totals.revenue or ZERO, totals.cost or ZERO
    profit = totals.profit if totals.profit is not None else pb - cost
    ratio = (profit / pb).quantize(Decimal("0.001"), ROUND_HALF_UP) if pb else None
    return TodayFigures(today, totals.sales, totals.tickets, pb, cost, profit, percent_fr(ratio))


def _accountant_rows(
    db: Session, actor: User, today: date, yesterday: date, before: date
) -> tuple[tuple[CompareRow, ...], bool, TodayFigures]:
    """Counts of sales and P.B totals as the list of days gives them (``sales.day_totals``: the
    sales not voided, their P.B added up), the cost never summed, so no profit either. Today's
    come in the same statement as yesterday's and the day before's."""
    views = sales.sales_for_days_for(db, actor, [today, yesterday, before])

    def count_and_pb(day: date) -> tuple[int, Decimal]:
        of_day = [v for v in views if v.day == day and v.status != SALE_VOIDED]
        return len(of_day), sum((v.pb for v in of_day), ZERO)

    (now, now_pb), (then, then_pb) = count_and_pb(yesterday), count_and_pb(before)
    rows = (
        _row(SALES_LABEL, Decimal(now), Decimal(then), count=True),
        _row(PB_TOTAL_LABEL, now_pb, then_pb),
    )
    of_today = [v for v in views if v.day == today and v.status != SALE_VOIDED]
    tickets = sum(len(v.tickets) for v in of_today)
    count, pb = count_and_pb(today)
    return rows, now > 0, TodayFigures(today, count, tickets, pb)


def _counts(
    db: Session, agency_id: int, today: date, yesterday: date, before: date
) -> tuple[int, date | None, int, str | None, str | None]:
    """One statement: days not closed before today (count, oldest), flags open or answered, and
    the status of yesterday and of the day before."""
    still_open = (
        ReportDay.agency_id == agency_id,
        ReportDay.status != DAY_CLOSED,
        ReportDay.day < today,
    )

    def status_of(day: date) -> ScalarSelect[str]:
        return (
            select(ReportDay.status)
            .where(ReportDay.agency_id == agency_id, ReportDay.day == day)
            .scalar_subquery()
        )

    row = db.execute(
        select(
            select(func.count(ReportDay.id)).where(*still_open).scalar_subquery(),
            select(func.min(ReportDay.day)).where(*still_open).scalar_subquery(),
            flags.waiting_query(agency_id),
            status_of(yesterday),
            status_of(before),
        )
    ).one()
    return int(row[0] or 0), row[1], int(row[2] or 0), row[3], row[4]


def _recover(db: Session, previous: int | None) -> None:
    """As ``client_alerts``: the binding put back first, then the failed transaction rolled back."""
    restore_binding(db, previous)
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - must not replace the error being handled
        log.warning("rollback failed after the morning summary failed")


def _build(
    db: Session,
    actor: User,
    today: date,
    partner: PartnerAlerts | None,
    client: ClientAlerts | None,
) -> MorningSummary:
    yesterday = yesterday_of(today)
    before = yesterday_of(yesterday)
    open_days, oldest, flags_waiting, status_now, status_before = _counts(
        db, actor.agency_id, today, yesterday, before
    )
    with_profit = permissions.can_see_sales_report(actor) and permissions.can_see_profit(actor)
    to_correct = without_amount = 0
    if with_profit:
        report = sales_report.build_report(
            db, actor, Period(CUSTOM, yesterday, yesterday), today=today, totals_only=True
        )
        rows = tuple(sales_report.compare_rows(report))
        has_sales = report.has_figures
        provisional, previous_provisional = report.provisional, report.previous_provisional
        to_correct = len(report.to_correct) - report.previous_to_correct  # yesterday's only
        without_amount = report.refunds_without_amount
        today_figures = _manager_today(db, actor, today)
    else:
        rows, has_sales, today_figures = _accountant_rows(db, actor, today, yesterday, before)
        # The report's rule for a past day: written to (it has a day) and not closed.
        provisional = status_now is not None and status_now != DAY_CLOSED
        previous_provisional = status_before is not None and status_before != DAY_CLOSED
    late = partner.overdue if partner is not None else ()
    waiting = Waiting(
        client_overdue=client.overdue if client is not None else None,
        client_overdue_amount=client.overdue_amount if client is not None else ZERO,
        partner_overdue=len(late) if partner is not None else None,
        partner_overdue_amount=sum((a.amount for a in late), ZERO),
        open_days=open_days,
        oldest_open=oldest,
        flags_waiting=flags_waiting,
    )
    return MorningSummary(
        yesterday=yesterday,
        day_before=before,
        with_profit=with_profit,
        has_sales=has_sales,
        provisional=provisional,
        previous_provisional=previous_provisional,
        rows=rows,
        waiting=waiting,
        to_correct=to_correct,
        refunds_without_amount=without_amount,
        today=today_figures,
    )


def morning_summary(
    db: Session,
    actor: User,
    today: date,
    *,
    partner: PartnerAlerts | None = None,
    client: ClientAlerts | None = None,
) -> MorningSummary | None:
    """The block for the actor; None for an agent (nothing new for them) or an unknown role, and
    when a statement fails (the home page must still open; logged by type and agency only)."""
    if not permissions.can_see_totals(actor) or not actor.is_active:
        return None
    agency_id = actor.agency_id  # read now: a rollback below expires the actor
    previous = bound_tenant(db)
    try:
        return _build(db, actor, today, partner, client)
    except (ValueError, ReportError, DBAPIError) as exc:
        if isinstance(exc, DBAPIError):
            _recover(db, previous)
        log.error(  # noqa: TRY400 - the traceback, or the statement, could carry a name
            "morning summary failed", extra={"error": type(exc).__name__, "agency_id": agency_id}
        )
        return None


__all__ = ["MorningSummary", "TodayFigures", "Waiting", "morning_summary", "yesterday_of"]

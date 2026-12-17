"""« Bilan des ventes » (phase H, slice H1): the sales of a period, for the manager only.

docs/design/18-reports-plan.md section 2 holds the rules of the figures; decisions 13, 21 to 27,
29 to 31. Read-only, ``Decimal`` from end to end.

* **Source**: the current version of every active sale, on the day it is filed under now
  (``sales.report_day_id``, so a moved sale counts on its new day only). A voided sale counts for
  nothing, and neither does a ticket set aside as « Pas une vente » (it is in no sale).
* **A cancelled ticket** (``CANX``) inside an active sale counts for nothing: not in the tickets,
  not in the cost. A partner sale also loses that ticket's own price (its cost plus the fee: P.B of
  a partner sale is exactly that sum). A **direct** sale has one typed price for all its tickets and
  the application cannot know what was given back: it is left out of every figure and listed in
  « Ventes à corriger » until its price is corrected (decision 31;
  ``direct_sale_with_cancelled_ticket``, the one place of that rule). A sale with no other ticket
  is not counted.
* **Revenue** = P.B, **cost** = TOTAL DOC. The **commission** is ``COMM`` of the Amadeus report for
  the tickets of these sales; **profit** = revenue - cost + commission (decision 13) and **margin**
  = profit / revenue, None when the revenue is zero.
* **A commission is counted once**: of each report date only the newest upload is read (through the
  upload that holds its lines, see ``repository.lines_upload_for``), cancellation and refund lines
  are ignored, and a ticket number keeps one line, the newest.
* **Refunds** (decision 30): every ``RFND`` line of the reports lowers the revenue AND the cost by
  its Amadeus amount (what the airline gives back, not what the client got): the profit does not
  move. It counts on the day of the report that lists it, once per ticket (the newest upload
  wins), whether or not the ticket is in a sale; not when the refund was entered as a sale of its
  own (that sale counts it). Its line: the sign and the airline of the report line, and the side
  (partner or direct) of the sale that holds the ticket, else « Vente d'origine inconnue ».
* **Breakdowns**: every sale and every refund goes, whole, on exactly one line of each, so each
  adds up to the total. Tickets of several airlines in one sale go on « Plusieurs compagnies ».
* **The period before** has the same length and ends the day before; a whole calendar month is
  compared with the calendar month before it.

A fixed number of statements (seven at most) whatever the number of sales, partners or days, and no
client name or phone among the columns read.
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import Session, aliased

from app import days, permissions, repository
from app.airlines import airline_name
from app.comparison import NEVER_MOVES, TRNC_CANX, TRNC_RFND, normalise_doc
from app.dashboard import CHART_MAX_HEIGHT, CHART_MIN_HEIGHT
from app.errors import UserError
from app.formatting import NARROW_NBSP, NOT_AVAILABLE, date_fr, day_month_fr, money_fr
from app.models import (
    AG_PARTNER,
    DAY_CLOSED,
    SALE_ACTIVE,
    AmadeusLine,
    Partner,
    ReportDay,
    Sale,
    SaleTicket,
    SaleVersion,
    Upload,
    User,
)
from app.sales_rules import TicketLine, lines_from_json

ZERO: Final = Decimal("0.00")
MAX_PERIOD_DAYS: Final = 366
CHART_MAX_DAYS: Final = 31  # beyond that the bars say nothing the table does not
# A ticket sold late in the evening may only appear in a later report than its sale's day.
LATE_REPORT: Final = timedelta(days=31)
# The reports read for the commission start this long before the period before; a ticket issued
# earlier is looked for in the reports of its own issue date and the day after only, so an old (or
# mistyped) issue date never makes the read grow.
EARLY_REPORT: Final = timedelta(days=31)

TODAY, WEEK, MONTH, LAST_MONTH, CUSTOM = "today", "week", "month", "last_month", "custom"
PRESETS: Final = (
    (TODAY, "Aujourd'hui"),
    (WEEK, "Cette semaine"),
    (MONTH, "Ce mois"),
    (LAST_MONTH, "Mois dernier"),
)

SEVERAL_AIRLINES: Final = "Plusieurs compagnies"
UNASSIGNED: Final = "Non attribué"
DIRECT_LABEL: Final = "Ventes directes"
PARTNER_LABEL: Final = "Ventes partenaires"
UNKNOWN_ORIGIN_LABEL: Final = "Vente d'origine inconnue"
UNKNOWN_PARTNER: Final = "Partenaire inconnu"
DIRECT, UNKNOWN = "direct", "unknown"  # the side of a refund whose ticket is in no partner sale

# A direct sale holding a cancelled ticket (decision 31, owner 17 Dec 2026: the agency gives the
# client the money back): its P.B covers every ticket and nobody knows what was given back, so it is
# left out of every figure, under « Ventes à corriger », until the agent enters the right price.
# The one place of that rule: True would count its P.B whole instead (still listed, to check).
KEEP_DIRECT_PRICE_WITH_CANCELLED: Final = False

NO_PERMISSION = "Seul le gérant voit le bilan des ventes."
BAD_PERIOD = "Période invalide."
DATES_REQUIRED = "Choisissez une date de début et une date de fin."
END_BEFORE_START = "La date de fin est avant la date de début."
TOO_LONG = f"Choisissez une période de {MAX_PERIOD_DAYS} jours au plus."


class ReportError(UserError):
    """A period that cannot be shown; ``str(error)`` is French."""


class ReportForbidden(ReportError):
    """The actor may not read the report (a 403)."""


# --- the period -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Period:
    kind: str
    start: date
    end: date  # included

    @property
    def is_calendar_month(self) -> bool:
        return (self.start, self.end) == _month_of(self.start)

    def previous(self) -> Period:
        """The period this one is compared with; it always ends the day before this one starts."""
        before = self.start - timedelta(days=1)
        if self.is_calendar_month:
            return Period(CUSTOM, before.replace(day=1), before)
        return Period(CUSTOM, before - (self.end - self.start), before)


def _month_of(day: date) -> tuple[date, date]:
    last = calendar.monthrange(day.year, day.month)[1]
    return day.replace(day=1), day.replace(day=last)


def make_period(
    kind: str, today: date, start: date | None = None, end: date | None = None
) -> Period:
    """The period asked for. A week runs from Monday to Sunday and « ce mois » is the whole calendar
    month, even when they are not over. Chosen dates are neither in the future nor too old, and
    cover ``MAX_PERIOD_DAYS`` days at most. A named period given with its dates (the download link
    of a page) keeps those dates, so the file holds the days the page showed even after midnight.
    ``ReportError`` otherwise."""
    if kind in _NAMED and start is not None and end is not None:
        return _shown(kind, today, start, end)
    if kind == TODAY:
        return Period(kind, today, today)
    if kind == WEEK:
        monday = today - timedelta(days=today.weekday())
        return Period(kind, monday, monday + timedelta(days=6))
    if kind == MONTH:
        return Period(kind, *_month_of(today))
    if kind == LAST_MONTH:
        return Period(kind, *_month_of(today.replace(day=1) - timedelta(days=1)))
    if kind != CUSTOM:
        raise ReportError(BAD_PERIOD)
    if start is None or end is None:
        raise ReportError(DATES_REQUIRED)
    if end < start:
        raise ReportError(END_BEFORE_START)
    try:
        days.check_day(start, today)
        days.check_day(end, today)
    except days.DayError as exc:
        raise ReportError(str(exc)) from None
    if (end - start).days >= MAX_PERIOD_DAYS:
        raise ReportError(TOO_LONG)
    return Period(kind, start, end)


_NAMED: Final = frozenset({TODAY, WEEK, MONTH, LAST_MONTH})


def _shown(kind: str, today: date, start: date, end: date) -> Period:
    """A named period with the dates a page showed: they must have its shape and not start in the
    future."""
    shapes = {
        TODAY: start == end,
        WEEK: start.weekday() == 0 and end == start + timedelta(days=6),
        MONTH: (start, end) == _month_of(start),
        LAST_MONTH: (start, end) == _month_of(start),
    }
    if not shapes[kind] or start > today:
        raise ReportError(BAD_PERIOD)
    return Period(kind, start, end)


# --- the figures ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Figures:
    sales: int = 0
    tickets: int = 0
    revenue: Decimal = ZERO
    cost: Decimal = ZERO
    commission: Decimal = ZERO
    refunds: int = 0  # RFND lines; their amount is already taken off the revenue and the cost
    refunded: Decimal = ZERO

    def __add__(self, other: Figures) -> Figures:
        return Figures(
            self.sales + other.sales,
            self.tickets + other.tickets,
            self.revenue + other.revenue,
            self.cost + other.cost,
            self.commission + other.commission,
            self.refunds + other.refunds,
            self.refunded + other.refunded,
        )

    @property
    def gross(self) -> Decimal:
        """P.B minus the cost, before the airline commission."""
        return self.revenue - self.cost

    @property
    def profit(self) -> Decimal:
        return self.gross + self.commission

    @property
    def margin(self) -> Decimal | None:
        """Profit / revenue, rounded to a tenth of a percent; None without revenue."""
        return _ratio(self.profit, self.revenue)

    @property
    def margin_text(self) -> str:
        return percent_fr(self.margin)


@dataclass(frozen=True)
class Line:
    """One line of a breakdown. ``key`` is the day, the sign, the airline code or the partner id
    (empty for the line of several airlines)."""

    key: str
    label: str
    figures: Figures
    day: date | None = None


@dataclass(frozen=True)
class DayBar:
    """One bar of the chart; ``height`` and ``top`` are percentages of the plot (SVG attributes,
    the CSP forbids styles)."""

    label: str
    short_label: str
    revenue: Decimal
    highest: bool
    height: float
    top: float


@dataclass(frozen=True)
class ToCorrect:
    """A direct sale holding a cancelled ticket, left out of the figures (« Ventes à corriger »)."""

    sale_id: int
    day: date
    sign: str
    agent: str
    pb: Decimal


@dataclass(frozen=True)
class Report:
    period: Period
    previous: Period
    today: date
    totals: Figures
    previous_totals: Figures
    by_day: tuple[Line, ...]  # only the days with a sale, oldest first
    by_agent: tuple[Line, ...]  # one line per staff sign
    by_airline: tuple[Line, ...]
    direct: Line
    partners: Line
    unknown: Line  # refunds of tickets in no active sale
    by_partner: tuple[Line, ...]  # adds up to ``partners``
    open_days: tuple[date, ...]
    previous_open_days: tuple[date, ...]
    has_commission: bool  # a commission was found in the period or in the one before
    to_correct: tuple[ToCorrect, ...]  # direct sales with a cancelled ticket, of this period
    previous_to_correct: int  # the same, in the period before

    @property
    def provisional(self) -> bool:
        return bool(self.open_days)

    @property
    def previous_provisional(self) -> bool:
        return bool(self.previous_open_days)

    @property
    def has_refunds(self) -> bool:
        return bool(self.totals.refunds or self.previous_totals.refunds)

    @property
    def kinds(self) -> tuple[Line, ...]:
        """Direct, partners and, when there is any, the refunds of unknown origin."""
        if self.unknown.figures == Figures():
            return (self.direct, self.partners)
        return (self.direct, self.partners, self.unknown)

    @property
    def has_figures(self) -> bool:
        """A sale or a refund counted in the period."""
        return self.totals != Figures()

    @property
    def running(self) -> bool:
        """The period is not over, while the one it is compared with is."""
        return self.period.end > self.today

    @property
    def open_days_text(self) -> str:
        return ", ".join(_ranges(self.open_days))

    @property
    def previous_open_days_text(self) -> str:
        return ", ".join(_ranges(self.previous_open_days))

    @property
    def bars(self) -> tuple[DayBar, ...]:
        """Revenue per day, for a period of at most ``CHART_MAX_DAYS`` days."""
        length = (self.period.end - self.period.start).days + 1
        if length > CHART_MAX_DAYS or len(self.by_day) < 2:
            return ()
        biggest = max(line.figures.revenue for line in self.by_day)
        bars: list[DayBar] = []
        for line in self.by_day:
            revenue = line.figures.revenue
            share = float(revenue / biggest) if biggest > 0 else 0.0  # a size, not an amount
            height = round(max(CHART_MIN_HEIGHT, share * CHART_MAX_HEIGHT), 2)
            short = day_month_fr(line.day) if line.day is not None else line.label
            top = round(100 - height, 2)
            bars.append(DayBar(line.label, short, revenue, revenue == biggest, height, top))
        return tuple(bars)


def _ratio(part: Decimal, whole: Decimal) -> Decimal | None:
    if whole == 0:
        return None
    return (part / whole).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def percent_fr(ratio: Decimal | None, *, signed: bool = False) -> str:
    """``0.123`` as « 12,3 % »; « — » for None."""
    if ratio is None:
        return NOT_AVAILABLE
    value = (ratio * 100).quantize(Decimal("0.1"))
    if value == 0:
        value = abs(value)  # never « -0,0 % »
    sign = "+" if signed and value > 0 else ""
    return f"{sign}{value}".replace(".", ",") + f"{NARROW_NBSP}%"


@dataclass(frozen=True)
class CompareRow:
    """One total next to the period before, as text."""

    label: str
    now: str
    before: str
    change: str
    percent: str


def _compare(label: str, now: Decimal, before: Decimal) -> CompareRow:
    diff = now - before
    sign = "+" if diff > 0 else ""
    # A change from zero or from a loss has no meaningful percentage.
    percent = _ratio(diff, before) if before > 0 else None
    return CompareRow(
        label,
        money_fr(now),
        money_fr(before),
        sign + money_fr(diff),
        percent_fr(percent, signed=True),
    )


REFUNDED_LABEL: Final = "Montant remboursé (Amadeus)"


def compare_rows(report: Report) -> list[CompareRow]:
    """The totals table of the page."""
    now, before = report.totals, report.previous_totals
    rows = [
        _compare("Ventes", Decimal(now.sales), Decimal(before.sales)),
        _compare("Billets", Decimal(now.tickets), Decimal(before.tickets)),
    ]
    if report.has_refunds:
        rows += [
            _compare("Remboursements", Decimal(now.refunds), Decimal(before.refunds)),
            _compare(REFUNDED_LABEL, now.refunded, before.refunded),
        ]
    rows += [
        _compare("Chiffre d'affaires (P.B)", now.revenue, before.revenue),
        _compare("Coût Amadeus", now.cost, before.cost),
    ]
    if report.has_commission:
        rows += [
            _compare("P.B − coût", now.gross, before.gross),
            _compare("Commission des compagnies", now.commission, before.commission),
        ]
    rows += [
        _compare("Profit", now.profit, before.profit),
        CompareRow("Marge", now.margin_text, before.margin_text, NOT_AVAILABLE, NOT_AVAILABLE),
    ]
    return rows


# --- one sale -------------------------------------------------------------------------------------


def direct_sale_with_cancelled_ticket(ag_kind: str, tickets: Sequence[TicketLine]) -> bool:
    """A direct sale holding a cancelled ticket next to a live one: its one P.B covers them all."""
    return (
        ag_kind != AG_PARTNER
        and any(t.trnc == TRNC_CANX for t in tickets)
        and any(t.trnc != TRNC_CANX for t in tickets)
    )


@dataclass(frozen=True)
class _Counted:
    """A sale reduced to what the report adds up."""

    airline: str  # "" for several
    figures: Figures
    to_correct: bool  # listed in « Ventes à corriger »
    counted: bool  # its figures are in the totals


def _doc(ticket: TicketLine) -> str:
    """The ticket number as the report lines are keyed (``normalise_doc``), as the comparison
    reads a sale's tickets."""
    return normalise_doc(ticket.doc_number, ticket.airline) or ticket.doc_number


def _count(
    ag_kind: str,
    pb: Decimal,
    fee: Decimal | None,
    tickets: Sequence[TicketLine],
    commissions: Mapping[str, Decimal],
) -> _Counted | None:
    """The figures of one active sale, or None when all its tickets are cancelled."""
    live = [t for t in tickets if t.trnc != TRNC_CANX]
    if not live:
        return None
    gone = [t for t in tickets if t.trnc == TRNC_CANX]
    if gone and ag_kind == AG_PARTNER:
        pb -= sum((t.total_doc + (fee or ZERO) for t in gone), ZERO)
    airlines = {t.airline for t in live}
    figures = Figures(
        sales=1,
        tickets=len(live),
        revenue=pb,
        cost=sum((t.total_doc for t in live), ZERO),
        # a refund entered as a sale has no commission of its own
        commission=sum(
            (commissions.get(_doc(t), ZERO) for t in live if t.trnc not in NEVER_MOVES), ZERO
        ),
    )
    to_correct = direct_sale_with_cancelled_ticket(ag_kind, tickets)
    return _Counted(
        airline=airlines.pop() if len(airlines) == 1 else "",
        figures=figures,
        to_correct=to_correct,
        counted=KEEP_DIRECT_PRICE_WITH_CANCELLED or not to_correct,
    )


@dataclass(frozen=True)
class _Refund:
    """One RFND line of a report, as the report counts it."""

    day: date
    sign: str
    airline: str
    side: int | str  # a partner id, ``DIRECT`` or ``UNKNOWN``
    figures: Figures


@dataclass
class _Groups[K]:
    """Totals per key."""

    found: dict[K, Figures] = field(default_factory=dict)

    def add(self, key: K, figures: Figures) -> None:
        self.found[key] = self.found.get(key, Figures()) + figures


def _by_revenue(lines: Iterable[Line]) -> tuple[Line, ...]:
    return tuple(sorted(lines, key=lambda ln: (-ln.figures.revenue, ln.label, ln.key)))


# --- reading --------------------------------------------------------------------------------------


def _sales_between(db: Session, agency_id: int, start: date, end: date) -> list[Any]:
    """The active sales filed between two days: no client, phone or payment. Index-backed:
    ``uq_report_days_agency_day``, ``ix_sales_agency_day_sign`` and
    ``uq_sale_versions_agency_sale_version``."""
    return list(
        db.execute(
            select(
                Sale.id,
                ReportDay.day,
                Sale.staff_sign,
                SaleVersion.ag_kind,
                SaleVersion.partner_id,
                SaleVersion.pb,
                SaleVersion.fee_applied,
                SaleVersion.tickets,
            )
            .select_from(ReportDay)
            .join(
                Sale,
                and_(Sale.agency_id == ReportDay.agency_id, Sale.report_day_id == ReportDay.id),
            )
            .join(
                SaleVersion,
                and_(
                    SaleVersion.agency_id == Sale.agency_id,
                    SaleVersion.sale_id == Sale.id,
                    SaleVersion.version_no == Sale.current_version,
                ),
            )
            .where(
                ReportDay.agency_id == agency_id,
                Sale.agency_id == agency_id,
                SaleVersion.agency_id == agency_id,
                ReportDay.day.between(start, end),
                Sale.status == SALE_ACTIVE,
            )
        )
    )


def _newest_lines(
    db: Session, agency_id: int, dates: ColumnElement[bool], *lines: ColumnElement[bool]
) -> list[Any]:
    """The lines of the newest upload of each report date that ``dates`` keeps, oldest upload
    first. An upload of the same bytes as an earlier one stores no lines of its own: they are read
    from the earlier one (``holder``), as ``repository.lines_upload_for`` does. Index-backed:
    ``ix_uploads_agency_report_date``, ``ix_uploads_agency_sha256`` and
    ``ix_amadeus_lines_agency_upload_order``."""
    newest = (
        select(func.max(Upload.id))
        .where(Upload.agency_id == agency_id, dates)
        .group_by(Upload.report_date)
    )
    upload, holder = aliased(Upload), aliased(Upload)
    return list(
        db.execute(
            select(
                upload.report_date,
                AmadeusLine.doc_number,
                AmadeusLine.airline,
                AmadeusLine.staff_sign,
                AmadeusLine.comm,
                AmadeusLine.total_doc,
            )
            .select_from(upload)
            .join(
                holder,
                and_(
                    holder.agency_id == upload.agency_id,
                    holder.sha256 == upload.sha256,
                    holder.report_date == upload.report_date,
                    holder.id <= upload.id,
                ),
            )
            .join(
                AmadeusLine,
                and_(AmadeusLine.agency_id == holder.agency_id, AmadeusLine.upload_id == holder.id),
            )
            .where(
                upload.agency_id == agency_id,
                holder.agency_id == agency_id,
                AmadeusLine.agency_id == agency_id,
                upload.id.in_(newest),
                *lines,
            )
            .order_by(upload.id, holder.id, AmadeusLine.seq_order)
        )
    )


def _trnc() -> ColumnElement[str]:
    return func.upper(func.trim(AmadeusLine.trnc))


def _commissions(
    db: Session, agency_id: int, start: date, end: date, old_days: Iterable[date] = ()
) -> dict[str, Decimal]:
    """``{ticket number: COMM}`` from the reports dated between two days, and of the days of
    ``old_days`` (tickets issued before ``start``), each ticket once: the newest upload wins."""
    dates: ColumnElement[bool] = Upload.report_date.between(start, end)
    extra = sorted(set(old_days))
    if extra:
        dates = or_(dates, Upload.report_date.in_(extra))
    rows = _newest_lines(
        db, agency_id, dates, AmadeusLine.comm.is_not(None), _trnc().not_in(sorted(NEVER_MOVES))
    )
    found: dict[str, Decimal] = {}
    for row in rows:
        doc = normalise_doc(row.doc_number, row.airline)
        if doc and row.comm is not None:
            found[doc] = row.comm
    return found


def _refund_lines(db: Session, agency_id: int, start: date, end: date) -> dict[str, Any]:
    """``{ticket number: RFND line}`` of the reports dated from ``start`` on, each ticket once (the
    newest upload wins), kept when that line is dated up to ``end``. Later reports are read too, so
    a ticket listed again after the period counts there, not twice."""
    rows = _newest_lines(
        db,
        agency_id,
        Upload.report_date >= start,
        _trnc() == TRNC_RFND,
        AmadeusLine.total_doc.is_not(None),
    )
    found: dict[str, Any] = {}
    for row in rows:
        if doc := normalise_doc(row.doc_number, row.airline):
            found[doc] = row
    return {doc: row for doc, row in found.items() if row.report_date <= end and row.total_doc}


def _origins(db: Session, agency_id: int, docs: Sequence[str]) -> dict[str, Any]:
    """``{ticket number: (partner id, tickets)}`` of the active sales holding these tickets now.
    Index-backed: ``uq_sale_tickets_agency_doc_number``, then the sale and its current version."""
    if not docs:
        return {}
    rows = db.execute(
        select(SaleTicket.doc_number, SaleVersion.partner_id, SaleVersion.tickets)
        .select_from(SaleTicket)
        .join(Sale, and_(Sale.agency_id == SaleTicket.agency_id, Sale.id == SaleTicket.sale_id))
        .join(
            SaleVersion,
            and_(
                SaleVersion.agency_id == Sale.agency_id,
                SaleVersion.sale_id == Sale.id,
                SaleVersion.version_no == Sale.current_version,
            ),
        )
        .where(
            SaleTicket.agency_id == agency_id,
            Sale.agency_id == agency_id,
            SaleVersion.agency_id == agency_id,
            Sale.status == SALE_ACTIVE,
            SaleTicket.doc_number.in_(sorted(docs)),
        )
    )
    return {row.doc_number: row for row in rows}


def _refunds(db: Session, agency_id: int, start: date, end: date) -> list[_Refund]:
    """The refunds dated between two days, each with its line of every breakdown."""
    lines = _refund_lines(db, agency_id, start, end)
    origins = _origins(db, agency_id, list(lines))
    found: list[_Refund] = []
    for doc, line in sorted(lines.items()):
        side: int | str = UNKNOWN
        if (origin := origins.get(doc)) is not None:
            tickets = lines_from_json(origin.tickets)
            if any(_doc(t) == doc and t.trnc == TRNC_RFND for t in tickets):
                continue  # entered as a sale of its own: that sale counts it
            side = DIRECT if origin.partner_id is None else origin.partner_id
        amount = abs(line.total_doc)
        figures = Figures(revenue=-amount, cost=-amount, refunds=1, refunded=amount)
        found.append(
            _Refund(line.report_date, line.staff_sign.strip(), line.airline.strip(), side, figures)
        )
    return found


def _open_days(
    db: Session, agency_id: int, start: date, end: date, today: date
) -> tuple[date, ...]:
    """The days between two days that are not closed: those somebody wrote to (a sale or a
    report), and today, which is still running even before its first sale."""
    statuses: dict[date, str] = {
        day: status
        for day, status in db.execute(
            select(ReportDay.day, ReportDay.status).where(
                ReportDay.agency_id == agency_id, ReportDay.day.between(start, end)
            )
        )
    }
    still_open = {day for day, status in statuses.items() if status != DAY_CLOSED}
    if start <= today <= end and statuses.get(today) != DAY_CLOSED:
        still_open.add(today)
    return tuple(sorted(still_open))


def _ranges(found: Sequence[date]) -> list[str]:
    """« 3 octobre 2026 », « du 5 octobre 2026 au 9 octobre 2026 »: days in a row together."""
    runs: list[tuple[date, date]] = []
    for day in found:
        if runs and day - runs[-1][1] == timedelta(days=1):
            runs[-1] = (runs[-1][0], day)
        else:
            runs.append((day, day))
    return [date_fr(a) if a == b else f"du {date_fr(a)} au {date_fr(b)}" for a, b in runs]


def _partner_names(db: Session, agency_id: int) -> dict[int, str]:
    rows = db.execute(select(Partner.id, Partner.name).where(Partner.agency_id == agency_id))
    return {row.id: row.name for row in rows}


def build_report(db: Session, actor: User, period: Period, *, today: date) -> Report:
    """The report of ``period`` for the actor's agency; ``ReportForbidden`` for anybody but the
    manager (nothing is read)."""
    if not permissions.can_see_sales_report(actor):
        raise ReportForbidden(NO_PERMISSION)
    agency_id = actor.agency_id
    previous = period.previous()
    # Both periods at once: they touch each other.
    rows = [
        (row, lines_from_json(row.tickets))
        for row in _sales_between(db, agency_id, previous.start, period.end)
    ]
    # A sale is filed under its newest ticket: an older one is in an earlier report.
    floor = previous.start - EARLY_REPORT
    old_days = {
        day
        for _, tickets in rows
        for t in tickets
        if t.issue_date is not None and t.issue_date < floor
        for day in (t.issue_date, t.issue_date + timedelta(days=1))
    }
    commissions = _commissions(db, agency_id, floor, period.end + LATE_REPORT, old_days)
    by_day: _Groups[date] = _Groups()
    by_sign: _Groups[str] = _Groups()
    by_airline: _Groups[str] = _Groups()
    by_side: _Groups[int | str] = _Groups()
    before = Figures()
    has_commission = False
    to_fix: list[tuple[int, date, str, Decimal]] = []
    previous_to_correct = 0

    def add(day: date, sign: str, airline: str, side: int | str, figures: Figures) -> None:
        nonlocal before
        if day < period.start:
            before += figures
            return
        by_day.add(day, figures)
        by_sign.add(sign, figures)
        by_airline.add(airline, figures)
        by_side.add(side, figures)

    for row, tickets in rows:
        sale = _count(row.ag_kind, row.pb, row.fee_applied, tickets, commissions)
        if sale is None:
            continue
        if sale.to_correct:
            if row.day < period.start:
                previous_to_correct += 1
            else:
                to_fix.append((row.id, row.day, row.staff_sign, row.pb))
        if not sale.counted:
            continue
        has_commission = has_commission or sale.figures.commission != 0
        side = DIRECT if row.partner_id is None else row.partner_id
        add(row.day, row.staff_sign, sale.airline, side, sale.figures)
    for refund in _refunds(db, agency_id, previous.start, period.end):
        add(refund.day, refund.sign, refund.airline, refund.side, refund.figures)

    owners = repository.sign_owners(db, agency_id)
    names = _partner_names(db, agency_id)
    airlines = _by_revenue(
        Line(code, airline_name(code), f) for code, f in by_airline.found.items() if code
    )
    if "" in by_airline.found:  # last, whatever its amount: it is not an airline
        airlines += (Line("", SEVERAL_AIRLINES, by_airline.found[""]),)
    sides = by_side.found
    partners = [(pid, f) for pid, f in sides.items() if isinstance(pid, int)]
    open_days = _open_days(db, agency_id, previous.start, period.end, today)
    return Report(
        period=period,
        previous=previous,
        today=today,
        totals=sum(sides.values(), Figures()),
        previous_totals=before,
        by_day=tuple(
            Line(d.isoformat(), date_fr(d), f, d) for d, f in sorted(by_day.found.items())
        ),
        by_agent=_by_revenue(
            Line(sign, owners.get(sign, UNASSIGNED), f) for sign, f in by_sign.found.items()
        ),
        by_airline=airlines,
        direct=Line(DIRECT, DIRECT_LABEL, sides.get(DIRECT, Figures())),
        partners=Line("partner", PARTNER_LABEL, sum((f for _, f in partners), Figures())),
        unknown=Line(UNKNOWN, UNKNOWN_ORIGIN_LABEL, sides.get(UNKNOWN, Figures())),
        by_partner=_by_revenue(
            Line(str(pid), names.get(pid, UNKNOWN_PARTNER), f) for pid, f in partners
        ),
        open_days=tuple(d for d in open_days if d >= period.start),
        previous_open_days=tuple(d for d in open_days if d < period.start),
        has_commission=has_commission,
        to_correct=tuple(
            ToCorrect(sale_id, day, sign, owners.get(sign, UNASSIGNED), pb)
            for sale_id, day, sign, pb in sorted(to_fix, key=lambda x: (x[1], x[0]))
        ),
        previous_to_correct=previous_to_correct,
    )

"""« Bilan des ventes » (phase H, slice H1): the sales of a period, for the manager only.

docs/design/18-reports-plan.md section 2 holds the rules of the figures; decisions 13, 21 to 27 and
29. Read-only, ``Decimal`` from end to end.

* **Source**: the current version of every active sale, on the day it is filed under now
  (``sales.report_day_id``, so a moved sale counts on its new day only). A voided sale counts for
  nothing, and neither does a ticket set aside as « Pas une vente » (it is in no sale).
* **A cancelled ticket** (``CANX``) inside an active sale counts for nothing: not in the tickets,
  not in the cost. A partner sale also loses that ticket's own price (its cost plus the fee: P.B of
  a partner sale is exactly that sum). A direct sale has one typed price, which is never split: it
  stays whole, and the report says how many sales are in that case. A sale with no other ticket is
  not counted.
* **Revenue** = P.B, **cost** = TOTAL DOC. The **commission** is ``COMM`` of the Amadeus report for
  the tickets of these sales; **profit** = revenue - cost + commission (decision 13) and **margin**
  = profit / revenue, None when the revenue is zero.
* **A commission is counted once**: of each report date only the newest upload is read (through the
  upload that holds its lines, see ``repository.lines_upload_for``), cancellation and refund lines
  are ignored, and a ticket number keeps one line, the newest.
* **Breakdowns**: every sale goes, whole, on exactly one line of each, so each adds up to the
  total. Tickets of several airlines in one sale go on « Plusieurs compagnies ».
* **The period before** has the same length and ends the day before; a whole calendar month is
  compared with the calendar month before it.

A fixed number of statements (five) whatever the number of sales, partners or days, and no client
name or phone among the columns read.
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session, aliased

from app import days, permissions, repository
from app.airlines import airline_name
from app.comparison import NEVER_MOVES, TRNC_CANX, normalise_doc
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
    cover ``MAX_PERIOD_DAYS`` days at most. ``ReportError`` otherwise."""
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


# --- the figures ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Figures:
    sales: int = 0
    tickets: int = 0
    revenue: Decimal = ZERO
    cost: Decimal = ZERO
    commission: Decimal = ZERO

    def __add__(self, other: Figures) -> Figures:
        return Figures(
            self.sales + other.sales,
            self.tickets + other.tickets,
            self.revenue + other.revenue,
            self.cost + other.cost,
            self.commission + other.commission,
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
    by_partner: tuple[Line, ...]  # adds up to ``partners``
    open_days: tuple[date, ...]
    has_commission: bool  # a commission was found in the period or in the one before
    kept_prices: int  # direct sales with a cancelled ticket, whose P.B was kept whole

    @property
    def provisional(self) -> bool:
        return bool(self.open_days)

    @property
    def running(self) -> bool:
        """The period is not over, while the one it is compared with is."""
        return self.period.end > self.today

    @property
    def open_days_text(self) -> str:
        return ", ".join(_ranges(self.open_days))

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


def compare_rows(report: Report) -> list[CompareRow]:
    """The totals table of the page."""
    now, before = report.totals, report.previous_totals
    rows = [
        _compare("Ventes", Decimal(now.sales), Decimal(before.sales)),
        _compare("Billets", Decimal(now.tickets), Decimal(before.tickets)),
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


@dataclass(frozen=True)
class _Counted:
    """A sale reduced to what the report adds up."""

    airline: str  # "" for several
    figures: Figures
    kept_price: bool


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
        commission=sum((commissions.get(_doc(t), ZERO) for t in live), ZERO),
    )
    return _Counted(
        airline=airlines.pop() if len(airlines) == 1 else "",
        figures=figures,
        kept_price=bool(gone) and ag_kind != AG_PARTNER,
    )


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


def _commissions(db: Session, agency_id: int, start: date, end: date) -> dict[str, Decimal]:
    """``{ticket number: COMM}`` from the reports dated between two days, each ticket once.

    Only the newest upload of a date is read. An upload of the same bytes as an earlier one stores
    no lines of its own: they are read from the earlier one (``holder``), as
    ``repository.lines_upload_for`` does. When reports of two dates list the same ticket, the
    newest upload wins. Index-backed: ``ix_uploads_agency_report_date``,
    ``ix_uploads_agency_sha256`` and ``ix_amadeus_lines_agency_upload_order``."""
    newest = (
        select(func.max(Upload.id))
        .where(Upload.agency_id == agency_id, Upload.report_date.between(start, end))
        .group_by(Upload.report_date)
    )
    upload, holder = aliased(Upload), aliased(Upload)
    rows = db.execute(
        select(AmadeusLine.doc_number, AmadeusLine.airline, AmadeusLine.comm)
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
            AmadeusLine.comm.is_not(None),
            func.upper(func.trim(AmadeusLine.trnc)).not_in(sorted(NEVER_MOVES)),
        )
        .order_by(upload.id, holder.id, AmadeusLine.seq_order)
    )
    found: dict[str, Decimal] = {}
    for doc_number, airline, comm in rows:
        doc = normalise_doc(doc_number, airline)
        if doc and comm is not None:
            found[doc] = comm
    return found


def _open_days(db: Session, agency_id: int, period: Period, today: date) -> tuple[date, ...]:
    """The days of the period that are not closed: those somebody wrote to (a sale or a report),
    and today, which is still running even before its first sale."""
    statuses: dict[date, str] = {
        day: status
        for day, status in db.execute(
            select(ReportDay.day, ReportDay.status).where(
                ReportDay.agency_id == agency_id, ReportDay.day.between(period.start, period.end)
            )
        )
    }
    still_open = {day for day, status in statuses.items() if status != DAY_CLOSED}
    if period.start <= today <= period.end and statuses.get(today) != DAY_CLOSED:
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
    issued = [t.issue_date for _, tickets in rows for t in tickets if t.issue_date is not None]
    commissions = _commissions(
        db, agency_id, min([previous.start, *issued]), period.end + LATE_REPORT
    )
    by_day: _Groups[date] = _Groups()
    by_sign: _Groups[str] = _Groups()
    by_airline: _Groups[str] = _Groups()
    by_partner: _Groups[int] = _Groups()
    direct = partner = before = Figures()
    has_commission = False
    kept_prices = 0
    for row, tickets in rows:
        sale = _count(row.ag_kind, row.pb, row.fee_applied, tickets, commissions)
        if sale is None:
            continue
        figures = sale.figures
        has_commission = has_commission or figures.commission != 0
        if row.day < period.start:
            before += figures
            continue
        by_day.add(row.day, figures)
        by_sign.add(row.staff_sign, figures)
        by_airline.add(sale.airline, figures)
        if row.partner_id is None:
            direct += figures
        else:
            partner += figures
            by_partner.add(row.partner_id, figures)
        kept_prices += sale.kept_price
    owners = repository.sign_owners(db, agency_id)
    names = _partner_names(db, agency_id)
    airlines = _by_revenue(
        Line(code, airline_name(code), f) for code, f in by_airline.found.items() if code
    )
    if "" in by_airline.found:  # last, whatever its amount: it is not an airline
        airlines += (Line("", SEVERAL_AIRLINES, by_airline.found[""]),)
    return Report(
        period=period,
        previous=previous,
        today=today,
        totals=direct + partner,
        previous_totals=before,
        by_day=tuple(
            Line(d.isoformat(), date_fr(d), f, d) for d, f in sorted(by_day.found.items())
        ),
        by_agent=_by_revenue(
            Line(sign, owners.get(sign, UNASSIGNED), f) for sign, f in by_sign.found.items()
        ),
        by_airline=airlines,
        direct=Line("direct", DIRECT_LABEL, direct),
        partners=Line("partner", PARTNER_LABEL, partner),
        by_partner=_by_revenue(
            Line(str(pid), names[pid], f) for pid, f in by_partner.found.items()
        ),
        open_days=_open_days(db, agency_id, period, today),
        has_commission=has_commission,
        kept_prices=kept_prices,
    )

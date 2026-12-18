"""« Bilan des ventes » (phase H, slice H1): the sales of a period, for the manager only.

docs/design/18-reports-plan.md section 2 holds the rules of the figures; decisions 13, 21 to 27,
29 to 31. Read-only, ``Decimal`` from end to end.

* **Source**: the current version of every active sale, on the day it is filed under now
  (``sales.report_day_id``, so a moved sale counts on its new day only). A voided sale counts for
  nothing, and neither does a ticket set aside as « Pas une vente » (it is in no sale).
* **A cancelled ticket** (``CANX``) inside an active sale counts for nothing: not in the tickets,
  not in the cost. A partner sale also loses that ticket's own price (its cost plus the fee: P.B of
  a partner sale is exactly that sum). A **direct** sale has one typed price for all its tickets and
  the application cannot know what was given back (decision 31): it is left out of every figure and
  listed in « Ventes à corriger » (the right price to enter, or the sale to void when every ticket
  is cancelled); ``direct_sale_with_cancelled_ticket`` is the one place of that rule. Once the
  cancelled ticket is removed the sale counts again; a direct sale that lost a ticket and earns
  clearly more since is listed in « Prix à vérifier après un billet retiré »
  (``_unchanged_price``, from the sale's versions).
* **Revenue** = P.B, **cost** = TOTAL DOC. The **commission** is ``COMM`` of the Amadeus report for
  the tickets of these sales; **profit** = revenue - cost + commission (decision 13) and **margin**
  = profit / revenue before refunds, None when that is zero.
* **A commission is counted once**: of each report date only the newest upload is read (through the
  upload that holds its lines, see ``repository.lines_upload_for``), cancellation and refund lines
  are ignored, and a ticket number keeps one line: the latest report date, then the latest upload.
* **Refunds** (decision 30): every ``RFND`` line of the reports lowers the revenue AND the cost by
  its Amadeus amount (what the airline gives back, not what the client got): the profit does not
  move. It counts on the day of the report that lists it, once per ticket (the latest report date,
  then the latest upload, decides; a line without a usable amount counts nothing and is counted
  apart), whether or not the ticket is in a sale. A refund typed as a sale (TRNC ``RFND``) follows
  the same rule: its TOTAL DOC comes off revenue and cost, its P.B is not used, and the report line
  of that ticket is not counted again. Its line: the sign and the airline of the report line, and
  the side (partner or direct) of the sale that holds the ticket, else « Vente d'origine inconnue ».
* **Breakdowns**: every sale and every refund goes, whole, on exactly one line of each, so each
  adds up to the total. Tickets of several airlines in one sale go on « Plusieurs compagnies ».
* **The period before** has the same length and ends the day before; a whole calendar month is
  compared with the calendar month before it.

A fixed number of statements (eight at most) whatever the number of sales, partners or days, and no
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
# The refund lines read run this long after the period: a ticket listed again within it counts on
# its latest date only, whatever period is asked; one listed again later than that would count in
# both periods (an Amadeus report lists a refund once, on the day it is made).
REFUND_LOOKAHEAD: Final = timedelta(days=92)
# A removed ticket makes a « Prix à vérifier » when the profit grows by more than this share
# of its cost: a reissue that costs about the same is a normal case, not an alarm.
REISSUE_TOLERANCE: Final = Decimal("0.10")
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
NO_AIRLINE: Final = "?"  # the key of a refund line without an airline
NO_AIRLINE_LABEL: Final = "Compagnie non indiquée"
UNASSIGNED: Final = "Non attribué"
DIRECT_LABEL: Final = "Ventes directes"
PARTNER_LABEL: Final = "Ventes partenaires"
UNKNOWN_ORIGIN_LABEL: Final = "Vente d'origine inconnue"
UNKNOWN_PARTNER: Final = "Partenaire inconnu"
DIRECT, UNKNOWN = "direct", "unknown"  # the side of a refund whose ticket is in no partner sale

# A direct sale holding a cancelled ticket (decision 31, owner 17 Dec 2026: the agency gives the
# client the money back): its P.B covers every ticket and nobody knows what was given back, so it is
# left out of every figure, under « Ventes à corriger », until the agent enters the right price.
# The one place of that rule (with ``direct_sale_with_cancelled_ticket``): True would count its P.B
# whole instead (still listed, to check).
KEEP_DIRECT_PRICE_WITH_CANCELLED: Final = False

NO_PERMISSION = "Seul le gérant voit le bilan des ventes."
BAD_PERIOD = "Période invalide."
DATES_REQUIRED = "Choisissez une date de début et une date de fin."
END_BEFORE_START = "La date de fin est avant la date de début."
TOO_LONG = f"Choisissez une période de {MAX_PERIOD_DAYS} jours au plus."
ACTION_PRICE, ACTION_VOID = "price", "void"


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
    ``ReportError`` otherwise, never another error, whatever the dates."""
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
        return Period(kind, *_last_month(today))
    if kind != CUSTOM:
        raise ReportError(BAD_PERIOD)
    if start is None or end is None:
        raise ReportError(DATES_REQUIRED)
    if end < start:
        raise ReportError(END_BEFORE_START)
    _check(start, today)
    _check(end, today)
    if (end - start).days >= MAX_PERIOD_DAYS:
        raise ReportError(TOO_LONG)
    return Period(kind, start, end)


_NAMED: Final = frozenset({TODAY, WEEK, MONTH, LAST_MONTH})


def _check(day: date, today: date) -> None:
    """The limits of a chosen date: not in the future, not too old (``days.check_day``)."""
    try:
        days.check_day(day, today)
    except days.DayError as exc:
        raise ReportError(str(exc)) from None


def _last_month(today: date) -> tuple[date, date]:
    return _month_of(today.replace(day=1) - timedelta(days=1))


def _shown(kind: str, today: date, start: date, end: date) -> Period:
    """A named period with the dates a page showed. Its first day goes through the limits of a
    chosen date (checked first, so no date is ever added to or compared after an overflow); only
    the end of a period still running may be after today. The dates must have the period's shape,
    and « mois dernier » is last month only."""
    _check(start, today)
    if end < start:
        raise ReportError(END_BEFORE_START)
    if end <= today:
        _check(end, today)
    shapes = {
        TODAY: start == end,
        WEEK: start.weekday() == 0 and (end - start).days == 6,
        MONTH: (start, end) == _month_of(start),
        LAST_MONTH: (start, end) == _last_month(today),
    }
    if not shapes[kind]:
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
    def revenue_before_refunds(self) -> Decimal:
        return self.revenue + self.refunded

    @property
    def margin(self) -> Decimal | None:
        """Profit / revenue before refunds, to a tenth of a percent; None when that is zero. A
        refund leaves the profit as it is, so it does not move the margin either."""
        return _ratio(self.profit, self.revenue_before_refunds)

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
    """A direct sale holding a cancelled ticket, left out of the figures (« Ventes à corriger »):
    its price to correct, or (every ticket cancelled) the sale to void."""

    sale_id: int
    day: date
    sign: str
    agent: str
    pb: Decimal
    action: str  # ``ACTION_PRICE`` or ``ACTION_VOID``
    previous: bool  # in the period before


@dataclass(frozen=True)
class UnchangedPrice:
    """A direct sale that lost a ticket and earns clearly more since: its P.B was not lowered
    enough (« Prix à vérifier après un billet retiré »). It informs, it does not block."""

    sale_id: int
    day: date
    sign: str
    agent: str
    old_pb: Decimal  # the P.B of the last version that still held the removed ticket
    new_pb: Decimal
    removed_cost: Decimal  # of the tickets removed by the last step
    may_add: Decimal  # what this may add to the profit
    previous: bool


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
    to_correct: tuple[ToCorrect, ...]  # both periods, this one first
    unchanged_prices: tuple[UnchangedPrice, ...]  # both periods, this one first
    refunds_without_amount: int  # RFND lines whose newest version has no usable amount
    previous_refunds_without_amount: int

    @property
    def previous_to_correct(self) -> int:
        return sum(1 for sale in self.to_correct if sale.previous)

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
    def has_lists(self) -> bool:
        """Sales to correct, or to check, in either period."""
        return bool(self.to_correct or self.unchanged_prices)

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
MARGIN_BEFORE_REFUNDS: Final = "Marge (profit ÷ P.B avant remboursements)"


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
        CompareRow(
            MARGIN_BEFORE_REFUNDS if report.has_refunds else "Marge",
            now.margin_text,
            before.margin_text,
            NOT_AVAILABLE,
            NOT_AVAILABLE,
        ),
    ]
    return rows


# --- one sale -------------------------------------------------------------------------------------


def direct_sale_with_cancelled_ticket(ag_kind: str, tickets: Sequence[TicketLine]) -> bool:
    """A direct sale holding a cancelled ticket: its one P.B covers them all (decision 31)."""
    return ag_kind != AG_PARTNER and any(t.trnc == TRNC_CANX for t in tickets)


@dataclass(frozen=True)
class _Counted:
    """A sale reduced to what the report adds up."""

    airline: str  # "" for several
    figures: Figures
    to_correct: str  # "" or the action of « Ventes à corriger »
    counted: bool  # its figures are in the totals


def _doc(ticket: TicketLine) -> str:
    """The ticket number as the report lines are keyed (``normalise_doc``), as the comparison
    reads a sale's tickets."""
    return normalise_doc(ticket.doc_number, ticket.airline) or ticket.doc_number


def _refund_figures(amounts: Iterable[Decimal]) -> Figures:
    """Refunds of these Amadeus amounts: off the revenue and the cost alike (decision 30)."""
    found = [abs(a) for a in amounts]
    total = sum(found, ZERO)
    return Figures(revenue=-total, cost=-total, refunds=len(found), refunded=total)


def _count(
    ag_kind: str,
    pb: Decimal,
    fee: Decimal | None,
    tickets: Sequence[TicketLine],
    commissions: Mapping[str, Decimal],
) -> _Counted | None:
    """The figures of one active sale, or None for a partner sale whose tickets are all
    cancelled (it is worth nothing, exactly)."""
    live = [t for t in tickets if t.trnc != TRNC_CANX]
    if direct_sale_with_cancelled_ticket(ag_kind, tickets):
        action = ACTION_PRICE if live else ACTION_VOID
        if not live or not KEEP_DIRECT_PRICE_WITH_CANCELLED:
            return _Counted("", Figures(), action, counted=False)
    if not live:
        return None
    refunded = [t for t in live if t.trnc == TRNC_RFND]  # a refund typed as a sale
    issued = [t for t in live if t.trnc != TRNC_RFND]
    if ag_kind == AG_PARTNER:  # its P.B is the sum of cost and fee of every ticket
        others = [t for t in tickets if t.trnc in NEVER_MOVES]
        pb -= sum((t.total_doc + (fee or ZERO) for t in others), ZERO)
    figures = _refund_figures(t.total_doc for t in refunded)
    if issued:
        figures += Figures(
            sales=1,
            tickets=len(issued),
            revenue=pb,
            cost=sum((t.total_doc for t in issued), ZERO),
            commission=sum((commissions.get(_doc(t), ZERO) for t in issued), ZERO),
        )
    airlines = {t.airline for t in (issued or refunded)}
    return _Counted(
        airline=airlines.pop() if len(airlines) == 1 else "",
        figures=figures,
        to_correct=ACTION_PRICE if direct_sale_with_cancelled_ticket(ag_kind, tickets) else "",
        counted=True,
    )


@dataclass(frozen=True)
class _Version:
    version_no: int
    ag_kind: str
    pb: Decimal
    tickets: tuple[TicketLine, ...]

    @property
    def cost(self) -> Decimal:
        """Every ticket's cost, the cancelled ones included: what the P.B was meant to cover."""
        return sum((t.total_doc for t in self.tickets), ZERO)


def _unchanged_price(
    versions: Sequence[_Version], current: _Version
) -> tuple[Decimal, Decimal, Decimal] | None:
    """``(old P.B, cost removed, what it may add to the profit)`` when a direct sale lost a ticket
    and earns clearly more since, else None.

    A ticket of an earlier version that the sale no longer holds is gone, whether it was marked
    cancelled before its removal or not (Amadeus may have cancelled it without the agent marking
    it). ``base`` is the version just before the first of them was cancelled or removed, or the
    first version when the sale was entered with it cancelled. What the removal may add is how
    much more the sale earns now than at ``base``: nearly nothing for a reissue that costs about
    the same or for a P.B lowered as it should be. Only that amount decides, never whether the
    P.B went down: a price lowered by 1 is as wrong as one left alone."""
    if current.ag_kind == AG_PARTNER:
        return None
    now = {_doc(t) for t in current.tickets}

    def gone(version: _Version) -> list[TicketLine]:
        if version.ag_kind == AG_PARTNER:
            return []
        return [t for t in version.tickets if t.trnc != TRNC_RFND and _doc(t) not in now]

    held = [n for n, version in enumerate(versions) if gone(version)]
    if not held:
        return None
    lost = {_doc(t) for n in held for t in gone(versions[n])}
    seen: set[str] = set()
    first = len(versions)  # the version that cancels or drops the first of them; now, if none does
    for n, version in enumerate(versions):
        live = {_doc(t) for t in version.tickets if t.trnc != TRNC_CANX}
        cancelled = {_doc(t) for t in version.tickets if t.trnc == TRNC_CANX}
        if (seen - live) or (cancelled & lost):
            first = n
            break
        seen |= live & lost
    base = versions[max(first - 1, 0)]
    if base.ag_kind == AG_PARTNER:
        base = versions[held[0]]
    last = versions[held[-1]]
    # the tickets removed by the last step (an earlier step may have lowered the price already)
    removed_cost = sum((t.total_doc for t in gone(last)), ZERO)
    may_add = (current.pb - current.cost) - (base.pb - base.cost)
    if may_add <= removed_cost * REISSUE_TOLERANCE:
        return None
    return last.pb, removed_cost, may_add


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


def _history(db: Session, agency_id: int, start: date, end: date) -> dict[int, list[_Version]]:
    """``{sale id: its earlier versions, oldest first}`` of the active sales filed between two
    days: one statement. Index-backed like ``_sales_between``."""
    rows = db.execute(
        select(
            SaleVersion.sale_id,
            SaleVersion.version_no,
            SaleVersion.ag_kind,
            SaleVersion.pb,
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
                SaleVersion.version_no < Sale.current_version,
            ),
        )
        .where(
            ReportDay.agency_id == agency_id,
            Sale.agency_id == agency_id,
            SaleVersion.agency_id == agency_id,
            ReportDay.day.between(start, end),
            Sale.status == SALE_ACTIVE,
        )
        .order_by(SaleVersion.sale_id, SaleVersion.version_no)
    )
    found: dict[int, list[_Version]] = {}
    for row in rows:
        version = _Version(row.version_no, row.ag_kind, row.pb, lines_from_json(row.tickets))
        found.setdefault(row.sale_id, []).append(version)
    return found


def _newest_lines(
    db: Session, agency_id: int, dates: ColumnElement[bool], *lines: ColumnElement[bool]
) -> list[Any]:
    """The lines of the newest upload of each report date that ``dates`` keeps, the oldest report
    date first (then the oldest upload), so the last line of a ticket is the one that decides. An
    upload of the same bytes as an earlier one stores no lines of its own: they are read from the
    earlier one (``holder``), as ``repository.lines_upload_for`` does. Index-backed:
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
            .order_by(upload.report_date, upload.id, holder.id, AmadeusLine.seq_order)
        )
    )


def _trnc() -> ColumnElement[str]:
    return func.upper(func.trim(AmadeusLine.trnc))


def _commissions(
    db: Session, agency_id: int, start: date, end: date, old_days: Iterable[date] = ()
) -> dict[str, Decimal]:
    """``{ticket number: COMM}`` from the reports dated between two days, and of the days of
    ``old_days`` (tickets issued before ``start``), each ticket once: the latest report date,
    then the latest upload, wins."""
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
    """``{ticket number: RFND line}`` dated between two days, each ticket once: its line of the
    latest report date, then of the latest upload, read up to ``REFUND_LOOKAHEAD`` after ``end``
    so that a ticket listed again soon after counts on that later date only. A line without a
    usable amount is kept: it decides too (and counts nothing)."""
    rows = _newest_lines(
        db,
        agency_id,
        Upload.report_date.between(start, end + REFUND_LOOKAHEAD),
        _trnc() == TRNC_RFND,
    )
    found: dict[str, Any] = {}
    for row in rows:
        if doc := normalise_doc(row.doc_number, row.airline):
            found[doc] = row
    return {doc: row for doc, row in found.items() if row.report_date <= end}


def _origins(db: Session, agency_id: int, docs: Sequence[str]) -> dict[str, Any]:
    """``{ticket number: (partner id, tickets)}`` of the active sales holding these tickets now. It
    starts from the ticket numbers (``uq_sale_tickets_agency_doc_number``), then reads the sale
    and its current version by their keys."""
    if not docs:
        return {}
    held = (
        select(SaleTicket.doc_number, SaleTicket.sale_id)
        .where(SaleTicket.agency_id == agency_id, SaleTicket.doc_number.in_(sorted(docs)))
        .subquery("held")
    )
    rows = db.execute(
        select(held.c.doc_number, SaleVersion.partner_id, SaleVersion.tickets)
        .select_from(held)
        .join(Sale, and_(Sale.agency_id == agency_id, Sale.id == held.c.sale_id))
        .join(
            SaleVersion,
            and_(
                SaleVersion.agency_id == agency_id,
                SaleVersion.sale_id == Sale.id,
                SaleVersion.version_no == Sale.current_version,
            ),
        )
        .where(Sale.status == SALE_ACTIVE)
    )
    return {row.doc_number: row for row in rows}


def _refunds(
    db: Session, agency_id: int, start: date, end: date
) -> tuple[list[_Refund], list[date]]:
    """The refunds dated between two days, each with its line of every breakdown, and the dates of
    those without a usable amount (they count nothing)."""
    lines = _refund_lines(db, agency_id, start, end)
    origins = _origins(db, agency_id, list(lines))
    found: list[_Refund] = []
    without: list[date] = []
    for doc, line in sorted(lines.items()):
        side: int | str = UNKNOWN
        if (origin := origins.get(doc)) is not None:
            tickets = lines_from_json(origin.tickets)
            if any(_doc(t) == doc and t.trnc == TRNC_RFND for t in tickets):
                continue  # typed as a sale: that sale counts it (``_count``)
            side = DIRECT if origin.partner_id is None else origin.partner_id
        if not line.total_doc:
            without.append(line.report_date)
            continue
        airline = line.airline.strip() or NO_AIRLINE
        figures = _refund_figures([line.total_doc])
        found.append(_Refund(line.report_date, line.staff_sign.strip(), airline, side, figures))
    return found, without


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


def build_report(
    db: Session, actor: User, period: Period, *, today: date, totals_only: bool = False
) -> Report:
    """The report of ``period`` for the actor's agency; ``ReportForbidden`` for anybody but the
    manager (nothing is read).

    ``totals_only`` (« Résumé du matin ») counts exactly the same totals, sales to correct and
    refunds without an amount, but reads nothing that only names or checks: not the earlier
    versions of the sales (``unchanged_prices`` is empty), nor the owners of the signs or the
    partners' names (the breakdowns and the sales to correct carry the fallback labels)."""
    if not permissions.can_see_sales_report(actor):
        raise ReportForbidden(NO_PERMISSION)
    agency_id = actor.agency_id
    previous = period.previous()
    # Both periods at once: they touch each other.
    rows = [
        (row, lines_from_json(row.tickets))
        for row in _sales_between(db, agency_id, previous.start, period.end)
    ]
    history = {} if totals_only else _history(db, agency_id, previous.start, period.end)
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
    to_fix: list[tuple[Any, str]] = []
    unchanged: list[tuple[Any, tuple[Decimal, Decimal, Decimal]]] = []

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
            to_fix.append((row, sale.to_correct))
        if not sale.counted:
            continue
        if row.id in history and not sale.to_correct:
            current = _Version(0, row.ag_kind, row.pb, tuple(tickets))
            if (found := _unchanged_price(history[row.id], current)) is not None:
                unchanged.append((row, found))
        has_commission = has_commission or sale.figures.commission != 0
        side = DIRECT if row.partner_id is None else row.partner_id
        add(row.day, row.staff_sign, sale.airline, side, sale.figures)
    refunds, without_amount = _refunds(db, agency_id, previous.start, period.end)
    for refund in refunds:
        add(refund.day, refund.sign, refund.airline, refund.side, refund.figures)

    owners = {} if totals_only else repository.sign_owners(db, agency_id)
    names = {} if totals_only else _partner_names(db, agency_id)
    airlines = _by_revenue(
        Line(code, airline_name(code), f)
        for code, f in by_airline.found.items()
        if code and code != NO_AIRLINE
    )
    if NO_AIRLINE in by_airline.found:
        airlines += (Line(NO_AIRLINE, NO_AIRLINE_LABEL, by_airline.found[NO_AIRLINE]),)
    if "" in by_airline.found:  # last, whatever its amount: it is not an airline
        airlines += (Line("", SEVERAL_AIRLINES, by_airline.found[""]),)
    sides = by_side.found
    partners = [(pid, f) for pid, f in sides.items() if isinstance(pid, int)]
    open_days = _open_days(db, agency_id, previous.start, period.end, today)

    def order(item: tuple[Any, Any]) -> tuple[bool, date, int]:
        return (item[0].day < period.start, item[0].day, item[0].id)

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
            ToCorrect(
                row.id,
                row.day,
                row.staff_sign,
                owners.get(row.staff_sign, UNASSIGNED),
                row.pb,
                action,
                row.day < period.start,
            )
            for row, action in sorted(to_fix, key=order)
        ),
        unchanged_prices=tuple(
            UnchangedPrice(
                row.id,
                row.day,
                row.staff_sign,
                owners.get(row.staff_sign, UNASSIGNED),
                old_pb,
                row.pb,
                removed,
                may_add,
                row.day < period.start,
            )
            for row, (old_pb, removed, may_add) in sorted(unchanged, key=order)
        ),
        refunds_without_amount=sum(1 for d in without_amount if d >= period.start),
        previous_refunds_without_amount=sum(1 for d in without_amount if d < period.start),
    )

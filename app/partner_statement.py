"""The partner statement (« relevé de compte partenaire ») as an Excel workbook (phase F, slice
F3; the layout of phase G, slice G0: the sheet the partner agencies already know, plan doc 17).

One workbook is one month of one partner, on one tab (« OCT »): the half-months side by side, each
with its table (DATE, SEQ NO, A/L, DOC NM, TOTAL DOC, PAX NAME, AS, TRNC, RLOC, Frais, P.T), its
totals box (TT PT, TT DOC) and its ledger (previous balance, payments, Solde, Solde net).
Downloading the first half gives the left block; downloading the second gives both. A half the
account does not have is left out, and the other one takes the left place.

**Where the figures come from.**

* A **closed** half is built ONLY from its frozen row: the lines from ``row.snapshot`` and the
  totals from the columns written by the close (``from_snapshot``). Nothing live is read for it,
  so a sale corrected after the close never changes the statement already sent (the difference
  is a ``CORRECTION`` line of the open half). The snapshot is checked to add up to the frozen
  totals; a snapshot that does not is refused (``StatementError``), never printed. Only the
  snapshots of the halves printed are read (the account defers the others). A closed half
  without its close date is refused too: a closed half never says « PROVISOIRE ». SEQ NO and
  AS are in the snapshots written since G0: on an older one these cells stay blank, they are
  never filled from live data.
* An **open** half is read from the live account (``_from_live``) and marked « PROVISOIRE » in its
  title and, when it is the half asked for, in the file name.
* The second half must open on what the first one left to pay, or nothing is printed.

**Signs.** In the application a balance is positive when the partner owes. The sheet keeps the
partners' own convention: « Solde » = payments − previous balance, « Solde net » = « Solde » − the
half's P.T, NEGATIVE when the partner owes; the last line says it in words. A previous balance
in the partner's favour is a negative debit.

**Manual lines** (ADM, refund, change fee, adjustment, correction) are rows of the ticket table,
after the tickets: their amount is in TOTAL DOC and in P.T, with no fee, so TT DOC and TT PT
count them. The partner receives this file: a line that does not count (rejected, or still waiting
for a decision) is NOT on it.

**Correction lines** never show the sale's internal id: « Vente #12 … » becomes « Billet
3940000001 : vente … » with the ticket numbers of the sale (frozen in the snapshot since G0, read
live for an open half), or « Vente … » when there are none.

**« Pour payer ».** Under the last sentence of the newest half: bank and account, Bankily,
Masrvi, Sedad, phones and NIF from « Coordonnées de l'agence », only those filled in, and no
block when none is. Nothing of the block above moves.

**Formula injection.** Every text that a person typed (the names, the passenger, the reasons, the
references) is first cleaned by ``clean_text`` (bidi overrides, zero-width characters and the
byte-order mark removed), then goes through ``export_apres.neutralise`` (a leading ``= + - @``,
tab or CR, even behind blanks such as U+3000, gets an apostrophe; characters XML cannot hold
are dropped) and is forced to a string cell. Amounts and dates are numbers and dates, never
text; nothing is a formula.

**Formatting.** Amounts are ``Decimal`` from end to end and written as numbers (``#,##0``, or
``#,##0.00`` for an amount with cents: a cent is never hidden); dates are real dates shown
``d-mmm``. Landscape A4, one page wide, the headings repeated on every page.

Who: manager and accountant (``permissions.can_export_partner_statement``); the agency is always
the actor's own (a partner of another agency is not found). This module only reads.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from typing import Any, Final

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import agency_details, partner_book, permissions
from app.errors import UserError
from app.export_apres import MONEY_FORMAT, XLSX_MEDIA_TYPE, neutralise
from app.formatting import date_fr, day_month_fr, money_fr
from app.models import (
    ENTRY_ADM,
    ENTRY_CORRECTION,
    ENTRY_RFND,
    ENTRY_SOURCE_AMADEUS,
    PERIOD_CLOSED,
    Agency,
    AgencyDetails,
    PartnerPeriod,
    User,
)
from app.parsing.amadeus import clean_text
from app.partner_accounts import report_seq_numbers, seq_of
from app.partner_book import KIND_LABELS, METHOD_LABELS, PeriodView, correction_doc_numbers
from app.partner_ledger import CENT, ZERO

PROVISIONAL: Final = "PROVISOIRE"
TICKET_HEAD: Final = (
    "DATE", "SEQ NO", "A/L", "DOC NM", "TOTAL DOC", "PAX NAME", "AS", "TRNC", "RLOC",
    "Frais", "P.T",
)  # fmt: skip
OWED: Final = "Reste à payer à {agency} : {amount} {currency}"  # the partner owes
CREDIT: Final = "Crédit en faveur de {partner} : {amount} {currency}"
SETTLED: Final = "Compte soldé"
ADM_LABEL: Final = "Pénalité compagnie (ADM)"
PAY_TITLE: Final = "Pour payer"
_SALE_ID = re.compile(r"^Vente #\d+ ")  # the start of ``partner_book.CORRECTION_REASON``
REFUND_LABEL: Final = "Remboursement"
DATE_FORMAT: Final = "d-mmm"
WHOLE_FORMAT: Final = "#,##0"
MONTH_TABS: Final = (
    "JAN", "FEV", "MARS", "AVR", "MAI", "JUIN", "JUIL", "AOUT", "SEPT", "OCT", "NOV", "DEC",
)  # fmt: skip

# Where things are: a half is a block of 17 columns, the next one starts two columns further.
FIRST_COL: Final = 2
BLOCK_STEP: Final = 19
BOX_OFFSET: Final = 13  # the totals box and the ledger, from the block's first column
HALF_TITLE_ROW: Final = 3
HEAD_ROW: Final = 4
TOTALS_ROW: Final = 5
LEDGER_ROW: Final = 10
TABLE_WIDTHS: Final = (9, 9, 6, 13, 12, 30, 9, 12, 10, 11, 12, 3, 3)
BOX_WIDTHS: Final = (17, 12, 12, 12)
NOTE_WRAP: Final = 28  # a payment's note longer than this wraps inside its column
PAX_WRAP: Final = 30

NO_PERMISSION = "Seuls le gérant et le comptable téléchargent les relevés des partenaires."
NOT_FOUND = "Période introuvable."
BAD_SNAPSHOT = "Le relevé figé de cette période est illisible ou ne correspond pas à ses totaux."

_BLUE = PatternFill("solid", fgColor="FF4472C4")
_BAND = PatternFill("solid", fgColor="FFD9E1F2")
_ORANGE = PatternFill("solid", fgColor="FFED7D31")
_WHITE = Font(bold=True, color="FFFFFFFF")
_BOLD = Font(bold=True)
_ITALIC = Font(italic=True)
_SIDE = Side(style="thin", color="FFB4C6E7")
_BOX = Border(left=_SIDE, right=_SIDE, top=_SIDE, bottom=_SIDE)


class StatementError(UserError):
    """The statement cannot be built: a frozen period that does not add up (never printed).
    ``period_id`` names the frozen row when there is one (for the log line, never shown);
    ``half`` the dates of the half that cannot be printed (shown on the 409 page)."""

    period_id: int | None = None
    half: tuple[date, date] | None = None


class StatementNotFound(StatementError):
    """No such period for this partner (a 404)."""


class StatementForbidden(StatementError):
    """The actor may not download a statement (a 403)."""


@dataclass(frozen=True)
class TicketRow:
    day: date
    seq_no: str  # "" when the Amadeus report has no line for the ticket, or before G0
    airline: str  # the numeric code, as in the report
    doc_number: str
    cost: Decimal
    passenger: str
    sign: str  # the agent sign of the sale; "" before G0
    trnc: str
    pnr: str
    fee: Decimal
    pt: Decimal  # cost + fee


@dataclass(frozen=True)
class EntryRow:
    day: date
    kind: str  # the kind's code, shown under TRNC
    label: str  # what the partner reads, shown under PAX NAME
    counted: bool  # a line that does not count is never printed
    amount: Decimal  # signed


@dataclass(frozen=True)
class PaymentRow:
    day: date
    method: str  # the method's French label
    reference: str
    amount: Decimal


@dataclass(frozen=True)
class Body:
    """The lines and the totals of one half-month."""

    tickets: tuple[TicketRow, ...]
    entries: tuple[EntryRow, ...]
    payments: tuple[PaymentRow, ...]
    opening: Decimal
    sales_total: Decimal
    entries_total: Decimal
    payments_total: Decimal
    closing: Decimal

    @property
    def printed_entries(self) -> tuple[EntryRow, ...]:
        return tuple(e for e in self.entries if e.counted)

    @property
    def tt_doc(self) -> Decimal:
        return sum((t.cost for t in self.tickets), ZERO) + self.entries_total

    @property
    def tt_pt(self) -> Decimal:
        return self.sales_total + self.entries_total


@dataclass(frozen=True)
class Half:
    start: date
    end: date
    provisional: bool  # an open half, from the live account
    closed_on: date | None
    period_id: int | None  # the frozen row of a closed half
    body: Body


@dataclass(frozen=True)
class Statement:
    """One month of one partner up to the half asked for, which is the last of ``halves``."""

    agency_name: str
    currency: str
    partner_id: int
    partner_name: str
    halves: tuple[Half, ...]
    pay_lines: tuple[str, ...] = ()  # « Pour payer », from the agency's details

    @property
    def asked(self) -> Half:
        return self.halves[-1]

    @property
    def start(self) -> date:
        return self.asked.start

    @property
    def end(self) -> date:
        return self.asked.end

    @property
    def provisional(self) -> bool:
        return self.asked.provisional

    @property
    def period_id(self) -> int | None:
        return self.asked.period_id

    @property
    def closing(self) -> Decimal:
        return self.asked.body.closing


# --- the figures ----------------------------------------------------------------------------------


def _amount(raw: object) -> Decimal:
    if not isinstance(raw, str | int | Decimal) or isinstance(raw, bool):
        raise StatementError(BAD_SNAPSHOT)
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise StatementError(BAD_SNAPSHOT) from None
    if not value.is_finite():
        raise StatementError(BAD_SNAPSHOT)
    return value.quantize(CENT)


def _day(raw: object) -> date:
    if not isinstance(raw, str):
        raise StatementError(BAD_SNAPSHOT)
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise StatementError(BAD_SNAPSHOT) from None


def _str(raw: object) -> str:
    return raw if isinstance(raw, str) else ""


def _docs(raw: object) -> tuple[str, ...]:
    """A correction's frozen ticket numbers; absent (before G0) or malformed gives none."""
    if not isinstance(raw, list):
        return ()
    return tuple(d for d in raw if isinstance(d, str))


def _list(raw: object) -> list[Mapping[str, Any]]:
    if not isinstance(raw, list) or not all(isinstance(item, Mapping) for item in raw):
        raise StatementError(BAD_SNAPSHOT)
    return raw


def _correction_label(reason: str, doc_numbers: tuple[str, ...]) -> str:
    """A correction's text without the sale's internal id: « Billet(s) <numbers> : vente
    modifiée après … », or « Vente modifiée après … » without ticket numbers."""
    text = _SALE_ID.sub("Vente ", reason) if reason else KIND_LABELS[ENTRY_CORRECTION]
    docs = [d for d in (clean_text(d) for d in doc_numbers) if d]
    if not docs:
        return text
    word = "Billet" if len(docs) == 1 else "Billets"
    tail = text[:1].lower() + text[1:] if text.startswith("Vente ") else text
    return f"{word} {', '.join(docs)} : {tail}"


def _label(
    kind: str, source: str, reason: str, doc_number: str, doc_numbers: tuple[str, ...] = ()
) -> str:
    """What the partner reads for a manual line: what it is, then the reason typed for it. The
    reason of a refund proposed from Amadeus is the application's own note to the accountant
    (« montant Amadeus, à vérifier »): the ticket number is shown instead. A correction's reason
    says it all already, once its sale is named by its tickets (``doc_numbers``)."""
    reason, doc_number = clean_text(reason), clean_text(doc_number)
    if kind == ENTRY_CORRECTION:
        return _correction_label(reason, doc_numbers)
    label = {ENTRY_ADM: ADM_LABEL, ENTRY_RFND: REFUND_LABEL}.get(kind) or KIND_LABELS.get(
        kind, kind
    )
    if doc_number:
        label = f"{label} {doc_number}"
    if reason and source != ENTRY_SOURCE_AMADEUS:
        label = f"{label} : {reason}"
    return label


def _checked(body: Body) -> Body:
    """The lines add up to the totals and the totals to the new balance; else StatementError."""
    if (
        sum((t.pt for t in body.tickets), ZERO) != body.sales_total
        or sum((e.amount for e in body.entries if e.counted), ZERO) != body.entries_total
        or sum((p.amount for p in body.payments), ZERO) != body.payments_total
        or body.opening + body.sales_total + body.entries_total - body.payments_total
        != body.closing
    ):
        raise StatementError(BAD_SNAPSHOT)
    return body


def from_snapshot(row: PartnerPeriod, snapshot: Mapping[str, Any] | None) -> Body:
    """The body of a CLOSED period from its frozen row only: the totals written by the close and
    the lines of its snapshot (which must agree with them)."""
    frozen = (
        row.opening_balance,
        row.sales_total,
        row.entries_total,
        row.payments_total,
        row.closing_balance,
    )
    if row.status != PERIOD_CLOSED or snapshot is None or any(v is None for v in frozen):
        raise StatementError(BAD_SNAPSHOT)
    opening, sales_total, entries_total, payments_total, closing = (
        Decimal(v).quantize(CENT) for v in frozen if v is not None
    )
    try:
        stored = tuple(
            _amount(snapshot[k])
            for k in ("opening", "sales_total", "entries_total", "payments_total", "closing")
        )
        tickets = tuple(
            TicketRow(
                day=_day(sale["day"]),
                seq_no=_str(t.get("seq_no")),  # absent from a snapshot older than G0
                airline=_str(t.get("airline")),
                doc_number=_str(t.get("doc_number")),
                cost=_amount(t["total_doc"]),
                passenger=_str(t.get("pax_name")),
                sign=_str(sale.get("staff_sign")),  # likewise
                trnc=_str(t.get("trnc")),
                pnr=_str(t.get("rloc")),
                fee=_amount(sale["fee"]),
                pt=_amount(t["total_doc"]) + _amount(sale["fee"]),
            )
            for sale in _list(snapshot["sales"])
            for t in _list(sale["tickets"])
        )
        entries = tuple(
            EntryRow(
                _day(e["date"]),
                _str(e.get("kind")),
                _label(
                    _str(e.get("kind")),
                    _str(e.get("source")),
                    _str(e.get("reason")),
                    _str(e.get("doc_number")),
                    _docs(e.get("doc_numbers")),
                ),
                e.get("counted") is True,
                _amount(e["amount"]),
            )
            for e in _list(snapshot["entries"])
        )
        payments = tuple(
            PaymentRow(
                _day(p["date"]),
                METHOD_LABELS.get(_str(p.get("method")), _str(p.get("method"))),
                _str(p.get("reference")),
                _amount(p["amount"]),
            )
            for p in _list(snapshot["payments"])
        )
    except (KeyError, TypeError, AttributeError):
        raise StatementError(BAD_SNAPSHOT) from None
    if stored != (opening, sales_total, entries_total, payments_total, closing):
        raise StatementError(BAD_SNAPSHOT)
    return _checked(
        Body(
            tickets,
            entries,
            payments,
            opening,
            sales_total,
            entries_total,
            payments_total,
            closing,
        )  # fmt: skip
    )


def _from_live(db: Session, agency_id: int, period: PeriodView) -> Body:
    """The body of an OPEN period, as the account computes it now."""
    totals = period.totals
    if totals is None:  # pragma: no cover - an open period always has its live totals
        raise StatementError(BAD_SNAPSHOT)
    seq_numbers = report_seq_numbers(db, agency_id, period.sales)
    tickets = tuple(
        TicketRow(
            day=line.day,
            seq_no=seq_of(seq_numbers, line.day, t),
            airline=t.airline,
            doc_number=t.doc_number,
            cost=t.total_doc,
            passenger=t.pax_name,
            sign=line.staff_sign,
            trnc=t.trnc,
            pnr=t.rloc,
            fee=line.fee,
            pt=t.total_doc + line.fee,
        )
        for line in period.sales
        for t in line.tickets
    )
    sale_docs = correction_doc_numbers(db, agency_id, period.entries)
    entries = tuple(
        EntryRow(
            e.entry.entry_date,
            e.entry.kind,
            _label(
                e.entry.kind,
                e.entry.source,
                e.entry.reason or "",
                e.entry.doc_number or "",
                sale_docs.get(e.entry.sale_id, ()) if e.entry.sale_id is not None else (),
            ),
            e.counted,
            e.entry.amount,
        )
        for e in period.entries
    )
    payments = tuple(
        PaymentRow(p.paid_on, METHOD_LABELS.get(p.method, p.method), p.reference or "", p.amount)
        for p in period.payments
    )
    return _checked(
        Body(
            tickets,
            entries,
            payments,
            totals.opening,
            totals.sales_total,
            totals.entries_total,
            totals.payments_total,
            totals.closing,
        )  # fmt: skip
    )


def closed_date(row: PartnerPeriod) -> date:
    """The day a closed period was closed; ``StatementError`` when the row has none (a closed
    statement is never printed without it, and never as « PROVISOIRE »)."""
    if row.status != PERIOD_CLOSED or row.closed_at is None:
        raise StatementError(BAD_SNAPSHOT)
    return row.closed_at.date()


def _snapshot_of(db: Session, agency_id: int, period_id: int) -> Mapping[str, Any] | None:
    """The snapshot of one period row, read on its own (the account defers every snapshot)."""
    found: Mapping[str, Any] | None = db.scalar(
        select(PartnerPeriod.snapshot).where(
            PartnerPeriod.agency_id == agency_id, PartnerPeriod.id == period_id
        )
    )
    return found


def _half(db: Session, agency_id: int, period: PeriodView) -> Half:
    """One half-month of the sheet: a closed one from its frozen row, an open one live."""
    row = period.row
    try:
        if not period.closed or row is None:
            body = _from_live(db, agency_id, period)
            return Half(period.start, period.end, True, None, None, body)
        closed_on = closed_date(row)
        body = from_snapshot(row, _snapshot_of(db, agency_id, row.id))
    except StatementError as exc:
        exc.period_id = row.id if row is not None else None
        exc.half = (period.start, period.end)
        raise
    return Half(period.start, period.end, False, closed_on, row.id, body)


def _check_carried(halves: tuple[Half, ...]) -> None:
    """Each half opens on what the one before it left to pay; else ``StatementError``."""
    for before, after in pairwise(halves):
        if after.body.opening != before.body.closing:
            error = StatementError(BAD_SNAPSHOT)
            error.period_id = after.period_id or before.period_id
            error.half = (after.start, after.end)
            raise error


def statement_for(
    db: Session, actor: User, partner_id: int, start: date, *, today: date
) -> Statement:
    """The statement of the period of ``partner_id`` (of the actor's agency) starting on
    ``start``, with the first half of the same month before it when ``start`` is the second
    one and the account has both. ``partner_book.AccountNotFound`` for a partner that is not the
    agency's, ``StatementNotFound`` for a period that does not exist."""
    if not permissions.can_export_partner_statement(actor):
        raise StatementForbidden(NO_PERMISSION)
    # The snapshots stay deferred: only those of the halves printed are read, below.
    acc = partner_book.get_account(db, actor, partner_id, today, snapshots=False)
    if not any(p.start == start for p in acc.periods):
        raise StatementNotFound(NOT_FOUND)
    halves = tuple(
        _half(db, actor.agency_id, p)
        for p in acc.periods  # oldest first
        if start.replace(day=1) <= p.start <= start
    )
    _check_carried(halves)
    agency = db.scalars(select(Agency).where(Agency.id == actor.agency_id)).one()
    details = agency_details.get_details(db, actor.agency_id)
    return Statement(
        agency_name=agency_details.header_lines(details, agency.name)[0],
        currency=agency.currency,
        partner_id=acc.partner.id,
        partner_name=acc.partner.name,
        halves=halves,
        pay_lines=pay_lines(details),
    )


def pay_lines(details: AgencyDetails | None) -> tuple[str, ...]:
    """The lines of « Pour payer », in order; only what is filled in (none without details).
    Each starts with its label, so a typed value never starts a cell."""
    if details is None:
        return ()

    def joined(*parts: tuple[str, str | None]) -> str:
        return " · ".join(f"{label} : {v}" for label, raw in parts if (v := clean_text(raw or "")))

    lines = (
        # One detail per line: a line stays inside the four columns of the ledger, which is
        # where the page ends for the newest half.
        joined(("Banque", details.bank_name)),
        joined(("Compte", details.bank_account)),
        joined(("Bankily", details.bankily)),
        joined(("Masrvi", details.masrvi)),
        joined(("Sedad", details.sedad)),
        joined(("Tél.", details.phones)),
        joined(("NIF", details.nif)),
    )
    return tuple(line for line in lines if line)


def half_label(half: tuple[date, date]) -> str:
    """« du 1 au 15 octobre 2026 »: a half named for the 409 page."""
    return f"du {half[0].day} au {date_fr(half[1])}"


def statement_filename(statement: Statement) -> str:
    """``releve-partenaire-<id>-<start>-<end>.xlsx`` (``-PROVISOIRE`` for an open period): ids
    and dates only, never a name."""
    suffix = f"-{PROVISIONAL}" if statement.provisional else ""
    return (
        f"releve-partenaire-{statement.partner_id}-{statement.start.isoformat()}-"
        f"{statement.end.isoformat()}{suffix}.xlsx"
    )


# --- the workbook ---------------------------------------------------------------------------------


class _Sheet:
    """Writes one styled cell at a time; a typed text can only become a string cell."""

    def __init__(self, ws: Worksheet) -> None:
        self.ws = ws

    def _styled(
        self, row: int, col: int, font: Font | None, fill: PatternFill | None, box: bool
    ) -> Any:
        cell = self.ws.cell(row=row, column=col)
        if font is not None:
            cell.font = font
        if fill is not None:
            cell.fill = fill
        if box:
            cell.border = _BOX
        return cell

    def text(
        self,
        row: int,
        col: int,
        value: str,
        *,
        font: Font | None = None,
        fill: PatternFill | None = None,
        box: bool = True,
        center: bool = False,
        wrap_over: int | None = None,
    ) -> None:
        cell = self._styled(row, col, font, fill, box)
        # Bidi overrides, zero-width characters and the byte-order mark go first (they could
        # hide or reorder what the partner reads), then a formula start is neutralised.
        clean = neutralise(clean_text(value))
        if not clean:
            return
        cell.value = clean
        cell.data_type = "s"  # a string cell, whatever the text looks like
        if center:
            cell.alignment = Alignment(horizontal="center")
        elif wrap_over is not None and len(clean) > wrap_over:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    def money(
        self,
        row: int,
        col: int,
        value: Decimal,
        *,
        font: Font | None = None,
        fill: PatternFill | None = None,
    ) -> None:
        cell = self._styled(row, col, font, fill, True)
        amount = value.quantize(CENT)
        cell.value = amount
        whole = amount == amount.to_integral_value()
        cell.number_format = WHOLE_FORMAT if whole else MONEY_FORMAT

    def day(self, row: int, col: int, value: date, *, fill: PatternFill | None = None) -> None:
        cell = self._styled(row, col, None, fill, True)
        cell.value = value
        cell.number_format = DATE_FORMAT

    def blank(self, row: int, col: int, *, fill: PatternFill | None = None) -> None:
        self._styled(row, col, None, fill, True)


def _half_title(half: Half) -> str:
    title = f"Du {half.start.day} au {day_month_fr(half.end)}"
    if half.provisional:
        return f"{title} — {PROVISIONAL}"
    if half.closed_on is None:  # a closed half is never shown as provisional
        raise StatementError(BAD_SNAPSHOT)
    return title


def _table(sheet: _Sheet, left: int, body: Body) -> None:
    """The tickets, then the manual lines that count, then their totals."""
    for n, title in enumerate(TICKET_HEAD):
        sheet.text(HEAD_ROW, left + n, title, font=_WHITE, fill=_BLUE, center=True)
    row = HEAD_ROW + 1
    for t in body.tickets:
        fill = _BAND if row % 2 else None
        sheet.day(row, left, t.day, fill=fill)
        sheet.text(row, left + 1, t.seq_no, fill=fill)
        sheet.text(row, left + 2, t.airline, fill=fill)
        sheet.text(row, left + 3, t.doc_number, fill=fill)
        sheet.money(row, left + 4, t.cost, fill=fill)
        sheet.text(row, left + 5, t.passenger, fill=fill)
        sheet.text(row, left + 6, t.sign, fill=fill)
        sheet.text(row, left + 7, t.trnc, fill=fill)
        sheet.text(row, left + 8, t.pnr, fill=fill)
        sheet.money(row, left + 9, t.fee, fill=fill)
        sheet.money(row, left + 10, t.pt, fill=fill)
        row += 1
    for e in body.printed_entries:
        fill = _BAND if row % 2 else None
        sheet.day(row, left, e.day, fill=fill)
        for n in (1, 2, 3, 6, 8, 9):  # no ticket, no fee
            sheet.blank(row, left + n, fill=fill)
        sheet.money(row, left + 4, e.amount, fill=fill)
        sheet.text(row, left + 5, e.label, fill=fill, wrap_over=PAX_WRAP)
        sheet.text(row, left + 7, e.kind, fill=fill)
        sheet.money(row, left + 10, e.amount, fill=fill)
        row += 1
    sheet.text(row, left + 3, "Total", font=_BOLD)
    sheet.money(row, left + 4, body.tt_doc, font=_BOLD)
    sheet.money(row, left + 9, body.tt_pt - body.tt_doc, font=_BOLD)
    sheet.money(row, left + 10, body.tt_pt, font=_BOLD)


def _box(sheet: _Sheet, left: int, body: Body, statement: Statement) -> int:
    """The totals box and the ledger, in the partners' sign: negative when the partner owes.
    Returns the row of the closing sentence."""
    sheet.text(TOTALS_ROW, left, "TT PT", font=_WHITE, fill=_BLUE, center=True)
    sheet.text(TOTALS_ROW, left + 1, "TT DOC", font=_WHITE, fill=_BLUE, center=True)
    sheet.money(TOTALS_ROW + 1, left, body.tt_pt, font=_BOLD)
    sheet.money(TOTALS_ROW + 1, left + 1, body.tt_doc, font=_BOLD)
    for n, title in enumerate(("Date", "Credit", "Debit")):
        sheet.text(LEDGER_ROW, left + n, title, font=_WHITE, fill=_ORANGE, center=True)
    row = LEDGER_ROW + 1
    sheet.text(row, left, "Solde précédent")
    sheet.blank(row, left + 1)
    sheet.money(row, left + 2, body.opening)
    for p in body.payments:
        row += 1
        sheet.day(row, left, p.day)
        sheet.money(row, left + 1, p.amount)
        sheet.blank(row, left + 2)
        method, reference = clean_text(p.method), clean_text(p.reference)
        note = f"{method} · {reference}" if reference else method
        sheet.text(row, left + 3, note, box=False, wrap_over=NOTE_WRAP)
    row += 2
    sheet.text(row, left, "Total", font=_BOLD)
    sheet.money(row, left + 1, body.payments_total, font=_BOLD)
    sheet.money(row, left + 2, body.opening, font=_BOLD)
    sheet.text(row + 1, left + 1, "Solde", font=_BOLD)
    sheet.money(row + 1, left + 2, body.payments_total - body.opening, font=_BOLD)
    net = body.payments_total - body.opening - body.tt_pt  # = −closing (``_checked``)
    sheet.text(row + 2, left, "Solde net", font=_WHITE, fill=_ORANGE)
    sheet.money(row + 2, left + 1, net, font=_WHITE, fill=_ORANGE)
    sheet.text(row + 3, left, _ending(net, statement), font=_ITALIC, box=False)
    return row + 3


def _pay_block(sheet: _Sheet, row: int, left: int, lines: tuple[str, ...]) -> None:
    """« Pour payer » from ``row`` down; nothing at all without a line."""
    if not lines:
        return
    sheet.text(row, left, PAY_TITLE, font=_BOLD, box=False)
    for n, line in enumerate(lines, start=1):
        sheet.text(row + n, left, line, box=False)


def _ending(net: Decimal, statement: Statement) -> str:
    """The net balance in words. The agency is named: several agencies use the application."""
    if net == 0:
        return SETTLED
    return (OWED if net < 0 else CREDIT).format(
        agency=clean_text(statement.agency_name),
        partner=clean_text(statement.partner_name),
        amount=money_fr(abs(net)),
        currency=statement.currency,
    )


def build_statement_xlsx(statement: Statement) -> bytes:
    """The workbook of ``statement`` as bytes (pure: no database)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None  # noqa: S101 - a new workbook always has an active sheet
    ws.title = MONTH_TABS[statement.start.month - 1]
    sheet = _Sheet(ws)
    month = date_fr(statement.start).split(" ", 1)[1].capitalize()  # « Octobre 2026 »
    # Each typed part is cleaned on its own, so a blank or an invisible character at its edge
    # does not survive inside the joined title.
    agency, partner = clean_text(statement.agency_name), clean_text(statement.partner_name)
    title = f"{agency} — Compte : {partner} — {month}"
    sheet.text(1, FIRST_COL, title, font=Font(bold=True, size=13), box=False)
    ws.column_dimensions["A"].width = 2
    for n, half in enumerate(statement.halves):
        left = FIRST_COL + n * BLOCK_STEP
        sheet.text(HALF_TITLE_ROW, left, _half_title(half), font=_BOLD, box=False)
        _table(sheet, left, half.body)
        last = _box(sheet, left + BOX_OFFSET, half.body, statement)
        if half is statement.asked:  # the newest half
            _pay_block(sheet, last + 2, left + BOX_OFFSET, statement.pay_lines)
        for offset, width in enumerate(TABLE_WIDTHS + BOX_WIDTHS):
            ws.column_dimensions[get_column_letter(left + offset)].width = width
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0  # as many pages long as needed
    ws.print_title_rows = f"1:{HEAD_ROW}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


__all__ = [
    "PROVISIONAL",
    "XLSX_MEDIA_TYPE",
    "Body",
    "EntryRow",
    "Half",
    "PaymentRow",
    "Statement",
    "StatementError",
    "StatementForbidden",
    "StatementNotFound",
    "TicketRow",
    "build_statement_xlsx",
    "closed_date",
    "half_label",
    "pay_lines",
    "from_snapshot",
    "statement_filename",
    "statement_for",
]

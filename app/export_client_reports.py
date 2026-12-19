"""« Factures impayées » and « Situation de client » as Excel workbooks (phase G4): what the
pages show, nothing more. P.B only, never a cost or a profit.

Pure: the service's result in, bytes out. Amounts are ``Decimal`` written as numbers, dates real
dates, nothing is a formula: every text a person typed (client and passenger names, the agency's
name, a payment's reference) is cleaned (``clean_text``), goes through
``export_apres.neutralise`` (a text starting with ``=``, ``+``, ``-`` or ``@`` gets a leading
``'``) and is forced to a string cell, as the other exports do. File names hold dates and the
client's code only, never a name.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Final

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from app.client_invoices import STATUS_LABELS
from app.client_openings import OpeningDebts
from app.client_reports import (
    RECOMPUTED_NOTE,
    TO_CHECK,
    SituationPage,
    UnpaidList,
    UnpaidRow,
    period_text,
    statement_lines,
)
from app.export_apres import MONEY_FORMAT, XLSX_MEDIA_TYPE, neutralise
from app.formatting import date_fr
from app.parsing.amadeus import clean_text

DATE_FORMAT: Final = "dd/mm/yyyy"
UNPAID_TITLE: Final = "FACTURES IMPAYÉES"
SITUATION_TITLE: Final = "SITUATION DE CLIENT"
APART_TITLE: Final = "À annuler par un avoir (hors totaux, ne pas relancer)"
OPENINGS_TITLE: Final = "Soldes d'ouverture (hors factures, hors totaux)"
OPENINGS_COLUMNS: Final = ("Client", "Code", "Date du solde", "Solde d'ouverture", "Reste")
PENDING: Final = "Annulation en attente du gérant"
TO_CANCEL: Final = "À annuler par un avoir"
UNPAID_COLUMNS: Final = (
    "Client", "Code", "Facture", "Date", "Échéance", "Total", "Payé aujourd'hui",
    "Reste aujourd'hui", "Jours de retard", "Mention",
)  # fmt: skip
SITUATION_COLUMNS: Final = (
    "Date", "Opération", "Référence", "Billets et passagers", "Débit", "Crédit", "Solde",
    "Mention",
)  # fmt: skip
_BOLD = Font(bold=True)
_FILL_HEAD = PatternFill("solid", fgColor="FFD9D9D9")


def unpaid_filename(today: date) -> str:
    return f"factures-impayees-{today.isoformat()}.xlsx"


def situation_filename(found: SituationPage) -> str:
    s = found.situation
    code = "".join(c for c in found.client.code if c.isalnum() or c == "-")
    return f"situation-{code}-{s.start.isoformat()}-{s.end.isoformat()}.xlsx"


def _text(ws: Worksheet, row: int, col: int, value: str, *, bold: bool = False) -> None:
    cell = ws.cell(row=row, column=col)
    cell.value = neutralise(clean_text(value))
    cell.data_type = "s"  # a string cell, whatever the text looks like
    if bold:
        cell.font = _BOLD


def _money(ws: Worksheet, row: int, col: int, value: Decimal, *, bold: bool = False) -> None:
    cell = ws.cell(row=row, column=col)
    cell.value, cell.number_format = value, MONEY_FORMAT
    if bold:
        cell.font = _BOLD


def _date(ws: Worksheet, row: int, col: int, day: date) -> None:
    cell = ws.cell(row=row, column=col)
    cell.value, cell.number_format = day, DATE_FORMAT


def _head(ws: Worksheet, row: int, titles: Sequence[str]) -> None:
    for col, title in enumerate(titles, start=1):
        cell = ws.cell(row=row, column=col, value=title)
        cell.font, cell.fill = _BOLD, _FILL_HEAD
        cell.alignment = Alignment(horizontal="center")


def _widths(ws: Worksheet, widths: Sequence[int]) -> None:
    for n, width in enumerate(widths):
        ws.column_dimensions[chr(ord("A") + n)].width = width


def _new(title: str) -> tuple[openpyxl.Workbook, Worksheet]:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None  # noqa: S101 - a new workbook always has an active sheet
    ws.title = title
    return wb, ws


def _bytes(wb: openpyxl.Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _invoice_row(ws: Worksheet, row: int, r: UnpaidRow, name: str, code: str, note: str) -> None:
    inv = r.invoice
    _text(ws, row, 1, name)
    _text(ws, row, 2, code)
    _text(ws, row, 3, inv.number)
    _date(ws, row, 4, inv.issued_on)
    _date(ws, row, 5, inv.due_on)
    _money(ws, row, 6, inv.total)
    _money(ws, row, 7, r.paid)
    _money(ws, row, 8, r.remaining)
    ws.cell(row=row, column=9, value=r.days_overdue)
    if note:
        _text(ws, row, 10, note)


def build_unpaid_xlsx(
    found: UnpaidList,
    *,
    agency_name: str,
    currency: str,
    openings: OpeningDebts | None = None,
) -> bytes:
    """« Factures impayées »: per client, its invoices and a subtotal, then the total; the
    opening balances still owed (G6: not invoices) and the invoices to cancel apart, out of
    every total."""
    wb, ws = _new("Factures impayées")
    _text(ws, 1, 1, agency_name, bold=True)
    _text(ws, 2, 1, UNPAID_TITLE, bold=True)
    _text(ws, 3, 1, f"Au {date_fr(found.today)} · montants en {currency}")
    _head(ws, 5, UNPAID_COLUMNS)
    ws.freeze_panes = "A6"
    row = 5
    for group in found.groups:
        for r in group.rows:
            row += 1
            _invoice_row(ws, row, r, group.client.name, group.client.code, " · ".join(r.notes))
        row += 1
        _text(ws, row, 1, f"Total {group.client.code}", bold=True)
        _money(ws, row, 6, group.total, bold=True)
        _money(ws, row, 7, group.paid, bold=True)
        _money(ws, row, 8, group.remaining, bold=True)
    row += 1
    _text(ws, row, 1, "Total", bold=True)
    _money(ws, row, 6, found.total, bold=True)
    _money(ws, row, 7, found.paid, bold=True)
    _money(ws, row, 8, found.remaining, bold=True)
    if openings is not None and openings.rows:
        row += 2
        _text(ws, row, 1, OPENINGS_TITLE, bold=True)
        row += 1
        _head(ws, row, OPENINGS_COLUMNS)
        for o in openings.rows:
            row += 1
            _text(ws, row, 1, o.client.name)
            _text(ws, row, 2, o.client.code)
            _date(ws, row, 3, o.as_of)
            _money(ws, row, 4, o.amount)
            _money(ws, row, 5, o.remaining)
        row += 1
        _text(ws, row, 1, "Total", bold=True)
        _money(ws, row, 5, openings.total, bold=True)
    if found.apart:
        row += 2
        _text(ws, row, 1, APART_TITLE, bold=True)
        for r, client in found.apart:
            row += 1
            note = PENDING if r.view.pending is not None else TO_CANCEL
            _invoice_row(ws, row, r, client.name, client.code, note)
    _widths(ws, (30, 14, 16, 12, 12, 14, 16, 16, 14, 44))
    return _bytes(wb)


def build_situation_xlsx(found: SituationPage, *, agency_name: str, currency: str) -> bytes:
    """« Situation de client »: the balance before, every line with the running balance, the
    balance after, then the client's live invoices. A document the client may receive: a
    provisional sale shows « vente à vérifier », not its tickets (``statement_lines``)."""
    wb, ws = _new("Situation")
    s = found.situation
    client = found.client
    _text(ws, 1, 1, agency_name, bold=True)
    _text(ws, 2, 1, SITUATION_TITLE, bold=True)
    _text(ws, 3, 1, f"{client.name} ({client.code})")
    _text(ws, 4, 1, f"Période {period_text(s)} · montants en {currency}")
    _text(ws, 5, 1, RECOMPUTED_NOTE)
    _head(ws, 6, SITUATION_COLUMNS)
    ws.freeze_panes = "A7"
    _text(ws, 7, 2, "Solde au début de la période", bold=True)
    _money(ws, 7, 7, s.opening, bold=True)
    row = 7
    for line in statement_lines(found, for_client=True):
        row += 1
        m = line.move
        _date(ws, row, 1, m.day)
        _text(ws, row, 2, line.label)
        if line.reference:
            _text(ws, row, 3, line.reference)
        if line.to_check:
            _text(ws, row, 4, TO_CHECK)
        elif line.tickets:
            _text(ws, row, 4, ", ".join(f"{d} {p}".strip() for d, p in line.tickets))
        if m.debit:
            _money(ws, row, 5, m.debit)
        if m.credit:
            _money(ws, row, 6, m.credit)
        _money(ws, row, 7, m.balance)
        if line.notes:
            _text(ws, row, 8, " · ".join(line.notes))
    row += 1
    _text(ws, row, 2, "Total de la période", bold=True)
    _money(ws, row, 5, s.debits, bold=True)
    _money(ws, row, 6, s.credits, bold=True)
    row += 1
    _text(ws, row, 2, "Solde à la fin de la période", bold=True)
    _money(ws, row, 7, s.closing, bold=True)
    if found.invoices:
        row += 2
        _text(ws, row, 1, "Factures en cours", bold=True)
        row += 1
        _head(ws, row, ("Facture", "Date", "Échéance", "Total", "Reste aujourd'hui", "Statut"))
        for v in found.invoices:
            row += 1
            _text(ws, row, 1, v.invoice.number)
            _date(ws, row, 2, v.invoice.issued_on)
            _date(ws, row, 3, v.invoice.due_on)
            _money(ws, row, 4, v.invoice.total)
            _money(ws, row, 5, v.remaining_today or Decimal(0))
            _text(ws, row, 6, STATUS_LABELS.get(v.status, v.status))
    _widths(ws, (12, 40, 34, 44, 14, 14, 14, 44))
    return _bytes(wb)


__all__ = [
    "XLSX_MEDIA_TYPE",
    "build_situation_xlsx",
    "build_unpaid_xlsx",
    "situation_filename",
    "unpaid_filename",
]

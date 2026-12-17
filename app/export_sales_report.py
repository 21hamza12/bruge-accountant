"""The « Bilan des ventes » as an Excel workbook: what the page shows, one sheet per table.

Pure: a ``sales_report.Report`` in, bytes out. Amounts are ``Decimal`` written as numbers, nothing
is a formula: every text that a person typed (agency, agent and partner names) is cleaned
(``clean_text``), goes through ``export_apres.neutralise`` and is forced to a string cell. The file
name holds dates only.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Final

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from app.export_apres import MONEY_FORMAT, XLSX_MEDIA_TYPE, neutralise
from app.formatting import NOT_AVAILABLE, date_fr
from app.parsing.amadeus import clean_text
from app.sales_report import ACTION_VOID, Figures, Line, Period, Report

PROVISIONAL: Final = "PROVISOIRE"
TITLE: Final = "BILAN DES VENTES"
DATE_FORMAT: Final = "dd/mm/yyyy"
PERCENT_FORMAT: Final = "0.0%"
COUNT_FORMAT: Final = "#,##0"
REFUNDS_NOTE: Final = (
    "montant Amadeus (rendu par la compagnie, pas ce que le client a reçu), déduit du P.B et du "
    "coût : le profit ne change pas ; la marge est calculée sur le P.B avant remboursements"
)
CURRENT: Final = "Cette période"
PREVIOUS: Final = "Précédente"
PRICE_TEXT: Final = "Saisir le bon prix"
VOID_TEXT: Final = "Annuler la vente (tous les billets sont annulés)"
UNCHANGED_NOTE: Final = (
    "Ventes directes dont un billet a été retiré sans que le P.B baisse d'autant : elles comptent, "
    "vérifiez le prix (le profit peut être surestimé)."
)
TO_CORRECT_NOTE: Final = (
    "Ventes directes avec un billet annulé, hors de tous les chiffres : l'agent doit saisir le "
    "bon prix (modifier la vente, retirer le billet annulé et corriger le P.B) ; si tous les "
    "billets sont annulés, il annule la vente."
)
_BOLD = Font(bold=True)
_FILL_HEAD = PatternFill("solid", fgColor="FFD9D9D9")


def report_filename(report: Report) -> str:
    suffix = f"-{PROVISIONAL}" if report.provisional else ""
    period = report.period
    return f"bilan-ventes-{period.start.isoformat()}-{period.end.isoformat()}{suffix}.xlsx"


def _text(ws: Worksheet, row: int, col: int, value: str, *, bold: bool = False) -> None:
    cell = ws.cell(row=row, column=col)
    cell.value = neutralise(clean_text(value))
    cell.data_type = "s"  # a string cell, whatever the text looks like
    if bold:
        cell.font = _BOLD


def _number(
    ws: Worksheet, row: int, col: int, value: Decimal | int, fmt: str, *, bold: bool = False
) -> None:
    cell = ws.cell(row=row, column=col)
    cell.value = value
    cell.number_format = fmt
    if bold:
        cell.font = _BOLD


def _head(ws: Worksheet, row: int, titles: Sequence[str]) -> None:
    for col, title in enumerate(titles, start=1):
        cell = ws.cell(row=row, column=col, value=title)
        cell.font, cell.fill = _BOLD, _FILL_HEAD
        cell.alignment = Alignment(horizontal="center")


@dataclass(frozen=True)
class _Shape:
    """Which optional columns the workbook has: the same in every sheet."""

    commission: bool
    refunds: bool


def _columns(shape: _Shape) -> tuple[str, ...]:
    refunds = ("Remboursements", "Remboursé (Amadeus)") if shape.refunds else ()
    extra = ("P.B − coût", "Commission") if shape.commission else ()
    margin = "Marge (avant remb.)" if shape.refunds else "Marge"
    return ("Ventes", "Billets", *refunds, "P.B", "Coût", *extra, "Profit", margin)


def _figures(
    ws: Worksheet, row: int, col: int, f: Figures, shape: _Shape, *, bold: bool = False
) -> None:
    counts = [f.sales, f.tickets, *((f.refunds,) if shape.refunds else ())]
    for n, count in enumerate(counts, start=col):
        _number(ws, row, n, count, COUNT_FORMAT, bold=bold)
    amounts = [
        *((f.refunded,) if shape.refunds else ()),
        f.revenue,
        f.cost,
        *((f.gross, f.commission) if shape.commission else ()),
        f.profit,
    ]
    start = col + len(counts)
    for n, amount in enumerate(amounts, start=start):
        _number(ws, row, n, amount, MONEY_FORMAT, bold=bold)
    last = start + len(amounts)
    if f.margin is None:
        _text(ws, row, last, NOT_AVAILABLE, bold=bold)
    else:
        _number(ws, row, last, f.margin, PERCENT_FORMAT, bold=bold)


def _widths(ws: Worksheet, labels: Sequence[int], shape: _Shape) -> None:
    counts = [10] * (3 if shape.refunds else 2)
    amounts = [16] * (3 + (2 if shape.commission else 0) + (1 if shape.refunds else 0))
    for n, width in enumerate((*labels, *counts, *amounts, 10)):
        ws.column_dimensions[chr(ord("A") + n)].width = width


def _table(
    wb: openpyxl.Workbook,
    title: str,
    head: str,
    lines: Sequence[Line],
    total: Line,
    shape: _Shape,
    code: str = "",
) -> None:
    """One sheet: the label (and, with ``code``, the sign or the airline code in a second column),
    the figures, then the total."""
    ws = wb.create_sheet(title)
    first = 3 if code else 2  # where the figures start
    _head(ws, 1, (head, *((code,) if code else ()), *_columns(shape)))
    ws.freeze_panes = "A2"
    row = 1
    for line in lines:
        row += 1
        if line.day is not None:
            cell = ws.cell(row=row, column=1)
            cell.value, cell.number_format = line.day, DATE_FORMAT
        else:
            _text(ws, row, 1, line.label)
        if code and line.key:
            _text(ws, row, 2, line.key)
        _figures(ws, row, first, line.figures, shape)
    row += 1
    _text(ws, row, 1, total.label, bold=True)
    _figures(ws, row, first, total.figures, shape, bold=True)
    _widths(ws, (30, 12) if code else (30,), shape)


def _date_cell(ws: Worksheet, row: int, col: int, day: date) -> None:
    cell = ws.cell(row=row, column=col)
    cell.value, cell.number_format = day, DATE_FORMAT


def _to_correct(wb: openpyxl.Workbook, report: Report) -> None:
    """The direct sales with a cancelled ticket, left out of the figures (decision 31)."""
    ws = wb.create_sheet("Ventes à corriger")
    _text(ws, 1, 1, TO_CORRECT_NOTE)
    _head(ws, 2, ("Vente", "Période", "Jour", "Agent", "Signe", "P.B saisi", "À faire"))
    for row, sale in enumerate(report.to_correct, start=3):
        _number(ws, row, 1, sale.sale_id, "0")
        _text(ws, row, 2, PREVIOUS if sale.previous else CURRENT)
        _date_cell(ws, row, 3, sale.day)
        _text(ws, row, 4, sale.agent)
        _text(ws, row, 5, sale.sign)
        _number(ws, row, 6, sale.pb, MONEY_FORMAT)
        _text(ws, row, 7, VOID_TEXT if sale.action == ACTION_VOID else PRICE_TEXT)
    for n, width in enumerate((12, 16, 12, 30, 12, 16, 40)):
        ws.column_dimensions[chr(ord("A") + n)].width = width


def _unchanged(wb: openpyxl.Workbook, report: Report) -> None:
    """The direct sales that lost a ticket without their P.B being lowered enough."""
    ws = wb.create_sheet("Prix à vérifier")
    _text(ws, 1, 1, UNCHANGED_NOTE)
    titles = ("Vente", "Période", "Jour", "Agent", "Signe", "P.B avant", "P.B maintenant")
    _head(ws, 2, (*titles, "Coût du billet retiré", "Peut ajouter au profit"))
    for row, sale in enumerate(report.unchanged_prices, start=3):
        _number(ws, row, 1, sale.sale_id, "0")
        _text(ws, row, 2, PREVIOUS if sale.previous else CURRENT)
        _date_cell(ws, row, 3, sale.day)
        _text(ws, row, 4, sale.agent)
        _text(ws, row, 5, sale.sign)
        for col, amount in enumerate(
            (sale.old_pb, sale.new_pb, sale.removed_cost, sale.may_add), start=6
        ):
            _number(ws, row, col, amount, MONEY_FORMAT)
    for n, width in enumerate((12, 16, 12, 30, 12, 16, 16, 20, 20)):
        ws.column_dimensions[chr(ord("A") + n)].width = width


def _span(period: Period) -> str:
    return f"du {date_fr(period.start)} au {date_fr(period.end)}"


def build_report_xlsx(report: Report, *, agency_name: str, currency: str) -> bytes:
    """The workbook of ``report`` as bytes."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None  # noqa: S101 - a new workbook always has an active sheet
    ws.title = "Bilan"
    shape = _Shape(report.has_commission, report.has_refunds)
    _text(ws, 1, 1, agency_name, bold=True)
    _text(ws, 2, 1, f"{TITLE} — {PROVISIONAL}" if report.provisional else TITLE, bold=True)
    facts = [("Période", _span(report.period)), ("Période précédente", _span(report.previous))]
    if report.provisional:
        facts.append(("Journées non clôturées", report.open_days_text))
    if report.previous_provisional:
        facts.append(("Période précédente provisoire", report.previous_open_days_text))
    if report.to_correct:
        now = len(report.to_correct) - report.previous_to_correct
        note = f"{now} (période précédente : {report.previous_to_correct})"
        facts.append(("Ventes à corriger, hors des chiffres", note))
    if report.unchanged_prices:
        facts.append(("Prix à vérifier après un billet retiré", str(len(report.unchanged_prices))))
    if report.has_refunds:
        facts.append(("Remboursements", REFUNDS_NOTE))
    if report.refunds_without_amount or report.previous_refunds_without_amount:
        note = (
            f"{report.refunds_without_amount} (période précédente : "
            f"{report.previous_refunds_without_amount}), non comptés"
        )
        facts.append(("Remboursements sans montant", note))
    facts += [("Édité le", date_fr(report.today)), ("Devise", currency)]
    row = 2
    for label, value in facts:
        row += 1
        _text(ws, row, 1, label, bold=True)
        _text(ws, row, 2, value)
    row += 2
    _head(ws, row, ("Totaux", *_columns(shape)))
    _text(ws, row + 1, 1, "Cette période", bold=True)
    _figures(ws, row + 1, 2, report.totals, shape)
    _text(ws, row + 2, 1, "Période précédente", bold=True)
    _figures(ws, row + 2, 2, report.previous_totals, shape)
    _widths(ws, (36,), shape)

    total = Line("", "Total", report.totals)
    _table(wb, "Par jour", "Jour", report.by_day, total, shape)
    _table(wb, "Par agent", "Agent", report.by_agent, total, shape, code="Signe")
    _table(wb, "Par compagnie", "Compagnie", report.by_airline, total, shape, code="Code")
    _table(wb, "Direct et partenaires", "Type", report.kinds, total, shape)
    _table(wb, "Par partenaire", "Partenaire", report.by_partner, report.partners, shape)
    if report.to_correct:
        _to_correct(wb, report)
    if report.unchanged_prices:
        _unchanged(wb, report)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


__all__ = ["XLSX_MEDIA_TYPE", "build_report_xlsx", "report_filename"]

"""The « Bilan des ventes » as an Excel workbook: what the page shows, one sheet per table.

Pure: a ``sales_report.Report`` in, bytes out. Amounts are ``Decimal`` written as numbers, nothing
is a formula: every text that a person typed (agency, agent and partner names) is cleaned
(``clean_text``), goes through ``export_apres.neutralise`` and is forced to a string cell. The file
name holds dates only.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from decimal import Decimal
from typing import Final

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.worksheet import Worksheet

from app.export_apres import MONEY_FORMAT, XLSX_MEDIA_TYPE, neutralise
from app.formatting import NOT_AVAILABLE, date_fr
from app.parsing.amadeus import clean_text
from app.sales_report import Figures, Line, Period, Report

PROVISIONAL: Final = "PROVISOIRE"
TITLE: Final = "BILAN DES VENTES"
DATE_FORMAT: Final = "dd/mm/yyyy"
PERCENT_FORMAT: Final = "0.0%"
COUNT_FORMAT: Final = "#,##0"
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


def _columns(commission: bool) -> tuple[str, ...]:
    extra = ("P.B − coût", "Commission") if commission else ()
    return ("Ventes", "Billets", "P.B", "Coût", *extra, "Profit", "Marge")


def _figures(
    ws: Worksheet, row: int, col: int, f: Figures, commission: bool, *, bold: bool = False
) -> None:
    _number(ws, row, col, f.sales, COUNT_FORMAT, bold=bold)
    _number(ws, row, col + 1, f.tickets, COUNT_FORMAT, bold=bold)
    amounts = [f.revenue, f.cost, *((f.gross, f.commission) if commission else ()), f.profit]
    for n, amount in enumerate(amounts, start=col + 2):
        _number(ws, row, n, amount, MONEY_FORMAT, bold=bold)
    last = col + 2 + len(amounts)
    if f.margin is None:
        _text(ws, row, last, NOT_AVAILABLE, bold=bold)
    else:
        _number(ws, row, last, f.margin, PERCENT_FORMAT, bold=bold)


def _widths(ws: Worksheet, labels: Sequence[int], commission: bool) -> None:
    for n, width in enumerate((*labels, 10, 10, *([16] * (5 if commission else 3)), 10)):
        ws.column_dimensions[chr(ord("A") + n)].width = width


def _table(
    wb: openpyxl.Workbook,
    title: str,
    head: str,
    lines: Sequence[Line],
    total: Line,
    commission: bool,
    code: str = "",
) -> None:
    """One sheet: the label (and, with ``code``, the sign or the airline code in a second column),
    the figures, then the total."""
    ws = wb.create_sheet(title)
    first = 3 if code else 2  # where the figures start
    _head(ws, 1, (head, *((code,) if code else ()), *_columns(commission)))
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
        _figures(ws, row, first, line.figures, commission)
    row += 1
    _text(ws, row, 1, total.label, bold=True)
    _figures(ws, row, first, total.figures, commission, bold=True)
    _widths(ws, (30, 12) if code else (30,), commission)


def _span(period: Period) -> str:
    return f"du {date_fr(period.start)} au {date_fr(period.end)}"


def build_report_xlsx(report: Report, *, agency_name: str, currency: str) -> bytes:
    """The workbook of ``report`` as bytes."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None  # noqa: S101 - a new workbook always has an active sheet
    ws.title = "Bilan"
    commission = report.has_commission
    _text(ws, 1, 1, agency_name, bold=True)
    _text(ws, 2, 1, f"{TITLE} — {PROVISIONAL}" if report.provisional else TITLE, bold=True)
    facts = [("Période", _span(report.period)), ("Période précédente", _span(report.previous))]
    if report.provisional:
        facts.append(("Journées non clôturées", report.open_days_text))
    if report.kept_prices:
        note = f"{report.kept_prices} (P.B compté en entier, à vérifier)"
        facts.append(("Ventes directes avec un billet annulé", note))
    facts += [("Édité le", date_fr(report.today)), ("Devise", currency)]
    row = 2
    for label, value in facts:
        row += 1
        _text(ws, row, 1, label, bold=True)
        _text(ws, row, 2, value)
    row += 2
    _head(ws, row, ("Totaux", *_columns(commission)))
    _text(ws, row + 1, 1, "Cette période", bold=True)
    _figures(ws, row + 1, 2, report.totals, commission)
    _text(ws, row + 2, 1, "Période précédente", bold=True)
    _figures(ws, row + 2, 2, report.previous_totals, commission)
    _widths(ws, (36,), commission)

    total = Line("", "Total", report.totals)
    _table(wb, "Par jour", "Jour", report.by_day, total, commission)
    _table(wb, "Par agent", "Agent", report.by_agent, total, commission, code="Signe")
    _table(wb, "Par compagnie", "Compagnie", report.by_airline, total, commission, code="Code")
    _table(wb, "Direct et partenaires", "Type", (report.direct, report.partners), total, commission)
    _table(wb, "Par partenaire", "Partenaire", report.by_partner, report.partners, commission)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


__all__ = ["XLSX_MEDIA_TYPE", "build_report_xlsx", "report_filename"]

"""« Ce qu'on nous doit, par ancienneté » and « Encaissements » (phase H, slice H2) as Excel
workbooks: what the pages show, one sheet per table.

Pure: a report in, bytes out, in the style of ``export_sales_report``. Amounts are ``Decimal``
written as numbers, nothing is a formula: every text a person typed (agency, client and partner
names) is cleaned (``clean_text``), goes through ``export_apres.neutralise`` and is forced to a
string cell. The file name holds dates only. No cost, no profit, no margin.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Final

import openpyxl
from openpyxl.worksheet.worksheet import Worksheet

from app.export_apres import MONEY_FORMAT, XLSX_MEDIA_TYPE
from app.export_sales_report import COUNT_FORMAT, _head, _number, _text
from app.formatting import date_fr
from app.money_received import COLUMNS, GIVEN_BACK_LABEL, Line, Received
from app.owed_by_age import BANDS, OwedReport, Table

OWED_TITLE: Final = "CE QU'ON NOUS DOIT, PAR ANCIENNETÉ"
RECEIVED_TITLE: Final = "ENCAISSEMENTS"
RECEIVED_HEAD: Final = (*(label for _k, label in COLUMNS), "Total reçu", GIVEN_BACK_LABEL, "Net")


def owed_filename(report: OwedReport) -> str:
    return f"creances-par-anciennete-{report.au.isoformat()}.xlsx"


def received_filename(report: Received) -> str:
    return f"encaissements-{report.start.isoformat()}-{report.end.isoformat()}.xlsx"


def _facts(ws: Worksheet, title: str, facts: Sequence[tuple[str, str]]) -> int:
    _text(ws, 1, 1, title, bold=True)
    row = 2
    for label, value in facts:
        row += 1
        _text(ws, row, 1, label, bold=True)
        _text(ws, row, 2, value)
    return row + 2


def _widths(ws: Worksheet, widths: Sequence[int]) -> None:
    for n, width in enumerate(widths):
        ws.column_dimensions[chr(ord("A") + n)].width = width


def _marked(label: str, *, inactive: bool) -> str:
    return f"{label} (inactif)" if inactive else label


def _aged(wb: openpyxl.Workbook, title: str, who: str, table: Table, apart_title: str) -> None:
    ws = wb.create_sheet(title)
    _head(ws, 1, (who, "Code", *(label for _k, label, _lo, _hi in BANDS), "Total"))
    row = 1
    for r in table.rows:
        row += 1
        _text(ws, row, 1, _marked(r.label, inactive=r.inactive))
        _text(ws, row, 2, r.code)
        for n, amount in enumerate((*r.bands, r.total), start=3):
            _number(ws, row, n, amount, MONEY_FORMAT)
    row += 1
    _text(ws, row, 1, "Total", bold=True)
    for n, amount in enumerate((*table.totals, table.total), start=3):
        _number(ws, row, n, amount, MONEY_FORMAT, bold=True)
    if table.apart:
        row += 2
        _text(ws, row, 1, apart_title, bold=True)
        for a in table.apart:
            row += 1
            _text(ws, row, 1, _marked(a.label, inactive=a.inactive))
            _text(ws, row, 2, a.code)
            _number(ws, row, 3, a.amount, MONEY_FORMAT)
        row += 1
        _text(ws, row, 1, "Total", bold=True)
        _number(ws, row, 3, table.apart_total, MONEY_FORMAT, bold=True)
    _widths(ws, (36, 14, 16, 16, 16, 16, 16))


def build_owed_xlsx(report: OwedReport, *, agency_name: str, currency: str) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None  # noqa: S101 - a new workbook always has an active sheet
    ws.title = "Résumé"
    facts = [
        ("Agence", agency_name),
        ("Situation au", date_fr(report.au)),
        ("Clients", f"{len(report.clients.rows)} doivent de l'argent"),
        ("Partenaires", f"{len(report.partners.rows)} doivent de l'argent"),
        ("Édité le", date_fr(report.today)),
        ("Devise", currency),
    ]
    row = _facts(ws, OWED_TITLE, facts)
    _head(ws, row, ("Total", *(label for _k, label, _lo, _hi in BANDS), "Total"))
    for n, (label, table) in enumerate(
        (("Clients", report.clients), ("Partenaires", report.partners)), start=1
    ):
        _text(ws, row + n, 1, label, bold=True)
        for col, amount in enumerate((*table.totals, table.total), start=2):
            _number(ws, row + n, col, amount, MONEY_FORMAT)
    _widths(ws, (36, 16, 16, 16, 16, 16))
    _aged(wb, "Clients", "Client", report.clients, "Clients en crédit (l'agence leur doit)")
    _aged(wb, "Partenaires", "Partenaire", report.partners, "Ce que l'agence doit aux partenaires")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _received_line(ws: Worksheet, row: int, label: str, line: Line, *, bold: bool = False) -> None:
    f = line.figures
    _text(ws, row, 1, label, bold=bold)
    amounts: tuple[Decimal, ...] = (f.client, f.counter, f.partner, f.received, f.given_back, f.net)
    for n, amount in enumerate(amounts, start=2):
        _number(ws, row, n, amount, MONEY_FORMAT, bold=bold)


def _received_sheet(
    wb: openpyxl.Workbook, title: str, head: str, lines: Sequence[Line], total: Line
) -> None:
    ws = wb.create_sheet(title)
    _head(ws, 1, (head, *RECEIVED_HEAD))
    row = 1
    for line in lines:
        row += 1
        _received_line(ws, row, line.label, line)
    _received_line(ws, row + 1, "Total", total, bold=True)
    _widths(ws, (24, 18, 18, 18, 16, 16, 16))


def build_received_xlsx(report: Received, *, agency_name: str, currency: str, today: date) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None  # noqa: S101 - a new workbook always has an active sheet
    ws.title = "Résumé"
    facts = [
        ("Agence", agency_name),
        ("Période", f"du {date_fr(report.start)} au {date_fr(report.end)}"),
        ("Édité le", date_fr(today)),
        ("Devise", currency),
    ]
    row = _facts(ws, RECEIVED_TITLE, facts)
    total = Line("", "Total", report.total)
    _head(ws, row, ("", *RECEIVED_HEAD))
    _received_line(ws, row + 1, "Total de la période", total, bold=True)
    apart = (
        ("Paiements clients annulés (non comptés)", report.cancelled_payments),
        ("Remboursements en attente du gérant (non comptés)", report.pending_refunds),
        ("Ventes au comptoir avec un billet annulé (prix à corriger)", report.to_correct),
        ("Ventes annulées sans remboursement (hors des totaux)", report.voided_unrefunded),
        ("Ajustements partenaires à vérifier, en plus (hors des totaux)", report.adjust_more),
        ("Ajustements partenaires à vérifier, en moins (hors des totaux)", report.adjust_less),
    )
    row += 3
    _head(ws, row, ("À part", "Nombre", "Montant"))
    for label, item in apart:
        row += 1
        _text(ws, row, 1, label)
        _number(ws, row, 2, item.count, COUNT_FORMAT)
        _number(ws, row, 3, item.amount, MONEY_FORMAT)
    _widths(ws, (56, 18, 18, 18, 16, 16, 16))
    _received_sheet(wb, "Par mode de paiement", "Mode", report.by_method, total)
    _received_sheet(wb, "Par jour", "Jour", report.by_day, total)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


__all__ = [
    "XLSX_MEDIA_TYPE",
    "build_owed_xlsx",
    "build_received_xlsx",
    "owed_filename",
    "received_filename",
]

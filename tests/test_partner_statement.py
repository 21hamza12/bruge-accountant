"""The partner statement as Excel (phase F, slice F3; the partners' own layout since phase G,
slice G0): a closed half from its frozen snapshot only, an open one « PROVISOIRE » from the live
account; one tab per month, the halves side by side; exact cells and totals; no formula can ever
come from typed text; manager and accountant only, agency-bound, rate-limited, audited."""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy import select

from app import agency_details, partner_book, partners, sales
from app.auth import ratelimit
from app.models import ROLE_ACCOUNTANT, AmadeusLine, PartnerPeriod, ReportDay, Upload, User
from app.sales import SaleInput, TicketInput
from app.tenancy import rebind_tenant
from tests.page_support import Env
from tests.web_support import (
    PASSWORD_S,
    T0,
    WebDb,
    add_user,
    audit_events,
    owner_session,
)

ACCOUNTANT_PHONE = "+22212345693"
OCT_1, OCT_3, OCT_16 = date(2026, 10, 1), date(2026, 10, 3), date(2026, 10, 16)
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DETAILS = {
    "name_fr": "Agence Test",
    "name_ar": "وكالة تجريبية",
    "address": "Rue Test, Nouakchott",
    "phones": "+222 45 00 00 00 / 22 00 00 00",
    "email": "contact@agence-test.example",
    "nif": "00000000",
    "bank_name": "Banque Test",
    "bank_account": "00000 00000 00000000000 00",
    "bankily": "22000000",
    "masrvi": "22000001",
    "sedad": "22000002",
}
HYPERLINK = '=HYPERLINK("http://example.invalid","clic")'
NNBSP = " "  # money_fr groups thousands with a narrow no-break space

# Where the blocks are: the first half from column B, the second from column U; the totals box
# and the ledger 13 columns to the right of their table.
LEFT, RIGHT, BOX = 2, 21, 13
HEAD_ROW = 4


@pytest.fixture
def env(web_db: WebDb) -> Env:
    return Env(web_db)


def _user(s: Any, user_id: int) -> User:
    found = s.scalars(select(User).where(User.id == user_id)).one()
    assert isinstance(found, User)
    return found


def ticket(doc: str, cost: str, pax: str = "SYNTH01/PAX") -> TicketInput:
    return TicketInput(
        doc_number=doc, airline="199", total_doc=cost, pax_name=pax, pax_type="ADT",
        rloc="ABC123", trnc="TKTT",
    )  # fmt: skip


def partner_sale(partner_id: int, *tickets: TicketInput) -> SaleInput:
    return SaleInput(
        ag_kind="partner", partner_id=partner_id, payment_method="credit", staff_sign="0004SV",
        tickets=tickets,
    )  # fmt: skip


def set_days(env: Env, status: str) -> None:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        for row in s.scalars(select(ReportDay).where(ReportDay.agency_id == env.seeded.agency_a)):
            row.status = status
            row.closed_at, row.closed_by_user_id = (
                (T0, env.seeded.manager_a) if status == "closed" else (None, None)
            )
        s.commit()


def save_details(env: Env, values: dict[str, str] | None = None) -> None:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        agency_details.save_details(
            s,
            _user(s, env.seeded.manager_a),
            DETAILS if values is None else values,
            request_key=partner_book.new_request_key(),
            now=T0,
        )
        s.commit()


def setup_account(
    env: Env,
    *,
    name: str = "Partenaire Test",
    reason: str = "pénalité de la compagnie",
    reference: str = "VIR 77",
    agency_id: int | None = None,
) -> tuple[int, int]:
    """A partner (fee 300) with, from 1 to 15 October: a sale of 21 368 on the 3rd, an ADM of
    1 500 on the 10th and a cash payment of 10 000 on the 12th. ``(partner id, sale id)``."""
    agency = agency_id or env.seeded.agency_a
    manager_id = env.seeded.manager_a if agency_id is None else env.seeded.manager_b
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, agency)
        manager = _user(s, manager_id)
        partner = partners.create_partner(s, manager, name, now=T0)
        partners.set_fee(s, partner, Decimal("300"), date(2026, 1, 1), manager, now=T0)
        s.commit()
        doc = "3940000001" if agency_id is None else "3940000002"
        result = sales.create_sale(
            s, manager, partner_sale(partner.id, ticket(doc, "21368")), day=OCT_3, now=T0
        )
        s.commit()
        partner_book.add_line(
            s, manager, partner.id, kind="ADM", amount="1500", reason=reason,
            request_key=partner_book.new_request_key(), entry_date="2026-10-10", now=T0,
        )  # fmt: skip
        partner_book.record_payment(
            s, manager, partner.id, amount="10000", method="cash", reference=reference,
            received_by_user_id=manager.id, request_key=partner_book.new_request_key(),
            paid_on="2026-10-12", now=T0,
        )  # fmt: skip
        s.commit()
        return partner.id, result.sale.id


def close_first_period(env: Env, partner_id: int) -> None:
    set_days(env, "closed")
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        partner_book.close_period(
            s, _user(s, env.seeded.manager_a), partner_id, OCT_1,
            request_key=partner_book.new_request_key(), now=T0,
        )  # fmt: skip
        s.commit()


def edit_sale_after_close(env: Env, partner_id: int, sale_id: int, cost: str) -> None:
    set_days(env, "open")
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        sales.edit_sale(
            s, _user(s, env.seeded.manager_a), sale_id,
            partner_sale(partner_id, ticket("3940000001", cost)), "coût corrigé après envoi",
            now=T0,
        )  # fmt: skip
        s.commit()


def add_report_line(
    env: Env, day: date, doc: str, seq_no: str, *, trnc: str = "TKTT", sha: str = "a"
) -> None:
    """One upload of the Amadeus report of ``day`` holding the line ``seq_no`` for ``doc``."""
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        upload = Upload(
            agency_id=env.seeded.agency_a, filename="synthetique.xlsx", sha256=sha * 64,
            report_range_raw=day.strftime("%d%b%y").upper(), report_date=day,
            generated_on=day, ticket_count=1, warnings=[],
        )  # fmt: skip
        s.add(upload)
        s.flush()
        s.add(
            AmadeusLine(
                agency_id=env.seeded.agency_a,
                upload_id=upload.id,
                seq_no=seq_no,
                seq_order=1,
                doc_number=doc,
                airline="199",
                total_doc=Decimal("1"),
                pax_name="SYNTH01/PAX",
                pax_type="ADT",
                staff_sign="0004SV",
                rloc="ABC123",
                trnc=trnc,
                flags=[],
                source_row=6,
            )  # fmt: skip
        )
        s.commit()


def url(partner_id: int, start: date = OCT_1) -> str:
    return f"/partner-accounts/{partner_id}/periods/{start.isoformat()}/statement.xlsx"


def workbook(content: bytes) -> Worksheet:
    wb = openpyxl.load_workbook(io.BytesIO(content))
    ws = wb.active
    assert ws is not None and len(wb.worksheets) == 1
    return ws


def _plain(value: object) -> object:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float | Decimal):
        return Decimal(str(value))
    return value


def _cells(ws: Worksheet, row: int, col: int, width: int) -> tuple[object, ...]:
    values = [_plain(ws.cell(row=row, column=col + n).value) for n in range(width)]
    while values and values[-1] is None:
        values.pop()
    return tuple(values)


def table(ws: Worksheet, left: int = LEFT) -> list[tuple[object, ...]]:
    """The ticket table of the block at ``left``: its heading row down to its « Total » row."""
    out: list[tuple[object, ...]] = []
    for row in range(HEAD_ROW, ws.max_row + 1):
        values = _cells(ws, row, left, 11)
        out.append(values)
        if len(values) > 3 and values[3] == "Total":
            return out
    raise AssertionError("no Total row")


def ledger(ws: Worksheet, left: int = LEFT) -> list[tuple[object, ...]]:
    """The totals box and the ledger of the block at ``left``, from TT PT down."""
    out = [_cells(ws, row, left + BOX, 4) for row in range(HEAD_ROW + 1, ws.max_row + 1)]
    while out and out[-1] == ():
        out.pop()
    return out


def texts(ws: Worksheet) -> list[str]:
    return [c.value for row in ws.iter_rows() for c in row if isinstance(c.value, str)]


def D(text: str) -> Decimal:  # noqa: N802 - short on purpose, used in the expected tables
    return Decimal(text)


def dt(day: int, month: int = 10) -> datetime:
    return datetime(2026, month, day)


TICKET_HEAD = (
    "DATE", "SEQ NO", "A/L", "DOC NM", "TOTAL DOC", "PAX NAME", "AS", "TRNC", "RLOC",
    "Frais", "P.T",
)  # fmt: skip
BOX_HEAD = ("TT PT", "TT DOC")
LEDGER_HEAD = ("Date", "Credit", "Debit")


def total(doc: str, fees: str, pt: str) -> tuple[object, ...]:
    return (None, None, None, "Total", D(doc), None, None, None, None, D(fees), D(pt))


def owed(amount: str, agency: str = "Agence Test") -> tuple[str]:
    return (f"Reste à payer à {agency} : {amount.replace(' ', NNBSP)} MRU",)


def ending(
    tt_pt: str, tt_doc: str, opening: str, payments: list[tuple[object, ...]], paid: str,
    net: str, last: tuple[str],
) -> list[tuple[object, ...]]:  # fmt: skip
    """The box and the ledger as the sample has them."""
    solde = D(paid) - D(opening)
    return [
        BOX_HEAD,
        (D(tt_pt), D(tt_doc)),
        (), (), (),
        LEDGER_HEAD,
        ("Solde précédent", None, D(opening)),
        *payments,
        (),
        ("Total", D(paid), D(opening)),
        (None, "Solde", solde),
        ("Solde net", D(net)),
        last,
    ]  # fmt: skip


SALE_ROW = (
    dt(3), None, "199", "3940000001", D("21368"), "SYNTH01/PAX", "0004SV", "TKTT", "ABC123",
    D("300"), D("21668"),
)  # fmt: skip
ADM_ROW = (
    dt(10), None, None, None, D("1500"), "Pénalité compagnie (ADM) : pénalité de la compagnie",
    None, "ADM", None, None, D("1500"),
)  # fmt: skip
FIRST_TABLE = [TICKET_HEAD, SALE_ROW, ADM_ROW, total("22868", "300", "23168")]
FIRST_LEDGER = ending(
    "23168", "22868", "0", [(dt(12), D("10000"), None, "Espèces · VIR 77")], "10000", "-13168",
    owed("13 168"),
)  # fmt: skip
# « Pour payer », under the last sentence of the newest half, from the agency's details.
PAY = [
    (),
    ("Pour payer",),
    ("Banque : Banque Test",),
    ("Compte : 00000 00000 00000000000 00",),
    ("Bankily : 22000000",),
    ("Masrvi : 22000001",),
    ("Sedad : 22000002",),
    ("Tél. : +222 45 00 00 00 / 22 00 00 00",),
    ("NIF : 00000000",),
]
FIRST_LEDGER_PAY = FIRST_LEDGER + PAY


# --- the closed half: exact cells, from the snapshot ---------------------------------------------


def test_a_closed_period_gives_exact_cells_and_totals(env: Env) -> None:
    save_details(env)
    pid, _ = setup_account(env)
    close_first_period(env, pid)
    response = env.manager_a().get(url(pid))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == XLSX
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="releve-partenaire-{pid}-2026-10-01-2026-10-15.xlsx"'
    )
    ws = workbook(response.content)
    assert ws.title == "OCT"
    assert ws["B1"].value == "Agence Test — Compte : Partenaire Test — Octobre 2026"
    assert ws["B3"].value == "Du 1 au 15 octobre"
    assert table(ws) == FIRST_TABLE
    assert ledger(ws) == FIRST_LEDGER_PAY
    assert ws["O19"].value == "Pour payer" and ws["O19"].font.bold
    # Only the first half: nothing to the right of its ledger.
    assert ws.max_column == LEFT + BOX + 3
    # A closed statement never says « PROVISOIRE », anywhere.
    assert not any("PROVISOIRE" in t for t in texts(ws))
    # Amounts are numbers, dates real dates, as in the sample.
    assert ws["F5"].data_type == "n" and ws["F5"].number_format == "#,##0"
    assert ws["B5"].is_date and ws["B5"].number_format == "d-mmm"
    assert ws["P16"].value == Decimal("-13168") and ws["O16"].value == "Solde net"
    # The sample's colours: blue headings, banded rows, an orange ledger and « Solde net ».
    assert ws["B4"].fill.fgColor.rgb == "FF4472C4" and ws["B4"].font.bold
    assert ws["B5"].fill.fgColor.rgb == "FFD9E1F2"
    assert ws["O10"].fill.fgColor.rgb == "FFED7D31" and ws["P16"].fill.fgColor.rgb == "FFED7D31"
    assert ws.freeze_panes is None


def test_the_closed_statement_never_changes_when_a_sale_changes_after_the_close(env: Env) -> None:
    save_details(env)
    pid, sale_id = setup_account(env)
    close_first_period(env, pid)
    m = env.manager_a()
    before = workbook(m.get(url(pid)).content)
    edit_sale_after_close(env, pid, sale_id, "30000")
    after = workbook(m.get(url(pid)).content)
    assert table(after) == table(before) == FIRST_TABLE
    assert ledger(after) == ledger(before) == FIRST_LEDGER_PAY
    # The difference went to the open half, as a correction; the closed half beside it is the
    # frozen one, unchanged.
    both = workbook(m.get(url(pid, OCT_16)).content)
    assert table(both) == FIRST_TABLE and ledger(both) == FIRST_LEDGER
    right = table(both, RIGHT)
    assert right[0] == TICKET_HEAD and right[-1] == total("8632", "0", "8632")
    [correction] = right[1:-1]
    assert correction[0] == dt(18) and correction[4] == correction[10] == D("8632")
    assert correction[7] == "CORRECTION"
    # The sale is named by its ticket, never by the application's internal id.
    assert correction[5] == (
        "Billet 3940000001 : vente modifiée après la clôture de la période du 1 au 15 octobre 2026"
    )
    assert not any(f"#{sale_id}" in t for t in texts(both))
    assert ledger(both, RIGHT) == (
        ending("8632", "8632", "13168", [], "0", "-21800", owed("21 800")) + PAY
    )


def test_the_closed_statement_reads_the_snapshot_not_the_live_sales(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live ticket lines of a closed period are never read: a sale line source that would
    say otherwise is not even asked for that period."""
    save_details(env)
    pid, _ = setup_account(env)
    close_first_period(env, pid)
    from app import partner_statement

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a closed statement must not read the live account")

    monkeypatch.setattr(partner_statement, "_from_live", refuse)
    monkeypatch.setattr(partner_statement, "report_seq_numbers", refuse)
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        statement = partner_statement.statement_for(
            s, _user(s, env.seeded.manager_a), pid, OCT_1, today=T0.date()
        )
    assert not statement.provisional and statement.closing == Decimal("13168.00")
    ws = workbook(partner_statement.build_statement_xlsx(statement))
    assert table(ws) == FIRST_TABLE and ledger(ws) == FIRST_LEDGER_PAY


def test_a_snapshot_that_does_not_add_up_is_refused(env: Env) -> None:
    from app import partner_statement

    save_details(env)
    pid, _ = setup_account(env)
    close_first_period(env, pid)
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        row = s.scalars(select(PartnerPeriod).where(PartnerPeriod.partner_id == pid)).one()
        snapshot = dict(row.snapshot or {})
        snapshot["sales"] = []  # the lines no longer give the frozen ticket total
        with pytest.raises(partner_statement.StatementError):
            partner_statement.from_snapshot(row, snapshot)


# --- SEQ NO and AS --------------------------------------------------------------------------------


def test_the_close_freezes_seq_no_and_as_and_the_sheet_prints_them(env: Env) -> None:
    save_details(env)
    pid, _ = setup_account(env)
    # Two reports of the 3rd: the latest one is the day's report.
    add_report_line(env, OCT_3, "3940000001", "000001", sha="a")
    add_report_line(env, OCT_3, "3940000001", "005094", sha="b")
    open_ws = workbook(env.manager_a().get(url(pid)).content)
    assert table(open_ws)[1] == (SALE_ROW[0], "005094", *SALE_ROW[2:])
    close_first_period(env, pid)
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        row = s.scalars(select(PartnerPeriod).where(PartnerPeriod.partner_id == pid)).one()
        [sale] = (row.snapshot or {})["sales"]
        assert sale["staff_sign"] == "0004SV" and sale["tickets"][0]["seq_no"] == "005094"
    ws = workbook(env.manager_a().get(url(pid)).content)
    assert table(ws) == [TICKET_HEAD, (dt(3), "005094", *SALE_ROW[2:]), *FIRST_TABLE[2:]]


def test_a_ticket_the_report_does_not_hold_or_only_refunds_has_no_seq_no(env: Env) -> None:
    pid = new_partner(env)
    add_sale(env, pid, ticket("3940000001", "1000"), ticket("3940000003", "2000"))
    add_report_line(env, OCT_3, "3940000003", "005100", trnc="RFND")  # not the sale's number
    rows = table(workbook(env.manager_a().get(url(pid)).content))
    assert [r[1] for r in rows[1:-1]] == [None, None]


def test_a_snapshot_closed_before_g0_prints_blank_seq_no_and_as(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older snapshot has neither field: the cells stay blank, never filled from the live
    report (which here does hold the ticket) nor from the sale."""
    from app import partner_statement

    save_details(env)
    pid, _ = setup_account(env)
    add_report_line(env, OCT_3, "3940000001", "005094")
    close_first_period(env, pid)
    real = partner_statement._snapshot_of

    def before_g0(*args: Any) -> Any:
        snapshot = dict(real(*args) or {})
        snapshot["sales"] = [
            {
                **{k: v for k, v in sale.items() if k != "staff_sign"},
                "tickets": [{k: v for k, v in t.items() if k != "seq_no"} for t in sale["tickets"]],
            }
            for sale in snapshot["sales"]
        ]
        return snapshot

    monkeypatch.setattr(partner_statement, "_snapshot_of", before_g0)
    ws = workbook(env.manager_a().get(url(pid)).content)
    blank = (SALE_ROW[0], None, *SALE_ROW[2:6], None, *SALE_ROW[7:])
    assert table(ws) == [TICKET_HEAD, blank, *FIRST_TABLE[2:]]
    assert ledger(ws) == FIRST_LEDGER_PAY
    assert "005094" not in texts(ws) and "0004SV" not in texts(ws)


# --- both halves ---------------------------------------------------------------------------------


NOV_5 = datetime(2026, 11, 5, 9, 0, tzinfo=T0.tzinfo)


def test_the_second_half_gives_both_halves_and_carries_the_balance(env: Env) -> None:
    save_details(env)
    pid, _ = setup_account(env)
    close_first_period(env, pid)
    add_payment(env, pid, "3000", "2026-10-17", method="bankily")
    add_line(env, pid, "CHANGEMENT", "800", "date du retour", "2026-10-18")
    response = env.manager_a().get(url(pid, OCT_16))
    assert response.headers["content-disposition"] == (
        f'attachment; filename="releve-partenaire-{pid}-2026-10-16-2026-10-31-PROVISOIRE.xlsx"'
    )
    ws = workbook(response.content)
    assert ws.title == "OCT"
    assert ws["B3"].value == "Du 1 au 15 octobre"
    assert ws["U3"].value == "Du 16 au 31 octobre — PROVISOIRE"
    assert table(ws) == FIRST_TABLE and ledger(ws) == FIRST_LEDGER
    assert table(ws, RIGHT) == [
        TICKET_HEAD,
        (dt(18), None, None, None, D("800"), "Frais de changement : date du retour", None,
         "CHANGEMENT", None, None, D("800")),
        total("800", "0", "800"),
    ]  # fmt: skip
    # « Solde précédent » of the second half = what the first one left to pay.
    assert ledger(ws, RIGHT) == ending(
        "800", "800", "13168", [(dt(17), D("3000"), None, "Bankily")], "3000", "-10968",
        owed("10 968"),
    ) + PAY  # fmt: skip
    # The first half is closed: only the second is provisional.
    assert [t for t in texts(ws) if "PROVISOIRE" in t] == ["Du 16 au 31 octobre — PROVISOIRE"]


def test_both_halves_closed_and_the_credit_ending(env: Env) -> None:
    pid = new_partner(env)
    add_sale(env, pid, ticket("3940000001", "1000"))
    close_first_period(env, pid)  # 1 to 15 October: 1 300 owed
    add_payment(env, pid, "2000", "2026-10-17")
    close_at(env, pid, OCT_16, NOV_5)
    ws = workbook(env.manager_a().get(url(pid, OCT_16)).content)
    assert ws["B3"].value == "Du 1 au 15 octobre" and ws["U3"].value == "Du 16 au 31 octobre"
    assert table(ws, RIGHT) == [TICKET_HEAD, total("0", "0", "0")]
    assert ledger(ws, RIGHT) == ending(
        "0", "0", "1300", [(dt(17), D("2000"), None, "Espèces")], "2000", "700",
        ("Crédit en faveur de Partenaire Test : 700 MRU",),
    )  # fmt: skip
    assert not any("PROVISOIRE" in t for t in texts(ws))


def test_a_second_half_without_a_first_takes_the_left_place(env: Env) -> None:
    pid = new_partner(env)
    add_payment(env, pid, "500", "2026-10-17")  # the account starts on the 16th
    ws = workbook(env.manager_a().get(url(pid, OCT_16)).content)
    assert ws["B3"].value == "Du 16 au 31 octobre — PROVISOIRE"
    assert ws.max_column == LEFT + BOX + 3  # one block only
    assert ws["B1"].value == "Agence A — Compte : Partenaire Test — Octobre 2026"
    assert ledger(ws) == ending(
        "0", "0", "0", [(dt(17), D("500"), None, "Espèces")], "500", "500",
        ("Crédit en faveur de Partenaire Test : 500 MRU",),
    )  # fmt: skip


def test_a_second_half_that_does_not_open_on_the_first_is_refused() -> None:
    from app import partner_statement as ps

    def half(start: date, opening: str, closing: str) -> Any:
        z = D("0.00")
        body = ps.Body((), (), (), D(opening), z, z, D(opening) - D(closing), D(closing))
        return ps.Half(start, start, True, None, None, body)

    ps._check_carried((half(OCT_1, "0", "0"), half(OCT_16, "0", "0")))
    with pytest.raises(ps.StatementError):
        ps._check_carried((half(OCT_1, "0", "0"), half(OCT_16, "100", "100")))


# --- manual lines: refunds, penalties; pending and rejected lines absent --------------------------


def test_refunds_and_penalties_are_ticket_rows_and_uncounted_lines_are_absent(env: Env) -> None:
    acc_id = add_user(
        env.db.owner_url, env.seeded.agency_a, ACCOUNTANT_PHONE, role=ROLE_ACCOUNTANT,
        display_name="Comptable A",
    )  # fmt: skip
    pid = new_partner(env)
    unknown = TicketInput(
        doc_number="3940000003", airline="999", total_doc="5000", pax_name="SYNTH02/PAX",
        pax_type="ADT", rloc="XYZ789", trnc="TKTT",
    )  # fmt: skip
    add_sale(env, pid, ticket("3940000001", "10000"), unknown)
    add_line(env, pid, "ADM", "1500", "pénalité test", "2026-10-09")
    add_line(env, pid, "RFND", "700", "remboursement billet", "2026-10-10")
    add_line(env, pid, "CHANGEMENT", "400", "changement de date", "2026-10-11")
    rejected = add_line(
        env, pid, "AJUSTEMENT", "200", "frais oubliés test", "2026-10-11", by=acc_id,
        direction="plus",
    )  # fmt: skip
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        partner_book.decide_line(
            s, _user(s, env.seeded.manager_a), pid, rejected, decision="reject",
            note="pas justifié ici", now=T0,
        )  # fmt: skip
        s.commit()
    add_line(
        env, pid, "AJUSTEMENT", "250", "en attente test", "2026-10-12", by=acc_id, direction="moins"
    )
    expected = [
        TICKET_HEAD,
        (dt(3), None, "199", "3940000001", D("10000"), "SYNTH01/PAX", "0004SV", "TKTT", "ABC123",
         D("300"), D("10300")),
        (dt(3), None, "999", "3940000003", D("5000"), "SYNTH02/PAX", "0004SV", "TKTT", "XYZ789",
         D("300"), D("5300")),
        (dt(9), None, None, None, D("1500"), "Pénalité compagnie (ADM) : pénalité test", None,
         "ADM", None, None, D("1500")),
        (dt(10), None, None, None, D("-700"), "Remboursement : remboursement billet", None,
         "RFND", None, None, D("-700")),
        (dt(11), None, None, None, D("400"), "Frais de changement : changement de date", None,
         "CHANGEMENT", None, None, D("400")),
        # TT DOC = Σ TOTAL DOC (lines included), TT PT = TT DOC + the fees.
        total("16200", "600", "16800"),
    ]  # fmt: skip
    # The period is still open: the pending line waits, the rejected one never counts.
    ws = workbook(env.manager_a().get(url(pid)).content)
    assert table(ws) == expected
    assert ledger(ws)[:2] == [BOX_HEAD, (D("16800"), D("16200"))]
    for typed in ("frais oubliés test", "en attente test"):
        assert not any(typed in t for t in texts(ws)), typed


def test_the_three_endings() -> None:
    from app import partner_statement as ps

    z = D("0.00")

    def ending_of(opening: str, paid: str) -> str:
        body = ps.Body(
            (), (), (ps.PaymentRow(OCT_3, "Espèces", "", D(paid)),), D(opening), z, z, D(paid),
            D(opening) - D(paid),
        )  # fmt: skip
        statement = ps.Statement(
            "Agence Exemple", "MRU", 1, "Partenaire Test",
            (ps.Half(OCT_1, date(2026, 10, 15), True, None, None, body),),
        )  # fmt: skip
        rows = ledger(workbook(ps.build_statement_xlsx(statement)))
        net_row = rows[-2]
        assert net_row == ("Solde net", D(paid) - D(opening))
        return str(rows[-1][0])

    assert ending_of("1000", "250.50") == "Reste à payer à Agence Exemple : 749,50 MRU"
    assert ending_of("1000", "1200") == "Crédit en faveur de Partenaire Test : 200 MRU"
    assert ending_of("1000", "1000") == "Compte soldé"


# --- the agency's name ---------------------------------------------------------------------------


def test_without_details_the_agency_is_named_by_its_own_name(env: Env) -> None:
    pid, _ = setup_account(env)
    ws = workbook(env.manager_a().get(url(pid)).content)
    assert ws["B1"].value == "Agence A — Compte : Partenaire Test — Octobre 2026"
    assert ledger(ws)[-1] == owed("13 168", agency="Agence A")
    # The other details (NIF, bank, wallets) are not on the partners' sheet.
    assert not any(t.startswith(("NIF", "Tél.", "Bankily")) for t in texts(ws))


# --- size and printing ----------------------------------------------------------------------------


def test_two_hundred_tickets_and_many_payments_print_one_page_wide(env: Env) -> None:
    pid = new_partner(env)
    for n in range(10):  # 10 sales of 20 tickets (the most a sale may have)
        add_sale(
            env, pid,
            *(ticket(f"39410{n:02d}{k:03d}", "1000", f"SYNTH{n:02d}/P{k:02d}") for k in range(20)),
        )  # fmt: skip
    for day in range(1, 16):
        add_payment(env, pid, "2000", f"2026-10-{day:02d}")
        add_payment(env, pid, "1000", f"2026-10-{day:02d}", method="virement", reference="VIR")
    content = env.manager_a().get(url(pid)).content
    ws = workbook(content)
    found = table(ws)
    assert len(found) == 1 + 200 + 1
    assert found[-1] == total("200000", "60000", "260000")
    assert all(r[10] == D("1300") for r in found[1:-1])
    assert ledger(ws)[-4:] == [
        ("Total", D("45000"), D("0")),
        (None, "Solde", D("45000")),
        ("Solde net", D("-215000")),
        owed("215 000", agency="Agence A"),
    ]
    assert len([r for r in ledger(ws) if r and isinstance(r[0], datetime)]) == 30
    assert ws.page_setup.orientation == "landscape"
    setup = ws.sheet_properties.pageSetUpPr
    assert setup is not None and setup.fitToPage
    assert ws.page_setup.fitToWidth == 1 and ws.page_setup.fitToHeight == 0
    assert ws.print_title_rows == "$1:$4"


# --- formula injection --------------------------------------------------------------------------


def _formula_cells(content: bytes) -> list[str]:
    ws = workbook(content)
    return [c.coordinate for row in ws.iter_rows() for c in row if c.data_type == "f"]


def test_typed_text_can_never_become_a_formula(env: Env) -> None:
    save_details(env, {**DETAILS, "name_fr": "=1+1"})
    pid, _ = setup_account(env, name=HYPERLINK, reason="+1+1 frais", reference="=cmd|' /C calc'!A0")
    add_line(env, pid, "CHANGEMENT", "100", "-2+3 frais", "2026-10-11")
    close_first_period(env, pid)
    for start in (OCT_1, OCT_16):
        content = env.manager_a().get(url(pid, start)).content
        assert _formula_cells(content) == []
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            sheet = archive.read("xl/worksheets/sheet1.xml").decode()
        assert "<f>" not in sheet and "<f " not in sheet
    ws = workbook(env.manager_a().get(url(pid)).content)
    assert ws["B1"].value == f"'=1+1 — Compte : {HYPERLINK} — Octobre 2026"
    assert ws["B1"].data_type == "s"
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str):
                assert cell.data_type == "s"
                assert not cell.value.startswith(("=", "+", "-", "@")), cell.coordinate


# --- who may, isolation, limits and audit -------------------------------------------------------


def test_the_route_needs_the_statement_permission() -> None:
    from fastapi.routing import APIRoute

    from app.web.routes import partner_statements as routes

    [route] = [r for r in routes.router.routes if isinstance(r, APIRoute)]
    calls = [d.call for d in route.dependant.dependencies]
    assert routes.require_statement_reader in calls
    assert routes.require_statement_reader.__name__ == "require_can_export_partner_statement"


def test_the_accountant_downloads_it(env: Env) -> None:
    pid, _ = setup_account(env)
    add_user(
        env.db.owner_url, env.seeded.agency_a, ACCOUNTANT_PHONE, role=ROLE_ACCOUNTANT,
        display_name="Comptable A",
    )  # fmt: skip
    response = env.as_user(ACCOUNTANT_PHONE, PASSWORD_S).get(url(pid))
    assert response.status_code == 200 and response.headers["content-type"] == XLSX


def test_staff_get_403_and_an_audit_event(env: Env) -> None:
    pid, _ = setup_account(env)
    response = env.staff_a().get(url(pid))
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    (event,) = audit_events(env.db.owner_url, env.seeded.agency_a, "permission_denied")
    assert event.actor_user_id == env.seeded.staff_a and event.details["path"] == url(pid)
    assert audit_events(env.db.owner_url, env.seeded.agency_a, "partner_statement_downloaded") == []


def test_another_agency_gets_a_404(env: Env) -> None:
    pid, _ = setup_account(env)
    response = env.manager_b().get(url(pid))
    assert response.status_code == 404
    assert "Partenaire Test" not in response.text
    assert audit_events(env.db.owner_url, env.seeded.agency_b, "partner_statement_downloaded") == []


@pytest.mark.parametrize("start", ["2026-10-02", "2026-09-16", "2030-01-01", "2026-13-01"])
def test_a_period_that_does_not_exist_is_a_404_or_400(env: Env, start: str) -> None:
    pid, _ = setup_account(env)
    response = env.manager_a().get(f"/partner-accounts/{pid}/periods/{start}/statement.xlsx")
    assert response.status_code in (400, 404)


def test_a_download_is_audited_with_ids_only(env: Env) -> None:
    pid, _ = setup_account(env, name="Partenaire Secret")
    close_first_period(env, pid)
    m = env.manager_a()
    assert m.get(url(pid)).status_code == 200
    assert m.get(url(pid, OCT_16)).status_code == 200
    events = audit_events(env.db.owner_url, env.seeded.agency_a, "partner_statement_downloaded")
    period_id = events[0].details["period_id"]
    assert isinstance(period_id, int)
    assert [e.details for e in events] == [
        {"partner_id": pid, "period_start": "2026-10-01", "period_id": period_id,
         "provisional": False,
         "halves": [{"start": "2026-10-01", "end": "2026-10-15", "period_id": period_id,
                     "provisional": False}]},
        {"partner_id": pid, "period_start": "2026-10-16", "period_id": None, "provisional": True,
         "halves": [{"start": "2026-10-01", "end": "2026-10-15", "period_id": period_id,
                     "provisional": False},
                    {"start": "2026-10-16", "end": "2026-10-31", "period_id": None,
                     "provisional": True}]},
    ]  # fmt: skip
    assert all(e.actor_user_id == env.seeded.manager_a for e in events)
    assert "Secret" not in repr([e.details for e in events])


def test_downloads_are_rate_limited(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ratelimit, "PARTNER_STATEMENT_USER", ratelimit.Limit("partner_statement_user", 2, 3600)
    )
    pid, _ = setup_account(env)
    m = env.manager_a()
    assert [m.get(url(pid)).status_code for _ in range(3)] == [200, 200, 429]
    (event,) = audit_events(env.db.owner_url, env.seeded.agency_a, "rate_limited")
    assert event.details == {"scope": "partner_statement_user"}


def test_the_file_name_never_carries_the_partner_name(env: Env) -> None:
    pid, _ = setup_account(env, name="Partenaire Test")
    disposition = env.manager_a().get(url(pid)).headers["content-disposition"]
    assert re.fullmatch(
        r'attachment; filename="releve-partenaire-\d+-\d{4}-\d{2}-\d{2}-\d{4}-\d{2}-\d{2}'
        r'(-PROVISOIRE)?\.xlsx"',
        disposition,
    )
    assert "Partenaire" not in disposition


# --- the buttons ----------------------------------------------------------------------------------


def _page_ok(html: str) -> None:
    assert not re.search(r"\sstyle\s*=", html, re.I) and "<style" not in html.lower()
    assert not re.search(r"<script(?![^>]*\ssrc=)", html, re.I)
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)


def test_the_period_and_account_pages_offer_the_download(env: Env) -> None:
    pid, _ = setup_account(env)
    close_first_period(env, pid)
    m = env.manager_a()
    period = m.get(f"/partner-accounts/{pid}/periods/2026-10-01").text
    assert "Télécharger le relevé (Excel)" in period and f'href="{url(pid)}"' in period
    _page_ok(period)
    account = m.get(f"/partner-accounts/{pid}").text
    assert "Télécharger le relevé (Excel)" in account
    assert f'href="{url(pid, OCT_16)}"' in account  # the current (open) period
    _page_ok(account)


def test_the_accountant_sees_the_buttons_too(env: Env) -> None:
    pid, _ = setup_account(env)
    add_user(
        env.db.owner_url, env.seeded.agency_a, ACCOUNTANT_PHONE, role=ROLE_ACCOUNTANT,
        display_name="Comptable A",
    )  # fmt: skip
    c: TestClient = env.as_user(ACCOUNTANT_PHONE, PASSWORD_S)
    assert f'href="{url(pid)}"' in c.get(f"/partner-accounts/{pid}").text
    assert f'href="{url(pid)}"' in c.get(f"/partner-accounts/{pid}/periods/2026-10-01").text


# --- helpers for the accounts built line by line -------------------------------------------------


def new_partner(env: Env, name: str = "Partenaire Test") -> int:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        manager = _user(s, env.seeded.manager_a)
        partner = partners.create_partner(s, manager, name, now=T0)
        partners.set_fee(s, partner, Decimal("300"), date(2026, 1, 1), manager, now=T0)
        s.commit()
        return partner.id


def add_sale(env: Env, pid: int, *tickets: TicketInput) -> int:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        result = sales.create_sale(
            s, _user(s, env.seeded.manager_a), partner_sale(pid, *tickets), day=OCT_3, now=T0
        )
        s.commit()
        return result.sale.id


def add_line(
    env: Env, pid: int, kind: str, amount: str, reason: str, day: str, *, by: int | None = None,
    direction: str = "",
) -> int:  # fmt: skip
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        written = partner_book.add_line(
            s, _user(s, by or env.seeded.manager_a), pid, kind=kind, amount=amount,
            reason=reason, direction=direction, request_key=partner_book.new_request_key(),
            entry_date=day, now=T0,
        )  # fmt: skip
        s.commit()
        entry_id: int = written.row.id
        return entry_id


def add_payment(
    env: Env, pid: int, amount: str, day: str, *, method: str = "cash", reference: str = ""
) -> None:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        partner_book.record_payment(
            s, _user(s, env.seeded.manager_a), pid, amount=amount, method=method,
            reference=reference, received_by_user_id=env.seeded.manager_a,
            request_key=partner_book.new_request_key(), paid_on=day, now=T0,
        )  # fmt: skip
        s.commit()


def close_at(env: Env, pid: int, start: date, now: datetime) -> None:
    set_days(env, "closed")
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        partner_book.close_period(
            s, _user(s, env.seeded.manager_a), pid, start,
            request_key=partner_book.new_request_key(), now=now,
        )  # fmt: skip
        s.commit()


def test_an_empty_open_half_has_its_table_and_ledger(env: Env) -> None:
    pid = new_partner(env)
    add_sale(env, pid, ticket("3940000001", "1000"))
    add_payment(env, pid, "1300", "2026-10-12")
    close_first_period(env, pid)
    ws = workbook(env.manager_a().get(url(pid, OCT_16)).content)
    assert table(ws, RIGHT) == [TICKET_HEAD, total("0", "0", "0")]
    assert ledger(ws, RIGHT) == ending("0", "0", "0", [], "0", "0", ("Compte soldé",))


def test_a_partner_name_starting_with_equals_is_an_exact_text_cell(env: Env) -> None:
    save_details(env)
    pid, _ = setup_account(env, name="=SOMME(1;2) Partenaire")
    close_first_period(env, pid)
    ws = workbook(env.manager_a().get(url(pid)).content)
    assert ws["B1"].value == "Agence Test — Compte : =SOMME(1;2) Partenaire — Octobre 2026"
    assert ws["B1"].data_type == "s"
    assert table(ws) == FIRST_TABLE and ledger(ws) == FIRST_LEDGER_PAY


# --- invisible characters -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["　=1+1", "﻿=1+1", "​=1+1", " @SUM(A1)", " +1", " -1",
     " 　﻿=1"],
)  # fmt: skip
def test_neutralise_sees_a_formula_behind_wide_or_invisible_blanks(text: str) -> None:
    from app.export_apres import neutralise

    assert neutralise(text) == "'" + text


def _statement(body: Any = None, *, closed_on: date | None = date(2026, 10, 18), **kw: Any) -> Any:
    from app import partner_statement as ps

    zero = Decimal("0.00")
    fields: dict[str, Any] = {
        "agency_name": "Agence Test",
        "currency": "MRU",
        "partner_id": 1,
        "partner_name": "Partenaire Test",
    }
    fields.update(kw)
    half = ps.Half(
        OCT_1, date(2026, 10, 15), False, closed_on, 1,
        body or ps.Body((), (), (), zero, zero, zero, zero, zero),
    )  # fmt: skip
    return ps.Statement(**fields, halves=(half,))


def test_bidi_and_zero_width_characters_are_removed_from_every_text_cell() -> None:
    from app import partner_statement as ps

    body = ps.Body(
        (ps.TicketRow(OCT_3, "0050​94", "1​99", "394​0000001", D("1.00"),
                      '=HYPERLINK("y")', "00‮04SV", "TK﻿TT", "AB﻿C", D("0.00"),
                      D("1.00")),),
        (ps.EntryRow(OCT_3, "CORRECTION", '　=HYPERLINK("x")', True, D("1.00")),
         ps.EntryRow(OCT_3, "AJUSTEMENT", "rejetée", False, D("5.00"))),
        (ps.PaymentRow(OCT_3, "Espèces", "‮​+1+1", D("2.00")),),
        D("0.00"), D("1.00"), D("1.00"), D("2.00"), D("0.00"),
    )  # fmt: skip
    statement = _statement(body, partner_name="　​=Partenaire", agency_name="Agence‮ Test")
    ws = workbook(ps.build_statement_xlsx(statement))
    found = texts(ws)
    for bad in ("‮", "​", "﻿", "　"):
        assert not any(bad in t for t in found), repr(bad)
    for expected in (
        "Agence Test — Compte : =Partenaire — Octobre 2026", "005094", "199", "3940000001",
        "'=HYPERLINK(\"y\")", "0004SV", "TKTT", "ABC", "'=HYPERLINK(\"x\")", "Espèces · +1+1",
    ):  # fmt: skip
        assert expected in found, expected
    assert "rejetée" not in found  # a line that does not count is not printed
    # Amounts with cents keep them.
    assert ws["F5"].value == Decimal("1") and ws["F5"].number_format == "#,##0"
    assert [c.coordinate for row in ws.iter_rows() for c in row if c.data_type == "f"] == []


# --- a closed statement is never provisional ------------------------------------------------------


def test_a_closed_statement_without_its_close_date_is_refused() -> None:
    from app import partner_statement as ps

    with pytest.raises(ps.StatementError):
        ps.build_statement_xlsx(_statement(closed_on=None))
    row = PartnerPeriod(
        agency_id=1, partner_id=1, start_date=OCT_1, end_date=date(2026, 10, 15),
        status="closed", closed_at=None,
    )  # fmt: skip
    with pytest.raises(ps.StatementError):
        ps.closed_date(row)
    ws = workbook(ps.build_statement_xlsx(_statement()))
    assert ws["B3"].value == "Du 1 au 15 octobre"
    assert not any("PROVISOIRE" in t for t in texts(ws))


def test_an_amount_with_cents_shows_them() -> None:
    from app import partner_statement as ps

    z = D("0.00")
    body = ps.Body((), (ps.EntryRow(OCT_3, "ADM", "Pénalité", True, D("10.50")),), (), z, z,
                   D("10.50"), z, D("10.50"))  # fmt: skip
    ws = workbook(ps.build_statement_xlsx(_statement(body)))
    assert ws["F5"].value == Decimal("10.5") and ws["F5"].number_format == "#,##0.00"


# --- one snapshot read ----------------------------------------------------------------------------


@pytest.mark.parametrize(("start", "reads"), [(OCT_1, 1), (OCT_16, 2)])
def test_only_the_snapshots_of_the_halves_printed_are_read(
    env: Env, start: date, reads: int
) -> None:
    from sqlalchemy import event

    from app import partner_statement

    pid = new_partner(env)
    add_sale(env, pid, ticket("3940000001", "1000"))
    close_first_period(env, pid)
    add_payment(env, pid, "500", "2026-10-17")
    close_at(env, pid, OCT_16, NOV_5)
    seen: list[str] = []

    def listener(*args: Any) -> None:
        seen.append(args[2])

    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        engine = s.get_bind()
        event.listen(engine, "before_cursor_execute", listener)
        try:
            statement = partner_statement.statement_for(
                s, _user(s, env.seeded.manager_a), pid, start, today=NOV_5.date()
            )
        finally:
            event.remove(engine, "before_cursor_execute", listener)
    assert not statement.provisional and len(statement.halves) == reads
    assert statement.closing == (Decimal("1300.00") if reads == 1 else Decimal("800.00"))
    found = [q for q in seen if "partner_periods.snapshot" in q]
    assert len(found) == reads, found
    assert all("partner_periods.id =" in q for q in found)


# --- a corrupt snapshot is a 409, never a 500 -----------------------------------------------------


def _period_id(env: Env, pid: int) -> int:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        found: int = s.scalars(
            select(PartnerPeriod.id).where(PartnerPeriod.partner_id == pid)
        ).one()
        return found


def test_a_corrupt_snapshot_is_a_409_page_and_one_log_line(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import partner_statement
    from app.web.routes import partner_statements as routes

    pid, _ = setup_account(env, name="Partenaire Secret")
    close_first_period(env, pid)

    def corrupt(*args: Any, **kwargs: Any) -> Any:
        raise partner_statement.StatementError(partner_statement.BAD_SNAPSHOT)

    logged: list[tuple[str, dict[str, Any]]] = []

    class FakeLog:
        def error(self, message: str, *, extra: dict[str, Any]) -> None:
            logged.append((message, extra))

    monkeypatch.setattr(partner_statement, "from_snapshot", corrupt)
    monkeypatch.setattr(routes, "log", FakeLog())
    response = env.manager_a().get(url(pid))
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert "Le relevé figé de cette période est illisible" in response.text
    assert "Demi-mois qui ne peut pas être imprimé : du 1 au 15 octobre 2026." in response.text
    [(message, extra)] = logged
    assert extra == {"partner_id": pid, "period_id": _period_id(env, pid)}
    assert "Secret" not in message
    assert audit_events(env.db.owner_url, env.seeded.agency_a, "partner_statement_downloaded") == []


# --- « Pour payer », correction lines, the reason's help ------------------------------------------


def test_the_pay_block_prints_only_what_is_filled_in_and_nothing_without_details(
    env: Env,
) -> None:
    pid, _ = setup_account(env)
    ws = workbook(env.manager_a().get(url(pid)).content)
    no_details = FIRST_LEDGER[:-1] + [owed("13 168", "Agence A")]
    assert ledger(ws) == no_details  # no details: no block at all
    assert "Pour payer" not in texts(ws)
    save_details(env, {"name_fr": "Agence Test", "bankily": "22000000", "nif": "00000000"})
    ws = workbook(env.manager_a().get(url(pid)).content)
    assert ledger(ws) == [*FIRST_LEDGER, (), ("Pour payer",), ("Bankily : 22000000",),
                          ("NIF : 00000000",)]  # fmt: skip
    save_details(env, {"name_fr": "Agence Test", "address": "Rue Test"})  # nothing to pay with
    assert "Pour payer" not in texts(workbook(env.manager_a().get(url(pid)).content))


def test_the_pay_block_is_under_the_newest_half_only_and_moves_nothing(env: Env) -> None:
    pid, _ = setup_account(env)
    close_first_period(env, pid)
    without = workbook(env.manager_a().get(url(pid, OCT_16)).content)
    save_details(env)
    ws = workbook(env.manager_a().get(url(pid, OCT_16)).content)
    # The first half has no block; only the agency's name in the sentences differs.
    assert ledger(without) == FIRST_LEDGER[:-1] + [owed("13 168", "Agence A")]
    assert ledger(ws) == FIRST_LEDGER
    right, before = ledger(ws, RIGHT), ledger(without, RIGHT)
    assert right[-len(PAY) :] == PAY
    assert right[: -len(PAY)][:-1] == before[:-1]
    assert table(ws) == table(without) and table(ws, RIGHT) == table(without, RIGHT)


def test_a_typed_payment_detail_never_starts_a_cell() -> None:
    from app import partner_statement as ps
    from app.models import AgencyDetails

    details = AgencyDetails(agency_id=1, bank_name="=HYPERLINK(1)", bankily="\u200b+1", nif=" ")
    assert ps.pay_lines(details) == ("Banque : =HYPERLINK(1)", "Bankily : +1")
    assert ps.pay_lines(None) == ()


def test_a_correction_is_named_by_its_tickets_or_neutrally(env: Env) -> None:
    from app import partner_statement as ps

    reason = "Vente #12 modifiée après la clôture de la période du 1 au 15 octobre 2026"
    assert ps._label("CORRECTION", "system", reason, "", ("3940000001",)) == (
        "Billet 3940000001 : vente modifiée après la clôture de la période du 1 au 15 octobre 2026"
    )
    assert ps._label("CORRECTION", "system", reason, "", ("3940000001", "3940000002")) == (
        "Billets 3940000001, 3940000002 : vente modifiée après la clôture de la période du 1 au "
        "15 octobre 2026"
    )
    assert ps._label("CORRECTION", "system", reason, "", ()) == (
        "Vente modifiée après la clôture de la période du 1 au 15 octobre 2026"
    )
    assert ps._label("CORRECTION", "system", "", "", ()) == "Correction après clôture"


def test_a_closed_correction_keeps_its_frozen_tickets_and_an_old_one_is_neutral(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import partner_statement

    pid, sale_id = setup_account(env)
    close_first_period(env, pid)
    edit_sale_after_close(env, pid, sale_id, "30000")  # a correction in the second half
    close_at(env, pid, OCT_16, NOV_5)
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        row = s.scalars(
            select(PartnerPeriod).where(
                PartnerPeriod.partner_id == pid, PartnerPeriod.start_date == OCT_16
            )
        ).one()
        [entry] = (row.snapshot or {})["entries"]
        assert entry["doc_numbers"] == ["3940000001"]
    expected = "Billet 3940000001 : vente modifiée après la clôture de la période du 1 au"
    found = table(workbook(env.manager_a().get(url(pid, OCT_16)).content), RIGHT)
    assert str(found[1][5]).startswith(expected)
    real = partner_statement._snapshot_of

    def before_g0(*args: Any) -> Any:
        snapshot = dict(real(*args) or {})
        snapshot["entries"] = [
            {k: v for k, v in e.items() if k != "doc_numbers"} for e in snapshot["entries"]
        ]
        return snapshot

    monkeypatch.setattr(partner_statement, "_snapshot_of", before_g0)
    ws = workbook(env.manager_a().get(url(pid, OCT_16)).content)
    assert table(ws, RIGHT)[1][5] == (
        "Vente modifiée après la clôture de la période du 1 au 15 octobre 2026"
    )
    assert not any(f"#{sale_id}" in t for t in texts(ws))


def test_the_line_form_says_the_reason_is_sent_to_the_partner(env: Env) -> None:
    pid = new_partner(env)
    html = env.manager_a().get(f"/partner-accounts/{pid}/lines/new").text
    assert "Ce motif est imprimé sur le relevé Excel envoyé au partenaire." in html
    assert 'aria-describedby="reason-help"' in html
    _page_ok(html)


def test_the_details_page_says_what_is_printed_where(env: Env) -> None:
    html = env.manager_a().get("/agency-details").text
    assert "le nom (français) en titre" in html
    assert "dans le bloc « Pour payer »" in html


def test_a_second_half_that_does_not_carry_the_balance_names_itself() -> None:
    from app import partner_statement as ps

    z = D("0.00")
    first = ps.Half(OCT_1, date(2026, 10, 15), True, None, None, ps.Body((), (), (), z, z, z, z, z))
    second = ps.Half(
        OCT_16, date(2026, 10, 31), True, None, None,
        ps.Body((), (), (), D("5.00"), z, z, z, D("5.00")),
    )  # fmt: skip
    with pytest.raises(ps.StatementError) as info:
        ps._check_carried((first, second))
    assert info.value.half is not None
    assert ps.half_label(info.value.half) == "du 16 au 31 octobre 2026"

"""« Pas une vente » (decision 27): a ticket the report lists but nobody entered (``not_sent``) is
set aside with a reason, validated by a second person, and then no longer blocks the day.

Service level, on the made-up 20 October report. The owner's words: "i entered some tickets but
did not book them" / "they are not in ventes but they are still stuck in ecarts". Nothing is
deleted: the Amadeus line stays, no sale is made, the TJQ APRES leaves the ticket out.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import approvals, days, export_apres, flags, partner_refunds, sales
from app.db import make_engine, make_session_factory
from app.models import AmadeusLine, AuditEvent, ComparisonFlag, PartnerEntry, Sale, User
from app.tenancy import rebind_tenant
from tests.approval_support import answer, decisions, status_of, validate
from tests.fixtures import synthetic_20oct as fx
from tests.flag_support import D20, NOW, FlagWorld

REASON = "Réservation abandonnée par le client"


@pytest.fixture
def w(session: Session) -> FlagWorld:
    return FlagWorld(session)


def not_sent_world(
    w: FlagWorld, sign: str = "0004SV", data: bytes | None = None
) -> tuple[ComparisonFlag, AmadeusLine]:
    """Sell the report as it is but one ticket of ``sign``; compare: one ``not_sent`` flag."""
    upload_id = w.upload(data).upload_id
    lines = w.lines(upload_id)
    missing = next(x for x in lines if x.trnc in ("TKTT", "RFND") and x.staff_sign == sign)
    w.sell_all_issued(upload_id, skip=[missing.doc_number])
    w.run()
    (flag,) = w.live()
    assert flag.kind == "not_sent"
    return flag, missing


def gate(w: FlagWorld) -> list[str]:
    reasons = approvals.can_close(w.db, w.accountant, w.day(), now=NOW)
    w.db.commit()
    return reasons


def sale_count(w: FlagWorld) -> int:
    return w.db.scalar(select(func.count()).select_from(Sale)) or 0


# --- who may answer -----------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["staff", "accountant", "manager"])
def test_the_agent_the_accountant_or_the_manager_may_set_it_aside(w: FlagWorld, who: str) -> None:
    flag, _ = not_sent_world(w)
    before = sale_count(w)
    result = answer(w, getattr(w, who), flag.id, "not_a_sale", REASON)
    assert (result.status, result.applied) == ("answered", False)  # always waits for a validator
    assert status_of(w, flag.id) == "answered"
    (d,) = decisions(w, flag.id)
    assert (d.stage, d.choice, d.reason, d.sale_version_no) == ("agent", "not_a_sale", REASON, None)
    assert sale_count(w) == before  # no sale is made


def test_staff_cannot_set_aside_another_signs_ticket(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w, sign="0006AC")
    with pytest.raises(approvals.ApprovalNotFound):
        approvals.answer_flag(w.db, w.staff, flag.id, "not_a_sale", REASON, now=NOW)
    w.db.rollback()
    assert status_of(w, flag.id) == "open"


def test_another_agency_cannot_set_it_aside(w: FlagWorld, db_url: str) -> None:
    flag, _ = not_sent_world(w)
    engine = make_engine(db_url)
    try:
        with make_session_factory(engine)() as theirs:
            rebind_tenant(theirs, w.other_agency_id)
            stranger = theirs.get(User, w.other_manager.id)
            assert stranger is not None
            with pytest.raises(approvals.ApprovalNotFound):
                approvals.answer_flag(theirs, stranger, flag.id, "not_a_sale", REASON, now=NOW)
            theirs.rollback()
    finally:
        engine.dispose()
    assert status_of(w, flag.id) == "open"
    assert decisions(w, flag.id) == []


def test_an_inactive_user_can_neither_answer_nor_validate(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    w.staff.is_active = False
    w.db.commit()
    with pytest.raises(approvals.ApprovalForbidden):
        approvals.answer_flag(w.db, w.staff, flag.id, "not_a_sale", REASON, now=NOW)
    w.db.rollback()
    assert status_of(w, flag.id) == "open"
    answer(w, w.manager, flag.id, "not_a_sale", REASON)
    w.accountant.is_active = False
    w.db.commit()
    with pytest.raises(approvals.ApprovalForbidden):
        approvals.validate_flag(w.db, w.accountant, flag.id, True, None, now=NOW)
    w.db.rollback()
    assert status_of(w, flag.id) == "answered"
    refused = [
        e.details["action"]
        for e in w.db.scalars(select(AuditEvent).order_by(AuditEvent.id))
        if e.event_type == "permission_denied"
    ]
    assert refused == ["answer_flag", "validate_flag"]


@pytest.mark.parametrize("reason", [None, "", "     ", "ok", "  ab  "])
def test_a_reason_is_required(w: FlagWorld, reason: str | None) -> None:
    flag, _ = not_sent_world(w)
    with pytest.raises(approvals.ApprovalError) as caught:
        approvals.answer_flag(w.db, w.staff, flag.id, "not_a_sale", reason, now=NOW)
    assert "motif" in str(caught.value)
    w.db.rollback()
    assert status_of(w, flag.id) == "open" and decisions(w, flag.id) == []


def test_the_reason_is_cleaned(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", "   Billet   jamais   payé  ")
    (d,) = decisions(w, flag.id)
    assert d.reason == "Billet jamais payé"


def test_not_a_sale_is_only_for_a_ticket_not_sent(w: FlagWorld) -> None:
    from tests.approval_support import diff_world

    flag, _ = diff_world(w, "pax_name")
    with pytest.raises(approvals.ApprovalError):
        approvals.answer_flag(w.db, w.staff, flag.id, "not_a_sale", REASON, now=NOW)
    w.db.rollback()
    assert status_of(w, flag.id) == "open"


# --- the second person ------------------------------------------------------------------------


def test_nobody_validates_their_own_set_aside(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.accountant, flag.id, "not_a_sale", REASON)
    with pytest.raises(approvals.ApprovalForbidden) as caught:
        approvals.validate_flag(w.db, w.accountant, flag.id, True, None, now=NOW)
    assert "votre propre réponse" in str(caught.value)
    w.db.rollback()
    assert status_of(w, flag.id) == "answered"
    denied = [
        e.details["action"]
        for e in w.db.scalars(select(AuditEvent))
        if e.event_type == "permission_denied"
    ]
    assert denied == ["validate_flag_own"]


def test_staff_cannot_validate(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    with pytest.raises(approvals.ApprovalForbidden):
        approvals.validate_flag(w.db, w.staff2, flag.id, True, None, now=NOW)
    w.db.rollback()
    assert status_of(w, flag.id) == "answered"


@pytest.mark.parametrize("validator", ["manager", "accountant"])
def test_the_manager_or_the_accountant_validates_it(w: FlagWorld, validator: str) -> None:
    flag, _ = not_sent_world(w)
    before = sale_count(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    result = validate(w, getattr(w, validator), flag.id, True)
    assert (result.status, result.applied) == ("resolved", False)
    assert status_of(w, flag.id) == "resolved"
    assert [(d.stage, d.choice) for d in decisions(w, flag.id)] == [
        ("agent", "not_a_sale"),
        ("validator", "validated"),
    ]
    assert sale_count(w) == before


def test_a_rejection_sends_it_back_to_open_with_the_reason(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    with pytest.raises(approvals.ApprovalError):  # a rejection needs a reason too
        approvals.validate_flag(w.db, w.manager, flag.id, False, "  ", now=NOW)
    w.db.rollback()
    result = validate(w, w.manager, flag.id, False, "Le client a payé : saisissez la vente")
    assert result.status == "open" and status_of(w, flag.id) == "open"
    assert gate(w)  # still blocks
    # the agent may answer again, and enter the sale instead
    prefill = approvals.prefill_for_not_sent(w.db, w.staff, flag.id)
    assert prefill.doc_number == flag.doc_number


# --- the close ----------------------------------------------------------------------------------


def test_the_day_closes_once_validated_and_not_before(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    assert gate(w) == ["1 écart bloquant reste à traiter."]
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    assert gate(w) == ["1 réponse attend la validation du gérant ou du comptable."]
    with pytest.raises(approvals.CloseBlocked):
        approvals.close_day(w.db, w.accountant, w.day(), now=NOW)
    w.db.rollback()
    validate(w, w.manager, flag.id, True)
    assert gate(w) == []
    approvals.close_day(w.db, w.accountant, w.day(), now=NOW)
    w.db.commit()
    assert w.day().status == "closed"


def test_the_tjq_apres_leaves_the_ticket_out_and_the_report_keeps_it(w: FlagWorld) -> None:
    flag, missing = not_sent_world(w)
    upload_id = missing.upload_id

    def exported() -> list[str]:
        report = export_apres.apres_rows(w.db, w.manager, D20)
        assert report is not None
        return [line.doc_number for line in report.lines]

    assert missing.doc_number in exported()  # an open flag: still on the sheet, unmatched
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    assert missing.doc_number in exported()  # not yet validated
    validate(w, w.manager, flag.id, True)
    assert missing.doc_number not in exported()
    # the report (TJQ AVANT) still holds the line: nothing is deleted
    assert missing.doc_number in [x.doc_number for x in w.lines(upload_id)]
    assert missing.doc_number in [
        x.doc_number for x in flags.report_lines_for_day(w.db, w.agency_id, D20)
    ]
    # and the stored TJQ APRES of the close leaves it out too, its total without its cost
    stored = export_apres.close_day_with_export(w.db, w.accountant, w.day(), now=NOW)
    w.db.commit()
    assert stored is not None
    import io

    import openpyxl

    sheet = openpyxl.load_workbook(io.BytesIO(stored.content)).active
    assert sheet is not None
    docs = [str(c.value) for row in sheet.iter_rows(min_row=6, max_col=3) for c in row[2:3]]
    assert missing.doc_number not in docs


def test_the_decision_survives_a_rerun(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    validate(w, w.accountant, flag.id, True)
    w.run()
    w.run(actor=w.accountant)
    (kept,) = w.live()
    assert (kept.id, kept.status) == (flag.id, "resolved")
    assert flags.is_current(w.db, w.manager, w.day())
    assert gate(w) == []
    # a new upload of the same report keeps it too
    w.upload()
    w.run()
    (again,) = w.live()
    assert (again.id, again.status) == (flag.id, "resolved")


def test_an_answer_waiting_for_validation_survives_a_rerun(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    w.run()
    (kept,) = w.live()
    assert (kept.id, kept.status) == (flag.id, "answered")


def test_a_changed_report_line_reopens_the_question(w: FlagWorld) -> None:
    flag, missing = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    validate(w, w.accountant, flag.id, True)
    index = next(i for i, x in enumerate(fx.LINES) if str(x["DOC NUMBER"]) == missing.doc_number)
    w.upload(w.changed_20oct(index, **{"TOTAL DOC": 777}))
    w.run()
    (fresh,) = w.live()
    assert fresh.id != flag.id and fresh.status == "open"  # another ticket state: asked again


def superseded(w: FlagWorld) -> list[list[int]]:
    return [
        e.details["flag_ids"]
        for e in w.db.scalars(select(AuditEvent).order_by(AuditEvent.id))
        if e.event_type == "comparison_flags_superseded"
    ]


def test_entering_the_ticket_after_all_ends_the_set_aside_and_is_audited(w: FlagWorld) -> None:
    flag, missing = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    validate(w, w.accountant, flag.id, True)
    sale = w.sell([w.ticket_of(missing)], sign=missing.staff_sign)
    w.run()
    assert status_of(w, flag.id) == "superseded"
    assert superseded(w) == [[flag.id]]  # a validated decision never disappears silently
    assert approvals.set_aside_for_day(w.db, w.manager, w.day()) == ()
    report = export_apres.apres_rows(w.db, w.manager, D20)
    assert report is not None
    assert missing.doc_number in [line.doc_number for line in report.lines]
    # the sale voided, the ticket is asked about again: the old decision does not come back
    sales.void_sale(w.db, w.manager, sale.id, "Saisie par erreur", now=NOW)
    w.db.commit()
    w.run()
    (fresh,) = w.live()
    assert (fresh.kind, fresh.status) == ("not_sent", "open") and fresh.id != flag.id
    assert gate(w) == ["1 écart bloquant reste à traiter."]


def test_the_decision_survives_a_reopened_day(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    validate(w, w.accountant, flag.id, True)
    assert gate(w) == []
    approvals.close_day(w.db, w.accountant, w.day(), now=NOW)
    w.db.commit()
    days.reopen_day(w.db, w.manager, w.day(), "Erreur de saisie", now=NOW)
    w.db.commit()
    w.run()
    (kept,) = w.live()
    assert (kept.id, kept.status) == (flag.id, "resolved")
    assert superseded(w) == []
    assert gate(w) == []


# --- the lists and the audit ----------------------------------------------------------------------


def test_the_set_aside_tickets_of_the_day_are_listed_with_their_reason(w: FlagWorld) -> None:
    flag, missing = not_sent_world(w)
    assert approvals.set_aside_for_day(w.db, w.manager, w.day()) == ()
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    assert approvals.set_aside_for_day(w.db, w.manager, w.day()) == ()  # not validated yet
    validate(w, w.accountant, flag.id, True)
    (item,) = approvals.set_aside_for_day(w.db, w.manager, w.day())
    assert (item.flag_id, item.doc_number, item.sign, item.reason) == (
        flag.id,
        missing.doc_number,
        "0004SV",
        REASON,
    )
    assert (item.answered_by, item.validated_by) == (w.staff.id, w.accountant.id)
    assert item.total_doc == missing.total_doc and item.pax_name == missing.pax_name
    # staff see the tickets of their own signs only
    assert len(approvals.set_aside_for_day(w.db, w.staff, w.day())) == 1
    assert approvals.set_aside_for_day(w.db, w.staff2, w.day()) == ()


def test_the_partner_list_is_not_confused_with_it(w: FlagWorld) -> None:
    flag, missing = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    validate(w, w.accountant, flag.id, True)
    summary = flags.day_summary(w.db, w.manager, w.day())
    assert summary.partner_not_in_report == ()
    assert approvals.partner_list(w.db, w.manager, w.day()).tickets == ()
    assert missing.doc_number not in [t.doc_number for t in summary.cancelled]


def test_audit_records_ids_and_never_the_reason(w: FlagWorld) -> None:
    flag, _ = not_sent_world(w)
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    validate(w, w.accountant, flag.id, True)
    events = [
        e
        for e in w.db.scalars(select(AuditEvent).order_by(AuditEvent.id))
        if e.event_type in ("flag_answered", "flag_validated")
    ]
    assert [(e.event_type, e.details["choice"], e.details["status"]) for e in events] == [
        ("flag_answered", "not_a_sale", "answered"),
        ("flag_validated", "validated", "resolved"),
    ]
    for e in events:
        assert e.details["flag_id"] == flag.id and e.details["kind"] == "not_sent"
        assert REASON not in str(e.details) and "Réservation" not in str(e.details)


# --- partner accounts (F4) ------------------------------------------------------------------------


def test_the_rfnd_proposal_ignores_a_set_aside_refund_line(w: FlagWorld) -> None:
    index = next(i for i, x in enumerate(fx.LINES) if x["TRNC"] == "TKTT" and x["AS"] == "0004SV")
    data = w.changed_20oct(index, TRNC="RFND", **{"TOTAL DOC": -2505})
    flag, missing = not_sent_world(w, data=data)
    assert missing.trnc == "RFND" and missing.total_doc == Decimal("-2505")
    answer(w, w.staff, flag.id, "not_a_sale", REASON)
    validate(w, w.accountant, flag.id, True)
    proposed = partner_refunds.propose_after_comparison(w.db, w.manager, D20, now=NOW)
    assert proposed == []
    assert (w.db.scalar(select(func.count()).select_from(PartnerEntry)) or 0) == 0

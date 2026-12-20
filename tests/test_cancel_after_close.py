"""« Annuler après clôture » (owner decision, 20 Dec 2026): the manager cancels a sale of a closed
day in one guided action, on the made-up 20 October report. Service level: what is written, what
is refused, and that a close still blocked by something else rolls everything back."""

from __future__ import annotations

import io
from datetime import timedelta
from decimal import Decimal
from typing import Any

import openpyxl
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import (
    approvals,
    audit,
    cancel_after_close,
    days,
    export_apres,
    flags,
    partner_book,
    sales,
)
from app.comparison import normalise_doc
from app.models import (
    AuditEvent,
    ComparisonFlag,
    ComparisonRun,
    DayAcknowledgement,
    DayEvent,
    DayExport,
    FlagDecision,
    PartnerEntry,
    SaleVersion,
    User,
)
from app.sales import SaleInput, SaleView, TicketInput
from tests.flag_support import D20, NOW, FlagWorld

LATER = NOW + timedelta(hours=2)
REASON = "Le client a renoncé au voyage"


@pytest.fixture
def w(session: Session) -> FlagWorld:
    return FlagWorld(session)


# --- the worlds ---------------------------------------------------------------------------------


def close(w: FlagWorld) -> None:
    export_apres.close_day_with_export(w.db, w.accountant, w.day(), now=NOW)
    w.db.commit()
    assert w.day().status == "closed"


def clear_day(w: FlagWorld, *, skip: tuple[str, ...] = ()) -> tuple[int, list[SaleView]]:
    """The report sold line for line (but ``skip``), compared: nothing blocks."""
    upload_id = w.upload().upload_id
    made = w.sell_all_issued(upload_id, skip=skip)
    return upload_id, made


def issued(w: FlagWorld, upload_id: int) -> list[Any]:
    return [x for x in w.lines(upload_id) if x.trnc == "TKTT"]


def direct(w: FlagWorld, tickets: list[TicketInput], *, payment: str, sign: str) -> SaleView:
    data = SaleInput(
        tickets=tickets,
        ag_kind="direct",
        pb="88000",
        clt="Client Fictif",
        payment_method=payment,
        staff_sign=sign,
    )
    view = sales.create_sale(w.db, w.manager, data, day=D20, now=NOW).sale
    w.db.commit()
    return view


def closed_with(w: FlagWorld, kind: str) -> SaleView:
    """A closed 20 October whose one sale of interest is ``kind``: a cash sale, a credit sale, a
    partner sale (its ticket in the report), or one sale of two tickets."""
    upload_id = w.upload().upload_id
    lines = issued(w, upload_id)
    if kind == "multi":
        first, second = [x for x in lines if x.staff_sign == "0004SV"][:2]
        target_docs = {first.doc_number, second.doc_number}
    else:
        first = lines[0]
        target_docs = {first.doc_number}
    w.sell_all_issued(upload_id, skip=tuple(target_docs))
    if kind == "cash":
        target = direct(w, [w.ticket_of(first)], payment="cash", sign=first.staff_sign)
    elif kind == "credit":
        target = direct(w, [w.ticket_of(first)], payment="credit", sign=first.staff_sign)
    elif kind == "partner":
        target = w.sell([w.ticket_of(first)], sign=first.staff_sign, partner=True)
    else:
        target = direct(w, [w.ticket_of(first), w.ticket_of(second)], payment="cash", sign="0004SV")
    w.run()
    close(w)
    return target


def cancel(w: FlagWorld, sale_id: int, *, actor: User | None = None, reason: str = REASON) -> Any:
    view = sales.get_sale_for(w.db, w.manager, sale_id)
    assert view is not None
    done = cancel_after_close.cancel_after_close(
        w.db, actor or w.manager, sale_id, reason, expected_version=view.version_no, now=LATER
    )
    w.db.commit()
    return done


def count(w: FlagWorld, model: Any) -> int:
    return w.db.scalar(select(func.count()).select_from(model)) or 0


TABLES = (
    AuditEvent,
    DayEvent,
    DayExport,
    FlagDecision,
    ComparisonFlag,
    ComparisonRun,
    SaleVersion,
    PartnerEntry,
    DayAcknowledgement,
)


def snapshot(w: FlagWorld) -> dict[str, int]:
    w.db.expire_all()
    return {model.__tablename__: count(w, model) for model in TABLES}


def stored_cells(w: FlagWorld, version: int) -> set[str]:
    stored = export_apres.get_export(w.db, w.agency_id, w.day().id, version)
    assert stored is not None
    ws = openpyxl.load_workbook(io.BytesIO(stored.content)).active
    assert ws is not None
    return {str(c.value) for row in ws.iter_rows() for c in row if c.value is not None}


def docs_of(view: SaleView) -> set[str]:
    return {normalise_doc(t.doc_number, t.airline) for t in view.tickets}


def flags_of(w: FlagWorld, docs: set[str]) -> list[ComparisonFlag]:
    return [f for f in w.live() if f.doc_number in docs]


# --- the guided action ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["cash", "credit", "partner", "multi"])
def test_one_action_cancels_sets_aside_and_closes_again(w: FlagWorld, kind: str) -> None:
    target = closed_with(w, kind)
    docs = docs_of(target)
    assert {d for d in docs if any(d in cell for cell in stored_cells(w, 1))} == docs
    done = cancel(w, target.id)
    w.db.expire_all()
    day = w.day()
    assert day.status == "closed" and day.closed_by_user_id == w.manager.id
    view = sales.get_sale_for(w.db, w.manager, target.id)
    assert view is not None and view.status == "voided" and view.reason == REASON
    assert view.actor_user_id == w.manager.id
    # the « Non envoyé » flags of the sale's tickets, set aside by the manager alone
    found = flags_of(w, docs)
    assert {f.doc_number for f in found} == docs and len(found) == len(docs)
    assert all(f.kind == "not_sent" and f.status == "resolved" for f in found)
    assert set(done.set_aside) == {f.id for f in found}
    for f in found:
        rows = [(d.stage, d.choice, d.actor_user_id, d.reason) for d in decisions_of(w, f.id)]
        guided = f"Annulation après clôture par le gérant (vente {target.id})"
        assert rows == [
            ("agent", "not_a_sale", w.manager.id, REASON),
            ("validator", "validated", w.manager.id, guided),
        ]
    aside = approvals.set_aside_for_day(w.db, w.manager, day)
    assert {a.doc_number for a in aside} >= {t.doc_number for t in target.tickets}
    assert all(a.guided for a in aside) and all(a.reason == REASON for a in aside)
    # a new TJQ APRES without the tickets; version 1 stays as it was
    assert export_apres.stored_versions(w.db, w.agency_id, day.id) == [1, 2]
    assert done.export_version == 2
    later = stored_cells(w, 2)
    assert not any(d in cell for d in docs for cell in later)
    # the day's history: reopened (with the sale and the reason), closed again
    kinds = [(e.kind, e.actor_user_id) for e in days.day_events(w.db, w.agency_id, day.id)]
    assert kinds[-2:] == [("reopen", w.manager.id), ("close", w.manager.id)]
    reopen = days.day_events(w.db, w.agency_id, day.id)[-2]
    assert reopen.reason == f"Annulation après clôture de la vente {target.id} : {REASON}"
    events = [e.event_type for e in w.db.scalars(select(AuditEvent).order_by(AuditEvent.id))]
    tail = events[events.index(audit.DAY_REOPENED) :]
    for expected in (
        audit.SALE_VOIDED,
        audit.COMPARISON_RUN,
        audit.FLAG_ANSWERED,
        audit.FLAG_VALIDATED,
        audit.DAY_CLOSED,
        audit.DAY_EXPORT_STORED,
    ):
        assert expected in tail
    assert tail[-1] == audit.SALE_CANCELLED_AFTER_CLOSE
    assert audit.PERMISSION_DENIED not in tail
    last = w.db.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(1)).one()
    assert last.details == {
        "sale_id": target.id,
        "report_day_id": day.id,
        "set_aside": len(docs),
        "export_version": 2,
    }


def decisions_of(w: FlagWorld, flag_id: int) -> list[FlagDecision]:
    return list(
        w.db.scalars(
            select(FlagDecision).where(FlagDecision.flag_id == flag_id).order_by(FlagDecision.id)
        )
    )


def test_a_partner_sale_changes_the_partner_account_as_a_manual_void(
    w: FlagWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = closed_with(w, "partner")
    seen: list[tuple[Any, ...]] = []
    real = partner_book.correct_after_close

    def spy(db: Session, actor: User, sale_id: int, before: Any, after: Any, **kw: Any) -> Any:
        seen.append((actor.id, sale_id, before, after, kw["action"]))
        return real(db, actor, sale_id, before, after, **kw)

    monkeypatch.setattr(partner_book, "correct_after_close", spy)
    cancel(w, target.id)
    share = partner_book.SaleShare(w.badi.id, D20, target.pb)
    assert seen == [(w.manager.id, target.id, share, None, partner_book.ACTION_VOIDED)]
    live = sales.sales_for_day_for(w.db, w.manager, D20)
    assert target.id not in {v.id for v in live if v.status == "active"}


def test_a_partner_sale_not_in_the_report_has_nothing_to_set_aside(w: FlagWorld) -> None:
    upload_id, _ = clear_day(w)
    line = issued(w, upload_id)[0]
    target = w.sell([w.ticket_of(line, doc_number="3949999998")], partner=True)
    w.run()
    seen = approvals.partner_digest(w.db, w.accountant, w.day())
    approvals.acknowledge_partner_list(w.db, w.accountant, w.day(), seen_digest=seen, now=NOW)
    w.db.commit()
    close(w)
    done = cancel(w, target.id)
    assert done.set_aside == () and done.export_version == 2
    assert w.day().status == "closed"
    assert approvals.set_aside_for_day(w.db, w.manager, w.day()) == ()


# --- when something else still blocks: all or nothing -----------------------------------------


def assert_untouched(w: FlagWorld, before: dict[str, int], sale_id: int) -> None:
    w.db.expire_all()
    assert w.day().status == "closed"
    view = sales.get_sale_for(w.db, w.manager, sale_id)
    assert view is not None and view.status == "active"
    assert snapshot(w) == before
    assert export_apres.stored_versions(w.db, w.agency_id, w.day().id) == [1]


def test_a_changed_partner_list_rolls_everything_back(w: FlagWorld) -> None:
    upload_id, _ = clear_day(w)
    line = issued(w, upload_id)[0]
    target = w.sell([w.ticket_of(line, doc_number="3949999997")], partner=True)
    w.sell([w.ticket_of(line, doc_number="3949999996")], partner=True)
    w.run()
    seen = approvals.partner_digest(w.db, w.accountant, w.day())
    approvals.acknowledge_partner_list(w.db, w.accountant, w.day(), seen_digest=seen, now=NOW)
    w.db.commit()
    close(w)
    before = snapshot(w)
    view = sales.get_sale_for(w.db, w.manager, target.id)
    assert view is not None
    with pytest.raises(approvals.CloseBlocked) as caught:
        cancel_after_close.cancel_after_close(
            w.db, w.manager, target.id, REASON, expected_version=view.version_no, now=LATER
        )
    w.db.rollback()
    assert caught.value.reasons == [approvals.GATE_LIST]
    assert_untouched(w, before, target.id)


def test_another_open_gap_rolls_everything_back(w: FlagWorld) -> None:
    _, made = clear_day(w)
    w.run()
    close(w)
    # a corrected report arrived after the close: comparing again finds another gap
    w.upload(w.changed_20oct(1, **{"PAX NAME": "SYNTH/CHANGED"}), name="20OCT-v2.xlsx")
    before = snapshot(w)
    target = made[-1]
    with pytest.raises(approvals.CloseBlocked) as caught:
        cancel_after_close.cancel_after_close(
            w.db, w.manager, target.id, REASON, expected_version=target.version_no, now=LATER
        )
    w.db.rollback()
    assert caught.value.reasons
    assert_untouched(w, before, target.id)
    flag = flags_of(w, docs_of(target))
    assert not any(f.kind == "not_sent" for f in flag)  # no flag answered, none left behind


# --- refusals (before anything is written) ------------------------------------------------------


def test_a_day_that_is_not_closed_is_refused(w: FlagWorld) -> None:
    _, made = clear_day(w)
    w.run()
    before = snapshot(w)
    with pytest.raises(days.DayError) as caught:
        cancel(w, made[0].id)
    w.db.rollback()
    assert str(caught.value) == cancel_after_close.DAY_NOT_CLOSED
    assert snapshot(w) == before


def test_an_already_cancelled_sale_is_refused_and_a_second_submit_says_so(w: FlagWorld) -> None:
    target = closed_with(w, "cash")
    cancel(w, target.id)
    before = snapshot(w)
    with pytest.raises(sales.SaleVoided):
        cancel_after_close.cancel_after_close(
            w.db, w.manager, target.id, REASON, expected_version=target.version_no, now=LATER
        )
    w.db.rollback()
    assert snapshot(w) == before


def test_a_stale_page_and_a_bad_reason_are_refused(w: FlagWorld) -> None:
    target = closed_with(w, "cash")
    before = snapshot(w)
    with pytest.raises(sales.StaleSale):
        cancel_after_close.cancel_after_close(
            w.db, w.manager, target.id, REASON, expected_version=target.version_no + 1, now=LATER
        )
    w.db.rollback()
    with pytest.raises(sales.InvalidReason):
        cancel_after_close.cancel_after_close(
            w.db, w.manager, target.id, "non", expected_version=target.version_no, now=LATER
        )
    w.db.rollback()
    assert snapshot(w) == before


@pytest.mark.parametrize("who", ["accountant", "staff", "inactive manager"])
def test_only_the_manager_and_the_refusal_is_audited(w: FlagWorld, who: str) -> None:
    target = closed_with(w, "cash")
    if who == "inactive manager":
        w.manager.is_active = False
        w.db.commit()
        actor = w.manager
    else:
        actor = getattr(w, who)
    before = snapshot(w)
    with pytest.raises(cancel_after_close.CancelForbidden):
        cancel_after_close.cancel_after_close(
            w.db, actor, target.id, REASON, expected_version=target.version_no, now=LATER
        )
    w.db.rollback()
    after = snapshot(w)
    assert after.pop("audit_events") == before.pop("audit_events") + 1
    assert after == before
    last = w.db.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).limit(1)).one()
    assert last.event_type == audit.PERMISSION_DENIED
    assert last.details == {"action": "cancel_after_close"}
    assert w.day().status == "closed"


def test_another_agencys_sale_is_not_found(w: FlagWorld) -> None:
    target = closed_with(w, "cash")
    with pytest.raises(sales.SaleNotFound):
        cancel_after_close.cancel_after_close(
            w.db, w.other_manager, target.id, REASON, expected_version=1, now=LATER
        )


# --- the exception stays narrow ------------------------------------------------------------------


def test_the_exception_refuses_anything_but_a_sale_the_manager_just_cancelled(
    w: FlagWorld,
) -> None:
    target = closed_with(w, "cash")
    day = w.day()
    with pytest.raises(approvals.ApprovalError):
        approvals.set_aside_for_cancelled_sale(w.db, w.manager, day, target, REASON, now=LATER)
    with pytest.raises(approvals.ApprovalForbidden):
        approvals.set_aside_for_cancelled_sale(w.db, w.accountant, day, target, REASON, now=LATER)
    w.db.rollback()


def test_the_usual_validation_still_refuses_ones_own_answer(w: FlagWorld) -> None:
    upload_id, _ = clear_day(w, skip=(issued_doc(w),))
    w.run()
    flag = next(f for f in w.live() if f.kind == "not_sent")
    approvals.answer_flag(w.db, w.manager, flag.id, "not_a_sale", REASON, now=NOW)
    w.db.commit()
    with pytest.raises(approvals.ApprovalForbidden):
        approvals.validate_flag(w.db, w.manager, flag.id, True, now=NOW)
    w.db.rollback()
    assert upload_id


def issued_doc(w: FlagWorld) -> str:
    from tests.fixtures import synthetic_20oct as fx

    return next(str(x["DOC NUMBER"]) for x in fx.LINES if x["TRNC"] == "TKTT")


def test_amounts_are_untouched_for_the_other_sales(w: FlagWorld) -> None:
    target = closed_with(w, "cash")
    others = [v for v in sales.sales_for_day_for(w.db, w.manager, D20) if v.id != target.id]
    cancel(w, target.id)
    after = {v.id: v for v in sales.sales_for_day_for(w.db, w.manager, D20)}
    for v in others:
        assert after[v.id].status == "active" and after[v.id].pb == v.pb
        assert after[v.id].version_no == v.version_no
    assert sum((after[v.id].pb for v in others), Decimal(0)) > 0
    assert flags.is_current(w.db, w.manager, w.day())

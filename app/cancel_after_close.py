"""« Annuler après clôture »: the manager cancels a sale of a closed day in one guided action
(owner decision, 20 Dec 2026).

The manual path is six steps across two people: reopen the day, cancel the sale, compare again,
answer the « Non envoyé » gap « Pas une vente », have the other validator approve it, close the
day again. ``cancel_after_close`` runs the same steps with the same domain functions, in ONE
transaction, so every day event, sale version, flag decision and audit event is the one the
manual path writes:

1. ``days.reopen_day`` (the reason names the sale, so « Historique de la journée » says why);
2. ``sales.void_sale`` with the manager's reason, built on the version the page showed (a
   partner sale's account changes exactly as for a manual void);
3. ``flags.run_comparison``;
4. ``approvals.set_aside_for_cancelled_sale``: the report tickets of THIS sale now flagged
   « Non envoyé » are set aside « Pas une vente », answered and validated by the manager. That is
   the one narrow exception to « nobody validates their own answer »; nothing else is touched;
5. ``export_apres.close_day_with_export``: the close gate, the close and a new TJQ APRES version.

When the gate still finds something (another open gap, a validation waiting, the partner list,
a comparison that cannot be made) the close raises ``approvals.CloseBlocked`` and the CALLER ROLLS
EVERYTHING BACK: the day stays closed, the sale active, no flag answered, no new TJQ APRES. Each
refusal before the first write is the one the manual path gives (a day that is not closed, a
sale already cancelled, a stale page); a refusal of the role is audited like any other.

The refund to the client stays a separate step (the client's account). The caller commits.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import approvals, audit, days, export_apres, flags, permissions, sales
from app.clock import utc_now
from app.models import AG_DIRECT, DAY_CLOSED, SALE_VOIDED, ReportDay, User
from app.reasons import MAX_REASON_LENGTH, ReasonError, required_reason
from app.sales_rules import SaleView

FORBIDDEN: Final = "Seul le gérant peut annuler une vente après la clôture."
DAY_NOT_CLOSED: Final = (
    "La journée de cette vente n'est pas clôturée : utilisez « Annuler la vente »."
)
REOPEN_REASON: Final = "Annulation après clôture de la vente {sale_id} : {reason}"
NOTHING_CHANGED: Final = (
    "Rien n'a été changé : la journée reste clôturée et la vente active. "
    "Faites-le pas à pas : rouvrez la journée, annulez la vente, traitez les écarts, "
    "puis clôturez."
)


class CancelForbidden(sales.SaleForbidden):
    """The actor is not the manager (audited, refused before any write)."""


@dataclass(frozen=True)
class CancelResult:
    sale: SaleView
    set_aside: tuple[int, ...]  # the flags set aside « Pas une vente »
    export_version: int | None  # the new TJQ APRES version (None: no report, never here)


def refusal(actor: User, view: SaleView, report_day: ReportDay | None) -> str | None:
    """Why the action cannot start on this sale, as the French message the manual path would
    give, or None. Reads nothing; the action checks everything again."""
    if view.status == SALE_VOIDED:
        return sales.VOIDED
    if report_day is None or report_day.status != DAY_CLOSED:
        return DAY_NOT_CLOSED
    if not permissions.can_reopen_day(actor):
        return FORBIDDEN
    return None


def offered(actor: User, view: SaleView, report_day: ReportDay | None) -> bool:
    """The sale page shows « Annuler après clôture » (the manager, an active sale, a closed day)."""
    return refusal(actor, view, report_day) is None


def counter_paid(view: SaleView) -> bool:
    """A direct sale paid at the counter: its money goes back through the client's account."""
    return view.ag_kind == AG_DIRECT and view.payment_method != "credit"


def _report_day(db: Session, agency_id: int, report_day_id: int) -> ReportDay:
    return db.scalars(
        select(ReportDay).where(ReportDay.agency_id == agency_id, ReportDay.id == report_day_id)
    ).one()


def _reopen_reason(sale_id: int, reason: str) -> str:
    text = REOPEN_REASON.format(sale_id=sale_id, reason=reason)
    return text[:MAX_REASON_LENGTH]


def cancel_after_close(
    db: Session,
    actor: User,
    sale_id: int,
    reason: str | None,
    *,
    expected_version: int,
    now: datetime | None = None,
    ip: str | None = None,
) -> CancelResult:
    """Cancel an active sale of a closed day and close the day again (see the module text).
    Raises ``CancelForbidden`` (not the manager), ``sales.SaleNotFound``, ``sales.SaleVoided``,
    ``sales.StaleSale``, ``sales.InvalidReason``, ``days.DayError`` (the day is not closed),
    ``approvals.CloseBlocked`` (something else blocks: ROLL BACK) and whatever the steps raise
    (``UserError``: roll back). The caller commits on success."""
    moment = now or utc_now()
    # Every right the steps check, checked here first: a refusal commits its audit row at once,
    # so none may happen after the first write.
    if not (
        actor.is_active
        and permissions.can_reopen_day(actor)
        and permissions.can_close_day(actor)
        and permissions.can_validate_money(actor)
    ):
        audit.refused(
            db, "cancel_after_close", agency_id=actor.agency_id, actor_user_id=actor.id, ip=ip,
            now=moment,
        )  # fmt: skip
        raise CancelForbidden(FORBIDDEN)
    view = sales.get_sale_for(db, actor, sale_id)
    if view is None:
        raise sales.SaleNotFound
    if view.status == SALE_VOIDED:
        raise sales.SaleVoided
    if view.version_no != expected_version:
        raise sales.StaleSale
    try:
        clean = required_reason(reason)
    except ReasonError as exc:
        raise sales.InvalidReason(str(exc)) from None
    report_day = _report_day(db, actor.agency_id, view.report_day_id)
    if report_day.status != DAY_CLOSED:
        raise days.DayError(DAY_NOT_CLOSED)
    # From here on everything is written in the caller's transaction: all of it, or none.
    days.reopen_day(db, actor, report_day, _reopen_reason(view.id, clean), now=moment, ip=ip)
    voided = sales.void_sale(
        db, actor, view.id, clean, now=moment, ip=ip, expected_version=expected_version
    )
    if flags.latest_upload_for_day(db, actor.agency_id, report_day.day) is not None:
        flags.run_comparison(db, actor, report_day, now=moment, ip=ip)
    set_aside = approvals.set_aside_for_cancelled_sale(
        db, actor, report_day, voided, clean, now=moment, ip=ip
    )
    stored = export_apres.close_day_with_export(db, actor, report_day, now=moment, ip=ip)
    audit.record(
        db,
        audit.SALE_CANCELLED_AFTER_CLOSE,
        agency_id=actor.agency_id,
        actor_user_id=actor.id,
        ip=ip,
        details={
            "sale_id": view.id,
            "report_day_id": report_day.id,
            "set_aside": len(set_aside),
            "export_version": stored.version if stored is not None else None,
        },
        now=moment,
    )
    return CancelResult(voided, set_aside, stored.version if stored is not None else None)


__all__ = [
    "DAY_NOT_CLOSED",
    "FORBIDDEN",
    "NOTHING_CHANGED",
    "CancelForbidden",
    "CancelResult",
    "cancel_after_close",
    "counter_paid",
    "offered",
    "refusal",
]

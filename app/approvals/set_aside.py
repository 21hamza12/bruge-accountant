"""The tickets set aside as « Pas une vente » (decision 27), for the pages and the TJQ APRES.

A ticket the Amadeus report lists but nobody entered (a ``not_sent`` flag) is **set aside** once
an agent answered ``not_a_sale`` with a reason and a second person (a manager or the accountant
who did not answer) validated it: the flag is ``resolved``. Nothing is deleted: the Amadeus line
stays in the report (the TJQ AVANT) and in the history, and no sale is made.

* ``set_aside_for_day``: what the day page, the close confirmation and the parallel-run page show
  under « Billets écartés (pas une vente) », with the reason. A staff member sees the tickets of
  their own signs only (the same rule as the flags, ``flags.flags_for_day``).
* ``set_aside_docs``: the ticket numbers the TJQ APRES leaves out on purpose (it lists the sales
  of the day against the report; a ticket that was never a sale has no line there).

These are neither the partner tickets missing from the report (app sales issued in another
office, acknowledged with « J'ai vu la liste ») nor the cancelled lines: those are app tickets or
CANX lines, never a ``not_sent`` flag.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import flags
from app.comparison import normalise_doc
from app.models import (
    CHOICE_NOT_A_SALE,
    CHOICE_VALIDATED,
    FLAG_NOT_SENT,
    FLAG_RESOLVED,
    STAGE_AGENT,
    STAGE_VALIDATOR,
    ComparisonFlag,
    FlagDecision,
    ReportDay,
    User,
)


@dataclass(frozen=True)
class SetAside:
    """One ticket set aside: the report's facts, the reason and who decided."""

    flag_id: int
    doc_number: str
    sign: str
    trnc: str
    total_doc: Decimal | None
    pax_name: str
    reason: str
    answered_by: int
    validated_by: int

    @property
    def guided(self) -> bool:
        """Set aside by the manager alone, inside « Annuler après clôture »: the only way the
        answer and the validation can carry the same person (``set_aside_for_cancelled_sale``)."""
        return self.answered_by == self.validated_by


def _settled(
    db: Session, agency_id: int, rows: Iterable[ComparisonFlag]
) -> list[tuple[ComparisonFlag, FlagDecision, FlagDecision]]:
    """The resolved ``not_sent`` flags whose newest agent answer is ``not_a_sale`` and whose newest
    decision is a validation, with that answer and that validation (one query)."""
    wanted = [f for f in rows if f.kind == FLAG_NOT_SENT and f.status == FLAG_RESOLVED]
    if not wanted:
        return []
    by_flag: dict[int, list[FlagDecision]] = {}
    for d in db.scalars(
        select(FlagDecision)
        .where(
            FlagDecision.agency_id == agency_id,
            FlagDecision.flag_id.in_([f.id for f in wanted]),
        )
        .order_by(FlagDecision.id)
    ):
        by_flag.setdefault(d.flag_id, []).append(d)
    out = []
    for f in wanted:
        decided = by_flag.get(f.id, [])
        agents = [d for d in decided if d.stage == STAGE_AGENT]
        if not agents or agents[-1].choice != CHOICE_NOT_A_SALE:
            continue
        last = decided[-1]
        if last.stage != STAGE_VALIDATOR or last.choice != CHOICE_VALIDATED:
            continue
        out.append((f, agents[-1], last))
    return out


def set_aside_for_day(db: Session, actor: User, report_day: ReportDay) -> tuple[SetAside, ...]:
    """The tickets of the day set aside as not a sale that the actor may see, in flag order."""
    settled = _settled(db, actor.agency_id, flags.flags_for_day(db, actor, report_day))
    if not settled:
        return ()
    lines = {
        normalise_doc(x.doc_number, x.airline): x
        for x in flags.report_lines_for_day(db, actor.agency_id, report_day.day)
    }
    out = []
    for f, answer, validation in settled:
        line = lines.get(f.doc_number)
        out.append(
            SetAside(
                flag_id=f.id,
                doc_number=line.doc_number if line is not None else f.doc_number,
                sign=f.responsible_sign,
                trnc=f.amadeus_value or "",
                total_doc=line.total_doc if line is not None else None,
                pax_name=line.pax_name if line is not None else "",
                reason=answer.reason or "",
                answered_by=answer.actor_user_id,
                validated_by=validation.actor_user_id,
            )
        )
    return tuple(out)


def not_sent_raised(
    db: Session, agency_id: int, report_day_id: int, docs: Iterable[str]
) -> dict[int, datetime]:
    """The « Non envoyé » flags ever raised on this day for these (normalised) ticket numbers:
    flag id -> when it was raised. Reads only (the guard of « Annuler après clôture »)."""
    rows = db.scalars(
        select(ComparisonFlag).where(
            ComparisonFlag.agency_id == agency_id,
            ComparisonFlag.report_day_id == report_day_id,
            ComparisonFlag.kind == FLAG_NOT_SENT,
            ComparisonFlag.doc_number.in_(sorted(docs)),
        )
    ).all()
    return {f.id: f.created_at for f in rows}


def ever_answered_not_a_sale(db: Session, agency_id: int, flag_ids: Iterable[int]) -> bool:
    """One of these flags was answered « Pas une vente » at some point. Reads only."""
    found = db.scalars(
        select(FlagDecision.id)
        .where(
            FlagDecision.agency_id == agency_id,
            FlagDecision.flag_id.in_(list(flag_ids)),
            FlagDecision.choice == CHOICE_NOT_A_SALE,
        )
        .limit(1)
    ).first()
    return found is not None


def set_aside_docs(db: Session, agency_id: int, report_day_id: int) -> frozenset[str]:
    """The normalised ticket numbers of the day set aside as not a sale (every sign)."""
    rows = db.scalars(
        select(ComparisonFlag).where(
            ComparisonFlag.agency_id == agency_id,
            ComparisonFlag.report_day_id == report_day_id,
            ComparisonFlag.kind == FLAG_NOT_SENT,
            ComparisonFlag.status == FLAG_RESOLVED,
        )
    )
    return frozenset(f.doc_number for f, _, _ in _settled(db, agency_id, rows))

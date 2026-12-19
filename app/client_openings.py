"""Client opening balances (phase G, slice G6; decision 32): what a client still owed before the
application started, typed once as **one total**: an amount and the day it stood (« doit
45 000 au 1er janvier »), with an optional note. No invoice number, no ticket: the agency has no
usable list of the old software's unpaid invoices.

**Who.** The accountant or the manager enter it (``permissions.can_record_client_payment``).
It is a debt created by typing a number, so the accountant's waits for the manager
(« en attente du gérant ») and counts for nothing until approved
(``permissions.can_approve_client_correction``); the manager's counts at once, as a credit note
does. A refusal says why. Only the manager cancels one that counts, with a reason: a second
append-only row (``client_opening_balance_cancellations``), never an edit of the amount. Agents
see none of it.

**Rules.** At most one **live** opening balance (pending or counted) per client, its group
included (the clients merged into it): checked under ``client_links.lock_clients``, the lock the
invoice and payment numbers use (no index can say it: the state is in the decisions and the
cancellations). ``as_of`` is never in the future and never before ``CLIENT_DATE_FLOOR`` (the
statements' floor). A merged client is refused, pointing to the client kept. **Merges**: like a
payment, an opening balance stays on the client it was entered on and counts on the client kept
(the account reads its group), so when two clients that each had one are merged, both count:
the one-per-client rule only stops a new entry; it never drops money already counted.

**Money.** A counted opening balance is a debt line of the account dated ``as_of``
(``client_ledger.OpeningItem``): it raises the balance. It **starts to count** at its entry
when the manager typed it, at the manager's approval otherwise (``Opening.counts_from``): a
payment recorded until then (its ``created_at``, not the day typed) keeps the spread it had, so
a sale shown paid stays paid, and only what it still has left pays it (never a credit beside an
opening balance still owed). Payments recorded after pay it like the oldest debt (payments go
to the oldest lines first; on the same day it comes before the sales). It
has no cost and no profit and is never in the sales reports: it is not a sale.

**Double clicks.** The form's ``request_key`` is stored on the row with its author (unique per
agency, author and key); the same form posted again by the same person returns the row already
stored; the key reused with other values is refused (``StaleRequestKey``). **Sales already in
the application**: a client with counted sales dated on or before ``as_of`` gets a warning
(their count and total, ``SalesBefore``) and the form must confirm before it is saved. A
decision or a cancellation posted twice by the same person returns the first.

**Audit** (ids, amounts and dates; never a name, a note or a reason):
``client_opening_balance_entered``, ``client_opening_balance_decided``,
``client_opening_balance_cancelled``. Every query filters on the agency explicitly, on top of
row-level security. Functions never commit, except the audit row of a refusal.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, aliased

from app import audit, client_links, permissions, reasons
from app import client_accounts as ca
from app.client_accounts import (
    STATE_CANCELLED,
    STATE_COUNTED,
    STATE_PENDING,
    STATE_REJECTED,
    AccountConflict,
    AccountForbidden,
    AccountNotFound,
    ClientAccountError,
    Opening,
    StaleRequestKey,
    Written,
)
from app.client_ledger import KIND_OPENING
from app.client_links import root_id
from app.clock import Clock, utc_now
from app.formatting import date_fr, money_fr
from app.models import (
    DECISION_APPROVE,
    DECISION_REJECT,
    MAX_OPENING_NOTE,
    Client,
    ClientOpeningBalance,
    ClientOpeningBalanceCancellation,
    ClientOpeningBalanceDecision,
    User,
)
from app.parsing.amadeus import clean_text
from app.partner_ledger import ZERO
from app.sql_ids import among

STATE_LABELS = {
    STATE_PENDING: "en attente du gérant",
    STATE_COUNTED: "compte dans le solde",
    STATE_REJECTED: "refusé par le gérant",
    STATE_CANCELLED: "annulé par le gérant",
}
OPENING_NOT_FOUND = "Solde d'ouverture introuvable."
NO_DATE = "Saisissez la date du solde d'ouverture (AAAA-MM-JJ)."
NOTE_TOO_LONG = f"La note ne peut pas dépasser {MAX_OPENING_NOTE} caractères."
ON_MERGED = (
    "Ce client a été fusionné avec le client {code} : saisissez le solde d'ouverture sur le "
    "compte de {code}."
)
ALREADY_LIVE = (
    "Ce client a déjà un solde d'ouverture ({state}) : un seul par client. Le gérant doit le "
    "refuser ou l'annuler avant qu'un autre soit saisi."
)
NOT_MANAGER = "Seul le gérant approuve, refuse ou annule un solde d'ouverture."
NOT_COUNTED = {
    STATE_PENDING: (
        "Ce solde d'ouverture attend encore le gérant : refusez-le au lieu de l'annuler."
    ),
    STATE_REJECTED: "Ce solde d'ouverture a été refusé : il ne compte pas.",
}
ALREADY_CANCELLED = "Ce solde d'ouverture est déjà annulé."
SALES_BEFORE = (
    "Ces ventes sont déjà dans le compte : ne les comptez pas deux fois. Ce client a "
    "{count} vente(s) datée(s) du {as_of} ou avant, pour {total} MRU en tout. Si le solde "
    "d'ouverture ne les contient pas, cochez la case de confirmation et enregistrez de nouveau."
)


class SalesBefore(ClientAccountError):
    """The client has sales in the application dated on or before ``as_of``: the form must
    confirm they are not in the opening balance too."""


def _as_of(raw: str, today: date) -> date:
    if not isinstance(raw, str) or not raw.strip():
        raise ClientAccountError(NO_DATE)
    return ca.parse_day(raw, today)


def _note(raw: str) -> str | None:
    text = " ".join(clean_text(raw if isinstance(raw, str) else "").split())
    if not text:
        return None
    if len(text) > MAX_OPENING_NOTE:
        raise ClientAccountError(NOTE_TOO_LONG)
    return text


def _approval_note(raw: str) -> str | None:
    """An approval's note: optional and possibly short (« ok »); only a refusal needs a reason
    of ``MIN_REASON_LENGTH`` characters."""
    text = " ".join(clean_text(raw if isinstance(raw, str) else "").split())
    if len(text) > reasons.MAX_REASON_LENGTH:
        raise reasons.ReasonError(reasons.REASON_TOO_LONG)
    return text or None


def _group(db: Session, agency_id: int, client_id: int) -> set[int]:
    return {int(i) for i in db.scalars(ca._members(agency_id, client_id))}


def _check_manager(db: Session, actor: User, action: str, now: datetime, ip: str | None) -> None:
    ca._require(db, actor, action, now, ip)
    if not permissions.can_approve_client_correction(actor):
        audit.refused(
            db, action, agency_id=actor.agency_id, actor_user_id=actor.id, ip=ip, now=now
        )  # fmt: skip
        raise AccountForbidden(NOT_MANAGER)


def get_opening(
    db: Session, agency_id: int, opening_id: int, *, client_id: int | None = None
) -> Opening:
    """One opening balance of the agency, with its decision and cancellation; ``client_id``:
    it must count on that (active) client's account, else it is not found either."""
    found = [
        o
        for o in ca._openings(
            db, agency_id, select(ClientOpeningBalance.client_id).where(
                ClientOpeningBalance.agency_id == agency_id, ClientOpeningBalance.id == opening_id
            )
        )
        if o.row.id == opening_id
    ]  # fmt: skip
    if not found or (client_id is not None and found[0].owner != client_id):
        raise AccountNotFound(OPENING_NOT_FOUND)
    return found[0]


def enter_opening(
    db: Session,
    actor: User,
    client_id: int,
    *,
    amount: str,
    as_of: str,
    note: str = "",
    request_key: str,
    confirmed: bool = False,
    now: datetime | None = None,
    ip: str | None = None,
    clock: Clock = utc_now,
) -> Written:
    """« Solde d'ouverture »: what ``client_id`` owed on ``as_of``. The accountant's waits for
    the manager; the manager's counts at once. The same form posted twice by the same person
    returns the row already stored. When the client has counted sales in the application dated
    on or before ``as_of``, ``SalesBefore`` (their count and total) unless ``confirmed``: they
    are in the account already."""
    moment = now or clock()
    ca._require(db, actor, "enter_client_opening_balance", moment, ip)
    key = ca.check_request_key(request_key)
    agency_id = actor.agency_id
    value = ca._amount(amount)
    day = _as_of(as_of, moment.date())
    clean = _note(note)

    def existing() -> Written | None:
        row = db.scalars(
            select(ClientOpeningBalance)
            .where(
                ClientOpeningBalance.agency_id == agency_id,
                ClientOpeningBalance.created_by_user_id == actor.id,
                ClientOpeningBalance.request_key == key,
            )
            .execution_options(populate_existing=True)
        ).one_or_none()
        if row is None:
            return None
        if row.client_id not in _group(db, agency_id, client_id):
            raise StaleRequestKey(ca.KEY_USED_ELSEWHERE)
        if (row.amount, row.as_of, row.note) != (value, day, clean):
            raise StaleRequestKey(ca.KEY_REUSED)
        return Written(row, False)

    found = existing()
    if found is not None:
        return found
    waits = ca._check_approver(db, actor)
    client_links.lock_clients(db, agency_id)
    if now is None:  # the stamp is read once the lock is held: never before a payment, an
        moment = clock()  # opening balance or a decision written by whoever held it before
    found = existing()  # a double click that waited behind the first one
    if found is not None:
        return found
    client = ca._client(db, agency_id, client_id)
    if client.merged_into_id is not None:
        kept = ca._client(db, agency_id, client.merged_into_id)
        raise AccountConflict(ON_MERGED.format(code=kept.code))
    live = [o for o in ca._openings(db, agency_id, ca._members(agency_id, client.id)) if o.live]
    if live:
        raise AccountConflict(ALREADY_LIVE.format(state=STATE_LABELS[live[-1].state]))
    if not confirmed:
        acc = ca._account(db, agency_id, client)
        before = [s for s in acc.sales if s.day <= day and s.item().counted]
        if before:
            total = sum((s.pb for s in before), ZERO)
            raise SalesBefore(
                SALES_BEFORE.format(count=len(before), as_of=date_fr(day), total=money_fr(total))
            )
    row = ClientOpeningBalance(
        agency_id=agency_id, client_id=client.id, as_of=day, amount=value, note=clean,
        needs_approval=waits, created_by_user_id=actor.id, request_key=key, created_at=moment,
    )  # fmt: skip
    ca._insert(db, [row])
    ca._audit(
        db, audit.CLIENT_OPENING_ENTERED, actor, moment, ip, client_id=client.id,
        opening_id=row.id, amount=str(value), as_of=day.isoformat(), needs_approval=waits,
    )  # fmt: skip
    return Written(row, True)


def decide_opening(
    db: Session,
    actor: User,
    opening_id: int,
    *,
    decision: str,
    note: str = "",
    client_id: int | None = None,
    now: datetime | None = None,
    ip: str | None = None,
    clock: Clock = utc_now,
) -> Written:
    """The manager approves (it counts from its own day) or refuses (with a reason) an opening
    balance the accountant entered. The same decision posted twice by the same person returns
    the first."""
    moment = now or clock()
    _check_manager(db, actor, "decide_client_opening_balance", moment, ip)
    if decision not in (DECISION_APPROVE, DECISION_REJECT):
        raise ClientAccountError(ca.BAD_DECISION)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    if now is None:  # the stamp is read once the lock is held: never before a payment, an
        moment = clock()  # opening balance or a decision written by whoever held it before
    opening = get_opening(db, agency_id, opening_id, client_id=client_id)
    if not opening.row.needs_approval:
        raise AccountConflict(ca.NO_DECISION_NEEDED)
    stored = opening.decision
    if stored is not None:
        if stored.decision == decision and stored.decided_by_user_id == actor.id:
            return Written(stored, False)
        raise AccountConflict(ca.ALREADY_DECIDED)
    if opening.cancellation is not None:  # pragma: no cover - only a counted one is cancelled
        raise AccountConflict(ALREADY_CANCELLED)
    if opening.row.created_by_user_id == actor.id:
        audit.refused(
            db, "decide_own_client_opening_balance", agency_id=agency_id,
            actor_user_id=actor.id, ip=ip, now=moment,
        )  # fmt: skip
        raise AccountForbidden(ca.OWN_ITEM)
    try:
        clean = (
            reasons.required_reason(note) if decision == DECISION_REJECT else _approval_note(note)
        )
    except reasons.ReasonError as exc:
        raise ClientAccountError(str(exc)) from None
    row = ClientOpeningBalanceDecision(
        agency_id=agency_id, opening_id=opening.row.id, decision=decision,
        decided_by_user_id=actor.id, note=clean, created_at=moment,
    )  # fmt: skip
    ca._insert(db, [row])
    ca._audit(
        db, audit.CLIENT_OPENING_DECIDED, actor, moment, ip, opening_id=opening.row.id,
        client_id=opening.row.client_id, decision=decision,
    )  # fmt: skip
    return Written(row, True)


def cancel_opening(
    db: Session,
    actor: User,
    opening_id: int,
    *,
    reason: str,
    client_id: int | None = None,
    now: datetime | None = None,
    ip: str | None = None,
    clock: Clock = utc_now,
) -> Written:
    """The manager cancels an opening balance that counts, with a reason: it stops counting
    from the day of the cancellation (« Situation de client » keeps both lines). The same
    cancellation posted twice by the same person returns the first."""
    moment = now or clock()
    _check_manager(db, actor, "cancel_client_opening_balance", moment, ip)
    clean = ca._reason(reason)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    if now is None:  # the stamp is read once the lock is held: never before a payment, an
        moment = clock()  # opening balance or a decision written by whoever held it before
    opening = get_opening(db, agency_id, opening_id, client_id=client_id)
    stored = opening.cancellation
    if stored is not None:
        if stored.cancelled_by_user_id == actor.id and stored.reason == clean:
            return Written(stored, False)
        raise AccountConflict(ALREADY_CANCELLED)
    if opening.state != STATE_COUNTED:
        raise AccountConflict(NOT_COUNTED[opening.state])
    row = ClientOpeningBalanceCancellation(
        agency_id=agency_id, opening_id=opening.row.id, reason=clean,
        cancelled_by_user_id=actor.id, created_at=moment,
    )  # fmt: skip
    ca._insert(db, [row])
    ca._audit(
        db, audit.CLIENT_OPENING_CANCELLED, actor, moment, ip, opening_id=opening.row.id,
        client_id=opening.row.client_id, amount=str(opening.row.amount),
    )  # fmt: skip
    return Written(row, True)


@dataclass(frozen=True)
class WaitingOpening:
    """An opening balance the accountant entered, waiting for the manager."""

    row: ClientOpeningBalance
    client: Client  # the active client it counts on

    @property
    def amount(self) -> Decimal:
        return self.row.amount


def waiting_openings(db: Session, actor: User) -> list[WaitingOpening]:
    """« À approuver »: the opening balances that wait for the manager. One query."""
    ca._require(db, actor, "client_account_waiting", utc_now(), None)
    agency_id = actor.agency_id
    member = aliased(Client)
    root = aliased(Client)
    rows = db.execute(
        select(ClientOpeningBalance, root)
        .join(
            member,
            and_(
                member.agency_id == ClientOpeningBalance.agency_id,
                member.id == ClientOpeningBalance.client_id,
            ),
        )
        .join(root, and_(root.agency_id == member.agency_id, root.id == root_id(member)))
        .outerjoin(
            ClientOpeningBalanceDecision,
            and_(
                ClientOpeningBalanceDecision.agency_id == ClientOpeningBalance.agency_id,
                ClientOpeningBalanceDecision.opening_id == ClientOpeningBalance.id,
            ),
        )
        .where(
            ClientOpeningBalance.agency_id == agency_id,
            ClientOpeningBalance.needs_approval.is_(True),
            ClientOpeningBalanceDecision.id.is_(None),
        )
        .order_by(ClientOpeningBalance.id)
    )
    return [WaitingOpening(r, c) for r, c in rows]


@dataclass(frozen=True)
class OpeningDebt:
    """What a client's counted opening balances still owe today (« Factures impayées »: not an
    invoice, shown apart)."""

    client: Client  # the active client they count on
    as_of: date  # the oldest of them
    amount: Decimal  # as typed
    remaining: Decimal  # still owed today: payments go to the oldest debt first


@dataclass(frozen=True)
class OpeningDebts:
    rows: tuple[OpeningDebt, ...]  # by client name

    @property
    def total(self) -> Decimal:
        return sum((r.remaining for r in self.rows), ZERO)


def opening_debts(db: Session, actor: User) -> OpeningDebts:
    """The clients whose counted opening balance still owes something today. One query when
    none counts; otherwise the accounts of those clients only (their groups, as
    « Factures impayées » reads those of the clients with an invoice), then the clients. Their
    roots are passed on as one bound value (``sql_ids.among``)."""
    ca._require(db, actor, "client_unpaid_invoices", utc_now(), None)
    agency_id = actor.agency_id
    counted = [o for o in ca._openings(db, agency_id, None) if o.counted]
    if not counted:
        return OpeningDebts(())
    roots = sorted({o.owner for o in counted})
    members = select(Client.id).where(
        Client.agency_id == agency_id,
        or_(among(Client.id, roots), among(Client.merged_into_id, roots)),
    )
    loaded = ca._load(db, agency_id, members)
    clients = {
        c.id: c
        for c in db.scalars(
            select(Client).where(Client.agency_id == agency_id, among(Client.id, roots))
        )
    }
    rows = []
    for owner in roots:
        mine = [o for o in loaded.openings if o.owner == owner]
        totals = ca._compute(
            [s for s in loaded.sales if s.owner == owner],
            [p for p in loaded.payments if p.owner == owner],
            [r for r in loaded.refunds if r.owner == owner],
            mine,
        )
        remaining = sum((x.remaining for x in totals.lines if x.kind == KIND_OPENING), ZERO)
        live = [o for o in mine if o.counted]
        if remaining > 0 and live and owner in clients:
            rows.append(
                OpeningDebt(
                    clients[owner], min(o.row.as_of for o in live),
                    sum((o.row.amount for o in live), ZERO), remaining,
                )
            )  # fmt: skip
    rows.sort(key=lambda r: (r.client.name.casefold(), r.client.id))
    return OpeningDebts(tuple(rows))


__all__ = [
    "STATE_LABELS",
    "OpeningDebt",
    "OpeningDebts",
    "WaitingOpening",
    "cancel_opening",
    "decide_opening",
    "enter_opening",
    "get_opening",
    "opening_debts",
    "waiting_openings",
]

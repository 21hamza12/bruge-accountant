"""Client accounts, the application side (phase G, slice G2): who owes what, the payments, the
sales they were put on, money given back and payments cancelled. The arithmetic is
``app/client_ledger.py``; nothing here stores a balance, it is computed every time.

**Which sales.** The account of a client is the account of its group: the client and every
client merged into it (read through ``merged_into_id``, as G1 links are). It holds every active
direct sale (its current version) linked to one of them; and, by the rule of plan 17 §3, a sale
that waits for a person counts on its **former client** (``former_client_id``), else on its
**suggested client**; else it is a **debt without a name** (« Dettes sans nom »), and so is an
active direct sale whose link is missing or still says « partner »: it is never lost. Its
debt moves to its real client the moment a person or the matching links it.

**Who.** Reading and writing: an active accountant or manager of the agency
(``permissions.can_record_client_payment``, decision 28). Money given back and the cancellation
of a payment need a reason; the accountant's wait for the manager
(``permissions.can_approve_client_correction``) and count once approved, the manager's count at
once. So an accountant's is only accepted while an active manager could approve it. A refused
attempt is a ``permission_denied`` audit event, committed before the error is raised.

**Payments** are numbered ``RG<yymm>-<seq>``, ``seq`` one unbroken running number per agency,
read and used under the clients' advisory lock in the same transaction (a rollback leaves no
gap; nothing is deleted, so no number is reused). The month is that of the recording. A payment
is spread on the sales ticked first, then on the oldest unpaid (``client_ledger``); only the
ticks are stored. A sale may be ticked when it is linked to the client and still owes something;
a ticked sale keeps its client (``client_links.may_change_client``) until the tick is withdrawn
(« Retirer ce choix »). A payment is never edited or deleted: a mistake is cancelled.

**Money given back** either gives back the client's credit (at most the credit left once the
other refunds still waiting are counted, checked again when the manager approves) or, for a
sale paid at the counter, is the cash given back for it (``at_counter``: no balance moves; at
most the highest P.B the sale ever had).

**Locks.** Every write first takes ``client_links.lock_clients`` (the agency's exclusive
advisory lock, always the first lock of its transaction, waited for like G1's pages do), so two
people recording at once, a double click, the matching and a person moving a sale are one after
the other, and the account checked under the lock is the one written against. No sale row is
locked or written: the new rows point at the sale's link (``sale_clients``), so an agent saving
a sale never waits. A sale edited or voided meanwhile is simply read as it is next time.

**Double clicks.** Every form carries a ``request_key`` (unique per agency): the same form posted
twice returns the row already written; a key used for other values is refused
(``StaleRequestKey``). A decision is unique per item.

**Audit** (ids, numbers, amounts, dates; never a name, a phone or a reason):
``client_payment_recorded``, ``client_payment_choice_withdrawn``, ``client_refund_entered``,
``client_payment_cancellation_entered``, ``client_account_decided``.

**Queries.** « Comptes clients » reads the whole agency in a fixed number of queries (the sales
on credit or given back on, the payments, their ticks, cancellations and refunds, then the
clients of the page), whatever the number of clients; one account reads its group the same way.
Every query filters on the agency explicitly, on top of row-level security. Functions never
commit, except the audit row of a refusal.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app import audit, client_links, money, permissions, reasons
from app.client_ledger import (
    KIND_SALE,
    AccountTotals,
    Allocation,
    Line,
    PaymentItem,
    RefundItem,
    SaleItem,
    compute_account,
)
from app.client_links import in_group, root_id
from app.clock import utc_now
from app.comparison import TRNC_CANX
from app.errors import UserError
from app.formatting import date_fr, money_fr
from app.models import (
    AG_DIRECT,
    CHOICE_PAYMENT_CANCELLED,
    CHOICE_UNDONE,
    CLIENT_DATE_FLOOR,
    CLIENT_PAYMENT_PREFIX,
    DECISION_APPROVE,
    DECISION_REJECT,
    LINK_LINKED,
    LINK_WAITING,
    MAX_PAYMENT_REFERENCE,
    MAX_REQUEST_KEY,
    PARTNER_PAYMENT_METHODS,
    SALE_ACTIVE,
    Client,
    ClientAccountDecision,
    ClientPayment,
    ClientPaymentCancellation,
    ClientPaymentChoice,
    ClientRefund,
    ReportDay,
    Sale,
    SaleClient,
    SaleVersion,
    User,
)
from app.parsing.amadeus import clean_text
from app.partner_ledger import ZERO
from app.sales_rules import lines_from_json

PAGE_SIZE = 50
MAX_CHOSEN = 50  # sales ticked on one payment
CREDIT = "credit"
WAIT_FORMER = "former"  # counted on the client it belonged to before it started waiting
WAIT_SUGGESTED = "suggested"  # counted on the client suggested for it
STATE_PENDING, STATE_COUNTED, STATE_REJECTED = "pending", "counted", "rejected"
METHOD_LABELS = {
    "cash": "Espèces",
    "bankily": "Bankily",
    "masrvi": "Masrvi",
    "sedad": "Sedad",
    "virement": "Virement",
    "cheque": "Chèque",
}

NO_PERMISSION = "Seuls le gérant et le comptable gèrent les comptes clients."
NOT_MANAGER = "Seul le gérant approuve ou rejette un remboursement ou une annulation."
OWN_ITEM = "Vous avez saisi cette demande : un autre gérant doit l'approuver ou la rejeter."
NO_APPROVER = (
    "Aucun gérant actif ne pourrait l'approuver : demandez au gérant de la saisir lui-même."
)
INACTIVE_ACTOR = "Votre compte est désactivé."
NOT_FOUND = "Client introuvable."
PAYMENT_NOT_FOUND = "Paiement introuvable."
ITEM_NOT_FOUND = "Demande introuvable."
CLIENT_MERGED = "Ce client a été fusionné avec un autre : rechargez la page."
ZERO_AMOUNT = "Le montant doit être supérieur à zéro."
BAD_DATE = "Saisissez une date valide (AAAA-MM-JJ)."
FUTURE_DATE = "La date ne peut pas être dans le futur."
TOO_OLD = "Cette date est trop ancienne."
BAD_METHOD = "Choisissez un mode de paiement."
BAD_RECEIVER = "Choisissez la personne qui a reçu le paiement parmi les utilisateurs actifs."
REFERENCE_TOO_LONG = f"La référence ne peut pas dépasser {MAX_PAYMENT_REFERENCE} caractères."
BAD_REQUEST_KEY = "Ce formulaire n'est plus valable : rechargez la page et recommencez."
KEY_USED_ELSEWHERE = "Ce formulaire a déjà servi pour autre chose : rechargez la page."
KEY_REUSED = (
    "Ce formulaire a déjà été envoyé avec d'autres valeurs. Vérifiez la saisie et envoyez-le "
    "de nouveau."
)
TOO_MANY_CHOSEN = f"Cochez au plus {MAX_CHOSEN} ventes pour un paiement."
CHOSEN_NOT_OWED = (
    "Une vente cochée n'est plus à payer sur ce compte (déjà payée, modifiée, annulée ou "
    "rattachée à un autre client) : rechargez la page et cochez de nouveau."
)
CHOSEN_WAITING = (
    "Une vente cochée attend encore une vérification dans « Ventes sans client » : elle ne "
    "peut être cochée qu'une fois rattachée à ce client."
)
OVER_CREDIT = (
    "Le montant dépasse le crédit du client ({credit} MRU, les remboursements en attente "
    "déduits). Un remboursement rend de l'argent que le client a en crédit sur son compte."
)
OVER_CREDIT_NOW = (
    "Le crédit du client n'est plus que de {credit} MRU : ce remboursement ne peut pas être "
    "approuvé. Rejetez-le, puis saisissez le bon montant."
)
COUNTER_SALE_ON_CREDIT = (
    "Cette vente est à crédit : rien n'a été payé au comptoir. Rendez plutôt le crédit du "
    "compte (sans choisir de vente)."
)
COUNTER_SALE_UNKNOWN = "Cette vente n'est pas sur le compte de ce client."
OVER_COUNTER = "Le montant dépasse le prix de la vente ({pb} MRU)."
ALREADY_CANCELLED = "Ce paiement est déjà annulé."
CANCEL_PENDING = "Une annulation de ce paiement attend déjà l'approbation du gérant."
ALREADY_DECIDED = "Cette demande a déjà été traitée."
NO_DECISION_NEEDED = "Cette demande compte déjà : elle n'attend aucune décision."
BAD_DECISION = "Choisissez d'approuver ou de rejeter."
CHOICE_NOT_FOUND = "Ce choix n'existe plus : rechargez la page."
DB_REFUSED = (
    "Enregistrement refusé : la saisie ne respecte pas une règle du compte. Rechargez la page "
    "et vérifiez la saisie."
)

_REQUEST_KEY = re.compile(rf"[A-Za-z0-9_-]{{16,{MAX_REQUEST_KEY}}}", re.ASCII)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_FLOOR = date.fromisoformat(CLIENT_DATE_FLOOR)


class ClientAccountError(UserError):
    """A mistake the user can correct, or a refusal; ``str(error)`` is a French message."""


class AccountNotFound(ClientAccountError):
    """No such client, payment or request in the actor's agency (a 404)."""


class AccountForbidden(ClientAccountError):
    """The actor may not do this (a 403)."""


class AccountConflict(ClientAccountError):
    """The state does not allow it now (a 409)."""


class StaleRequestKey(ClientAccountError):
    """The form's key was used already for other values: the form comes back with a new one."""


# --- small helpers ----------------------------------------------------------------------------


def check_request_key(raw: object) -> str:
    if not isinstance(raw, str) or _REQUEST_KEY.fullmatch(raw) is None:
        raise ClientAccountError(BAD_REQUEST_KEY)
    return raw


def parse_day(raw: object, today: date) -> date:
    """A posted ``AAAA-MM-JJ`` date, today or earlier; an empty field means today."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return today
    if not isinstance(raw, str) or _ISO_DATE.fullmatch(raw.strip()) is None:
        raise ClientAccountError(BAD_DATE)
    try:
        day = date.fromisoformat(raw.strip())
    except ValueError:
        raise ClientAccountError(BAD_DATE) from None
    if day > today:
        raise ClientAccountError(FUTURE_DATE)
    if day < _FLOOR:
        raise ClientAccountError(TOO_OLD)
    return day


def _amount(raw: str) -> Decimal:
    try:
        value = money.parse_amount(raw)
    except money.MoneyError as exc:
        raise ClientAccountError(str(exc)) from None
    if value <= 0:
        raise ClientAccountError(ZERO_AMOUNT)
    return value


def _reference(raw: str) -> str | None:
    text = " ".join(clean_text(raw if isinstance(raw, str) else "").split())
    if not text:
        return None
    if len(text) > MAX_PAYMENT_REFERENCE:
        raise ClientAccountError(REFERENCE_TOO_LONG)
    return text


def _reason(raw: str) -> str:
    try:
        return reasons.required_reason(raw)
    except reasons.ReasonError as exc:
        raise ClientAccountError(str(exc)) from None


def _require(db: Session, actor: User, action: str, now: datetime, ip: str | None) -> None:
    if not permissions.can_record_client_payment(actor):
        audit.refused(db, action, agency_id=actor.agency_id, actor_user_id=actor.id, ip=ip, now=now)
        raise AccountForbidden(NO_PERMISSION)
    if not actor.is_active:
        audit.refused(db, action, agency_id=actor.agency_id, actor_user_id=actor.id, ip=ip, now=now)
        raise AccountForbidden(INACTIVE_ACTOR)


def _audit(
    db: Session, event: str, actor: User, now: datetime, ip: str | None, **details: Any
) -> None:
    audit.record(
        db, event, agency_id=actor.agency_id, actor_user_id=actor.id, ip=ip, details=details,
        now=now,
    )  # fmt: skip


def _client(db: Session, agency_id: int, client_id: int) -> Client:
    found = db.scalars(
        select(Client)
        .where(Client.agency_id == agency_id, Client.id == client_id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if found is None:
        raise AccountNotFound(NOT_FOUND)
    return found


def _active_client(db: Session, agency_id: int, client_id: int) -> Client:
    found = _client(db, agency_id, client_id)
    if found.merged_into_id is not None:
        raise AccountConflict(CLIENT_MERGED)
    return found


def _active_user(db: Session, agency_id: int, user_id: int | None) -> User | None:
    if user_id is None:
        return None
    return db.scalars(
        select(User).where(
            User.agency_id == agency_id, User.id == user_id, User.is_active.is_(True)
        )
    ).one_or_none()


def _a_manager_could_approve(db: Session, actor: User) -> bool:
    others = db.scalars(
        select(User).where(
            User.agency_id == actor.agency_id, User.is_active.is_(True), User.id != actor.id
        )
    )
    return any(permissions.can_approve_client_correction(u) for u in others)


def receivers(db: Session, agency_id: int) -> list[User]:
    """Who may have received a payment: the active users of the agency."""
    return list(
        db.scalars(
            select(User)
            .where(User.agency_id == agency_id, User.is_active.is_(True))
            .order_by(User.display_name, User.id)
        )
    )


def user_names(db: Session, agency_id: int, ids: Collection[int]) -> dict[int, str]:
    if not ids:
        return {}
    return {
        u.id: (u.display_name or "").strip() or u.role
        for u in db.scalars(select(User).where(User.agency_id == agency_id, User.id.in_(ids)))
    }


# --- loading ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SaleRow:
    """A sale of an account as the pages show it: no cost, no profit."""

    sale_id: int
    version_no: int
    day: date
    tickets: tuple[tuple[str, str], ...]  # (ticket number, passenger)
    pb: Decimal
    payment_method: str
    on_credit: bool
    to_correct: bool  # it holds a cancelled ticket (decision 31)
    owner: int | None  # the active client it counts on, None: a debt without a name
    linked: bool  # linked to that client (else it waits, counted there by the rule of §3)
    waiting: str | None  # WAIT_FORMER, WAIT_SUGGESTED, or None


@dataclass(frozen=True)
class Cancellation:
    row: ClientPaymentCancellation
    decision: ClientAccountDecision | None

    @property
    def state(self) -> str:
        return _state(self.row.needs_approval, self.decision)


@dataclass(frozen=True)
class Refund:
    row: ClientRefund
    owner: int
    decision: ClientAccountDecision | None

    @property
    def state(self) -> str:
        return _state(self.row.needs_approval, self.decision)


def _state(needs_approval: bool, decision: ClientAccountDecision | None) -> str:
    if not needs_approval:
        return STATE_COUNTED
    if decision is None:
        return STATE_PENDING
    return STATE_COUNTED if decision.decision == DECISION_APPROVE else STATE_REJECTED


@dataclass(frozen=True)
class Payment:
    row: ClientPayment
    owner: int
    chosen: tuple[int, ...]  # sale ids ticked and not withdrawn
    cancellations: tuple[Cancellation, ...]

    @property
    def counted(self) -> bool:
        return not any(c.state == STATE_COUNTED for c in self.cancellations)

    @property
    def cancel_pending(self) -> bool:
        return any(c.state == STATE_PENDING for c in self.cancellations)


@dataclass
class _Loaded:
    sales: list[SaleRow] = field(default_factory=list)
    payments: list[Payment] = field(default_factory=list)
    refunds: list[Refund] = field(default_factory=list)


_Linked = aliased(Client)
_Former = aliased(Client)
_Suggested = aliased(Client)


def _is_to_correct(tickets: Iterable[Any]) -> bool:
    return any(t.trnc.strip().upper() == TRNC_CANX for t in tickets)


def _owner(link: SaleClient | None, linked: Any, former: Any, suggested: Any) -> tuple[Any, ...]:
    """(the client it counts on, linked?, why it counts there) by the rule of plan 17 §3."""
    if link is None:
        return None, False, None
    if link.status == LINK_LINKED:
        return linked, True, None
    if link.status in LINK_WAITING:
        if former is not None:
            return former, False, WAIT_FORMER
        if suggested is not None:
            return suggested, False, WAIT_SUGGESTED
    return None, False, None


def _sales(db: Session, agency_id: int, wanted: Any) -> list[SaleRow]:
    query = (
        select(
            Sale.id,
            SaleVersion,
            ReportDay.day,
            SaleClient,
            root_id(_Linked),
            root_id(_Former),
            root_id(_Suggested),
        )
        .join(
            SaleVersion,
            and_(
                SaleVersion.agency_id == Sale.agency_id,
                SaleVersion.sale_id == Sale.id,
                SaleVersion.version_no == Sale.current_version,
            ),
        )
        .join(
            ReportDay,
            and_(ReportDay.agency_id == Sale.agency_id, ReportDay.id == Sale.report_day_id),
        )
        .outerjoin(
            SaleClient, and_(SaleClient.agency_id == Sale.agency_id, SaleClient.sale_id == Sale.id)
        )
        .outerjoin(
            _Linked,
            and_(_Linked.agency_id == SaleClient.agency_id, _Linked.id == SaleClient.client_id),
        )
        .outerjoin(
            _Former,
            and_(
                _Former.agency_id == SaleClient.agency_id, _Former.id == SaleClient.former_client_id
            ),
        )
        .outerjoin(
            _Suggested,
            and_(
                _Suggested.agency_id == SaleClient.agency_id,
                _Suggested.id == SaleClient.suggested_client_id,
            ),
        )
        .where(
            Sale.agency_id == agency_id,
            Sale.status == SALE_ACTIVE,
            SaleVersion.ag_kind == AG_DIRECT,
            wanted,
        )
        .order_by(ReportDay.day, Sale.id)
    )
    found: list[SaleRow] = []
    for sale_id, version, day, link, linked, former, suggested in db.execute(query):
        tickets = lines_from_json(version.tickets)
        owner, is_linked, waiting = _owner(link, linked, former, suggested)
        found.append(
            SaleRow(
                sale_id=int(sale_id),
                version_no=version.version_no,
                day=day,
                tickets=tuple((t.doc_number, t.pax_name) for t in tickets),
                pb=version.pb,
                payment_method=version.payment_method,
                on_credit=version.payment_method == CREDIT,
                to_correct=_is_to_correct(tickets),
                owner=None if owner is None else int(owner),
                linked=is_linked,
                waiting=waiting,
            )
        )
    return found


def _load(db: Session, agency_id: int, members: Any | None) -> _Loaded:
    """Everything of the accounts of ``members`` (a SQL selection of client ids: one group), or
    of the whole agency (``None``: then only the sales that can move a balance are read: those
    on credit, and those money was given back on). Five queries either way."""
    loaded = _Loaded()
    refunded = select(ClientRefund.sale_id).where(
        ClientRefund.agency_id == agency_id, ClientRefund.sale_id.is_not(None)
    )
    if members is None:
        wanted = or_(SaleVersion.payment_method == CREDIT, Sale.id.in_(refunded))
    else:
        wanted = or_(
            and_(SaleClient.status == LINK_LINKED, SaleClient.client_id.in_(members)),
            and_(SaleClient.status.in_(LINK_WAITING), SaleClient.former_client_id.in_(members)),
            and_(
                SaleClient.status.in_(LINK_WAITING),
                SaleClient.former_client_id.is_(None),
                SaleClient.suggested_client_id.in_(members),
            ),
        )
    loaded.sales = _sales(db, agency_id, wanted)
    payer = aliased(Client)
    whose = [ClientPayment.agency_id == agency_id]
    if members is not None:
        whose.append(ClientPayment.client_id.in_(members))
    paid_by = and_(payer.agency_id == ClientPayment.agency_id, payer.id == ClientPayment.client_id)
    payments = list(
        db.execute(
            select(ClientPayment, root_id(payer))
            .join(payer, paid_by)
            .where(*whose)
            .order_by(ClientPayment.paid_on, ClientPayment.id)
            .execution_options(populate_existing=True)
        )
    )
    choices: dict[int, list[int]] = defaultdict(list)
    for payment_id, sale_id in db.execute(
        select(ClientPaymentChoice.payment_id, ClientPaymentChoice.sale_id)
        .join(
            ClientPayment,
            and_(
                ClientPayment.agency_id == ClientPaymentChoice.agency_id,
                ClientPayment.id == ClientPaymentChoice.payment_id,
            ),
        )
        .where(*whose, ClientPaymentChoice.withdrawn_at.is_(None))
    ):
        choices[int(payment_id)].append(int(sale_id))
    cancels: dict[int, list[Cancellation]] = defaultdict(list)
    for row, decision in db.execute(
        select(ClientPaymentCancellation, ClientAccountDecision)
        .join(
            ClientPayment,
            and_(
                ClientPayment.agency_id == ClientPaymentCancellation.agency_id,
                ClientPayment.id == ClientPaymentCancellation.payment_id,
            ),
        )
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientPaymentCancellation.agency_id,
                ClientAccountDecision.cancellation_id == ClientPaymentCancellation.id,
            ),
        )
        .where(*whose)
        .order_by(ClientPaymentCancellation.id)
        .execution_options(populate_existing=True)
    ):
        cancels[row.payment_id].append(Cancellation(row, decision))
    loaded.payments = [
        Payment(
            row, int(owner), tuple(sorted(choices.get(row.id, ()))), tuple(cancels.get(row.id, ()))
        )
        for row, owner in payments
    ]
    taker = aliased(Client)
    refund_whose = [ClientRefund.agency_id == agency_id]
    if members is not None:
        refund_whose.append(ClientRefund.client_id.in_(members))
    for row, owner, decision in db.execute(
        select(ClientRefund, root_id(taker), ClientAccountDecision)
        .join(
            taker,
            and_(taker.agency_id == ClientRefund.agency_id, taker.id == ClientRefund.client_id),
        )
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientRefund.agency_id,
                ClientAccountDecision.refund_id == ClientRefund.id,
            ),
        )
        .where(*refund_whose)
        .order_by(ClientRefund.refunded_on, ClientRefund.id)
        .execution_options(populate_existing=True)
    ):
        loaded.refunds.append(Refund(row, int(owner), decision))
    return loaded


def _compute(
    sales: Sequence[SaleRow], payments: Sequence[Payment], refunds: Sequence[Refund]
) -> AccountTotals:
    return compute_account(
        [SaleItem(s.sale_id, s.day, s.pb, s.on_credit, s.to_correct) for s in sales],
        [
            PaymentItem(p.row.id, p.row.paid_on, p.row.amount, p.chosen, p.counted)
            for p in payments
        ],
        [
            RefundItem(
                r.row.id, r.row.refunded_on, r.row.amount, r.state == STATE_COUNTED,
                r.row.at_counter, r.row.sale_id,
            )
            for r in refunds
        ],
    )  # fmt: skip


# --- one account ------------------------------------------------------------------------------


@dataclass(frozen=True)
class ClientAccount:
    client: Client
    totals: AccountTotals
    sales: tuple[SaleRow, ...]  # oldest first
    payments: tuple[Payment, ...]  # oldest first
    refunds: tuple[Refund, ...]

    @property
    def balance(self) -> Decimal:
        return self.totals.balance

    def line(self, sale_id: int) -> Line | None:
        return self.totals.line(KIND_SALE, sale_id)

    def allocations(self, payment_id: int) -> tuple[Allocation, ...]:
        return tuple(a for a in self.totals.allocations if a.payment_id == payment_id)

    def sale(self, sale_id: int) -> SaleRow | None:
        return next((s for s in self.sales if s.sale_id == sale_id), None)

    @property
    def pending_refunds(self) -> Decimal:
        """Money given back from the credit that waits for the manager."""
        waiting = (r for r in self.refunds if r.state == STATE_PENDING and not r.row.at_counter)
        return sum((r.row.amount for r in waiting), ZERO)

    @property
    def available_credit(self) -> Decimal:
        return max(ZERO, self.totals.credit - self.pending_refunds)

    @property
    def payable(self) -> tuple[SaleRow, ...]:
        """The sales that may be ticked on a payment: linked here and still owing."""
        out = []
        for s in self.sales:
            line = self.line(s.sale_id)
            if s.linked and line is not None and line.remaining > 0:
                out.append(s)
        return tuple(out)

    @property
    def counter_sales(self) -> tuple[SaleRow, ...]:
        """The sales paid at the counter: money may be given back for one of them."""
        return tuple(s for s in self.sales if not s.on_credit)

    @property
    def waiting_count(self) -> int:
        refunds = sum(1 for r in self.refunds if r.state == STATE_PENDING)
        cancels = sum(1 for p in self.payments if p.cancel_pending)
        return refunds + cancels


def _members(agency_id: int, client_id: int) -> Any:
    return select(Client.id).where(Client.agency_id == agency_id, in_group(client_id))


def _account(db: Session, agency_id: int, client: Client) -> ClientAccount:
    loaded = _load(db, agency_id, _members(agency_id, client.id))
    sales = [s for s in loaded.sales if s.owner == client.id]
    return ClientAccount(
        client=client,
        totals=_compute(sales, loaded.payments, loaded.refunds),
        sales=tuple(sales),
        payments=tuple(loaded.payments),
        refunds=tuple(loaded.refunds),
    )


def get_account(
    db: Session, actor: User, client_id: int, *, now: datetime | None = None
) -> ClientAccount:
    """The account of an active client (``AccountConflict`` for a merged one: the page sends
    the reader to the client kept)."""
    _require(db, actor, "client_account", now or utc_now(), None)
    client = _active_client(db, actor.agency_id, client_id)
    return _account(db, actor.agency_id, client)


def get_client(db: Session, actor: User, client_id: int) -> Client:
    _require(db, actor, "client_account", utc_now(), None)
    return _client(db, actor.agency_id, client_id)


# --- the list ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class AccountRow:
    client: Client
    balance: Decimal
    credit: Decimal
    oldest_unpaid: date | None
    to_correct: int
    waiting: int  # refunds and cancellations waiting for the manager

    def age(self, today: date) -> int | None:
        return None if self.oldest_unpaid is None else (today - self.oldest_unpaid).days


@dataclass(frozen=True)
class Unnamed:
    """Debts without a name: active direct sales on credit that count on no client."""

    sales: tuple[SaleRow, ...]  # oldest first
    total: Decimal
    to_correct: int

    @property
    def oldest(self) -> date | None:
        owed = [s.day for s in self.sales if not s.to_correct]
        return min(owed) if owed else None


@dataclass(frozen=True)
class AccountList:
    rows: Sequence[AccountRow]
    number: int
    total: int
    unnamed: Unnamed
    owed_total: Decimal  # every client's debt (not the credits)

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // PAGE_SIZE))


def _matching_roots(agency_id: int, query: str) -> Any | None:
    text = clean_text(query)
    key = client_links.name_key(text)
    if not key:
        return None
    wanted = [
        Client.name_key.contains(key, autoescape=True),
        Client.code.startswith(text.upper(), autoescape=True),
    ]
    digits = re.sub(r"[\s.+-]", "", text)
    if digits.isascii() and digits.isdigit() and len(digits) >= 3:  # noqa: PLR2004
        wanted.append(Client.phone.contains(digits.removeprefix("00"), autoescape=True))
    return select(root_id()).where(Client.agency_id == agency_id, or_(*wanted))


def account_list(db: Session, actor: User, query: str = "", page: int = 1) -> AccountList:
    """« Comptes clients »: every client whose account is not settled (owes, has a credit, has a
    sale to correct or a request waiting), the oldest debt first, then the biggest; a search by
    name, code or phone (of the client or of one merged into it). A fixed number of queries."""
    _require(db, actor, "client_account_list", utc_now(), None)
    agency_id = actor.agency_id
    loaded = _load(db, agency_id, None)
    sales: dict[int | None, list[SaleRow]] = defaultdict(list)
    for s in loaded.sales:
        sales[s.owner].append(s)
    payments: dict[int, list[Payment]] = defaultdict(list)
    for p in loaded.payments:
        payments[p.owner].append(p)
    refunds: dict[int, list[Refund]] = defaultdict(list)
    for r in loaded.refunds:
        refunds[r.owner].append(r)
    owners = {o for o in sales if o is not None} | set(payments) | set(refunds)
    computed: dict[int, tuple[AccountTotals, int, int]] = {}
    for owner in owners:
        totals = _compute(sales.get(owner, []), payments.get(owner, []), refunds.get(owner, []))
        waiting = sum(1 for r in refunds.get(owner, []) if r.state == STATE_PENDING) + sum(
            1 for p in payments.get(owner, []) for c in p.cancellations if c.state == STATE_PENDING
        )
        fix = len(totals.to_correct)
        if totals.balance != 0 or fix or waiting:
            computed[owner] = (totals, fix, waiting)
    matching = _matching_roots(agency_id, query)
    if matching is not None:
        found = {int(i) for i in db.scalars(matching)}
        computed = {k: v for k, v in computed.items() if k in found}

    def rank(item: tuple[int, tuple[AccountTotals, int, int]]) -> tuple[Any, ...]:
        totals = item[1][0]
        return (
            totals.oldest_unpaid is None,
            totals.oldest_unpaid or date.max,
            -totals.balance,
            item[0],
        )

    ordered = sorted(computed.items(), key=rank)
    number = max(1, page)
    shown = ordered[(number - 1) * PAGE_SIZE : number * PAGE_SIZE]
    clients = (
        {
            c.id: c
            for c in db.scalars(
                select(Client).where(
                    Client.agency_id == agency_id, Client.id.in_([k for k, _ in shown])
                )
            )
        }
        if shown
        else {}
    )
    rows = [
        AccountRow(clients[k], t.balance, t.credit, t.oldest_unpaid, fix, waiting)
        for k, (t, fix, waiting) in shown
        if k in clients
    ]
    nameless = sales.get(None, [])
    owed = [s for s in nameless if s.on_credit]
    unnamed = Unnamed(
        sales=tuple(owed),
        total=sum((s.pb for s in owed if not s.to_correct), ZERO),
        to_correct=sum(1 for s in owed if s.to_correct),
    )
    return AccountList(
        rows=rows,
        number=number,
        total=len(ordered),
        unnamed=unnamed,
        owed_total=sum((t.remaining_total for t, _f, _w in computed.values()), ZERO),
    )


def unnamed_debts(db: Session, actor: User) -> Unnamed:
    return account_list(db, actor).unnamed


# --- what waits for the manager ---------------------------------------------------------------


@dataclass(frozen=True)
class WaitingItem:
    kind: str  # "refund" or "cancellation"
    item_id: int
    client: Client
    amount: Decimal
    day: date
    reason: str
    created_by_user_id: int
    payment: ClientPayment | None = None
    sale_id: int | None = None


def waiting_items(db: Session, actor: User) -> list[WaitingItem]:
    """The refunds and cancellations the accountant entered that wait for the manager."""
    _require(db, actor, "client_account_waiting", utc_now(), None)
    agency_id = actor.agency_id
    out: list[WaitingItem] = []
    member = aliased(Client)
    root = aliased(Client)
    on_member = and_(
        member.agency_id == ClientRefund.agency_id, member.id == ClientRefund.client_id
    )
    for refund, client in db.execute(
        select(ClientRefund, root)
        .join(member, on_member)
        .join(root, and_(root.agency_id == member.agency_id, root.id == root_id(member)))
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientRefund.agency_id,
                ClientAccountDecision.refund_id == ClientRefund.id,
            ),
        )
        .where(
            ClientRefund.agency_id == agency_id,
            ClientRefund.needs_approval.is_(True),
            ClientAccountDecision.id.is_(None),
        )
        .order_by(ClientRefund.id)
    ):
        out.append(
            WaitingItem(
                "refund", refund.id, client, refund.amount, refund.refunded_on, refund.reason,
                refund.created_by_user_id, sale_id=refund.sale_id,
            )
        )  # fmt: skip
    payer = aliased(Client)
    payer_root = aliased(Client)
    for cancel, payment, client in db.execute(
        select(ClientPaymentCancellation, ClientPayment, payer_root)
        .join(
            ClientPayment,
            and_(
                ClientPayment.agency_id == ClientPaymentCancellation.agency_id,
                ClientPayment.id == ClientPaymentCancellation.payment_id,
            ),
        )
        .join(
            payer,
            and_(payer.agency_id == ClientPayment.agency_id, payer.id == ClientPayment.client_id),
        )
        .join(
            payer_root,
            and_(payer_root.agency_id == payer.agency_id, payer_root.id == root_id(payer)),
        )
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientPaymentCancellation.agency_id,
                ClientAccountDecision.cancellation_id == ClientPaymentCancellation.id,
            ),
        )
        .where(
            ClientPaymentCancellation.agency_id == agency_id,
            ClientPaymentCancellation.needs_approval.is_(True),
            ClientAccountDecision.id.is_(None),
        )
        .order_by(ClientPaymentCancellation.id)
    ):
        out.append(
            WaitingItem(
                "cancellation", cancel.id, client, payment.amount, payment.paid_on, cancel.reason,
                cancel.created_by_user_id, payment=payment,
            )
        )  # fmt: skip
    return out


def waiting_count(db: Session, actor: User) -> int:
    return len(waiting_items(db, actor))


# --- frozen sales (G1's pages) ----------------------------------------------------------------


def frozen_sales(db: Session, agency_id: int, sale_ids: Collection[int]) -> dict[int, list[str]]:
    """``{sale id: payment numbers}`` for the sales a payment was explicitly put on: they keep
    their client until the choice is withdrawn. One query."""
    if not sale_ids:
        return {}
    out: dict[int, list[str]] = defaultdict(list)
    for sale_id, number in db.execute(
        select(ClientPaymentChoice.sale_id, ClientPayment.number)
        .join(
            ClientPayment,
            and_(
                ClientPayment.agency_id == ClientPaymentChoice.agency_id,
                ClientPayment.id == ClientPaymentChoice.payment_id,
            ),
        )
        .where(
            ClientPaymentChoice.agency_id == agency_id,
            ClientPaymentChoice.sale_id.in_(list(sale_ids)),
            ClientPaymentChoice.withdrawn_at.is_(None),
        )
        .order_by(ClientPayment.seq)
    ):
        out[int(sale_id)].append(str(number))
    return dict(out)


# --- writes -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Written:
    """The row a write produced, and whether this request wrote it (False: the same form was
    posted before, and this is the row already stored)."""

    row: Any
    created: bool


def _by_key(db: Session, model: Any, agency_id: int, key: str) -> Any:
    return db.scalars(
        select(model)
        .where(model.agency_id == agency_id, model.request_key == key)
        .execution_options(populate_existing=True)
    ).one_or_none()


def _insert(db: Session, rows: Sequence[Any]) -> None:
    """Insert in a savepoint; a refusal by the database is a French message, never a 500."""
    try:
        with db.begin_nested():
            db.add_all(rows)
            db.flush()
    except IntegrityError:
        raise AccountConflict(DB_REFUSED) from None


def _next_number(db: Session, agency_id: int, now: datetime) -> tuple[int, str]:
    """Under ``lock_clients``: read and used in the same transaction, so no gap and no reuse."""
    last = db.scalar(
        select(func.max(ClientPayment.seq)).where(ClientPayment.agency_id == agency_id)
    )
    seq = int(last or 0) + 1
    return seq, f"{CLIENT_PAYMENT_PREFIX}{now:%y%m}-{seq:04d}"


def record_payment(
    db: Session,
    actor: User,
    client_id: int,
    *,
    amount: str,
    method: str,
    received_by_user_id: int | None,
    request_key: str,
    paid_on: str = "",
    reference: str = "",
    chosen: Sequence[int] = (),
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """Money received from a client. ``chosen``: the sales it pays first (ticked); the rest of
    the money follows the oldest unpaid sales, an excess stays as a credit."""
    moment = now or utc_now()
    _require(db, actor, "record_client_payment", moment, ip)
    key = check_request_key(request_key)
    value = _amount(amount)
    if method not in PARTNER_PAYMENT_METHODS:
        raise ClientAccountError(BAD_METHOD)
    day = parse_day(paid_on, moment.date())
    ticked = sorted(set(chosen))
    if len(ticked) > MAX_CHOSEN:
        raise ClientAccountError(TOO_MANY_CHOSEN)
    agency_id = actor.agency_id

    def same(row: ClientPayment, sales: Collection[int]) -> bool:
        return (row.amount, row.method, row.paid_on) == (value, method, day) and set(sales) == set(
            ticked
        )

    def existing() -> Written | None:
        row = _by_key(db, ClientPayment, agency_id, key)
        if row is None:
            return None
        mine = db.scalars(
            select(Client.id).where(Client.agency_id == agency_id, in_group(client_id))
        )
        if row.client_id not in set(mine):
            raise StaleRequestKey(KEY_USED_ELSEWHERE)
        sales = db.scalars(
            select(ClientPaymentChoice.sale_id).where(
                ClientPaymentChoice.agency_id == agency_id, ClientPaymentChoice.payment_id == row.id
            )
        )
        if not same(row, list(sales)):
            raise StaleRequestKey(KEY_REUSED)
        return Written(row, False)

    found = existing()
    if found is not None:
        return found
    receiver = _active_user(db, agency_id, received_by_user_id)
    if receiver is None:
        raise ClientAccountError(BAD_RECEIVER)
    ref = _reference(reference)
    client_links.lock_clients(db, agency_id)
    found = existing()  # a double click that waited behind the first one
    if found is not None:
        return found
    client = _active_client(db, agency_id, client_id)
    if ticked:
        acc = _account(db, agency_id, client)
        for sale_id in ticked:
            sale = acc.sale(sale_id)
            line = acc.line(sale_id)
            if sale is not None and not sale.linked:
                raise AccountConflict(CHOSEN_WAITING)
            if sale is None or line is None or line.remaining <= 0:
                raise AccountConflict(CHOSEN_NOT_OWED)
    seq, number = _next_number(db, agency_id, moment)
    row = ClientPayment(
        agency_id=agency_id, seq=seq, number=number, client_id=client.id, paid_on=day,
        amount=value, method=method, reference=ref, received_by_user_id=receiver.id,
        recorded_by_user_id=actor.id, request_key=key, created_at=moment,
    )  # fmt: skip
    _insert(db, [row])
    _insert(
        db,
        [
            ClientPaymentChoice(
                agency_id=agency_id, payment_id=row.id, sale_id=s, created_at=moment
            )
            for s in ticked
        ],
    )
    _audit(
        db, audit.CLIENT_PAYMENT_RECORDED, actor, moment, ip, client_id=client.id,
        payment_id=row.id, number=number, amount=str(value), method=method,
        paid_on=day.isoformat(), received_by_user_id=receiver.id, chosen_sale_ids=ticked,
    )  # fmt: skip
    return Written(row, True)


def _payment(db: Session, agency_id: int, payment_id: int) -> ClientPayment:
    row = db.scalars(
        select(ClientPayment)
        .where(ClientPayment.agency_id == agency_id, ClientPayment.id == payment_id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if row is None:
        raise AccountNotFound(PAYMENT_NOT_FOUND)
    return row


def _withdraw_choices(
    db: Session,
    agency_id: int,
    payment_id: int,
    by: int,
    reason: str,
    now: datetime,
    sale_id: int | None = None,
) -> list[int]:
    query = select(ClientPaymentChoice).where(
        ClientPaymentChoice.agency_id == agency_id,
        ClientPaymentChoice.payment_id == payment_id,
        ClientPaymentChoice.withdrawn_at.is_(None),
    )
    if sale_id is not None:
        query = query.where(ClientPaymentChoice.sale_id == sale_id)
    rows = list(db.scalars(query.execution_options(populate_existing=True)))
    for choice in rows:
        choice.withdrawn_at, choice.withdrawn_by_user_id, choice.withdrawn_reason = now, by, reason
    db.flush()
    return [c.sale_id for c in rows]


def withdraw_choice(
    db: Session,
    actor: User,
    payment_id: int,
    sale_id: int,
    *,
    now: datetime | None = None,
    ip: str | None = None,
) -> ClientPayment:
    """« Retirer ce choix »: the payment no longer pays this sale first (its money follows the
    oldest unpaid sales), and the sale may change client again. Twice changes nothing more."""
    moment = now or utc_now()
    _require(db, actor, "withdraw_client_choice", moment, ip)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    payment = _payment(db, agency_id, payment_id)
    done = _withdraw_choices(db, agency_id, payment.id, actor.id, CHOICE_UNDONE, moment, sale_id)
    if done:
        _audit(
            db, audit.CLIENT_CHOICE_WITHDRAWN, actor, moment, ip, payment_id=payment.id,
            sale_id=sale_id,
        )  # fmt: skip
        return payment
    ever = db.scalar(
        select(ClientPaymentChoice.id).where(
            ClientPaymentChoice.agency_id == agency_id,
            ClientPaymentChoice.payment_id == payment.id,
            ClientPaymentChoice.sale_id == sale_id,
        )
    )
    if ever is None:
        raise AccountNotFound(CHOICE_NOT_FOUND)
    return payment  # already withdrawn: the same click again


def _check_approver(db: Session, actor: User) -> bool:
    """True when what ``actor`` enters counts at once (the manager), False when it waits; raises
    when nobody could approve it."""
    if permissions.can_approve_client_correction(actor):
        return False
    if not _a_manager_could_approve(db, actor):
        raise ClientAccountError(NO_APPROVER)
    return True


def _max_pb(db: Session, agency_id: int, sale_id: int) -> Decimal:
    found = db.scalar(
        select(func.max(SaleVersion.pb)).where(
            SaleVersion.agency_id == agency_id, SaleVersion.sale_id == sale_id
        )
    )
    return Decimal(found or 0)


def request_refund(
    db: Session,
    actor: User,
    client_id: int,
    *,
    amount: str,
    method: str,
    reason: str,
    request_key: str,
    refunded_on: str = "",
    reference: str = "",
    sale_id: int | None = None,
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """« Rembourser »: money given back to the client, from its credit, or (``sale_id``) for a
    sale paid at the counter. The accountant's waits for the manager; the manager's counts."""
    moment = now or utc_now()
    _require(db, actor, "request_client_refund", moment, ip)
    key = check_request_key(request_key)
    value = _amount(amount)
    if method not in PARTNER_PAYMENT_METHODS:
        raise ClientAccountError(BAD_METHOD)
    day = parse_day(refunded_on, moment.date())
    agency_id = actor.agency_id

    def existing() -> Written | None:
        row = _by_key(db, ClientRefund, agency_id, key)
        if row is None:
            return None
        if (row.amount, row.method, row.refunded_on, row.sale_id) != (value, method, day, sale_id):
            raise StaleRequestKey(KEY_REUSED)
        mine = set(
            db.scalars(select(Client.id).where(Client.agency_id == agency_id, in_group(client_id)))
        )
        if row.client_id not in mine:
            raise StaleRequestKey(KEY_USED_ELSEWHERE)
        return Written(row, False)

    found = existing()
    if found is not None:
        return found
    clean = _reason(reason)
    ref = _reference(reference)
    waits = _check_approver(db, actor)
    client_links.lock_clients(db, agency_id)
    found = existing()
    if found is not None:
        return found
    client = _active_client(db, agency_id, client_id)
    acc = _account(db, agency_id, client)
    at_counter = False
    if sale_id is not None:
        sale = acc.sale(sale_id)
        if sale is None:
            raise AccountConflict(COUNTER_SALE_UNKNOWN)
        if sale.on_credit:
            raise AccountConflict(COUNTER_SALE_ON_CREDIT)
        ceiling = _max_pb(db, agency_id, sale_id)
        if value > ceiling:
            raise ClientAccountError(OVER_COUNTER.format(pb=money_fr(ceiling)))
        at_counter = True
    elif value > acc.available_credit:
        raise AccountConflict(OVER_CREDIT.format(credit=money_fr(acc.available_credit)))
    row = ClientRefund(
        agency_id=agency_id, client_id=client.id, refunded_on=day, amount=value, method=method,
        reference=ref, reason=clean, sale_id=sale_id, at_counter=at_counter,
        needs_approval=waits, created_by_user_id=actor.id, request_key=key, created_at=moment,
    )  # fmt: skip
    _insert(db, [row])
    _audit(
        db, audit.CLIENT_REFUND_ENTERED, actor, moment, ip, client_id=client.id,
        refund_id=row.id, amount=str(value), method=method, refunded_on=day.isoformat(),
        sale_id=sale_id, at_counter=at_counter, needs_approval=waits,
    )  # fmt: skip
    return Written(row, True)


def request_cancellation(
    db: Session,
    actor: User,
    payment_id: int,
    *,
    reason: str,
    request_key: str,
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """« Annuler ce paiement »: a payment recorded by mistake. The accountant's waits for the
    manager; the manager's counts at once (the payment then counts nothing, its ticks go)."""
    moment = now or utc_now()
    _require(db, actor, "request_client_cancellation", moment, ip)
    key = check_request_key(request_key)
    agency_id = actor.agency_id

    def existing() -> Written | None:
        row = _by_key(db, ClientPaymentCancellation, agency_id, key)
        if row is None:
            return None
        if row.payment_id != payment_id:
            raise StaleRequestKey(KEY_USED_ELSEWHERE)
        return Written(row, False)

    found = existing()
    if found is not None:
        return found
    clean = _reason(reason)
    waits = _check_approver(db, actor)
    client_links.lock_clients(db, agency_id)
    found = existing()
    if found is not None:
        return found
    payment = _payment(db, agency_id, payment_id)
    for row, decision in db.execute(
        select(ClientPaymentCancellation, ClientAccountDecision)
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientPaymentCancellation.agency_id,
                ClientAccountDecision.cancellation_id == ClientPaymentCancellation.id,
            ),
        )
        .where(
            ClientPaymentCancellation.agency_id == agency_id,
            ClientPaymentCancellation.payment_id == payment.id,
        )
    ):
        state = _state(row.needs_approval, decision)
        if state == STATE_COUNTED:
            raise AccountConflict(ALREADY_CANCELLED)
        if state == STATE_PENDING:
            raise AccountConflict(CANCEL_PENDING)
    row = ClientPaymentCancellation(
        agency_id=agency_id, payment_id=payment.id, reason=clean, needs_approval=waits,
        created_by_user_id=actor.id, request_key=key, created_at=moment,
    )  # fmt: skip
    _insert(db, [row])
    released: list[int] = []
    if not waits:
        released = _withdraw_choices(
            db, agency_id, payment.id, actor.id, CHOICE_PAYMENT_CANCELLED, moment
        )
    _audit(
        db, audit.CLIENT_CANCELLATION_ENTERED, actor, moment, ip, payment_id=payment.id,
        cancellation_id=row.id, number=payment.number, amount=str(payment.amount),
        needs_approval=waits, released_sale_ids=released,
    )  # fmt: skip
    return Written(row, True)


def decide(
    db: Session,
    actor: User,
    *,
    decision: str,
    refund_id: int | None = None,
    cancellation_id: int | None = None,
    note: str = "",
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """The manager approves or rejects a refund or a cancellation the accountant entered (a
    rejection needs a reason). The same decision posted twice by the same person returns the
    first."""
    moment = now or utc_now()
    _require(db, actor, "decide_client_account", moment, ip)
    if not permissions.can_approve_client_correction(actor):
        audit.refused(
            db,
            "decide_client_account",
            agency_id=actor.agency_id,
            actor_user_id=actor.id,
            ip=ip,
            now=moment,
        )
        raise AccountForbidden(NOT_MANAGER)
    if decision not in (DECISION_APPROVE, DECISION_REJECT) or (refund_id is None) == (
        cancellation_id is None
    ):
        raise ClientAccountError(BAD_DECISION)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    item: ClientRefund | ClientPaymentCancellation | None
    if refund_id is not None:
        item = db.scalars(
            select(ClientRefund).where(
                ClientRefund.agency_id == agency_id, ClientRefund.id == refund_id
            )
        ).one_or_none()
        stored_q = select(ClientAccountDecision).where(
            ClientAccountDecision.agency_id == agency_id,
            ClientAccountDecision.refund_id == refund_id,
        )
    else:
        item = db.scalars(
            select(ClientPaymentCancellation).where(
                ClientPaymentCancellation.agency_id == agency_id,
                ClientPaymentCancellation.id == cancellation_id,
            )
        ).one_or_none()
        stored_q = select(ClientAccountDecision).where(
            ClientAccountDecision.agency_id == agency_id,
            ClientAccountDecision.cancellation_id == cancellation_id,
        )
    if item is None:
        raise AccountNotFound(ITEM_NOT_FOUND)
    if not item.needs_approval:
        raise AccountConflict(NO_DECISION_NEEDED)
    stored = db.scalars(stored_q.execution_options(populate_existing=True)).one_or_none()
    if stored is not None:
        if stored.decision == decision and stored.decided_by_user_id == actor.id:
            return Written(stored, False)
        raise AccountConflict(ALREADY_DECIDED)
    if item.created_by_user_id == actor.id:
        audit.refused(
            db,
            "decide_own_client_account",
            agency_id=agency_id,
            actor_user_id=actor.id,
            ip=ip,
            now=moment,
        )
        raise AccountForbidden(OWN_ITEM)
    try:
        clean = (
            reasons.required_reason(note)
            if decision == DECISION_REJECT
            else reasons.clean_reason(note)
        )
    except reasons.ReasonError as exc:
        raise ClientAccountError(str(exc)) from None
    released: list[int] = []
    if decision == DECISION_APPROVE and isinstance(item, ClientRefund) and not item.at_counter:
        root = client_links.root_of(_client(db, agency_id, item.client_id))
        acc = _account(db, agency_id, _client(db, agency_id, root))
        # Its own amount waits too: the credit left once the OTHER waiting refunds are counted.
        room = acc.totals.credit - (acc.pending_refunds - item.amount)
        if item.amount > room:
            raise AccountConflict(OVER_CREDIT_NOW.format(credit=money_fr(max(ZERO, room))))
    row = ClientAccountDecision(
        agency_id=agency_id, refund_id=refund_id, cancellation_id=cancellation_id,
        decision=decision, decided_by_user_id=actor.id, note=clean, created_at=moment,
    )  # fmt: skip
    _insert(db, [row])
    if decision == DECISION_APPROVE and isinstance(item, ClientPaymentCancellation):
        released = _withdraw_choices(
            db, agency_id, item.payment_id, actor.id, CHOICE_PAYMENT_CANCELLED, moment
        )
    _audit(
        db, audit.CLIENT_ACCOUNT_DECIDED, actor, moment, ip, refund_id=refund_id,
        cancellation_id=cancellation_id, decision=decision, released_sale_ids=released,
    )  # fmt: skip
    return Written(row, True)


def describe_line(line: Line) -> str:
    """« Remboursement du 3 décembre 2026 » and the like, for a line that is not a sale."""
    return f"Remboursement du {date_fr(line.day)}"

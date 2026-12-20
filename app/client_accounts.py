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
other refunds still waiting are counted, less what a sale waiting for its price could still
take) or, for a **counter sale** (never on « Crédit » in any version), is the cash given
back for it (``at_counter``): with what was given back or waits on that sale on every account,
at most its highest P.B minus what it still keeps (``client_ledger.counter_room``); the manager
alone may go beyond, ticking a confirmation (stored ``beyond_limit``), up to the sum of its
price rises. Both read only the price that stood at the end of each day (``Version.counts``:
a price corrected the same day never reached the till; a version voided or holding a cancelled
ticket never lowers what its day received). Within what the sale allows, cash
given back moves no balance; **beyond it, it is owed** on the sale's line by its current
client (``client_ledger.SaleItem.counter_owed``: a ticket restored, a price corrected the same
day, a sale put on « Crédit » after the cash went back), read per sale whatever client it was
entered on (``SaleRow.counter_given``). A sale **voided**, or whose tickets are all cancelled,
keeps nothing: its cash may go back, on the client it belonged to (« Ventes
annulées payées au comptoir »). A **credit sale** (on « Crédit » in some version) gives nothing
back at the counter: it is owed at its P.B and paid only by recorded payments, so its money is
always in the credit. The refund form and « À approuver » show each sale's versions (date, P.B,
method). Every condition is checked when it is asked and again when the manager approves
(``_check_refund``).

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
ever on credit, given back on or holding a cancelled ticket, their versions, the payments, their
ticks, cancellations and refunds, then the clients of the page), whatever the number of clients;
one account reads its group the same way. Every query filters on the agency explicitly, on top
of row-level security. Functions never commit, except the audit row of a refusal.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app import audit, client_links, money, permissions, reasons
from app.client_ledger import (
    KIND_OPENING,
    KIND_REFUND,
    KIND_SALE,
    AccountTotals,
    Allocation,
    Line,
    OpeningItem,
    PaymentItem,
    RefundItem,
    SaleItem,
    compute_account,
    counter_room,
    refundable_credit,
    standing,
)
from app.client_links import in_group, root_id
from app.clock import Clock, utc_now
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
    SALE_VOIDED,
    Client,
    ClientAccountDecision,
    ClientOpeningBalance,
    ClientOpeningBalanceCancellation,
    ClientOpeningBalanceDecision,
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
STATE_CANCELLED = "cancelled"  # an opening balance the manager cancelled (G6)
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
    "Cette vente a été à crédit : elle n'est payée que par les paiements enregistrés, rien n'est "
    "rendu au comptoir pour elle. Rendez le crédit du compte (sans choisir de vente)."
)
COUNTER_SALE_UNKNOWN = (
    "Cette vente n'est plus sur le compte de ce client (passée en vente partenaire ou rattachée "
    "à un autre client) : rien ne peut être rendu au comptoir pour elle ici."
)
OVER_COUNTER = (
    "Le montant dépasse ce qui peut être rendu pour cette vente : {room} MRU. C'est son plus "
    "haut P.B resté en fin de journée ({highest} MRU), moins ce qu'elle garde ({kept} MRU : "
    "son P.B actuel, rien si elle est annulée ou si tous ses billets sont annulés), moins ce "
    "qui a déjà été rendu ou attend le gérant ({given} MRU). Si des billets sont annulés, "
    "corrigez d'abord le P.B de la vente. Seul le gérant peut dépasser cette limite, en le "
    "confirmant."
)
CANCEL_CORRECTED = (
    "Le prix de cette vente a été corrigé avec l'annulation ({pb} MRU le même jour) : sans "
    "confirmation, on rend au plus {room} MRU (ce P.B, moins ce qui a déjà été rendu ou attend "
    "le gérant : {given} MRU). Seul le gérant peut rendre plus, en le confirmant."
)
OVER_RISES = (
    "Même en le confirmant, on ne peut rendre que {room} MRU pour cette vente : la somme de ses "
    "hausses de prix ({rises} MRU), moins ce qu'elle garde ({kept} MRU), moins ce qui a déjà "
    "été rendu ou attend le gérant ({given} MRU)."
)
PRICE_WAITS = (
    "Corrigez d'abord le prix de la vente du {sales} : elle contient un billet annulé. Tant "
    "que son prix n'est pas corrigé, {held} MRU du crédit peuvent encore lui revenir : on peut "
    "rendre au plus {room} MRU aujourd'hui."
)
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


def client_codes(db: Session, agency_id: int, ids: Collection[int]) -> dict[int, str]:
    """``{client id: code}``: one query (none without an id)."""
    if not ids:
        return {}
    found = select(Client.id, Client.code).where(
        Client.agency_id == agency_id, Client.id.in_(sorted(ids))
    )
    return {int(i): str(code) for i, code in db.execute(found)}


def user_names(db: Session, agency_id: int, ids: Collection[int]) -> dict[int, str]:
    if not ids:
        return {}
    return {
        u.id: (u.display_name or "").strip() or u.role
        for u in db.scalars(select(User).where(User.agency_id == agency_id, User.id.in_(ids)))
    }


# --- loading ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Version:
    """One version of a sale, as the refund form and « À approuver » show it."""

    version_no: int
    day: date  # when it was saved (UTC, the agency's day)
    pb: Decimal
    payment_method: str
    direct: bool
    voided: bool = False  # the version a void writes
    cancelled: bool = False  # it holds a cancelled ticket
    # it stood at the end of its day (``client_ledger.standing``: the last of the day neither
    # voided nor holding a cancelled ticket); False: changed again the same day, the till was
    # never counted on it, or a cancellation (the limit and the cap leave it out)
    counts: bool = True
    # not a cancellation, it does not count and says something else than the version that
    # stood that day (P.B, method or kind): the forms mark it « corrigé le même jour : ne
    # compte pas »
    corrected: bool = False
    # it stood at the end of its day and a version voided or holding a cancelled ticket gave,
    # later that day, another P.B that is not zero (the lowest of them): the forms mark it
    # « prix corrigé avec l'annulation », and beyond that P.B only the manager gives cash back
    cancel_price: Decimal | None = None

    @property
    def gone(self) -> bool:
        """A cancellation: it never lowers what its day received (the forms mark it)."""
        return self.voided or self.cancelled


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
    all_cancelled: bool = False  # every ticket of it is cancelled
    voided: bool = False
    history: tuple[Version, ...] = ()  # every version, oldest first
    # cash given back at the counter on it, on every client: counted; counted or waiting
    counter_given: Decimal = ZERO
    counter_asked: Decimal = ZERO
    # the counted cash given back at the counter on it: the day of each, and the client (its
    # group's) it was entered on
    counter_days: tuple[date, ...] = ()
    counter_clients: tuple[int, ...] = ()
    # the same refunds as (the day each counted, amount), in date order (G4: « Situation de
    # client » dates the counter debt they open on the manager's approval when one was needed)
    counter_refunds: tuple[tuple[date, Decimal], ...] = ()
    # it has a client, and its current version names another name or phone than the one its
    # link was settled for: kept by a live invoice or a ticked payment (the sweep leaves a
    # frozen link as it was), or not settled yet (``client_links.settled_for``)
    client_changed: bool = False

    @property
    def rose_after_refund(self) -> bool:
        """« prix remonté après un remboursement »: cash went back at the counter, then a price
        of the till rose on a later day (taken as cash paid again: was it received?)."""
        if not self.counter_days:
            return False
        first = min(self.counter_days)
        till = [v for v in self.history if v.direct and v.counts]
        return any(b.pb > a.pb and b.day > first for a, b in zip(till, till[1:], strict=False))

    def given_elsewhere(self, client_id: int) -> tuple[int, ...]:
        """The other clients cash was given back on for it while it was theirs."""
        return tuple(sorted({c for c in self.counter_clients if c != client_id}))

    @property
    def provisional(self) -> bool:
        """Counted here only because it waits for a person: a reminder leaves it out."""
        return self.waiting is not None

    @property
    def credit_sale(self) -> bool:
        return self.item().credit_sale

    def item(self) -> SaleItem:
        earlier = [v for v in self.history if v.direct and v.version_no < self.version_no]
        before = tuple((v.pb, v.payment_method == CREDIT) for v in earlier)
        till = tuple(v.pb for v in earlier if v.counts)
        corrected = [v.cancel_price for v in earlier if v.counts and v.cancel_price is not None]
        return SaleItem(
            self.sale_id, self.day, self.pb, self.on_credit, self.to_correct, self.provisional,
            all_cancelled=self.all_cancelled, voided=self.voided, before=before,
            till_before=till, counter_given=self.counter_given,
            cancel_price=min(corrected) if corrected else None,
        )  # fmt: skip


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

    @property
    def counted_on(self) -> date | None:
        """The day it counted (G4, « Situation de client »): the manager's approval when it
        needed one, else the day it was entered; never before its own day. None while it does
        not count."""
        if self.state != STATE_COUNTED:
            return None
        return counted_day(
            self.row.refunded_on, None if self.decision is None else self.decision.created_at,
            self.row.created_at,
        )  # fmt: skip


def counted_day(day: date, decided_at: datetime | None, created_at: datetime) -> date:
    """The day money given back counted on « Situation de client »: the day of the manager's
    decision when it needed one, else the day it was entered (both in UTC, as a payment
    cancellation's), never before its own typed ``day``. A refund typed in the past with no
    approval therefore never changes a period already printed; the account
    (``compute_account``) still counts it on its typed day."""
    return max(day, _utc_day(created_at if decided_at is None else decided_at))


def _utc_day(moment: datetime) -> date:
    return moment.astimezone(UTC).date() if moment.tzinfo is not None else moment.date()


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


@dataclass(frozen=True)
class Opening:
    """An opening balance (G6, decision 32): what the client owed before the application, one
    total. It counts (``client_ledger.OpeningItem``, dated ``as_of``) once it needs no approval
    or the manager approved it, until the manager cancels it. It **starts to count**
    (``counts_from``) when the manager entered it, or when the manager approved the
    accountant's: a payment recorded until then pays it last, with what it has left once every
    other line is paid."""

    row: ClientOpeningBalance
    owner: int  # the active client it stands for (merges followed)
    decision: ClientOpeningBalanceDecision | None
    cancellation: ClientOpeningBalanceCancellation | None

    @property
    def state(self) -> str:
        if self.cancellation is not None:
            return STATE_CANCELLED
        if not self.row.needs_approval:
            return STATE_COUNTED
        if self.decision is None:
            return STATE_PENDING
        return STATE_COUNTED if self.decision.decision == DECISION_APPROVE else STATE_REJECTED

    @property
    def counted(self) -> bool:
        return self.state == STATE_COUNTED

    @property
    def live(self) -> bool:
        """Pending or counted: a client has at most one (entered on it or on its group)."""
        return self.state in (STATE_PENDING, STATE_COUNTED)

    @property
    def cancelled_on(self) -> date | None:
        """The day (UTC) its cancellation counted, never before its own day."""
        if self.cancellation is None:
            return None
        return max(self.row.as_of, _utc_day(self.cancellation.created_at))

    @property
    def counts_from(self) -> datetime | None:
        """The moment it started to count (UTC): its entry when it needed no approval, else the
        manager's approval (also once cancelled: it had counted). None while it waits or once
        refused."""
        if self.state not in (STATE_COUNTED, STATE_CANCELLED):
            return None
        if self.decision is None:
            return self.row.created_at
        return self.decision.created_at

    @property
    def counted_on(self) -> date | None:
        """The day (UTC) it started to count, never before ``as_of`` (« Situation de client »
        dates it there, as a refund: a period already printed never changes). None while it
        waits or once refused."""
        moment = self.counts_from
        return None if moment is None else max(self.row.as_of, _utc_day(moment))

    def item(self) -> OpeningItem:
        return OpeningItem(self.row.id, self.row.as_of, self.row.amount, self.counts_from)


@dataclass
class _Loaded:
    sales: list[SaleRow] = field(default_factory=list)
    payments: list[Payment] = field(default_factory=list)
    refunds: list[Refund] = field(default_factory=list)
    voided: list[SaleRow] = field(default_factory=list)  # paid at the counter, then voided
    openings: list[Opening] = field(default_factory=list)  # every state, oldest first


_Linked = aliased(Client)
_Former = aliased(Client)
_Suggested = aliased(Client)


def _is_to_correct(tickets: Iterable[Any]) -> bool:
    return any(t.trnc.strip().upper() == TRNC_CANX for t in tickets)


def _is_all_cancelled(tickets: Sequence[Any]) -> bool:
    return bool(tickets) and all(t.trnc.strip().upper() == TRNC_CANX for t in tickets)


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


def ever_on_credit() -> Any:
    """The sale had a direct version on « Crédit » (a credit sale); without one it is a counter
    sale. A correlated EXISTS on ``Sale``."""
    return (
        select(SaleVersion.id)
        .where(
            SaleVersion.agency_id == Sale.agency_id,
            SaleVersion.sale_id == Sale.id,
            SaleVersion.ag_kind == AG_DIRECT,
            SaleVersion.payment_method == CREDIT,
        )
        .correlate(Sale)
        .exists()
    )


def _histories(db: Session, agency_id: int, sale_ids: Any) -> dict[int, tuple[Version, ...]]:
    """Every version of the sales ``sale_ids`` (a SQL selection), oldest first, each marked
    whether it stood at the end of its day. One query."""
    out: dict[int, list[Version]] = defaultdict(list)
    for sale_id, number, saved, pb, method, kind, voided, tickets in db.execute(
        select(
            SaleVersion.sale_id, SaleVersion.version_no, SaleVersion.created_at, SaleVersion.pb,
            SaleVersion.payment_method, SaleVersion.ag_kind, SaleVersion.voided,
            SaleVersion.tickets,
        )
        .where(SaleVersion.agency_id == agency_id, SaleVersion.sale_id.in_(sale_ids))
        .order_by(SaleVersion.sale_id, SaleVersion.version_no)
    ):  # fmt: skip
        day = saved.astimezone(UTC).date() if saved.tzinfo is not None else saved.date()
        cancelled = _is_to_correct(lines_from_json(tickets))
        out[int(sale_id)].append(
            Version(number, day, pb, method, kind == AG_DIRECT, bool(voided), cancelled)
        )
    marked: dict[int, tuple[Version, ...]] = {}
    for sale_id, found in out.items():
        stood = standing([v.day for v in found], [v.gone for v in found])
        last_of = {v.day: v for v, last in zip(found, stood, strict=True) if last}
        # a version not gone always has one that stood on its day: the last not gone
        marked[sale_id] = tuple(
            replace(
                v, counts=last,
                corrected=not last and not v.gone and _says(v) != _says(last_of[v.day]),
                cancel_price=_cancel_price(v, found[i + 1 :]) if last and v.direct else None,
            )
            for i, (v, last) in enumerate(zip(found, stood, strict=True))
        )  # fmt: skip
    return marked


def _cancel_price(version: Version, later: Sequence[Version]) -> Decimal | None:
    """The lowest other, non-zero P.B a direct cancellation gave later the same day to
    ``version`` (the price that stood that day): « prix corrigé avec l'annulation ». A partner
    version's P.B is the partner's price, not the client's: never a candidate."""
    found = [
        v.pb
        for v in later
        if v.day == version.day and v.direct and v.gone and v.pb != 0 and v.pb != version.pb
    ]
    return min(found) if found else None


def _says(version: Version) -> tuple[Any, ...]:
    return version.pb, version.payment_method, version.direct


_Current = aliased(SaleVersion)


def _sales_query(agency_id: int, wanted: Any, status: Any) -> Any:
    """SQL: the direct sales ``wanted`` selects whose status is ``status`` (a condition), with
    their current version, day, link and clients."""
    return (
        select(
            Sale.id,
            _Current,
            ReportDay.day,
            SaleClient,
            root_id(_Linked),
            root_id(_Former),
            root_id(_Suggested),
        )
        .join(
            _Current,
            and_(
                _Current.agency_id == Sale.agency_id,
                _Current.sale_id == Sale.id,
                _Current.version_no == Sale.current_version,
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
        .where(Sale.agency_id == agency_id, status, _Current.ag_kind == AG_DIRECT, wanted)
    )


def _sale_ids(agency_id: int, wanted: Any) -> Any:
    """SQL: the ids of the direct sales ``wanted`` selects, active and voided (those ``_sales``
    reads), never a list of ids: it does not grow with the number of sales."""
    status = Sale.status.in_((SALE_ACTIVE, SALE_VOIDED))
    return _sales_query(agency_id, wanted, status).with_only_columns(Sale.id)


def _sales(db: Session, agency_id: int, wanted: Any, *, voided: bool = False) -> list[SaleRow]:
    """The direct sales ``wanted`` selects (active, or voided), with their versions: two
    queries."""
    status = Sale.status == (SALE_VOIDED if voided else SALE_ACTIVE)
    query = _sales_query(agency_id, wanted, status)
    histories = _histories(db, agency_id, query.with_only_columns(Sale.id))
    found: list[SaleRow] = []
    for sale_id, version, day, link, linked, former, suggested in db.execute(
        query.order_by(ReportDay.day, Sale.id)
    ):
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
                all_cancelled=_is_all_cancelled(tickets),
                voided=voided,
                history=histories.get(int(sale_id), ()),
                client_changed=(
                    link is not None
                    and link.client_id is not None
                    and link.name_key is not None
                    and not client_links.settled_for(link, version.clt, version.ap)
                ),
            )
        )
    return found


def _load(db: Session, agency_id: int, members: Any | None) -> _Loaded:
    """Everything of the accounts of ``members`` (a SQL selection of client ids: one group), or
    of the whole agency (``None``: then only the sales that can move a balance are read: those
    ever on credit, those money was given back on, and those holding a cancelled ticket). Seven
    queries (the seventh: the opening balances, G6); three more for a group (its voided direct
    sales, and the cash given back at the counter on its sales from any client)."""
    loaded = _Loaded()
    refunded = select(ClientRefund.sale_id).where(
        ClientRefund.agency_id == agency_id, ClientRefund.sale_id.is_not(None)
    )
    if members is None:
        # A sale holding a cancelled ticket is counted on « Comptes clients » whatever its
        # payment method (decision 31): the tickets are JSON, so this only narrows the rows
        # read; ``_is_to_correct`` decides on each one.
        cancelled = func.upper(cast(_Current.tickets, String)).contains(TRNC_CANX)
        wanted = or_(ever_on_credit(), Sale.id.in_(refunded), cancelled)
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
    if members is not None:
        loaded.voided = _sales(db, agency_id, wanted, voided=True)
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
    # The cash given back at the counter on each sale counts per sale, whatever client it was
    # entered on: the whole agency's refunds are read already, a group's need one query more.
    if members is None:
        counter = [
            (r.row.sale_id, r.row.amount, r.state, r.row.refunded_on, r.owner,
             counted_day(
                 r.row.refunded_on, None if r.decision is None else r.decision.created_at,
                 r.row.created_at,
             ))
            for r in loaded.refunds
            if r.row.at_counter
        ]  # fmt: skip
    elif loaded.sales or loaded.voided:
        # the same sales as a selection, never their ids: a list would grow with the group's
        # history (Postgres refuses more than 65 535 bound values in a statement)
        counter = _counter_refunds(db, agency_id, _sale_ids(agency_id, wanted))
    else:
        counter = []
    loaded.sales = _with_counter(loaded.sales, counter)
    loaded.voided = _with_counter(loaded.voided, counter)
    loaded.openings = _openings(db, agency_id, members)
    return loaded


def _openings(db: Session, agency_id: int, members: Any | None) -> list[Opening]:
    """The opening balances of ``members`` (or of the whole agency), with their decision and
    cancellation: one query."""
    member = aliased(Client)
    whose = [ClientOpeningBalance.agency_id == agency_id]
    if members is not None:
        whose.append(ClientOpeningBalance.client_id.in_(members))
    rows = db.execute(
        select(
            ClientOpeningBalance,
            root_id(member),
            ClientOpeningBalanceDecision,
            ClientOpeningBalanceCancellation,
        )
        .join(
            member,
            and_(
                member.agency_id == ClientOpeningBalance.agency_id,
                member.id == ClientOpeningBalance.client_id,
            ),
        )
        .outerjoin(
            ClientOpeningBalanceDecision,
            and_(
                ClientOpeningBalanceDecision.agency_id == ClientOpeningBalance.agency_id,
                ClientOpeningBalanceDecision.opening_id == ClientOpeningBalance.id,
            ),
        )
        .outerjoin(
            ClientOpeningBalanceCancellation,
            and_(
                ClientOpeningBalanceCancellation.agency_id == ClientOpeningBalance.agency_id,
                ClientOpeningBalanceCancellation.opening_id == ClientOpeningBalance.id,
            ),
        )
        .where(*whose)
        .order_by(ClientOpeningBalance.as_of, ClientOpeningBalance.id)
        .execution_options(populate_existing=True)
    )
    return [Opening(row, int(owner), decision, cancel) for row, owner, decision, cancel in rows]


# sale, amount, state, day, client, the day it counted (``counted_day``)
CounterRefund = tuple[int | None, Decimal, str, date, int, date]


def _with_counter(sales: list[SaleRow], refunds: Iterable[CounterRefund]) -> list[SaleRow]:
    """``sales`` with the cash given back at the counter on each (``(sale id, amount, state,
    day, client, day counted)`` of every counter refund on them, whatever client it was
    entered on)."""
    given: dict[int, Decimal] = defaultdict(lambda: ZERO)
    asked: dict[int, Decimal] = defaultdict(lambda: ZERO)
    days: dict[int, list[date]] = defaultdict(list)
    whose: dict[int, list[int]] = defaultdict(list)
    amounts: dict[int, list[tuple[date, Decimal]]] = defaultdict(list)
    for sale_id, amount, state, day, client, counted_on in refunds:
        if sale_id is None or state == STATE_REJECTED:
            continue
        asked[sale_id] += amount
        if state == STATE_COUNTED:
            given[sale_id] += amount
            days[sale_id].append(day)
            whose[sale_id].append(client)
            amounts[sale_id].append((counted_on, amount))
    return [
        replace(
            s, counter_given=given[s.sale_id], counter_asked=asked[s.sale_id],
            counter_days=tuple(sorted(days[s.sale_id])),
            counter_clients=tuple(sorted(set(whose[s.sale_id]))),
            counter_refunds=tuple(sorted(amounts[s.sale_id])),
        )
        if s.sale_id in asked
        else s
        for s in sales
    ]  # fmt: skip


def _counter_refunds(db: Session, agency_id: int, sale_ids: Any) -> list[CounterRefund]:
    """``(sale id, amount, state, day, client, day counted)`` of every counter refund on
    ``sale_ids`` (a SQL selection), on any client of the agency (the client's group). One
    query."""
    taker = aliased(Client)
    rows = db.execute(
        select(
            ClientRefund.sale_id, ClientRefund.amount, ClientRefund.needs_approval,
            ClientAccountDecision.decision, ClientRefund.refunded_on, root_id(taker),
            ClientAccountDecision.created_at, ClientRefund.created_at,
        )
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
        .where(
            ClientRefund.agency_id == agency_id,
            ClientRefund.at_counter.is_(True),
            ClientRefund.sale_id.in_(sale_ids),
        )
    )  # fmt: skip
    out: list[CounterRefund] = []
    for sale_id, amount, needs_approval, decision, day, client, decided_at, entered in rows:
        if not needs_approval or decision == DECISION_APPROVE:
            state = STATE_COUNTED
        else:
            state = STATE_PENDING if decision is None else STATE_REJECTED
        out.append(
            (sale_id, amount, state, day, int(client), counted_day(day, decided_at, entered))
        )
    return out


def _payment_items(payments: Iterable[Payment]) -> list[PaymentItem]:
    return [
        PaymentItem(p.row.id, p.row.paid_on, p.row.amount, p.chosen, p.counted, p.row.created_at)
        for p in payments
    ]


def _refund_items(refunds: Iterable[Refund]) -> list[RefundItem]:
    return [
        RefundItem(
            r.row.id, r.row.refunded_on, r.row.amount, r.state == STATE_COUNTED,
            r.row.at_counter, r.row.sale_id,
        )
        for r in refunds
    ]  # fmt: skip


def _compute(
    sales: Sequence[SaleRow],
    payments: Sequence[Payment],
    refunds: Sequence[Refund],
    openings: Sequence[Opening],
) -> AccountTotals:
    """The account of these rows; ``openings`` in every state (only those that count are
    owed)."""
    return compute_account(
        [s.item() for s in sales],
        _payment_items(payments),
        _refund_items(refunds),
        openings=[o.item() for o in openings if o.counted],
    )


# --- one account ------------------------------------------------------------------------------


@dataclass(frozen=True)
class ClientAccount:
    client: Client
    totals: AccountTotals
    sales: tuple[SaleRow, ...]  # oldest first
    payments: tuple[Payment, ...]  # oldest first
    refunds: tuple[Refund, ...]
    voided_sales: tuple[SaleRow, ...] = ()  # voided direct sales
    openings: tuple[Opening, ...] = ()  # every state, oldest first (G6)

    @property
    def live_opening(self) -> Opening | None:
        """The opening balance pending or counted (the newest when merged clients brought
        several)."""
        live = [o for o in self.openings if o.live]
        return live[-1] if live else None

    @property
    def opening_total(self) -> Decimal:
        """The opening balances that count, as typed (in ``totals.owed_total``)."""
        return sum((o.row.amount for o in self.openings if o.counted), ZERO)

    @property
    def opening_owed(self) -> Decimal:
        """What the opening balances that count still owe today (payments go to the oldest
        first)."""
        lines = (x for x in self.totals.lines if x.kind == KIND_OPENING)
        return sum((x.remaining for x in lines), ZERO)

    @property
    def provisional(self) -> tuple[SaleRow, ...]:
        """Sales counted here only because they wait for a person."""
        return tuple(s for s in self.sales if s.provisional)

    @property
    def balance(self) -> Decimal:
        return self.totals.balance

    def line(self, sale_id: int) -> Line | None:
        return self.totals.line(KIND_SALE, sale_id)

    def allocations(self, payment_id: int) -> tuple[Allocation, ...]:
        return tuple(a for a in self.totals.allocations if a.payment_id == payment_id)

    def sale(self, sale_id: int) -> SaleRow | None:
        return next((s for s in self.sales if s.sale_id == sale_id), None)

    def voided_sale(self, sale_id: int) -> SaleRow | None:
        return next((s for s in self.voided_sales if s.sale_id == sale_id), None)

    @property
    def voided(self) -> tuple[SaleRow, ...]:
        """« Ventes annulées payées au comptoir »: the voided counter sales of the account,
        while something could still be given back on them or was."""
        return tuple(
            s for s in self.voided_sales if self.counter_room(s) > 0 or self.given_back(s.sale_id)
        )

    def given_back(self, sale_id: int) -> Decimal:
        """Given back at the counter on a sale of the account, counted, on any client."""
        sale = self.sale(sale_id) or self.voided_sale(sale_id)
        return ZERO if sale is None else sale.counter_given

    @property
    def pending_refunds(self) -> Decimal:
        """Money given back from the credit that waits for the manager."""
        waiting = (r for r in self.refunds if r.state == STATE_PENDING and not r.row.at_counter)
        return sum((r.row.amount for r in waiting), ZERO)

    @property
    def pending_openings(self) -> Decimal:
        """The opening balances the accountant entered, waiting for the manager (G6): once
        approved they are owed, so the credit they would take is not given back meanwhile."""
        return sum((o.row.amount for o in self.openings if o.state == STATE_PENDING), ZERO)

    @property
    def available_credit(self) -> Decimal:
        """What may be given back from the credit (``client_ledger.refundable_credit``)."""
        return refundable_credit(self.totals, self.pending_refunds + self.pending_openings)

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
        """The sales cash may be given back for at the counter: the counter sales (also the
        voided ones)."""
        return (*(s for s in self.sales if not s.credit_sale), *self.voided)

    def counter_room(self, sale: SaleRow) -> Decimal:
        """What may still be given back at the counter for ``sale``, as the form shows it: what
        was given back or waits on it on every client, as ``request_refund`` checks it."""
        return counter_room(sale.item(), sale.counter_asked)

    @property
    def waiting_count(self) -> int:
        refunds = sum(1 for r in self.refunds if r.state == STATE_PENDING)
        cancels = sum(1 for p in self.payments if p.cancel_pending)
        openings = sum(1 for o in self.openings if o.state == STATE_PENDING)
        return refunds + cancels + openings


def _members(agency_id: int, client_id: int) -> Any:
    return select(Client.id).where(Client.agency_id == agency_id, in_group(client_id))


def _account(db: Session, agency_id: int, client: Client) -> ClientAccount:
    loaded = _load(db, agency_id, _members(agency_id, client.id))
    sales = [s for s in loaded.sales if s.owner == client.id]
    return ClientAccount(
        client=client,
        totals=_compute(sales, loaded.payments, loaded.refunds, loaded.openings),
        sales=tuple(sales),
        payments=tuple(loaded.payments),
        refunds=tuple(loaded.refunds),
        voided_sales=tuple(s for s in loaded.voided if s.owner == client.id),
        openings=tuple(loaded.openings),
    )


def cancellation_leaves_owing(acc: ClientAccount, payment_id: int) -> Decimal:
    """What the client would owe for money already given back from its credit if the payment
    ``payment_id`` stopped counting (« Annuler ce paiement »)."""
    payments = [p for p in acc.payments if p.row.id != payment_id]
    after = _compute(acc.sales, payments, acc.refunds, acc.openings)
    return sum((x.remaining for x in after.lines if x.kind == KIND_REFUND), ZERO)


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
    said_paid: int = 0  # credit sales said paid at the counter, nothing recorded
    rose_after_refund: int = 0  # « prix remonté après un remboursement »

    def age(self, today: date) -> int | None:
        return None if self.oldest_unpaid is None else (today - self.oldest_unpaid).days


@dataclass(frozen=True)
class Unnamed:
    """Debts without a name: active direct credit sales that count on no client."""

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
    openings: dict[int, list[Opening]] = defaultdict(list)
    for o in loaded.openings:
        openings[o.owner].append(o)
    owners = {o for o in sales if o is not None} | set(payments) | set(refunds) | set(openings)
    rose = {  # « prix remonté après un remboursement », on a counted line
        owner: sum(1 for s in found if s.rose_after_refund and not s.to_correct)
        for owner, found in sales.items()
        if owner is not None
    }
    computed: dict[int, tuple[AccountTotals, int, int]] = {}
    for owner in owners:  # (totals, sales to correct, requests waiting)
        mine = openings.get(owner, [])
        totals = _compute(
            sales.get(owner, []), payments.get(owner, []), refunds.get(owner, []), mine
        )
        waiting = sum(1 for r in refunds.get(owner, []) if r.state == STATE_PENDING) + sum(
            1 for p in payments.get(owner, []) for c in p.cancellations if c.state == STATE_PENDING
        )
        waiting += sum(1 for o in mine if o.state == STATE_PENDING)
        fix = len(totals.to_correct)
        if totals.balance != 0 or fix or waiting or rose.get(owner):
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
        AccountRow(
            clients[k], t.balance, t.credit, t.oldest_unpaid, fix, waiting, len(t.said_paid),
            rose.get(k, 0),
        )
        for k, (t, fix, waiting) in shown
        if k in clients
    ]  # fmt: skip
    nameless = sales.get(None, [])
    owed = [s for s in nameless if s.credit_sale]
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
    # a cancellation: what the client would owe for money already given back, once approved
    owed_after: Decimal = ZERO
    # a refund: why approving it would be refused now, and the versions of its sale
    blocked: str | None = None
    history: tuple[Version, ...] = ()


def waiting_items(db: Session, actor: User, *, explain: bool = False) -> list[WaitingItem]:
    """The refunds and cancellations the accountant entered that wait for the manager;
    ``explain``: with what approving each would do (one account read per client)."""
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
    if not explain:
        return out
    accounts: dict[int, ClientAccount] = {}
    return [_what_approving_does(db, agency_id, item, accounts) for item in out]


def _what_approving_does(
    db: Session, agency_id: int, item: WaitingItem, accounts: dict[int, ClientAccount]
) -> WaitingItem:
    """What the manager should know before approving ``item``, on the account as it is now."""
    acc = accounts.get(item.client.id)
    if acc is None:
        acc = accounts[item.client.id] = _account(db, agency_id, item.client)
    if item.kind == "cancellation" and item.payment is not None:
        return replace(item, owed_after=cancellation_leaves_owing(acc, item.payment.id))
    sale = None if item.sale_id is None else acc.sale(item.sale_id) or acc.voided_sale(item.sale_id)
    explained = replace(item, history=() if sale is None else sale.history)
    try:
        _check_refund(
            db, agency_id, acc, item.amount, item.sale_id,
            waiting_besides=ZERO if item.sale_id is not None else item.amount,
            besides=item.item_id,
        )  # fmt: skip
    except ClientAccountError as exc:
        return replace(explained, blocked=str(exc))
    return explained


def waiting_count(db: Session, actor: User) -> int:
    return len(waiting_items(db, actor))


# --- frozen sales and money on sales (G1's pages) ---------------------------------------------


def money_on_sales(db: Session, agency_id: int, sale_ids: Collection[int]) -> dict[int, Decimal]:
    """``{sale id: what payments put on it}`` on the account it counts on now, for the sales
    that have money on them: moving such a sale changes two accounts (« Rattacher »,
    « Remettre à vérifier » say so). A fixed number of queries, whatever the clients."""
    ids = sorted(set(sale_ids))
    if not ids:
        return {}
    owners = {s.owner for s in _sales(db, agency_id, Sale.id.in_(ids)) if s.owner is not None}
    if not owners:
        return {}
    members = select(Client.id).where(
        Client.agency_id == agency_id,
        or_(Client.id.in_(owners), Client.merged_into_id.in_(owners)),
    )
    loaded = _load(db, agency_id, members)
    out: dict[int, Decimal] = {}
    for owner in sorted(owners):
        totals = _compute(
            [s for s in loaded.sales if s.owner == owner],
            [p for p in loaded.payments if p.owner == owner],
            [r for r in loaded.refunds if r.owner == owner],
            [o for o in loaded.openings if o.owner == owner],
        )
        for sale_id in ids:
            line = totals.line(KIND_SALE, sale_id)
            if line is not None and line.paid > 0:
                out[sale_id] = line.paid
    return out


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
    clock: Clock = utc_now,
) -> Written:
    """Money received from a client. ``chosen``: the sales it pays first (ticked); the rest of
    the money follows the oldest unpaid sales, an excess stays as a credit. ``now``: one fixed
    moment for everything; without it, ``clock`` is read for the checks and again, for the
    row's ``created_at``, once the clients lock is held."""
    moment = now or clock()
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
    if now is None:  # the stamp is read once the lock is held: never before a payment, an
        moment = clock()  # opening balance or a decision written by whoever held it before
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
    released = [c.sale_id for c in rows]
    # A sale edited while the tick froze it was never matched again: now it may move, it is.
    client_links.recheck_released(db, agency_id, released)
    return released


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


def _given_back(
    db: Session, agency_id: int, sale_id: int, *, besides: int | None = None
) -> Decimal:
    """What was given back at the counter for a sale, counted and waiting together (whatever
    client it was entered on: a sale can move), ``besides`` one refund."""
    query = (
        select(func.coalesce(func.sum(ClientRefund.amount), 0))
        .outerjoin(
            ClientAccountDecision,
            and_(
                ClientAccountDecision.agency_id == ClientRefund.agency_id,
                ClientAccountDecision.refund_id == ClientRefund.id,
            ),
        )
        .where(
            ClientRefund.agency_id == agency_id,
            ClientRefund.sale_id == sale_id,
            ClientRefund.at_counter.is_(True),
            or_(
                ClientAccountDecision.id.is_(None),
                ClientAccountDecision.decision == DECISION_APPROVE,
            ),
        )
    )
    if besides is not None:
        query = query.where(ClientRefund.id != besides)
    return Decimal(db.scalar(query) or 0)


def _tickets_text(sale: SaleRow) -> str:
    return ", ".join(number for number, _pax in sale.tickets) or f"n° {sale.sale_id}"


def _check_refund(
    db: Session,
    agency_id: int,
    acc: ClientAccount,
    value: Decimal,
    sale_id: int | None,
    *,
    beyond: bool = False,
    waiting_besides: Decimal = ZERO,
    besides: int | None = None,
) -> bool:
    """Every condition of money given back, when it is asked and again when it is approved
    (``besides``: the refund being approved, ``waiting_besides`` its own amount); ``beyond``:
    the manager confirms going beyond the counter limit. True when it goes beyond."""
    if sale_id is not None:
        sale = acc.sale(sale_id) or acc.voided_sale(sale_id)
        if sale is None:
            raise AccountConflict(COUNTER_SALE_UNKNOWN)
        item = sale.item()
        if item.credit_sale:
            raise AccountConflict(COUNTER_SALE_ON_CREDIT)
        given = _given_back(db, agency_id, sale_id, besides=besides)
        room = counter_room(item, given)
        if value <= room:
            return False
        if (
            not beyond
            and item.cancel_price is not None
            and room < counter_room(replace(item, cancel_price=None), given)
        ):
            raise AccountConflict(
                CANCEL_CORRECTED.format(
                    pb=money_fr(item.cancel_price), room=money_fr(room), given=money_fr(given)
                )
            )
        if not beyond:
            raise AccountConflict(
                OVER_COUNTER.format(
                    room=money_fr(room), highest=money_fr(item.highest),
                    kept=money_fr(item.keeps), given=money_fr(given),
                )
            )  # fmt: skip
        most = counter_room(item, given, beyond=True)
        if value > most:
            raise AccountConflict(
                OVER_RISES.format(
                    room=money_fr(most), rises=money_fr(item.rises), kept=money_fr(item.keeps),
                    given=money_fr(given),
                )
            )  # fmt: skip
        return True
    room = refundable_credit(
        acc.totals, acc.pending_refunds - waiting_besides + acc.pending_openings
    )
    if value <= room:
        return False
    if acc.totals.held_for_prices > 0:
        waits = []
        for line in acc.totals.to_correct:
            waiting = acc.sale(line.item_id)
            what = _tickets_text(waiting) if waiting else f"n° {line.item_id}"
            waits.append(f"{date_fr(line.day)} ({what})")
        raise AccountConflict(
            PRICE_WAITS.format(
                sales=" ; ".join(waits), held=money_fr(acc.totals.held_for_prices),
                room=money_fr(room),
            )
        )  # fmt: skip
    template = OVER_CREDIT_NOW if besides is not None else OVER_CREDIT
    raise AccountConflict(template.format(credit=money_fr(room)))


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
    beyond_limit: bool = False,
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """« Rembourser »: money given back to the client, from its credit, or (``sale_id``) for a
    counter sale. The accountant's waits for the manager; the manager's counts.
    ``beyond_limit``: the manager confirms going beyond the counter limit (up to the sale's
    price rises); ignored for anyone else."""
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
    beyond = _check_refund(db, agency_id, acc, value, sale_id, beyond=beyond_limit and not waits)
    at_counter = sale_id is not None
    row = ClientRefund(
        agency_id=agency_id, client_id=client.id, refunded_on=day, amount=value, method=method,
        reference=ref, reason=clean, sale_id=sale_id, at_counter=at_counter,
        needs_approval=waits, beyond_limit=beyond, created_by_user_id=actor.id,
        request_key=key, created_at=moment,
    )  # fmt: skip
    _insert(db, [row])
    _audit(
        db, audit.CLIENT_REFUND_ENTERED, actor, moment, ip, client_id=client.id,
        refund_id=row.id, amount=str(value), method=method, refunded_on=day.isoformat(),
        sale_id=sale_id, at_counter=at_counter, needs_approval=waits, beyond_limit=beyond,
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
    first. Approving a refund checks again everything that was checked when it was asked, on
    the account as it is now, never beyond the counter limit (the manager who wants to go
    beyond rejects it and enters it himself)."""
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
    if decision == DECISION_APPROVE and isinstance(item, ClientRefund):
        root = client_links.root_of(_client(db, agency_id, item.client_id))
        acc = _account(db, agency_id, _client(db, agency_id, root))
        # Its own amount waits too: what is left once the OTHER waiting refunds are counted.
        _check_refund(
            db, agency_id, acc, item.amount, item.sale_id,
            waiting_besides=ZERO if item.at_counter else item.amount, besides=item.id,
        )  # fmt: skip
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

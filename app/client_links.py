"""Which client a direct sale belongs to (phase G, slice G1): the automatic part.

**The rule (owner, 17 Dec 2026): a link is made automatically only when nothing contradicts it.
Otherwise the sale waits in « Ventes sans client », with a suggestion.** Links will carry debts
(G2), so a wrong person is worse than a sale left for the accountant.

**The link** is one ``sale_clients`` row per sale, beside the append-only sale versions. It holds
the version of the sale it was settled for and what the sale said then (name key, phone). « Work
to do » is an active sale whose row is missing or behind ``sales.current_version``: a creation,
an edit, a switch between direct and partner and a day move all bump the version, whoever made
them. The sales stored before phase G are the same case. Version 0 means « look again » (after a
person changed a client, ``retry_unsettled``).

**Matching** (``_match``), for a direct sale with the name CLT and the phone AP. A phone of the
agency (its details, its wallets) or of one of its users is no client's phone: it is ignored.

1. One client has the phone and the same name (its own, or that of a client merged into it):
   linked. The owner of the very pair always wins over a remembered one.
2. A live pair (name, phone) a person confirmed before (``client_aliases``): that client, and
   the link records the pair (``via_alias_id``, reason ``via_alias``).
3. A client has the phone, another name: ``same_phone``, suggested. A placeholder name:
   ``no_name``, suggested.
4. A placeholder (« CLIENT », « PASSAGER », « X »…) without a known phone: ``no_name``; never a
   new client.
5. One client has the name: linked only when neither the sale nor that client has a phone;
   otherwise ``same_name``, suggested. Several: ``ambiguous``. A client's former name (it was
   renamed by a person) only ever suggests it: ``same_name``.
6. Nobody: a new client, with the sale's name and phone. Except on a re-check
   (``retry_unsettled``) of a sale that did not change: that never creates a client, the sale
   keeps waiting with its suggestion.

**A remembered pair can be undone.** A pair is never edited, only retired (``withdraw_alias``):
when a person forgets it (« Oublier »), attaches it to another client (or to its true owner), or
removes or changes the phone of its client. The sales it linked by itself that nobody confirmed
then wait again (``recheck``), with a suggestion. Each change is in ``client_alias_events``.

The automatic matching never writes a name or a phone onto an existing client, with one
exception: a client created by one sale that nobody else uses, edited or confirmed follows a
correction of that sale (a typo); when the corrected sale goes to somebody else, the client left
empty loses its phone, so that phone identifies nobody wrongly (it keeps its name and code).

**A changed sale.** The same name and phone as when it was settled: nothing moves. Otherwise it is
matched again, except that a client chosen by a person is not replaced: the sale waits
(``changed``) with that client suggested. A switch to a partner sale clears any link. A void keeps
the link; readers only count active sales. Before any link moves, ``may_change_client`` is asked
(G2 refuses while a payment was explicitly put on the sale; G3 will once it is invoiced); so
before a client is corrected in place.
A sale that starts waiting keeps the client it had (``former_client_id``) until it is linked
again: its debt is never lost.

**History.** Every change of a link's status or client is one ``sale_client_events`` row: ids, a
reason code, the person or NULL for the matching, the time.

**Locks.** Everything that writes a client or a link first takes one advisory lock per agency
(``lock_clients``), so two sales of the same new client give one client and the codes have no
gaps. It is always the FIRST lock of its transaction, and no transaction that holds a report-day,
sale or partner lock ever asks for it (the sale's own transaction is over by then). A batch then
takes a KEY SHARE lock on its sales up front with SKIP LOCKED: a sale being edited is left for the
next batch, never waited for; ``lock_timeout`` bounds any other wait, and a timeout is a lost lock.

Logs carry ids and counts only.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Integer, and_, cast, func, literal, or_, select, update
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.phone import InvalidPhoneError, normalize_phone
from app.errors import is_lock_conflict
from app.models import (
    AG_DIRECT,
    ALIAS_FORMER_NAME,
    ALIAS_MOVED,
    ALIAS_PHONE_CHANGED,
    ALIAS_REMEMBERED,
    ALIAS_RENAMED,
    LINK_AMBIGUOUS,
    LINK_CHANGED,
    LINK_FAILED,
    LINK_LINKED,
    LINK_NO_NAME,
    LINK_NOT_DIRECT,
    LINK_RECHECK,
    LINK_SAME_NAME,
    LINK_SAME_PHONE,
    MAX_CLIENT_KEY,
    MAX_CLIENT_NAME,
    SALE_ACTIVE,
    AgencyDetails,
    Client,
    ClientAlias,
    ClientAliasEvent,
    ClientInvoice,
    ClientInvoiceSale,
    ClientPayment,
    ClientPaymentChoice,
    Sale,
    SaleClient,
    SaleClientEvent,
    SaleVersion,
    User,
)
from app.parsing.amadeus import clean_text
from app.sales_rules import DEFAULT_CLIENT
from app.tenancy import set_local_lock_timeout

log = logging.getLogger(__name__)

ADVISORY_NAMESPACE = 170021  # 170017 is the partner accounts' (migration 0017)
BATCH = 100  # sales settled in one transaction: the lock is held for a short time
SWEEP_BATCHES = 5  # batches per page view
LOCK_TIMEOUT = "2s"
LOCK_NOT_AVAILABLE = "55P03"  # lock_timeout expired
NEW = "new"  # ``_match``: nobody fits, a client is to be created

# Names that say nobody (decision 25 and its usual variants), compared without punctuation.
PLACEHOLDERS = frozenset(
    {
        DEFAULT_CLIENT.casefold(), "client direct", "clients", "cliente", "direct", "passager",
        "passagere", "passagère", "passagers", "inconnu", "inconnue", "anonyme", "sans nom",
        "nn", "na", "n a", "xx", "xxx", "divers", "comptoir",
    }
)  # fmt: skip
_NOT_WORD = re.compile(r"[\W_]+")
_PHONE_SPLIT = re.compile(r"[/,;]")

# Reasons of a link change (``models.LINK_REASONS``).
FIRST, SALE_CHANGED, RETRY, ATTACHED, ATTACHED_NEW, ERROR = (
    "first", "sale_changed", "retry", "attached", "attached_new", "error",
)  # fmt: skip
VIA_ALIAS, PAIR_WITHDRAWN, DETACHED = "via_alias", "pair_withdrawn", "detached"
# The waiting statuses a person's correction makes the matching look at again.
RETRIED = (LINK_SAME_PHONE, LINK_SAME_NAME, LINK_AMBIGUOUS)


class LinkFrozen(Exception):
    """The client of this sale may no longer change (``may_change_client``)."""


def _live_choices(agency_id: int, sale_id: int) -> Any:
    return (
        select(ClientPayment.number)
        .join(
            ClientPaymentChoice,
            and_(
                ClientPaymentChoice.agency_id == ClientPayment.agency_id,
                ClientPaymentChoice.payment_id == ClientPayment.id,
            ),
        )
        .where(
            ClientPaymentChoice.agency_id == agency_id,
            ClientPaymentChoice.sale_id == sale_id,
            ClientPaymentChoice.withdrawn_at.is_(None),
        )
    )


def _live_invoices(agency_id: int, sale_id: int) -> Any:
    return (
        select(ClientInvoice.number)
        .join(
            ClientInvoiceSale,
            and_(
                ClientInvoiceSale.agency_id == ClientInvoice.agency_id,
                ClientInvoiceSale.invoice_id == ClientInvoice.id,
            ),
        )
        .where(
            ClientInvoiceSale.agency_id == agency_id,
            ClientInvoiceSale.sale_id == sale_id,
            ClientInvoiceSale.released_at.is_(None),
        )
    )


def may_change_client(db: Session, agency_id: int, sale_id: int) -> bool:
    """Whether the client of a sale may still change. Every path that moves a link asks it.

    G2: no while a payment was explicitly put on the sale (a live ``client_payment_choices``
    row): the accountant chose that this client's money pays this sale, so the sale stays with
    the client until that choice is withdrawn (« Retirer ce choix » on the client's account).
    G3: no while the sale is on a live invoice (a ``client_invoice_sales`` row not released):
    the client received a document naming it; it is released when the invoice's credit note
    counts. Anything else may move, and the balances follow (they are computed, never stored).
    Two index-backed lookups."""
    if db.scalar(_live_choices(agency_id, sale_id).limit(1)) is not None:
        return False
    return db.scalar(_live_invoices(agency_id, sale_id).limit(1)) is None


def recheck_released(db: Session, agency_id: int, sale_ids: Collection[int]) -> int:
    """After a tick was withdrawn (or its payment cancelled), under ``lock_clients``: a sale
    that nothing freezes any more and that changed while it was frozen (another name or phone,
    or no longer direct) is put back to « look again » (version 0), so the next sweep matches it
    by the usual rules. While it was frozen ``_settle`` only moved its version forward and kept
    what the link was settled for, so the difference is still there to see. Returns how many."""
    ids = sorted(set(sale_ids))
    if not ids:
        return 0
    rows = db.execute(
        select(SaleClient, SaleVersion)
        .join(Sale, and_(Sale.agency_id == SaleClient.agency_id, Sale.id == SaleClient.sale_id))
        .join(
            SaleVersion,
            and_(
                SaleVersion.agency_id == Sale.agency_id,
                SaleVersion.sale_id == Sale.id,
                SaleVersion.version_no == Sale.current_version,
            ),
        )
        .where(
            SaleClient.agency_id == agency_id,
            SaleClient.sale_id.in_(ids),
            SaleClient.client_id.is_not(None),
            SaleClient.sale_version == Sale.current_version,
            Sale.status == SALE_ACTIVE,
        )
        .execution_options(populate_existing=True)
    ).all()
    again = 0
    for link, version in rows:
        if not may_change_client(db, agency_id, link.sale_id):
            continue  # another payment still holds it
        if version.ag_kind == AG_DIRECT and settled_for(link, version.clt, version.ap):
            continue  # nothing changed: nothing to decide
        link.sale_version = 0
        again += 1
    db.flush()
    return again


def client_of_sale(db: Session, agency_id: int, sale_id: int) -> int | None:
    """The client a sale belongs to: the linked one, else the one it had before it started
    waiting (``former_client_id``), else None. A read only (no lock, no matching)."""
    link = db.scalars(
        select(SaleClient).where(SaleClient.agency_id == agency_id, SaleClient.sale_id == sale_id)
    ).first()
    if link is None:
        return None
    return link.client_id if link.client_id is not None else link.former_client_id


def frozen_by(db: Session, agency_id: int, sale_id: int) -> list[str]:
    """The numbers of the payments explicitly put on this sale (why it keeps its client)."""
    return list(db.scalars(_live_choices(agency_id, sale_id).order_by(ClientPayment.seq)))


def invoiced_by(db: Session, agency_id: int, sale_id: int) -> list[str]:
    """The number of the live invoice holding this sale, if any (why it keeps its client)."""
    return list(db.scalars(_live_invoices(agency_id, sale_id)))


def lock_clients(db: Session, agency_id: int, *, wait: bool = True) -> bool:
    """Postgres: the transaction's exclusive advisory lock on the agency's clients, then a short
    ``lock_timeout`` for the rest of the transaction. True once it is held; with ``wait=False``,
    False at once when somebody else holds it. SQLite: nothing (one writer at a time)."""
    if db.get_bind().dialect.name != "postgresql":
        return True
    key = (cast(literal(ADVISORY_NAMESPACE), Integer), cast(literal(agency_id), Integer))
    if wait:
        db.execute(select(func.pg_advisory_xact_lock(*key)))
    elif not db.scalar(select(func.pg_try_advisory_xact_lock(*key))):
        return False
    set_local_lock_timeout(db, LOCK_TIMEOUT)
    return True


def lost_lock(exc: BaseException) -> bool:
    """A deadlock, a serialization refusal or an expired ``lock_timeout``."""
    if is_lock_conflict(exc):
        return True
    original = getattr(exc, "orig", None)
    code = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return isinstance(exc, DBAPIError) and code == LOCK_NOT_AVAILABLE


# --- names and phones -------------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    """What a sale (or a form) says about a client. ``phone`` is the one that may identify a
    client (None for the agency's own numbers); ``typed_phone`` is the sale's, as typed."""

    name: str
    key: str
    phone: str | None
    typed_phone: str | None = None

    @property
    def placeholder(self) -> bool:
        return is_placeholder(self.key)


def is_placeholder(key: str) -> bool:
    """« CLIENT », « PASSAGER », « X », a single letter, no letter at all: not a name."""
    bare = " ".join(_NOT_WORD.sub(" ", key).split())
    letters = [ch for ch in bare if ch.isalpha()]
    return bare in PLACEHOLDERS or len(bare.replace(" ", "")) <= 1 or not letters


def identity(name: str | None, phone: str | None, reserved: Collection[str] = ()) -> Identity:
    clean = " ".join(unicodedata.normalize("NFC", clean_text(name or "")).split())
    clean = clean[:MAX_CLIENT_NAME].strip() or DEFAULT_CLIENT
    usable = None if phone is None or phone in reserved else phone
    return Identity(clean, name_key(clean), usable, phone)


def settled_for(link: SaleClient, name: str | None, phone: str | None) -> bool:
    """Whether a sale saying ``name`` and ``phone`` (its version's) says what its link was
    settled for. A frozen link keeps what it was settled for while the sale moves on
    (``_settle``): False then means another client was typed on the sale since (« client
    changé sur la vente », ``recheck_released``). The agency's own numbers do not matter here:
    the link keeps the phone as typed."""
    who = identity(name, phone)
    return (link.name_key, link.phone) == (who.key, who.typed_phone)


def name_key(text: str) -> str:
    key = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    return key[:MAX_CLIENT_KEY]


def reserved_phones(db: Session, agency_id: int) -> frozenset[str]:
    """The agency's own numbers: its users' and those of its details (phones and wallets)."""
    found = set(db.scalars(select(User.phone).where(User.agency_id == agency_id)))
    details = db.scalars(select(AgencyDetails).where(AgencyDetails.agency_id == agency_id)).first()
    if details is not None:
        texts = (details.phones, details.bankily, details.masrvi, details.sedad)
        for part in (p for t in texts if t for p in _PHONE_SPLIT.split(t)):
            try:
                found.add(normalize_phone(re.sub(r"[()]", "", part)))
            except InvalidPhoneError:
                continue
    return frozenset(p for p in found if p)


# --- finding clients --------------------------------------------------------------------------


def root_id(member: Any = Client) -> Any:
    """SQL: the active client a client row stands for (itself, or the one it was merged into)."""
    return func.coalesce(member.merged_into_id, member.id)


def in_group(client_id: int) -> Any:
    """SQL condition on ``Client``: the client itself or one merged into it."""
    return or_(Client.id == client_id, Client.merged_into_id == client_id)


def _roots(db: Session, agency_id: int, wanted: Any) -> list[Client]:
    """The active clients behind the client rows matching ``wanted``. At most three: callers
    only tell none, one and several apart."""
    found = list(
        db.scalars(
            select(root_id())
            .where(Client.agency_id == agency_id, wanted)
            .distinct()
            .order_by(root_id())
            .limit(3)
        )
    )
    if not found:
        return []
    return list(
        db.scalars(
            select(Client)
            .where(Client.agency_id == agency_id, Client.id.in_(found))
            .order_by(Client.id)
            .execution_options(populate_existing=True)
        )
    )


def clients_with_phone(db: Session, agency_id: int, phone: str) -> list[Client]:
    return _roots(db, agency_id, Client.phone == phone)


def clients_named(db: Session, agency_id: int, key: str) -> list[Client]:
    return _roots(db, agency_id, Client.name_key == key)


def has_phone(db: Session, client: Client) -> bool:
    """The client, or one merged into it, has a phone."""
    found = db.scalars(
        select(Client.id)
        .where(Client.agency_id == client.agency_id, in_group(client.id), Client.phone.is_not(None))
        .limit(1)
    ).first()
    return found is not None


def group_phones(db: Session, client: Client) -> set[str]:
    """The phones of the client and of the clients merged into it."""
    found = db.scalars(
        select(Client.phone).where(
            Client.agency_id == client.agency_id, in_group(client.id), Client.phone.is_not(None)
        )
    )
    return {phone for phone in found if phone is not None}


def group_has_name(db: Session, client: Client, key: str) -> bool:
    """The client, or one merged into it, has this name."""
    found = db.scalars(
        select(Client.id)
        .where(Client.agency_id == client.agency_id, in_group(client.id), Client.name_key == key)
        .limit(1)
    ).first()
    return found is not None


def live(alias: Any = ClientAlias) -> Any:
    """SQL condition: a remembered name that was not retired."""
    return alias.retired_at.is_(None)


def live_pair(db: Session, agency_id: int, key: str, phone: str) -> ClientAlias | None:
    """The live remembered pair (name, phone), if any (at most one: a unique index)."""
    return db.scalars(
        select(ClientAlias)
        .where(
            ClientAlias.agency_id == agency_id,
            ClientAlias.name_key == key,
            ClientAlias.phone == phone,
            live(),
        )
        .execution_options(populate_existing=True)
    ).first()


def alias_client(
    db: Session, agency_id: int, key: str, phone: str
) -> tuple[Client, ClientAlias] | None:
    """The active client a person confirmed this pair for, and the pair."""
    alias = live_pair(db, agency_id, key, phone)
    if alias is None:
        return None
    member = db.get(Client, alias.client_id, populate_existing=True)
    if member is None or member.agency_id != agency_id:
        return None
    client = db.get(Client, member.merged_into_id or member.id, populate_existing=True)
    return None if client is None else (client, alias)


def clients_formerly_named(db: Session, agency_id: int, key: str) -> list[Client]:
    """The active clients that a person renamed from this name (live former names)."""
    owners = select(ClientAlias.client_id).where(
        ClientAlias.agency_id == agency_id,
        ClientAlias.name_key == key,
        ClientAlias.phone.is_(None),
        live(),
    )
    return _roots(db, agency_id, Client.id.in_(owners))


@dataclass(frozen=True)
class Decision:
    status: str  # a ``LINK_*`` or ``NEW``
    client: Client | None = None  # the client linked
    suggestion: Client | None = None  # the client suggested while it waits
    via_alias: ClientAlias | None = None  # the remembered pair the link comes from


def match(db: Session, agency_id: int, who: Identity, *, ignore: Client | None = None) -> Decision:
    """What the rule says for a sale saying ``who`` (see the module's docstring)."""

    def others(found: list[Client]) -> list[Client]:
        return [c for c in found if ignore is None or c.id != ignore.id]

    by_phone = [] if who.phone is None else others(clients_with_phone(db, agency_id, who.phone))
    if who.phone is not None and not who.placeholder:
        if len(by_phone) == 1 and group_has_name(db, by_phone[0], who.key):
            return Decision(LINK_LINKED, by_phone[0])  # the owner of the very pair wins
        confirmed = alias_client(db, agency_id, who.key, who.phone)
        if confirmed is not None and (ignore is None or confirmed[0].id != ignore.id):
            return Decision(LINK_LINKED, confirmed[0], via_alias=confirmed[1])
    if who.phone is not None:
        if len(by_phone) > 1:
            return Decision(LINK_AMBIGUOUS)
        if by_phone:
            owner = by_phone[0]
            if who.placeholder:
                return Decision(LINK_NO_NAME, suggestion=owner)
            return Decision(LINK_SAME_PHONE, suggestion=owner)
    if who.placeholder:
        return Decision(LINK_NO_NAME)
    named = others(clients_named(db, agency_id, who.key))
    if not named:  # a former name only ever suggests its client
        former = others(clients_formerly_named(db, agency_id, who.key))
        if len(former) > 1:
            return Decision(LINK_AMBIGUOUS)
        return Decision(LINK_SAME_NAME, suggestion=former[0]) if former else Decision(NEW)
    if len(named) > 1:
        return Decision(LINK_AMBIGUOUS)
    if who.phone is None and not has_phone(db, named[0]):
        return Decision(LINK_LINKED, named[0])
    return Decision(LINK_SAME_NAME, suggestion=named[0])


# --- writing ----------------------------------------------------------------------------------


def new_client(
    db: Session,
    agency_id: int,
    who: Identity,
    now: datetime,
    *,
    by_user_id: int | None = None,
    request_key: str | None = None,
) -> Client:
    """A new client with the next code of the agency. Under ``lock_clients``: the number is read
    and used in the same transaction, so a rollback leaves no gap."""
    last = db.scalar(select(func.max(Client.seq)).where(Client.agency_id == agency_id)) or 0
    client = Client(
        agency_id=agency_id,
        seq=last + 1,
        code=f"CU{now:%y%m}-{last + 1:04d}",
        name=who.name,
        name_key=who.key,
        phone=who.phone,
        edited_by_user_id=by_user_id,
        request_key=request_key,
        created_at=now,
        updated_at=now,
    )
    db.add(client)
    db.flush()
    return client


def _alias_event(
    db: Session, alias: ClientAlias, action: str, by_user_id: int, now: datetime
) -> None:
    db.add(
        ClientAliasEvent(
            agency_id=alias.agency_id, alias_id=alias.id, client_id=alias.client_id,
            action=action, by_user_id=by_user_id, created_at=now,
        )
    )  # fmt: skip


def _new_alias(
    db: Session,
    client: Client,
    name: str,
    key: str,
    phone: str | None,
    action: str,
    by_user_id: int,
    now: datetime,
) -> ClientAlias:
    alias = ClientAlias(
        agency_id=client.agency_id, client_id=client.id, name=name, name_key=key, phone=phone,
        confirmed_by_user_id=by_user_id, created_at=now,
    )  # fmt: skip
    db.add(alias)
    db.flush()
    _alias_event(db, alias, action, by_user_id, now)
    return alias


def remember_pair(
    db: Session,
    client: Client,
    who: Identity,
    by_user_id: int,
    now: datetime,
    *,
    keep: bool = True,
) -> bool:
    """A person confirmed that a sale saying ``who`` is ``client``'s. A live pair (name, phone)
    remembered for somebody else is withdrawn (``ALIAS_MOVED``): the sales it linked by itself
    wait again, suggesting ``client``. With ``keep``, the pair is then remembered for ``client``,
    so the same name and phone go to it by themselves next time, unless it is simply the client's
    own name and phone. Only for a real name with a phone that may identify somebody. True when
    something was written."""
    if who.phone is None or who.placeholder:
        return False
    current = live_pair(db, client.agency_id, who.key, who.phone)
    if current is not None:
        member = db.get(Client, current.client_id)
        if member is not None and (member.merged_into_id or member.id) == client.id:
            return False  # already this client's
        withdraw_alias(db, current, ALIAS_MOVED, by_user_id, now, moved_to=client)
    owned = who.phone == client.phone and group_has_name(db, client, who.key)
    if keep and not owned:
        _new_alias(db, client, who.name, who.key, who.phone, ALIAS_REMEMBERED, by_user_id, now)
        return True
    return current is not None


def withdraw_alias(
    db: Session,
    alias: ClientAlias,
    action: str,
    by_user_id: int,
    now: datetime,
    *,
    moved_to: Client | None = None,
) -> int:
    """Retire a remembered name (once; a trigger refuses anything else) and put back to waiting
    the sales the matching linked through it that nobody confirmed, each with a suggestion: the
    client the pair moved to, else what the matching says now, else the client it was on. A sale
    whose client may no longer change (``may_change_client``) stays. Returns how many wait."""
    alias.retired_at, alias.retired_by_user_id = now, by_user_id
    db.flush()
    _alias_event(db, alias, action, by_user_id, now)
    links = db.scalars(
        select(SaleClient)
        .where(
            SaleClient.agency_id == alias.agency_id,
            SaleClient.via_alias_id == alias.id,
            SaleClient.status == LINK_LINKED,
            SaleClient.chosen_by_user_id.is_(None),
        )
        .order_by(SaleClient.sale_id)
        .execution_options(populate_existing=True)
    ).all()
    reserved = reserved_phones(db, alias.agency_id) if links else frozenset()
    undone = 0
    for link in links:
        if not may_change_client(db, link.agency_id, link.sale_id):
            continue
        suggestion = moved_to
        if suggestion is None and link.name_key:
            phone = None if link.phone is None or link.phone in reserved else link.phone
            decided = match(db, link.agency_id, Identity(link.name_key, link.name_key, phone))
            suggestion = decided.client or decided.suggestion
        if suggestion is None and link.client_id is not None:
            former = db.get(Client, link.client_id)
            suggestion = None if former is None else db.get(Client, root_of(former))
        put_link(
            db, link.agency_id, link.sale_id, link.sale_version,
            Decision(LINK_RECHECK, suggestion=suggestion), now,
            reason=PAIR_WITHDRAWN, by_user=by_user_id,
        )  # fmt: skip
        undone += 1
    return undone


def root_of(client: Client) -> int:
    return client.merged_into_id or client.id


def group_aliases(db: Session, client: Client) -> list[ClientAlias]:
    """The live remembered names of a client and of those merged into it, oldest first."""
    members = select(Client.id).where(Client.agency_id == client.agency_id, in_group(client.id))
    return list(
        db.scalars(
            select(ClientAlias)
            .where(
                ClientAlias.agency_id == client.agency_id,
                ClientAlias.client_id.in_(members),
                live(),
            )
            .order_by(ClientAlias.created_at, ClientAlias.id)
            .execution_options(populate_existing=True)
        )
    )


def phone_changed(
    db: Session, client: Client, old: str | None, by_user_id: int, now: datetime
) -> int:
    """A person removed or changed the phone ``old`` of ``client``: the pairs remembered for it
    (or a client merged into it) with that phone are withdrawn. Returns how many sales wait."""
    if old is None:
        return 0
    return sum(
        withdraw_alias(db, alias, ALIAS_PHONE_CHANGED, by_user_id, now)
        for alias in group_aliases(db, client)
        if alias.phone == old
    )


def renamed(
    db: Session, client: Client, old_name: str, old_key: str, by_user_id: int, now: datetime
) -> None:
    """A person renamed ``client`` (already done): its former name is remembered, as a
    suggestion only, unless it is no name; a former name equal to the new one is retired."""
    for alias in group_aliases(db, client):
        if alias.phone is None and alias.name_key == client.name_key:
            withdraw_alias(db, alias, ALIAS_RENAMED, by_user_id, now)
    if is_placeholder(old_key) or old_key == client.name_key:
        return
    if any(a.phone is None and a.name_key == old_key for a in group_aliases(db, client)):
        return
    _new_alias(db, client, old_name, old_key, None, ALIAS_FORMER_NAME, by_user_id, now)


def claim_pairs(db: Session, client: Client, by_user_id: int, now: datetime) -> int:
    """``client`` (active) now has, in its group, a phone and a name: it owns that very pair, and
    the owner always wins. A live pair (that name, that phone) remembered for another client is
    withdrawn (``ALIAS_MOVED``), and the sales it linked by itself wait again, suggesting
    ``client``. Called after a person changed a client's name or phone, or merged. Returns how
    many sales wait."""
    group = list(
        db.execute(
            select(Client.name_key, Client.phone).where(
                Client.agency_id == client.agency_id, in_group(client.id)
            )
        )
    )
    phones = {p for _, p in group if p is not None}
    keys = {k for k, _ in group}
    if not phones:
        return 0
    found = db.scalars(
        select(ClientAlias)
        .where(
            ClientAlias.agency_id == client.agency_id,
            ClientAlias.phone.in_(phones),
            ClientAlias.name_key.in_(keys),
            live(),
        )
        .order_by(ClientAlias.id)
        .execution_options(populate_existing=True)
    ).all()
    undone = 0
    for alias in found:
        member = db.get(Client, alias.client_id)
        if member is None or root_of(member) == client.id:
            continue
        if [c.id for c in clients_with_phone(db, client.agency_id, alias.phone or "")] != [
            client.id
        ]:
            continue  # the phone is not this client's alone: no owner to speak of
        undone += withdraw_alias(db, alias, ALIAS_MOVED, by_user_id, now, moved_to=client)
    return undone


def retry_unsettled(db: Session, agency_id: int, client_ids: Collection[int]) -> None:
    """After a person created, changed, confirmed or merged the clients ``client_ids``: the sales
    that waited because of them are looked at again by the next sweep, under the same rule (so
    nothing doubtful is linked): those suggested one of them, or saying one of their names or
    phones, and those that failed. A sale whose person's choice
    was undone by a change (``changed``), and one without a name, still wait for a person."""
    ids = list(client_ids)
    group = select(Client.id).where(
        Client.agency_id == agency_id, or_(Client.id.in_(ids), Client.merged_into_id.in_(ids))
    )
    names = select(Client.name_key).where(Client.agency_id == agency_id, Client.id.in_(group))
    phones = select(Client.phone).where(
        Client.agency_id == agency_id, Client.id.in_(group), Client.phone.is_not(None)
    )
    db.execute(
        update(SaleClient)
        .where(
            SaleClient.agency_id == agency_id,
            or_(
                and_(
                    SaleClient.status.in_(RETRIED),
                    or_(
                        SaleClient.suggested_client_id.in_(group),
                        SaleClient.name_key.in_(names),
                        SaleClient.phone.in_(phones),
                    ),
                ),
                SaleClient.status == LINK_FAILED,
            ),
        )
        .values(sale_version=0)
        .execution_options(synchronize_session=False)
    )


def put_link(
    db: Session,
    agency_id: int,
    sale_id: int,
    version_no: int,
    decision: Decision,
    now: datetime,
    *,
    reason: str,
    who: Identity | None = None,
    by_user: int | None = None,
) -> SaleClient:
    """Write the link of a sale and, when its status or client changed, one history row.
    ``by_user`` is the person (their choice is kept), None for the matching.

    The client a sale had is never lost while it waits: ``former_client_id`` takes the client a
    linked sale leaves, and stays through any number of waiting statuses until it is linked
    again."""
    link = db.get(SaleClient, (agency_id, sale_id), populate_existing=True)
    client_id = None if decision.client is None else decision.client.id
    before = None if link is None else (link.status, link.client_id)
    moves = link is not None and link.client_id is not None and link.client_id != client_id
    if moves and not may_change_client(db, agency_id, sale_id):
        raise LinkFrozen
    if link is None:
        link = SaleClient(agency_id=agency_id, sale_id=sale_id)
        db.add(link)
    elif client_id is None and link.client_id is not None:
        link.former_client_id = link.client_id
    if client_id is not None:
        link.former_client_id = None
    automatic = by_user is None and client_id is not None and decision.via_alias is not None
    if automatic and reason in (FIRST, SALE_CHANGED, RETRY):
        reason = VIA_ALIAS
    link.status = decision.status
    link.client_id = client_id
    link.suggested_client_id = None if decision.suggestion is None else decision.suggestion.id
    link.sale_version = version_no
    link.chosen_by_user_id = by_user if client_id is not None else None
    link.via_alias_id = decision.via_alias.id if automatic and decision.via_alias else None
    if who is not None:
        link.name_key, link.phone = who.key, who.typed_phone
    link.updated_at = now
    if before != (link.status, client_id):
        db.add(
            SaleClientEvent(
                agency_id=agency_id, sale_id=sale_id, sale_version=version_no,
                status=link.status, client_id=client_id,
                from_client_id=None if before is None else before[1],
                reason=reason, by_user_id=by_user, created_at=now,
            )
        )  # fmt: skip
    db.flush()
    return link


def _alone(db: Session, link: SaleClient) -> Client | None:
    """The client of ``link`` when nothing but this sale made it what it is: created by the
    matching, never edited by a person, no merge, no confirmed pair, no other sale."""
    client = db.get(Client, link.client_id, populate_existing=True)
    if client is None or client.edited_by_user_id is not None or client.merged_into_id is not None:
        return None
    checks = (
        select(SaleClient.sale_id).where(
            SaleClient.agency_id == link.agency_id,
            or_(SaleClient.client_id == client.id, SaleClient.suggested_client_id == client.id),
            SaleClient.sale_id != link.sale_id,
        ),
        select(Client.id).where(
            Client.agency_id == link.agency_id, Client.merged_into_id == client.id
        ),
        select(ClientAlias.id).where(
            ClientAlias.agency_id == link.agency_id, ClientAlias.client_id == client.id
        ),
    )
    if any(db.scalar(q.limit(1)) is not None for q in checks):
        return None
    return client


def _settle(
    db: Session,
    agency_id: int,
    version: SaleVersion,
    link: SaleClient | None,
    reserved: frozenset[str],
    now: datetime,
) -> None:
    """Bring one sale's link up to ``version`` (its current one)."""
    who = identity(version.clt, version.ap, reserved)
    reason = FIRST if link is None else (RETRY if link.sale_version == 0 else SALE_CHANGED)

    def put(decision: Decision) -> None:
        put_link(
            db,
            agency_id,
            version.sale_id,
            version.version_no,
            decision,
            now,
            reason=reason,
            who=who,
        )

    if (
        link is not None
        and link.client_id is not None
        and not may_change_client(db, agency_id, version.sale_id)
    ):
        # Frozen: only the version moves; what the link was settled for (name, phone) stays,
        # so ``recheck_released`` sees the change once nothing freezes the sale any more.
        link.sale_version = version.version_no
        db.flush()
        return
    if version.ag_kind != AG_DIRECT:
        put(Decision(LINK_NOT_DIRECT))
        return
    same = link is not None and link.name_key == who.key and link.phone == who.typed_phone
    settled = link is not None and link.status != LINK_NOT_DIRECT and link.sale_version != 0
    if (
        settled
        and link is not None
        and (link.status == LINK_CHANGED or (same and link.status != LINK_FAILED))
    ):
        link.sale_version = version.version_no  # nothing new to decide
        db.flush()
        return
    own: Client | None = None
    if link is not None and link.client_id is not None:
        if link.chosen_by_user_id is not None:  # a person's choice is never replaced
            former = db.get(Client, link.client_id)
            kept = None if former is None else db.get(Client, root_of(former))
            put(Decision(LINK_CHANGED, suggestion=kept))
            return
        # Correcting the client in place changes who the sale belongs to: asked like a move.
        if may_change_client(db, agency_id, version.sale_id):
            own = _alone(db, link)
    decision = match(db, agency_id, who, ignore=own)
    rechecked = link is not None and link.sale_version == 0 and same and link.status in RETRIED
    if decision.status == NEW and rechecked and link is not None:
        # A re-check never creates a client: the sale keeps waiting with its suggestion.
        link.sale_version = version.version_no
        db.flush()
        return
    if decision.status == NEW:
        if own is None:
            client = new_client(db, agency_id, who, now)
        else:  # the sale was corrected: its own client follows
            own.name, own.name_key, own.phone, own.updated_at = who.name, who.key, who.phone, now
            client = own
        decision = Decision(LINK_LINKED, client)
    elif own is not None and own.phone is not None:
        own.phone, own.updated_at = None, now  # left empty: its phone identifies nobody now
    db.flush()
    put(decision)


# --- the work to do ---------------------------------------------------------------------------


def _pending(agency_id: int) -> tuple[Any, Any]:
    """The outer join and the condition of « not settled for its current version »."""
    on = and_(SaleClient.agency_id == Sale.agency_id, SaleClient.sale_id == Sale.id)
    condition = and_(
        Sale.agency_id == agency_id,
        Sale.status == SALE_ACTIVE,
        or_(SaleClient.sale_id.is_(None), SaleClient.sale_version != Sale.current_version),
    )
    return on, condition


def pending_count(db: Session, agency_id: int) -> int:
    on, condition = _pending(agency_id)
    query = select(func.count()).select_from(Sale).outerjoin(SaleClient, on).where(condition)
    return int(db.scalar(query) or 0)


def sync_sales(
    db: Session,
    agency_id: int,
    now: datetime,
    *,
    sale_ids: Collection[int] | None = None,
    limit: int = BATCH,
    wait: bool = True,
) -> int:
    """Settle up to ``limit`` sales (only ``sale_ids`` when given); returns how many were looked
    at. The caller commits. 0 when there is nothing to do, or when the lock is taken and ``wait``
    is False. A sale being changed right now is skipped (the next batch takes it). One sale that
    cannot be settled is marked ``failed`` (the accountant sees it) and does not hold back the
    others; a lost lock or a lost connection is raised."""
    if not lock_clients(db, agency_id, wait=wait):
        return 0
    on, condition = _pending(agency_id)
    heads = (
        select(Sale.id).outerjoin(SaleClient, on).where(condition).order_by(Sale.id).limit(limit)
    )
    if sale_ids is not None:
        heads = heads.where(Sale.id.in_(list(sale_ids)))
    if db.get_bind().dialect.name == "postgresql":
        heads = heads.with_for_update(of=Sale, key_share=True, skip_locked=True)
    chosen = list(db.scalars(heads))
    if not chosen:
        return 0
    reserved = reserved_phones(db, agency_id)
    rows = db.execute(
        select(SaleVersion, SaleClient)
        .select_from(Sale)
        .join(
            SaleVersion,
            and_(
                SaleVersion.agency_id == Sale.agency_id,
                SaleVersion.sale_id == Sale.id,
                SaleVersion.version_no == Sale.current_version,
            ),
        )
        .outerjoin(SaleClient, on)
        .where(Sale.agency_id == agency_id, Sale.id.in_(chosen))
        .order_by(Sale.id)
        .execution_options(populate_existing=True)
    )
    todo = [(v, link, v.sale_id, v.version_no) for v, link in rows]
    for version, link, sale_id, version_no in todo:
        try:
            with db.begin_nested():
                _settle(db, agency_id, version, link, reserved, now)
        except Exception as exc:  # one sale never stops the others, whatever it raised
            lost = isinstance(exc, DBAPIError) and exc.connection_invalidated
            if lost or lost_lock(exc):
                raise
            log.warning(
                "the client of a sale could not be settled",
                extra={"agency_id": agency_id, "sale_id": sale_id, "error": type(exc).__name__},
            )
            _mark_failed(db, agency_id, sale_id, version_no, now)
    return len(todo)


def _mark_failed(db: Session, agency_id: int, sale_id: int, version_no: int, now: datetime) -> None:
    try:
        with db.begin_nested():
            put_link(db, agency_id, sale_id, version_no, Decision(LINK_FAILED), now, reason=ERROR)
    except LinkFrozen:
        return
    except SQLAlchemyError as exc:
        if lost_lock(exc):
            raise
        log.warning(
            "a failed sale could not be marked", extra={"agency_id": agency_id, "sale_id": sale_id}
        )


def link_after_save(db: Session, agency_id: int, sale_id: int, now: datetime) -> None:
    """Find the client of a sale that was just saved AND COMMITTED. Never raises and never
    waits: the sale is stored whatever happens here, and the next sweep settles what this could
    not."""
    try:
        sync_sales(db, agency_id, now, sale_ids=(sale_id,), wait=False)
        db.commit()
    except Exception as exc:
        _gave_up(db, agency_id, exc)


def sweep(db: Session, agency_id: int, now: datetime) -> int:
    """Settle the waiting sales, a few batches at most, each committed; returns how many are
    still waiting. Safe to repeat and to run from two pages at once (the second one leaves the
    work to the first). Never raises: the count says what is left."""
    try:
        for _ in range(SWEEP_BATCHES):
            done = sync_sales(db, agency_id, now, limit=BATCH, wait=False)
            db.commit()
            if done < BATCH:
                break
    except Exception as exc:
        _gave_up(db, agency_id, exc)
    try:
        return pending_count(db, agency_id)
    except SQLAlchemyError as exc:
        _gave_up(db, agency_id, exc)
        return 0


def _gave_up(db: Session, agency_id: int, exc: Exception) -> None:
    """Roll back and log the kind of error only (an error's text can quote a name)."""
    log.warning(
        "client matching stopped", extra={"agency_id": agency_id, "error": type(exc).__name__}
    )
    try:
        db.rollback()
    except SQLAlchemyError:  # the connection is gone: the session takes another one
        db.invalidate()

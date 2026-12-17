"""Which client a direct sale belongs to (phase G, slice G1): the automatic part.

**The link** is one ``sale_clients`` row per sale, beside the append-only sale versions. It holds
the version of the sale it was settled for, so « work to do » is simply an active sale whose row is
missing or behind ``sales.current_version``. Nothing has to be told about a change: a creation, an
edit, a switch between direct and partner and a day move all bump the version, whoever made them
(the form, an approval, the comparison, a server still running the previous release). The sales
stored before phase G are the same case.

``sync_sales`` settles a batch of them, oldest first. It runs:

* right after a sale saved from the form has been COMMITTED (``link_after_save``, for that one
  sale). It never raises and never waits for another matching: whatever goes wrong, the sale is
  stored and the next sweep picks it up;
* when a manager or the accountant opens a « Clients » page (``sweep``: a few batches, each
  committed on its own). Anything that reads clients' accounts must sweep first.

**Matching** (``_match``), for a direct sale with the name CLT and the phone AP:

1. by phone: the client that has it;
2. else by exact normalised name (NFKC; case and runs of spaces ignored). One client, and no
   conflicting phone: that one (it takes the sale's phone when it has none). Several clients, or a
   client with another phone: ``ambiguous``, left to the accountant;
3. else a new client.

« CLIENT » (decision 25) is not a name: without a phone the sale is ``no_name``; with one, only
the phone counts. A client merged into another is still found by its own name and phone, and
leads to the client kept.

**A changed sale.** Same name and phone as when it was settled (a price, a day): nothing moves,
even if the client was renamed since. Another name or phone: matched again; when its client was
made by this very sale and nobody else uses or edited it, that client is corrected in place
rather than left behind empty. A client chosen by a person stays, unless the sale became a partner
sale. A void keeps the link; readers only count active sales.

**Locks.** Everything that writes a client or a link first takes one advisory lock per agency
(``lock_clients``), so two sales of the same new client give one client and the codes have no
gaps. It is always the FIRST lock of its transaction, and no transaction that holds a report-day,
sale or partner lock ever asks for it (the sale's own transaction is over by then). Its holder
may wait for a sale row (the foreign key) but nobody waits the other way round: no cycle.

Logs carry ids and counts only.
"""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Integer, and_, cast, func, literal, or_, select, update
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.errors import is_lock_conflict
from app.models import (
    AG_DIRECT,
    LINK_AMBIGUOUS,
    LINK_FAILED,
    LINK_LINKED,
    LINK_NO_NAME,
    LINK_NOT_DIRECT,
    MAX_CLIENT_KEY,
    MAX_CLIENT_NAME,
    SALE_ACTIVE,
    Client,
    Sale,
    SaleClient,
    SaleVersion,
)
from app.parsing.amadeus import clean_text
from app.sales_rules import DEFAULT_CLIENT

log = logging.getLogger(__name__)

ADVISORY_NAMESPACE = 170021  # 170017 is the partner accounts' (migration 0017)
BATCH = 100  # sales settled in one transaction: the lock is held for a short time
SWEEP_BATCHES = 5  # batches per page view
PLACEHOLDER_KEY = DEFAULT_CLIENT.casefold()
NEW = "new"  # ``_match``: nobody fits, a client is to be created


def lock_clients(db: Session, agency_id: int, *, wait: bool = True) -> bool:
    """Postgres: the transaction's exclusive advisory lock on the agency's clients. True once it
    is held; with ``wait=False``, False at once when somebody else holds it. SQLite: nothing (one
    writer at a time; the unique keys refuse the loser of a race)."""
    if db.get_bind().dialect.name != "postgresql":
        return True
    key = (cast(literal(ADVISORY_NAMESPACE), Integer), cast(literal(agency_id), Integer))
    if wait:
        db.execute(select(func.pg_advisory_xact_lock(*key)))
        return True
    return bool(db.scalar(select(func.pg_try_advisory_xact_lock(*key))))


# --- names ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    """What a sale (or a form) says about a client."""

    name: str
    key: str
    phone: str | None

    @property
    def placeholder(self) -> bool:
        """« CLIENT » (or nothing readable): not a name."""
        return self.key in ("", PLACEHOLDER_KEY)


def identity(name: str | None, phone: str | None) -> Identity:
    clean = " ".join(unicodedata.normalize("NFC", clean_text(name or "")).split())
    clean = clean[:MAX_CLIENT_NAME].strip() or DEFAULT_CLIENT
    return Identity(clean, name_key(clean), phone)


def name_key(text: str) -> str:
    key = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    return key[:MAX_CLIENT_KEY]


# --- finding clients --------------------------------------------------------------------------


def root_id(member: Any = Client) -> Any:
    """SQL: the active client a client row stands for (itself, or the one it was merged into)."""
    return func.coalesce(member.merged_into_id, member.id)


def in_group(client_id: int) -> Any:
    """SQL condition on ``Client``: the client itself or one merged into it."""
    return or_(Client.id == client_id, Client.merged_into_id == client_id)


def _roots(db: Session, agency_id: int, wanted: Any) -> list[Client]:
    """The active clients behind the client rows matching ``wanted`` (their own row or that of a
    client merged into them). At most three: callers only tell none, one and several apart."""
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


def _match(
    db: Session, agency_id: int, who: Identity, *, ignore: Client | None = None
) -> tuple[str, Client | None]:
    """``(linked, client)``, ``(new, None)``, ``(ambiguous, None)`` or ``(no_name, None)``."""

    def others(found: list[Client]) -> list[Client]:
        return [c for c in found if ignore is None or c.id != ignore.id]

    if who.phone is not None:
        found = others(clients_with_phone(db, agency_id, who.phone))
        if found:
            return (LINK_LINKED, found[0]) if len(found) == 1 else (LINK_AMBIGUOUS, None)
    if who.placeholder:
        return (LINK_NO_NAME, None) if who.phone is None else (NEW, None)
    found = others(clients_named(db, agency_id, who.key))
    if not found:
        return NEW, None
    if len(found) > 1 or (who.phone is not None and has_phone(db, found[0])):
        return LINK_AMBIGUOUS, None
    return LINK_LINKED, found[0]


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


def complete(db: Session, client: Client, who: Identity, now: datetime) -> None:
    """What a sale adds to the client it belongs to: a phone when it has none (and nobody else
    has that one), a real name when all it had was « CLIENT »."""
    if (
        who.phone is not None
        and not has_phone(db, client)
        and not clients_with_phone(db, client.agency_id, who.phone)
    ):
        client.phone = who.phone
        client.updated_at = now
    if not who.placeholder and client.name_key == PLACEHOLDER_KEY:
        client.name, client.name_key = who.name, who.key
        client.updated_at = now
    db.flush()


def retry_unsettled(db: Session, agency_id: int) -> None:
    """After a person created, changed or merged a client: the sales left aside are looked at
    again by the next sweep (what was ambiguous may have one answer now)."""
    db.execute(
        update(SaleClient)
        .where(
            SaleClient.agency_id == agency_id,
            SaleClient.status.in_((LINK_AMBIGUOUS, LINK_FAILED)),
        )
        .values(sale_version=0)
        .execution_options(synchronize_session=False)
    )


def put_link(
    db: Session,
    agency_id: int,
    sale_id: int,
    version_no: int,
    status: str,
    client: Client | None,
    now: datetime,
    *,
    chosen_by: int | None = None,
) -> SaleClient:
    link = db.get(SaleClient, (agency_id, sale_id), populate_existing=True)
    if link is None:
        link = SaleClient(agency_id=agency_id, sale_id=sale_id)
        db.add(link)
    link.status = status
    link.client_id = None if client is None else client.id
    link.sale_version = version_no
    link.chosen_by_user_id = chosen_by
    link.updated_at = now
    db.flush()
    return link


def _made_by_this_sale_only(db: Session, link: SaleClient) -> Client | None:
    """The client of ``link`` when nothing but this sale made it what it is: created by the
    matching, never edited by a person, no merge, no other sale (voided ones count)."""
    client = db.scalars(
        select(Client)
        .where(Client.agency_id == link.agency_id, Client.id == link.client_id)
        .execution_options(populate_existing=True)
    ).one()
    if client.edited_by_user_id is not None or client.merged_into_id is not None:
        return None
    other_sale = select(SaleClient.sale_id).where(
        SaleClient.agency_id == link.agency_id,
        SaleClient.client_id == client.id,
        SaleClient.sale_id != link.sale_id,
    )
    merged = select(Client.id).where(
        Client.agency_id == link.agency_id, Client.merged_into_id == client.id
    )
    if db.scalar(other_sale.limit(1)) is not None or db.scalar(merged.limit(1)) is not None:
        return None
    return client


def _same_client_data(db: Session, link: SaleClient, who: Identity) -> bool:
    """The sale says the same about its client as when the link was settled, or only dropped the
    phone (the same name: still the same person)."""
    before = db.execute(
        select(SaleVersion.clt, SaleVersion.ap).where(
            SaleVersion.agency_id == link.agency_id,
            SaleVersion.sale_id == link.sale_id,
            SaleVersion.version_no == link.sale_version,
        )
    ).one_or_none()
    if before is None:
        return False
    old = identity(before.clt, before.ap)
    if old.key != who.key:
        return False
    return old.phone == who.phone or (who.phone is None and not who.placeholder)


def _settle(
    db: Session, agency_id: int, version: SaleVersion, link: SaleClient | None, now: datetime
) -> None:
    """Bring one sale's link up to ``version`` (its current one)."""

    def put(status: str, client: Client | None = None) -> None:
        put_link(db, agency_id, version.sale_id, version.version_no, status, client, now)

    if version.ag_kind != AG_DIRECT:
        put(LINK_NOT_DIRECT)
        return
    who = identity(version.clt, version.ap)
    own: Client | None = None
    if link is not None and link.client_id is not None:
        if link.chosen_by_user_id is not None or _same_client_data(db, link, who):
            link.sale_version = version.version_no
            link.updated_at = now
            db.flush()
            return
        own = _made_by_this_sale_only(db, link)
    status, client = _match(db, agency_id, who, ignore=own)
    if status == NEW:
        status = LINK_LINKED
        if own is None:
            client = new_client(db, agency_id, who, now)
        else:
            own.name, own.name_key, own.phone = who.name, who.key, who.phone
            own.updated_at = now
            client = own
    elif client is not None:
        complete(db, client, who, now)
    put(status, client)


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
    """Settle up to ``limit`` sales (only ``sale_ids`` when given); returns how many. The caller
    commits. 0 when there is nothing to do, or when the lock is taken and ``wait`` is False. One
    sale that cannot be settled is marked ``failed`` (the accountant sees it) and does not hold
    back the others; a deadlock or a lost connection is raised."""
    if not lock_clients(db, agency_id, wait=wait):
        return 0
    on, condition = _pending(agency_id)
    query = (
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
        .where(condition)
        .order_by(Sale.id)
        .limit(limit)
        .execution_options(populate_existing=True)
    )
    if sale_ids is not None:
        query = query.where(Sale.id.in_(list(sale_ids)))
    todo = [(v, link, v.sale_id, v.version_no) for v, link in db.execute(query)]
    for version, link, sale_id, version_no in todo:
        try:
            with db.begin_nested():
                _settle(db, agency_id, version, link, now)
        except SQLAlchemyError as exc:
            lost = isinstance(exc, DBAPIError) and exc.connection_invalidated
            if lost or is_lock_conflict(exc):
                raise
            log.warning(
                "the client of a sale could not be settled",
                extra={"agency_id": agency_id, "sale_id": sale_id, "error": type(exc).__name__},
            )
            with db.begin_nested():
                put_link(db, agency_id, sale_id, version_no, LINK_FAILED, None, now)
    return len(todo)


def link_after_save(db: Session, agency_id: int, sale_id: int, now: datetime) -> None:
    """Find the client of a sale that was just saved AND COMMITTED. Never raises: the sale is
    stored whatever happens here, and the next sweep settles what this could not."""
    try:
        sync_sales(db, agency_id, now, sale_ids=(sale_id,), wait=False)
        db.commit()
    except Exception as exc:
        _gave_up(db, agency_id, exc)


def sweep(db: Session, agency_id: int, now: datetime) -> int:
    """Settle the waiting sales, a few batches at most, each committed; returns how many are
    still waiting. Safe to repeat and to run from two pages at once (the second one leaves the
    work to the first). Never raises for a batch that failed: the count says so."""
    try:
        for _ in range(SWEEP_BATCHES):
            done = sync_sales(db, agency_id, now, limit=BATCH, wait=False)
            db.commit()
            if done < BATCH:
                break
    except SQLAlchemyError as exc:
        _gave_up(db, agency_id, exc)
    return pending_count(db, agency_id)


def _gave_up(db: Session, agency_id: int, exc: Exception) -> None:
    """Roll back and log the kind of error only (an error's text can quote a name)."""
    log.warning(
        "client matching stopped", extra={"agency_id": agency_id, "error": type(exc).__name__}
    )
    try:
        db.rollback()
    except SQLAlchemyError:  # the connection is gone: the session takes another one
        db.invalidate()

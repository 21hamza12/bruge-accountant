"""Clients, the part a person does (phase G, slice G1): the list, one client's sales, the sales
without a client, « Rattacher », rename, merge. The automatic matching is ``app/client_links.py``.

**Who.** The manager and the accountant (``permissions.can_manage_clients``), active, of the
agency; every function checks it and a refused write is a ``permission_denied`` audit event. Every
query filters on the actor's agency, on top of row-level security; another agency's client or
sale is « introuvable ».

**What is shown.** The P.B and the payment method, never the cost or the profit.

**Merging.** The merged client stays, inactive, and points at the client kept; clients merged into
it earlier are re-pointed too, so a group is always one level deep. Links are not rewritten: they
are read through ``merged_into_id``, as payments and invoices will be. ``client_merges`` keeps who
decided it. It cannot be undone.

**Phones.** One phone belongs to one client: giving a client a phone somebody else has is refused,
naming that client's code (merge them, or leave the phone out).

**Attaching by hand** never changes the client's record silently: taking the sale's phone or
name is a choice on the form, audited by field name. A confirmed pair (name, phone) is
remembered (``client_links.remember_pair``), so the next sale saying it goes to that client.
« Ventes sans client » comes in groups: one reason, one suggested client and one name and phone,
the likeliest first. Only « même téléphone » and « même nom » are confirmed in one click
(``attach_sales``, the count on the button), and the pair is then remembered only when the
person ticks it; the others are settled sale by sale.

**Undoing.** A remembered name is listed on the client's page and can be forgotten
(``forget_name``); a sale can be put back to be checked (``detach_sale``). Renaming remembers the
former name; changing or removing a phone withdraws the pairs that use it. Either way, the sales a
withdrawn pair linked by itself wait again, their former client kept.

**Double clicks and stale pages.** Attaching twice to the same client, saving the same name twice
and merging twice change nothing more. « Nouveau client » (from a sale, or by hand on the list
since G6: ``create_client``, for a client who owes from before the application) carries a
``request_key``. The attach
form carries the sale's version and the client it showed; if either moved, it is refused.

Every write takes ``client_links.lock_clients`` first. Audit events hold ids, and the names of the
fields changed. Functions never commit (except the audit row of a refusal)."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, and_, case, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app import audit, client_links, partner_book, permissions
from app.auth.phone import InvalidPhoneError, normalize_phone
from app.client_accounts import ever_on_credit
from app.client_links import Decision, Identity, LinkFrozen, identity, in_group, root_id
from app.errors import UserError
from app.models import (
    AG_DIRECT,
    ALIAS_FORGOTTEN,
    LINK_AMBIGUOUS,
    LINK_CHANGED,
    LINK_FAILED,
    LINK_GROUPABLE,
    LINK_LINKED,
    LINK_NO_NAME,
    LINK_RECHECK,
    LINK_SAME_NAME,
    LINK_SAME_PHONE,
    LINK_WAITING,
    MAX_CLIENT_NAME,
    SALE_ACTIVE,
    Client,
    ClientAlias,
    ClientMerge,
    ReportDay,
    Sale,
    SaleClient,
    SaleVersion,
    User,
)
from app.parsing.amadeus import clean_text
from app.sales_rules import lines_from_json

PAGE_SIZE = 50
MAX_CHOICES = 20  # clients offered by a search inside a form
MIN_PHONE_DIGITS = 3
WITHOUT_CLIENT = LINK_WAITING
MAX_BULK = 50  # sales of one group shown, and confirmed in one click
GROUP_PAGE = 20  # groups per page of « Ventes sans client »
# The likeliest first: the same phone, a person's former choice, the same name, then the rest.
_PRIORITY = {
    LINK_SAME_PHONE: 0, LINK_CHANGED: 1, LINK_RECHECK: 1, LINK_SAME_NAME: 2, LINK_NO_NAME: 3,
    LINK_AMBIGUOUS: 4, LINK_FAILED: 5,
}  # fmt: skip

NO_PERMISSION = "Seuls le gérant et le comptable gèrent les clients."
NOT_FOUND = "Client introuvable."
SALE_NOT_FOUND = "Vente introuvable."
NAME_REQUIRED = "Saisissez le nom du client."
NAME_TOO_LONG = f"Le nom ne peut pas dépasser {MAX_CLIENT_NAME} caractères."
NAME_IS_PLACEHOLDER = "« CLIENT » n'est pas un nom : saisissez le vrai nom du client."
PHONE_RESERVED = "Ce numéro est celui de l'agence ou d'un membre du personnel : pas d'un client."
FROZEN = (
    "Un paiement a été mis sur cette vente ({numbers}) : elle reste à ce client. Ouvrez le "
    "compte du client et cliquez sur « Retirer ce choix » sous ce paiement, puis recommencez."
)
FROZEN_INVOICE = (
    "Cette vente est sur la facture {numbers} : elle reste à ce client tant que la facture "
    "existe. Si elle n'est pas à ce client, ouvrez la facture et cliquez sur « Annuler par un "
    "avoir » (avec le motif), puis recommencez, et faites une nouvelle facture s'il le faut."
)
NOTHING_CHOSEN = "Aucune vente choisie."
PHONE_TAKEN = (
    "Ce numéro est déjà celui du client {code}. Fusionnez les deux clients s'il s'agit de la "
    "même personne, sinon laissez le numéro vide."
)
NOT_DIRECT = "Cette vente est une vente partenaire : elle n'a pas de client."
VOIDED = "Cette vente est annulée."
STALE_SALE = "La vente a changé entre-temps : vérifiez-la et recommencez."
CLIENT_MERGED = "Ce client a été fusionné avec un autre : rechargez la page."
SAME_CLIENT = "Choisissez deux clients différents."
KEY_REUSED = "Ce formulaire a déjà servi : rechargez la page et recommencez."
NOT_GROUPABLE = "Ces ventes se vérifient une par une : ouvrez chacune d'elles."
NAME_NOT_FOUND = "Ce nom retenu n'existe plus : rechargez la page."
NOT_ATTACHED = "Cette vente n'est rattachée à aucun client."


class ClientError(UserError):
    """A mistake the user can correct; ``str(error)`` is a French message."""


class ClientNotFound(ClientError):
    """No such client or sale in the actor's agency (a 404)."""


class ClientForbidden(ClientError):
    """The actor may not do this (a 403)."""


class ClientConflict(ClientError):
    """The state moved, or does not allow it (a 409)."""


# --- reading ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ClientRow:
    client: Client
    sale_count: int


@dataclass(frozen=True)
class SaleLine:
    """One active direct sale as the client pages show it: no cost, no profit."""

    sale_id: int
    version_no: int
    day: date
    tickets: tuple[tuple[str, str], ...]  # (ticket number, passenger)
    pb: Decimal
    payment_method: str
    clt: str  # as typed on the sale
    ap: str | None
    status: str | None  # the link's, None when the sale is not settled yet
    client: Client | None  # the active client it belongs to
    chosen: bool  # attached by a person
    suggested_id: int | None = None  # while it waits: the client suggested
    link_key: str | None = None  # what the sale said when settled
    link_phone: str | None = None
    former_id: int | None = None  # while it waits: the client it belonged to before
    via_alias: bool = False  # linked by the matching through a remembered pair


@dataclass(frozen=True)
class Group:
    """Sales of « Ventes sans client » that wait for the same reason, the same suggested client,
    with the same name and phone: most likely one person, confirmed in one click."""

    status: str
    suggestion: ClientRow | None
    total: int
    lines: Sequence[SaleLine]  # the first ``MAX_BULK``, newest first
    # on « Crédit » in some version (``client_accounts``' credit sale); else paid at the counter
    on_credit: bool = True

    @property
    def groupable(self) -> bool:
        """Only « même téléphone » and « même nom » are confirmed for a whole group."""
        return self.status in LINK_GROUPABLE and self.suggestion is not None and bool(self.lines)

    @property
    def name(self) -> str:
        return self.lines[0].clt if self.lines else ""

    @property
    def phone(self) -> str | None:
        return self.lines[0].ap if self.lines else None


@dataclass(frozen=True)
class Page[T]:
    rows: Sequence[T]
    number: int
    total: int

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // PAGE_SIZE))


def _require(
    db: Session, actor: User, action: str, now: datetime | None = None, ip: str | None = None
) -> None:
    if permissions.can_manage_clients(actor) and actor.is_active:
        return
    audit.refused(db, action, agency_id=actor.agency_id, actor_user_id=actor.id, ip=ip, now=now)
    raise ClientForbidden(NO_PERMISSION)


def _offset(number: int) -> int:
    return (max(1, number) - 1) * PAGE_SIZE


def _matching(query: str) -> Any:
    """SQL condition on ``Client`` for a search text: part of the name, start of the code, or part
    of the phone. None for an empty text."""
    text = clean_text(query)
    key = client_links.name_key(text)
    if not key:
        return None
    wanted = [
        Client.name_key.contains(key, autoescape=True),
        Client.code.startswith(text.upper(), autoescape=True),
    ]
    digits = re.sub(r"[\s.+-]", "", text)
    if digits.isascii() and digits.isdigit() and len(digits) >= MIN_PHONE_DIGITS:
        wanted.append(Client.phone.contains(digits.removeprefix("00"), autoescape=True))
    return or_(*wanted)


def _counts(db: Session, agency_id: int, client_ids: Sequence[int]) -> dict[int, int]:
    """``{client id: active sales}``, the sales of the clients merged into each included."""
    if not client_ids:
        return {}
    rows = db.execute(
        select(root_id(), func.count())
        .select_from(Client)
        .join(
            SaleClient,
            and_(SaleClient.agency_id == Client.agency_id, SaleClient.client_id == Client.id),
        )
        .join(Sale, and_(Sale.agency_id == SaleClient.agency_id, Sale.id == SaleClient.sale_id))
        .join(SaleVersion, _current_version())
        .where(
            Client.agency_id == agency_id,
            or_(Client.id.in_(client_ids), Client.merged_into_id.in_(client_ids)),
            Sale.status == SALE_ACTIVE,
            SaleVersion.ag_kind == AG_DIRECT,
        )
        .group_by(root_id())
    )
    return {int(client_id): int(n) for client_id, n in rows}


def _current_version() -> Any:
    return and_(
        SaleVersion.agency_id == Sale.agency_id,
        SaleVersion.sale_id == Sale.id,
        SaleVersion.version_no == Sale.current_version,
    )


def _rows(db: Session, agency_id: int, found: Sequence[Client]) -> list[ClientRow]:
    counts = _counts(db, agency_id, [c.id for c in found])
    return [ClientRow(c, counts.get(c.id, 0)) for c in found]


def list_clients(
    db: Session, actor: User, query: str = "", page: int = 1, *, size: int = PAGE_SIZE
) -> Page[ClientRow]:
    """The active clients by name. A search also finds a client by the name, code or phone of one
    merged into it."""
    _require(db, actor, "list_clients")
    agency_id = actor.agency_id
    conditions = [Client.agency_id == agency_id, Client.merged_into_id.is_(None)]
    matching = _matching(query)
    if matching is not None:
        conditions.append(
            Client.id.in_(select(root_id()).where(Client.agency_id == agency_id, matching))
        )
    total = db.scalar(select(func.count()).select_from(Client).where(*conditions)) or 0
    found = db.scalars(
        select(Client)
        .where(*conditions)
        .order_by(Client.name_key, Client.id)
        .offset(_offset(page))
        .limit(size)
    ).all()
    return Page(_rows(db, agency_id, found), max(1, page), int(total))


def get_client(db: Session, actor: User, client_id: int) -> Client:
    """A client of the actor's agency, active or merged; ``ClientNotFound`` otherwise."""
    _require(db, actor, "get_client")
    return _client(db, actor.agency_id, client_id)


def _client(db: Session, agency_id: int, client_id: int) -> Client:
    client = db.scalars(
        select(Client)
        .where(Client.agency_id == agency_id, Client.id == client_id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if client is None:
        raise ClientNotFound(NOT_FOUND)
    return client


def client_row(db: Session, actor: User, client_id: int) -> ClientRow:
    client = get_client(db, actor, client_id)
    return _rows(db, actor.agency_id, [client])[0]


def merged_into(db: Session, actor: User, client_id: int) -> list[Client]:
    """The clients merged into this one (their old codes stay on old papers)."""
    _require(db, actor, "get_client")
    return list(
        db.scalars(
            select(Client)
            .where(Client.agency_id == actor.agency_id, Client.merged_into_id == client_id)
            .order_by(Client.seq)
        )
    )


def remembered_names(db: Session, actor: User, client_id: int) -> list[ClientAlias]:
    """The live names a client is remembered by (pairs and former names), its merged ones'
    included, oldest first."""
    _require(db, actor, "get_client")
    return client_links.group_aliases(db, _client(db, actor.agency_id, client_id))


def waiting_from(db: Session, actor: User, client_id: int) -> int:
    """Active direct sales that belonged to this client (or one merged into it) and now wait
    for a person: still its debt until they are settled (plan 17, §3)."""
    _require(db, actor, "get_client")
    members = select(Client.id).where(Client.agency_id == actor.agency_id, in_group(client_id))
    query = _sale_lines(actor.agency_id).where(
        SaleClient.status.in_(WITHOUT_CLIENT), SaleClient.former_client_id.in_(members)
    )
    return int(
        db.scalar(select(func.count()).select_from(query.with_only_columns(Sale.id).subquery()))
        or 0
    )


_Member = aliased(Client)  # the client the link names
_Root = aliased(Client)  # the active client it stands for
type LineSelect = Select[Sale, SaleVersion, date, SaleClient, Client]


def _sale_lines(agency_id: int) -> LineSelect:
    return (
        select(Sale, SaleVersion, ReportDay.day, SaleClient, _Root)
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
            SaleClient,
            and_(SaleClient.agency_id == Sale.agency_id, SaleClient.sale_id == Sale.id),
        )
        .outerjoin(
            _Member,
            and_(_Member.agency_id == SaleClient.agency_id, _Member.id == SaleClient.client_id),
        )
        .outerjoin(_Root, and_(_Root.agency_id == _Member.agency_id, _Root.id == root_id(_Member)))
        .where(
            Sale.agency_id == agency_id,
            Sale.status == SALE_ACTIVE,
            SaleVersion.ag_kind == AG_DIRECT,
        )
        .execution_options(populate_existing=True)
    )


def _line(row: Any) -> SaleLine:
    head, version, day, link, client = row
    return SaleLine(
        sale_id=head.id,
        version_no=version.version_no,
        day=day,
        tickets=tuple((t.doc_number, t.pax_name) for t in lines_from_json(version.tickets)),
        pb=version.pb,
        payment_method=version.payment_method,
        clt=version.clt or "",
        ap=version.ap,
        status=None if link is None else link.status,
        client=client,
        chosen=link is not None and link.chosen_by_user_id is not None,
        suggested_id=None if link is None else link.suggested_client_id,
        link_key=None if link is None else link.name_key,
        link_phone=None if link is None else link.phone,
        former_id=None if link is None else link.former_client_id,
        via_alias=link is not None and link.via_alias_id is not None,
    )


def _page_of_lines(db: Session, query: LineSelect, page: int) -> Page[SaleLine]:
    total = db.scalar(select(func.count()).select_from(query.with_only_columns(Sale.id).subquery()))
    rows = db.execute(
        query.order_by(ReportDay.day.desc(), Sale.id.desc()).offset(_offset(page)).limit(PAGE_SIZE)
    )
    return Page([_line(row) for row in rows], max(1, page), int(total or 0))


def client_sales(db: Session, actor: User, client_id: int, page: int = 1) -> Page[SaleLine]:
    """The active direct sales of a client (and of those merged into it), newest first."""
    _require(db, actor, "client_sales")
    members = select(Client.id).where(Client.agency_id == actor.agency_id, in_group(client_id))
    query = _sale_lines(actor.agency_id).where(SaleClient.client_id.in_(members))
    return _page_of_lines(db, query, page)


def unattached_sales(db: Session, actor: User, page: int = 1) -> Page[SaleLine]:
    """The active direct sales that belong to no client, newest first."""
    _require(db, actor, "unattached_sales")
    query = _sale_lines(actor.agency_id).where(SaleClient.status.in_(WITHOUT_CLIENT))
    return _page_of_lines(db, query, page)


def unattached_count(db: Session, actor: User) -> int:
    """The same count as the page « Ventes sans client »."""
    return unattached_split(db, actor).total


@dataclass(frozen=True)
class Waiting:
    """The sales of « Ventes sans client »: on credit (they change what a client owes) and paid
    at the counter (never on « Crédit »: ``client_accounts``' counter sales), listed apart."""

    on_credit: int
    at_counter: int

    @property
    def total(self) -> int:
        return self.on_credit + self.at_counter


def unattached_split(db: Session, actor: User) -> Waiting:
    """``unattached_count`` split between credit and counter sales, in one statement."""
    _require(db, actor, "unattached_sales")
    query = _sale_lines(actor.agency_id).where(SaleClient.status.in_(WITHOUT_CLIENT))
    marked = query.with_only_columns(Sale.id, ever_on_credit().label("on_credit")).subquery()
    credit, total = db.execute(
        select(func.count().filter(marked.c.on_credit), func.count()).select_from(marked)
    ).one()
    return Waiting(int(credit or 0), int(total or 0) - int(credit or 0))


_GROUP_KEY = (
    SaleClient.status, SaleClient.suggested_client_id, SaleClient.name_key, SaleClient.phone,
)  # fmt: skip


@dataclass(frozen=True)
class GroupPage:
    groups: Sequence[Group]  # the credit sales' groups first, then the counter sales'
    number: int
    more: bool  # another page follows
    waiting: Waiting = Waiting(0, 0)

    @property
    def credit_groups(self) -> list[Group]:
        return [g for g in self.groups if g.on_credit]

    @property
    def counter_groups(self) -> list[Group]:
        return [g for g in self.groups if not g.on_credit]


def unattached_groups(db: Session, actor: User, page: int = 1) -> tuple[GroupPage, int]:
    """« Ventes sans client » in groups: the credit sales' first, then those paid at the counter
    (decision of 20 December 2026: they change no client's debt), each the likeliest first, then
    the biggest; and the number of sales waiting. Three statements whatever the size."""
    _require(db, actor, "unattached_sales")
    agency_id = actor.agency_id
    waiting = _sale_lines(agency_id).where(SaleClient.status.in_(WITHOUT_CLIENT))
    credit = ever_on_credit()
    keys = waiting.with_only_columns(*_GROUP_KEY, credit.label("on_credit"), Sale.id).subquery()
    rank = case(
        *((keys.c.status == status, n) for status, n in _PRIORITY.items()), else_=len(_PRIORITY)
    )
    columns = (
        keys.c.status, keys.c.suggested_client_id, keys.c.name_key, keys.c.phone,
        keys.c.on_credit,
    )  # fmt: skip
    by_group = select(*columns, func.count()).group_by(*columns)
    found = db.execute(
        by_group.order_by(
            keys.c.on_credit.desc(),
            rank,
            keys.c.suggested_client_id.is_(None),
            func.count().desc(),
            keys.c.name_key,
        )  # fmt: skip
        .offset((max(1, page) - 1) * GROUP_PAGE)
        .limit(GROUP_PAGE + 1)
    ).all()
    more = len(found) > GROUP_PAGE
    found = found[:GROUP_PAGE]
    groups: list[Group] = []
    if found:
        wanted = or_(
            *(
                and_(
                    *(c.is_not_distinct_from(v) for c, v in zip(_GROUP_KEY, row[:4], strict=True)),
                    credit if row[4] else ~credit,
                )
                for row in found
            )
        )
        marked = (
            waiting.where(wanted)
            .with_only_columns(
                Sale.id, *_GROUP_KEY, credit.label("on_credit"), ReportDay.day.label("day")
            )
            .subquery()
        )
        numbered = select(
            marked.c.id,
            func.row_number()
            .over(
                partition_by=(
                    marked.c.status, marked.c.suggested_client_id, marked.c.name_key,
                    marked.c.phone, marked.c.on_credit,
                ),
                order_by=(marked.c.day.desc(), marked.c.id.desc()),
            )
            .label("n"),
        ).subquery()  # fmt: skip
        shown = select(numbered.c.id).where(numbered.c.n <= MAX_BULK)
        lines = [
            (_line(r[:5]), bool(r[5]))
            for r in db.execute(
                waiting.add_columns(credit)
                .where(Sale.id.in_(shown))
                .order_by(ReportDay.day.desc(), Sale.id.desc())
            )
        ]
        suggested = {
            r.client.id: r
            for r in _rows(
                db, agency_id,
                list(db.scalars(select(Client).where(
                    Client.agency_id == agency_id,
                    Client.id.in_([row[1] for row in found if row[1] is not None]),
                ))),
            )
        }  # fmt: skip
        for status, suggested_id, key, phone, on_credit, count in found:
            mine = [
                ln for ln, ln_credit in lines
                if (ln.status, ln.suggested_id, ln.link_key, ln.link_phone, ln_credit)
                == (status, suggested_id, key, phone, bool(on_credit))
            ]  # fmt: skip
            row = None if suggested_id is None else suggested.get(suggested_id)
            groups.append(Group(status, row, int(count), mine, bool(on_credit)))
    split = unattached_split(db, actor)
    return GroupPage(groups, max(1, page), more, split), split.total


def sale_line(db: Session, actor: User, sale_id: int) -> SaleLine:
    """One active direct sale; ``ClientNotFound`` for anything else."""
    _require(db, actor, "attach_sale")
    row = db.execute(_sale_lines(actor.agency_id).where(Sale.id == sale_id)).one_or_none()
    if row is None:
        raise ClientNotFound(SALE_NOT_FOUND)
    return _line(row)


def suggestions(db: Session, actor: User, line: SaleLine) -> list[ClientRow]:
    """The clients a sale without a client could belong to: the same phone or the same name."""
    _require(db, actor, "attach_sale")
    who = identity(line.clt, line.ap, client_links.reserved_phones(db, actor.agency_id))
    wanted = [] if who.placeholder else [Client.name_key == who.key]
    if line.suggested_id is not None:
        wanted.append(Client.id == line.suggested_id)
    if who.phone is not None:
        wanted.append(Client.phone == who.phone)
    if not wanted:
        return []
    agency_id = actor.agency_id
    roots = select(root_id()).where(Client.agency_id == agency_id, or_(*wanted))
    found = db.scalars(
        select(Client)
        .where(Client.agency_id == agency_id, Client.id.in_(roots))
        .order_by(Client.name_key, Client.id)
        .limit(MAX_CHOICES)
    ).all()
    return _rows(db, agency_id, found)


# --- writing ----------------------------------------------------------------------------------


def _typed(
    db: Session,
    agency_id: int,
    name: str,
    phone: str,
    *,
    own: Client | None,
    phone_check: bool = True,
) -> Identity:
    """The name and phone of a form, checked; the phone must not be another client's (unless
    ``phone_check`` is False)."""
    text = " ".join(clean_text(name).split())
    if not text:
        raise ClientError(NAME_REQUIRED)
    if len(text) > MAX_CLIENT_NAME:
        raise ClientError(NAME_TOO_LONG)
    number = None
    if phone.strip():
        try:
            number = normalize_phone(phone)
        except InvalidPhoneError as exc:
            raise ClientError(str(exc)) from None
    who = identity(text, number)
    if who.placeholder:
        raise ClientError(NAME_IS_PLACEHOLDER)
    if number is not None and number in client_links.reserved_phones(db, agency_id):
        raise ClientError(PHONE_RESERVED)
    if number is not None and phone_check:
        for other in client_links.clients_with_phone(db, agency_id, number):
            if own is None or other.id != own.id:
                raise ClientConflict(PHONE_TAKEN.format(code=other.code))
    return who


def _active(db: Session, agency_id: int, client_id: int) -> Client:
    client = _client(db, agency_id, client_id)
    if client.merged_into_id is not None:
        raise ClientConflict(CLIENT_MERGED)
    return client


def _sale_to_attach(db: Session, agency_id: int, sale_id: int) -> tuple[SaleVersion, int | None]:
    """The current version of an active direct sale, and the active client it belongs to now."""
    row = db.execute(
        select(Sale.status, SaleVersion)
        .join(
            SaleVersion,
            and_(
                SaleVersion.agency_id == Sale.agency_id,
                SaleVersion.sale_id == Sale.id,
                SaleVersion.version_no == Sale.current_version,
            ),
        )
        .where(Sale.agency_id == agency_id, Sale.id == sale_id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if row is None:
        raise ClientNotFound(SALE_NOT_FOUND)
    if row.status != SALE_ACTIVE:
        raise ClientConflict(VOIDED)
    version: SaleVersion = row.SaleVersion
    if version.ag_kind != AG_DIRECT:
        raise ClientConflict(NOT_DIRECT)
    current = db.scalar(
        select(root_id())
        .join(
            SaleClient,
            and_(SaleClient.agency_id == Client.agency_id, SaleClient.client_id == Client.id),
        )
        .where(SaleClient.agency_id == agency_id, SaleClient.sale_id == sale_id)
    )
    return version, current


def _chosen(db: Session, agency_id: int, sale_id: int) -> bool:
    found = db.scalar(
        select(SaleClient.chosen_by_user_id).where(
            SaleClient.agency_id == agency_id, SaleClient.sale_id == sale_id
        )
    )
    return found is not None


def _attach(
    db: Session,
    actor: User,
    version: SaleVersion,
    client: Client,
    before: int | None,
    now: datetime,
    ip: str | None,
    *,
    take: Collection[str] = (),
    new: bool = False,
    remember: bool = True,
) -> None:
    """Attach as the person's choice. ``take`` names what the person chose to copy from the sale
    onto the client's record (``phone``, ``name``); nothing else of the record changes. A pair
    remembered for somebody else is withdrawn; with ``remember`` the sale's pair is remembered
    for ``client``."""
    agency_id = actor.agency_id
    reserved = client_links.reserved_phones(db, agency_id)
    who = identity(version.clt, version.ap, reserved)
    fields: list[str] = []
    if "phone" in take and who.phone is not None and who.phone != client.phone:
        if any(
            o.id != client.id for o in client_links.clients_with_phone(db, agency_id, who.phone)
        ):
            raise ClientConflict(PHONE_TAKEN.format(code=_phone_owner(db, agency_id, who.phone)))
        if client.phone is None:
            client.phone = who.phone
            fields.append("phone")
    if "name" in take and not who.placeholder and who.key != client.name_key:
        old_name, old_key = client.name, client.name_key
        client.name, client.name_key = who.name, who.key
        fields.append("name")
        db.flush()
        client_links.renamed(db, client, old_name, old_key, actor.id, now)
    if fields:
        client.edited_by_user_id, client.updated_at = actor.id, now
        db.flush()
    remembered = client_links.remember_pair(db, client, who, actor.id, now, keep=remember)
    if fields or new:
        client_links.claim_pairs(db, client, actor.id, now)
    try:
        client_links.put_link(
            db, agency_id, version.sale_id, version.version_no, Decision(LINK_LINKED, client), now,
            reason=client_links.ATTACHED_NEW if new else client_links.ATTACHED, who=who,
            by_user=actor.id,
        )  # fmt: skip
    except LinkFrozen:
        raise ClientConflict(_frozen(db, agency_id, version.sale_id)) from None
    client_links.retry_unsettled(db, agency_id, [client.id])
    _audit(
        db, audit.CLIENT_SALE_ATTACHED, actor, now, ip,
        sale_id=version.sale_id, client_id=client.id, from_client_id=before, fields=fields,
        remembered=remembered,
    )  # fmt: skip


def _frozen(db: Session, agency_id: int, sale_id: int) -> str:
    """Why the client of a sale may not change, and how to undo it (G2: a ticked payment; G3:
    a live invoice)."""
    invoices = client_links.invoiced_by(db, agency_id, sale_id)
    if invoices:
        return FROZEN_INVOICE.format(numbers=", ".join(invoices))
    numbers = ", ".join(client_links.frozen_by(db, agency_id, sale_id)) or "-"
    return FROZEN.format(numbers=numbers)


def _phone_owner(db: Session, agency_id: int, phone: str) -> str:
    found = client_links.clients_with_phone(db, agency_id, phone)
    return found[0].code if found else ""


def _audit(
    db: Session, event: str, actor: User, now: datetime, ip: str | None, **details: Any
) -> None:
    audit.record(
        db, event, agency_id=actor.agency_id, actor_user_id=actor.id, ip=ip, details=details,
        now=now,
    )  # fmt: skip


def _check_seen(
    version: SaleVersion, current: int | None, seen_version: int | None, seen_client: int | None
) -> None:
    if version.version_no != seen_version or current != seen_client:
        raise ClientConflict(STALE_SALE)


def attach_sale(
    db: Session,
    actor: User,
    sale_id: int,
    client_id: int,
    *,
    seen_version: int | None,
    seen_client: int | None,
    now: datetime,
    ip: str | None = None,
    take: Collection[str] = (),
) -> Client:
    """« Rattacher » a sale to an existing client, as the person's choice. ``seen_version`` and
    ``seen_client`` are what the form showed."""
    _require(db, actor, "attach_sale", now, ip)
    client_links.lock_clients(db, actor.agency_id)
    version, current = _sale_to_attach(db, actor.agency_id, sale_id)
    client = _active(db, actor.agency_id, client_id)
    if current == client.id and _chosen(db, actor.agency_id, sale_id):
        return client  # the same click again
    _check_seen(version, current, seen_version, seen_client)
    _attach(db, actor, version, client, current, now, ip, take=take)
    return client


def attach_sales(
    db: Session,
    actor: User,
    client_id: int,
    seen: Sequence[tuple[int, int]],
    *,
    status: str,
    remember: bool = False,
    now: datetime,
    ip: str | None = None,
) -> tuple[int, int]:
    """Confirm a group of « Ventes sans client » for one client in one click. The post carries
    what the page showed: ``status`` (« même téléphone » or « même nom » only, the others are
    settled sale by sale), the suggested ``client_id``, and ``seen``, the (sale id, version) of
    at most ``MAX_BULK`` sales. A sale that changed, got a client, or no longer waits for that
    reason, that suggestion and the same name and phone as the others, is left out. The pair is
    remembered only when the person ticked it (``remember``). Returns (attached, left out)."""
    _require(db, actor, "attach_sale", now, ip)
    if status not in LINK_GROUPABLE:
        raise ClientError(NOT_GROUPABLE)
    if not seen:
        raise ClientError(NOTHING_CHOSEN)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    client = _active(db, agency_id, client_id)
    done = skipped = 0
    pair: tuple[str | None, str | None] | None = None
    for sale_id, version_no in list(dict.fromkeys(seen))[:MAX_BULK]:
        try:
            version, current = _sale_to_attach(db, agency_id, sale_id)
            _check_seen(version, current, version_no, None)
        except ClientError:
            skipped += 1
            continue
        link = db.get(SaleClient, (agency_id, sale_id), populate_existing=True)
        if (
            link is None
            or link.status != status
            or link.suggested_client_id != client.id
            or link.sale_version not in (0, version.version_no)  # 0: an attach just above
            or (pair is not None and (link.name_key, link.phone) != pair)
        ):
            skipped += 1
            continue
        pair = (link.name_key, link.phone)
        _attach(db, actor, version, client, current, now, ip, remember=remember)
        done += 1
    return done, skipped


def attach_sale_to_new(
    db: Session,
    actor: User,
    sale_id: int,
    *,
    name: str,
    phone: str,
    request_key: str,
    seen_version: int | None,
    seen_client: int | None,
    now: datetime,
    ip: str | None = None,
) -> Client:
    """« Rattacher » a sale to a client created for it. Another client may have the same name (it
    is the person's decision), not the same phone."""
    _require(db, actor, "attach_sale", now, ip)
    try:
        key = partner_book.check_request_key(request_key)
    except UserError as exc:
        raise ClientError(str(exc)) from None
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    version, current = _sale_to_attach(db, agency_id, sale_id)
    written = db.scalars(
        select(Client).where(Client.agency_id == agency_id, Client.request_key == key)
    ).one_or_none()
    if written is not None:
        if current == (written.merged_into_id or written.id):
            return _client(db, agency_id, current)  # the same click again
        raise ClientConflict(KEY_REUSED)
    _check_seen(version, current, seen_version, seen_client)
    who = _typed(db, agency_id, name, phone, own=None)
    client = client_links.new_client(db, agency_id, who, now, by_user_id=actor.id, request_key=key)
    _audit(db, audit.CLIENT_CREATED, actor, now, ip, client_id=client.id, code=client.code)
    _attach(db, actor, version, client, current, now, ip, new=True)
    return client


@dataclass(frozen=True)
class Created:
    client: Client
    created: bool  # False: the client existed already (same identity, or the same form again)
    # the client returned had no phone (nor any client merged into it): the phone typed was not
    # saved, and the page says so
    phone_dropped: bool = False


def create_client(
    db: Session,
    actor: User,
    *,
    name: str,
    phone: str = "",
    request_key: str,
    now: datetime,
    ip: str | None = None,
) -> Created:
    """« Nouveau client » (G6): a client who owes from before the application and has no sale
    in it yet, so that an opening balance can be typed on its account. The name is cleaned as a
    sale's (``client_links.identity``), so a later sale with that name (and that phone, when one
    is given) links to it (``client_links.match``). An active client with the same name, and the
    same phone or none on either side, is returned instead of a second one; the name and the
    phones are those of its group (the clients merged into it included), so a name and a phone
    of a client merged into another return the client kept. A phone typed for a client returned
    that has none is not saved (``Created.phone_dropped``: the page says so). The same form
    posted again returns the client it created."""
    _require(db, actor, "create_client", now, ip)
    try:
        key = partner_book.check_request_key(request_key)
    except UserError as exc:
        raise ClientError(str(exc)) from None
    agency_id = actor.agency_id
    who = _typed(db, agency_id, name, phone, own=None, phone_check=False)

    def existing() -> Client | None:
        written = db.scalars(
            select(Client).where(Client.agency_id == agency_id, Client.request_key == key)
        ).one_or_none()
        if written is None:
            return None
        if written.edited_by_user_id != actor.id or written.name_key != who.key:
            raise ClientConflict(KEY_REUSED)
        return _client(db, agency_id, written.merged_into_id or written.id)

    found = existing()
    if found is not None:
        return Created(found, False)
    client_links.lock_clients(db, agency_id)
    found = existing()  # a double click that waited behind the first one
    if found is not None:
        return Created(found, False)
    for same in client_links.clients_named(db, agency_id, who.key):
        phones = client_links.group_phones(db, same)
        if who.phone is None or who.phone in phones:
            return Created(same, False)
        if not phones:
            return Created(same, False, phone_dropped=True)
    who = _typed(db, agency_id, name, phone, own=None)  # the phone must be nobody else's
    client = client_links.new_client(db, agency_id, who, now, by_user_id=actor.id, request_key=key)
    _audit(db, audit.CLIENT_CREATED, actor, now, ip, client_id=client.id)
    return Created(client, True)


def edit_client(
    db: Session,
    actor: User,
    client_id: int,
    *,
    name: str,
    phone: str,
    now: datetime,
    ip: str | None = None,
) -> Client:
    """Change a client's name and phone (an empty phone removes it). The sales keep what was typed
    on them, and stay with the client. The former name is remembered (it suggests the client,
    never links it). A phone removed or changed withdraws the pairs remembered with it: the sales
    they linked by themselves wait again."""
    _require(db, actor, "edit_client", now, ip)
    client_links.lock_clients(db, actor.agency_id)
    client = _active(db, actor.agency_id, client_id)
    who = _typed(db, actor.agency_id, name, phone, own=client)
    fields = [
        field
        for field, old, new in (("name", client.name, who.name), ("phone", client.phone, who.phone))
        if old != new
    ]
    if not fields:
        return client
    old_name, old_key, old_phone = client.name, client.name_key, client.phone
    client.name, client.name_key, client.phone = who.name, who.key, who.phone
    client.edited_by_user_id = actor.id
    client.updated_at = now
    db.flush()
    undone = 0
    if old_phone != who.phone:
        undone = client_links.phone_changed(db, client, old_phone, actor.id, now)
    if old_key != who.key:
        client_links.renamed(db, client, old_name, old_key, actor.id, now)
    undone += client_links.claim_pairs(db, client, actor.id, now)
    client_links.retry_unsettled(db, actor.agency_id, [client.id])
    _audit(
        db, audit.CLIENT_EDITED, actor, now, ip, client_id=client.id, fields=fields, undone=undone
    )
    return client


def forget_name(
    db: Session,
    actor: User,
    client_id: int,
    alias_id: int,
    *,
    now: datetime,
    ip: str | None = None,
) -> int:
    """« Oublier » a name the client is remembered by (a pair or a former name). The sales the
    pair linked by itself, that nobody confirmed, wait again with a suggestion. Forgetting twice
    changes nothing more. Returns how many sales wait again."""
    _require(db, actor, "forget_name", now, ip)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    client = _active(db, agency_id, client_id)
    members = select(Client.id).where(Client.agency_id == agency_id, in_group(client.id))
    alias = db.scalars(
        select(ClientAlias)
        .where(
            ClientAlias.agency_id == agency_id,
            ClientAlias.id == alias_id,
            ClientAlias.client_id.in_(members),
        )
        .execution_options(populate_existing=True)
    ).one_or_none()
    if alias is None:
        raise ClientNotFound(NAME_NOT_FOUND)
    if alias.retired_at is not None:
        return 0  # the same click again
    undone = client_links.withdraw_alias(db, alias, ALIAS_FORGOTTEN, actor.id, now)
    client_links.retry_unsettled(db, agency_id, [client.id])
    _audit(
        db, audit.CLIENT_NAME_FORGOTTEN, actor, now, ip,
        client_id=client.id, alias_id=alias.id, undone=undone,
    )  # fmt: skip
    return undone


def detach_sale(
    db: Session,
    actor: User,
    sale_id: int,
    *,
    seen_version: int | None,
    seen_client: int | None,
    now: datetime,
    ip: str | None = None,
) -> int:
    """« Remettre à vérifier »: take a sale off its client; it waits in « Ventes sans client »
    (``recheck``), its former client suggested and kept as such, until a person attaches it.
    If its name and phone are remembered for that client, the pair is forgotten too: the next sale
    must not go to a client just found wrong, and those the pair linked by itself wait again.
    Returns the client it was on. Twice changes nothing more."""
    _require(db, actor, "detach_sale", now, ip)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    version, current = _sale_to_attach(db, agency_id, sale_id)
    link = db.get(SaleClient, (agency_id, sale_id), populate_existing=True)
    if (
        current is None
        and link is not None
        and link.status == LINK_RECHECK
        and link.former_client_id is not None
        and seen_client is not None
        and client_links.root_of(_client(db, agency_id, link.former_client_id)) == seen_client
    ):
        return seen_client  # the same click again
    if current is None:
        raise ClientConflict(NOT_ATTACHED)
    _check_seen(version, current, seen_version, seen_client)
    try:
        client_links.put_link(
            db, agency_id, sale_id, version.version_no,
            Decision(LINK_RECHECK, suggestion=_client(db, agency_id, current)), now,
            reason=client_links.DETACHED, by_user=actor.id,
        )  # fmt: skip
    except LinkFrozen:
        raise ClientConflict(_frozen(db, agency_id, sale_id)) from None
    undone = 0
    if link is not None and link.name_key and link.phone:
        pair = client_links.live_pair(db, agency_id, link.name_key, link.phone)
        if pair is not None and client_links.root_of(_client(db, agency_id, pair.client_id)) == (
            current
        ):
            undone = client_links.withdraw_alias(db, pair, ALIAS_FORGOTTEN, actor.id, now)
    _audit(
        db, audit.CLIENT_SALE_DETACHED, actor, now, ip,
        sale_id=sale_id, client_id=current, undone=undone,
    )  # fmt: skip
    return current


def merge_clients(
    db: Session,
    actor: User,
    *,
    keep_id: int,
    merge_id: int,
    now: datetime,
    ip: str | None = None,
) -> Client:
    """Merge ``merge_id`` into ``keep_id`` for good. The client kept takes the other's phone when
    it has none."""
    _require(db, actor, "merge_clients", now, ip)
    agency_id = actor.agency_id
    if keep_id == merge_id:
        raise ClientError(SAME_CLIENT)
    client_links.lock_clients(db, agency_id)
    keep, merged = _client(db, agency_id, keep_id), _client(db, agency_id, merge_id)
    if merged.merged_into_id == keep.id:
        return keep  # the same click again
    if keep.merged_into_id is not None or merged.merged_into_id is not None:
        raise ClientConflict(CLIENT_MERGED)
    db.execute(
        update(Client)
        .where(Client.agency_id == agency_id, Client.merged_into_id == merged.id)
        .values(merged_into_id=keep.id, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    merged.merged_into_id = keep.id
    merged.updated_at = now
    db.flush()  # before the phone moves: one active client per phone
    if keep.phone is None and merged.phone is not None:
        keep.phone = merged.phone
    if identity(keep.name, None).placeholder:
        keep.name, keep.name_key = merged.name, merged.name_key
    keep.edited_by_user_id = actor.id
    keep.updated_at = now
    db.add(
        ClientMerge(
            agency_id=agency_id,
            merged_client_id=merged.id,
            kept_client_id=keep.id,
            merged_by_user_id=actor.id,
            created_at=now,
        )
    )
    db.flush()
    undone = client_links.claim_pairs(db, keep, actor.id, now)  # the owner of a pair wins
    client_links.retry_unsettled(db, agency_id, [keep.id])
    _audit(
        db, audit.CLIENT_MERGED, actor, now, ip,
        merged_client_id=merged.id, kept_client_id=keep.id, undone=undone,
    )  # fmt: skip
    return keep

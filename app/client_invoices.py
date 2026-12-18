"""Client invoices (phase G, slice G3): the accountant or the manager picks a client's unpaid
credit sales and issues an invoice; a mistake is cancelled by a credit note (« avoir »). The
arithmetic is ``client_ledger.invoice_figures``: the very lines of the account at the moment of
issue, so an invoice and the account always agree.

**What an invoice is.** A document the client receives. It lists the picked sales, one line per
ticket (a sale with several tickets has one price, on its first ticket, decision 21, and goes on
an invoice whole), the total, what was already paid on those sales and what remains, and the
due date (15 days after the invoice date, decision 6). **It moves no balance**: the debt comes
from the sale (plan 17 §3), and nothing of an invoice or a credit note is ever read by
``client_ledger.compute_account``. So cancelling one can never change what a client owes.

**Frozen.** An issued invoice never changes: it stores its own lines (``client_invoice_lines``,
with the sale's version invoiced), the client's name, phone and code and the agency's details
as printed. What was paid since is read from the account, shown beside it as today's state.

**Which sales may go on an invoice** (``candidates``, checked again under the lock): a sale of
the client's account (the client and those merged into it), linked to it (not waiting in
« Ventes sans client »: it could move), a **credit sale** (on « Crédit » in some version) that
still owes something, whose price counts (no cancelled ticket waiting for its price, decision
31), and not on another live invoice. Refused, with the reason on the page:

* a sale **said paid at the counter** (``said_paid``): its method says the money was received
  while nothing was recorded. An invoice is seen outside the agency: it must not ask for money
  the sale itself says was paid. Record the payment, or have the sale put back on « Crédit »;
* a sale carrying **cash given back beyond what it allows** (``counter_owed``): that debt is not
  a ticket's price, and an invoice line showing it as one would be wrong; it stays on the
  account (and a reminder);
* a counter sale (never on « Crédit »): paid at the counter, nothing to invoice.

**When a sale changes after it was invoiced** (price corrected, voided, turned partner, ticket
cancelled, tickets or date changed, said paid, another client's name or phone typed on it), the
invoice keeps its lines and says « ne correspond plus aux ventes », with what differs
(``differences``), on the invoice, the client's account and « Factures ». A sale on a live
invoice keeps its client (``client_links.may_change_client``); a credit note releases it.

**Numbers.** ``FA<yymm>-<seq>`` for invoices, ``AV<yymm>-<seq>`` for credit notes, ``seq`` one
unbroken running number per agency and kind, read and used under the clients' advisory lock in
the same transaction as the payments' ``RG`` numbers (a rollback leaves no gap; nothing is
deleted, so no number is reused). The month is that of the issue.

**Credit notes.** « Annuler par un avoir » cancels the whole invoice, with a reason (printed on
the credit note). The accountant's waits for the manager (« À approuver »); the manager's counts
at once. When it counts, the credit note is issued with its number and the invoice's sales are
released (they may go on a new invoice, or change client).

**Locks and double clicks.** Every write takes ``client_links.lock_clients`` first (waited for),
then re-reads the request key, reads the account under the lock and writes; a partial unique
index keeps a sale on one live invoice even so. No sale row is locked or written (the new rows
point at the sale's link, ``sale_clients``): an agent saving a sale never waits. A sale saved
meanwhile is invoiced at the version read, and is flagged as changed next time.

**Audit** (ids, numbers, amounts, dates; never a name, a phone or a reason):
``client_invoice_issued``, ``client_credit_note_requested``, ``client_credit_note_decided``,
``client_credit_note_issued``.

**Queries.** « Factures » reads the agency in a fixed number of queries (its invoices, the sales
they hold, the credit notes and requests, the accounts as « Comptes clients » reads them, then
the lines and the sales of the page). Every query filters on the agency explicitly, on top of
row-level security. Functions never commit, except the audit row of a refusal.

**An invoice to cancel** (``InvoiceView.to_cancel``): a live invoice holding a sale that no
longer counts on the client's account (voided, turned partner, waiting for its price after a
cancelled ticket, or off the account), or whose sales ask today for less than it printed (paid
plus remaining below its total: a P.B lowered since, paid in full, in part or not at all). Its
status is « À annuler par un avoir » (a pending cancellation keeps
« Annulation en attente du gérant »), never « Payée », and « Factures » lists it with the unpaid.

For G4 (« Factures impayées », « Situation de client », reminders): ``InvoiceView`` gives each
live invoice's state today (``paid_today``, ``remaining_today``, ``overdue``) from the account,
and ``to_cancel``: such an invoice asks for what the sales no longer owe; leave it out of a
reminder (or flag it) until its credit note.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased

from app import agency_details, audit, client_links, permissions, reasons
from app import client_accounts as ca
from app.client_accounts import (
    AccountConflict,
    AccountForbidden,
    AccountNotFound,
    ClientAccountError,
    SaleRow,
    StaleRequestKey,
    Written,
)
from app.client_ledger import KIND_SALE, AccountTotals, Line, invoice_figures, share
from app.client_links import root_id
from app.clock import utc_now
from app.formatting import date_fr, money_fr
from app.models import (
    CLIENT_CREDIT_NOTE_PREFIX,
    CLIENT_INVOICE_PREFIX,
    DECISION_APPROVE,
    DECISION_REJECT,
    INVOICE_DUE_DAYS,
    MAX_DOC_NUMBER,
    MAX_PAX_NAME,
    MAX_RLOC,
    RELEASE_CREDIT_NOTE,
    SALE_VOIDED,
    Agency,
    Client,
    ClientCreditNote,
    ClientCreditNoteDecision,
    ClientCreditNoteRequest,
    ClientInvoice,
    ClientInvoiceLine,
    ClientInvoiceSale,
    Sale,
    SaleVersion,
    User,
)
from app.partner_ledger import ZERO
from app.sales_rules import lines_from_json
from app.sql_ids import among

PAGE_SIZE = 50
MAX_INVOICE_SALES = 100  # sales on one invoice

STATUS_CANCELLED = "cancelled"
STATUS_CANCEL_PENDING = "cancel_pending"
STATUS_TO_CANCEL = "to_cancel"
STATUS_PAID = "paid"
STATUS_PARTLY = "partly"
STATUS_UNPAID = "unpaid"
STATUS_LABELS = {
    STATUS_CANCELLED: "Annulée",
    STATUS_CANCEL_PENDING: "Annulation en attente du gérant",
    STATUS_TO_CANCEL: "À annuler par un avoir",
    STATUS_PAID: "Payée",
    STATUS_PARTLY: "Payée en partie",
    STATUS_UNPAID: "Impayée",
}

NOTHING_PICKED = "Cochez au moins une vente à facturer."
TOO_MANY = f"Cochez au plus {MAX_INVOICE_SALES} ventes pour une facture."
INVOICE_NOT_FOUND = "Facture introuvable."
REQUEST_NOT_FOUND = "Demande introuvable."
GONE = (
    "Une vente cochée n'est plus à facturer sur ce compte (payée, modifiée, annulée ou "
    "rattachée à un autre client) : rechargez la page et cochez de nouveau."
)
REFUSED_SALE = "La vente du {day} ({tickets}) ne peut pas être facturée : {why}"
WAITING = (
    "elle attend une vérification dans « Ventes sans client » ; rattachez-la d'abord à ce client."
)
TO_CORRECT = "elle contient un billet annulé ; faites d'abord corriger son prix."
HELD = "elle est déjà sur la facture {number}."
SAID_PAID = (
    "elle est dite payée au comptoir sans paiement enregistré ; enregistrez le paiement reçu, "
    "ou faites remettre la vente à « Crédit »."
)
COUNTER_DEBT = (
    "de l'argent a été rendu au comptoir sur cette vente au-delà de ce qu'elle permet : ce "
    "n'est pas le prix d'un billet ; il reste dû sur le compte, sans facture."
)
DUPLICATE = (
    "Le billet {doc} est déjà sur la facture {number}, pour une autre vente (une vente annulée "
    "puis saisie de nouveau ?)."
)
CONFIRM_DUPLICATE = (
    "{found} Vérifiez que le client ne paiera pas ce billet deux fois (annulez l'autre facture "
    "par un avoir si elle est fausse), puis cochez « Je confirme facturer ce billet de "
    "nouveau »."
)
ALREADY_CANCELLED = "Cette facture est déjà annulée par un avoir."
CANCEL_PENDING = "Une annulation de cette facture attend déjà l'approbation du gérant."
ALREADY_DECIDED = "Cette demande a déjà été traitée."
NO_DECISION_NEEDED = "Cette demande compte déjà : elle n'attend aucune décision."
BAD_DECISION = "Choisissez d'approuver ou de rejeter."

# What differs between an invoice and its sales now (« ne correspond plus aux ventes »).
DIFF_VOIDED = "vente annulée"
DIFF_PARTNER = "passée en vente partenaire"
DIFF_CANCELLED = "billet annulé : prix à corriger"
DIFF_PRICE = "P.B modifié : {before} MRU sur la facture, {now} MRU aujourd'hui"
DIFF_TICKETS = "billets ou passagers modifiés"
DIFF_DAY = "date de vente modifiée : {before} sur la facture, {now} aujourd'hui"
DIFF_CLIENT = "n'est plus sur le compte de ce client"
DIFF_IDENTITY = (
    "client changé sur la vente (un autre nom ou téléphone) : elle reste sur ce compte tant "
    "que la facture compte"
)
DIFF_SAID_PAID = "dite payée au comptoir depuis la facture (aucun paiement enregistré)"


# --- what may be invoiced ---------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """A sale of the account that owes something, and why it may not go on an invoice (None:
    it may). ``duplicates``: (ticket number, invoice number) of its tickets already printed on
    another live invoice (a voided sale entered again as a new sale): a warning, the person
    confirms."""

    sale: SaleRow
    line: Line
    refusal: str | None = None
    duplicates: tuple[tuple[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return self.refusal is None


def candidates(
    acc: ca.ClientAccount,
    held: Mapping[int, str],
    printed: Mapping[str, Sequence[tuple[int, str]]] | None = None,
) -> list[Candidate]:
    """The sales of the account an invoice could name, oldest first: those that still owe
    something, and the credit sales whose price waits (shown, refused). ``held``: ``{sale id:
    number}`` of the live invoices holding some of them; ``printed``: ``{ticket number: [(sale
    id, invoice number)]}`` of the tickets on a live invoice (``printed_tickets``)."""
    out: list[Candidate] = []
    for sale in acc.sales:
        line = acc.line(sale.sale_id)
        if line is None:
            continue
        owes = line.counted and line.remaining > 0
        if not owes and not (not line.counted and sale.credit_sale):
            continue
        twins = tuple(
            (doc, number)
            for doc in dict.fromkeys(_cut(d, MAX_DOC_NUMBER) or "" for d, _p in sale.tickets)
            if doc
            for other, number in (printed or {}).get(doc, ())
            if other != sale.sale_id
        )
        out.append(Candidate(sale, line, _refusal(sale, line, held), twins))
    return out


def printed_tickets(
    db: Session, agency_id: int, sales: Sequence[SaleRow]
) -> dict[str, list[tuple[int, str]]]:
    """``{ticket number: [(sale id, invoice number)]}`` for the tickets of ``sales`` printed on
    a live invoice (no credit note), whatever sale they were printed for. One query (none
    without a ticket)."""
    docs = sorted({d for s in sales for t, _p in s.tickets if (d := _cut(t, MAX_DOC_NUMBER))})
    if not docs:
        return {}
    rows = db.execute(
        select(ClientInvoiceLine.doc_number, ClientInvoiceLine.sale_id, ClientInvoice.number)
        .join(
            ClientInvoice,
            and_(
                ClientInvoice.agency_id == ClientInvoiceLine.agency_id,
                ClientInvoice.id == ClientInvoiceLine.invoice_id,
            ),
        )
        .outerjoin(
            ClientCreditNote,
            and_(
                ClientCreditNote.agency_id == ClientInvoice.agency_id,
                ClientCreditNote.invoice_id == ClientInvoice.id,
            ),
        )
        .where(
            ClientInvoiceLine.agency_id == agency_id,
            ClientInvoiceLine.doc_number.in_(docs),
            ClientCreditNote.id.is_(None),
        )
        .order_by(ClientInvoice.seq)
    )
    out: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for doc, sale_id, number in rows:
        out[str(doc)].append((int(sale_id), str(number)))
    return out


def _refusal(sale: SaleRow, line: Line, held: Mapping[int, str]) -> str | None:
    if sale.sale_id in held:
        return HELD.format(number=held[sale.sale_id])
    if not sale.linked:
        return WAITING
    if not line.counted:
        return TO_CORRECT
    if line.counter_owed > 0 or not sale.credit_sale:
        return COUNTER_DEBT
    if line.said_paid:
        return SAID_PAID
    return None


def live_holds(db: Session, agency_id: int, sale_ids: Collection[int]) -> dict[int, str]:
    """``{sale id: invoice number}`` for the sales of ``sale_ids`` on a live invoice. One query
    (none without a sale)."""
    if not sale_ids:
        return {}
    rows = db.execute(
        select(ClientInvoiceSale.sale_id, ClientInvoice.number)
        .join(
            ClientInvoice,
            and_(
                ClientInvoice.agency_id == ClientInvoiceSale.agency_id,
                ClientInvoice.id == ClientInvoiceSale.invoice_id,
            ),
        )
        .where(
            ClientInvoiceSale.agency_id == agency_id,
            ClientInvoiceSale.sale_id.in_(sorted(set(sale_ids))),
            ClientInvoiceSale.released_at.is_(None),
        )
    )
    return {int(sale_id): str(number) for sale_id, number in rows}


def invoiced_sales(db: Session, agency_id: int, sale_ids: Collection[int]) -> dict[int, int]:
    """``{sale id: invoice id}`` for the sales on a live invoice (G1's client page). One query."""
    if not sale_ids:
        return {}
    rows = db.execute(
        select(ClientInvoiceSale.sale_id, ClientInvoiceSale.invoice_id).where(
            ClientInvoiceSale.agency_id == agency_id,
            ClientInvoiceSale.sale_id.in_(sorted(set(sale_ids))),
            ClientInvoiceSale.released_at.is_(None),
        )
    )
    return {int(sale_id): int(invoice_id) for sale_id, invoice_id in rows}


@dataclass(frozen=True)
class NewInvoice:
    """« Créer une facture »: the account and what may go on an invoice."""

    acc: ca.ClientAccount
    candidates: tuple[Candidate, ...]
    held: Mapping[int, str]
    invoices: Sequence[InvoiceView] = ()

    @property
    def ok(self) -> tuple[Candidate, ...]:
        return tuple(c for c in self.candidates if c.ok)

    @property
    def refused(self) -> tuple[Candidate, ...]:
        return tuple(c for c in self.candidates if not c.ok)

    @property
    def duplicates(self) -> tuple[Candidate, ...]:
        """The sales that may be invoiced, one of whose tickets is on another live invoice."""
        return tuple(c for c in self.ok if c.duplicates)


def new_invoice(db: Session, actor: User, client_id: int) -> NewInvoice:
    acc = ca.get_account(db, actor, client_id)
    held = live_holds(db, actor.agency_id, [s.sale_id for s in acc.sales])
    printed = printed_tickets(db, actor.agency_id, acc.sales)
    return NewInvoice(acc, tuple(candidates(acc, held, printed)), held)


def duplicate_text(candidate: Candidate) -> str:
    """« Le billet … est déjà sur la facture … » for each ticket of the sale already printed."""
    return " ".join(
        DUPLICATE.format(doc=doc, number=number) for doc, number in candidate.duplicates
    )


# --- creating one -----------------------------------------------------------------------------


def _tickets_text(sale: SaleRow) -> str:
    return ", ".join(number for number, _pax in sale.tickets) or f"n° {sale.sale_id}"


def _agency_block(db: Session, agency_id: int) -> dict[str, str]:
    """The agency's details as they are printed now (« Coordonnées de l'agence »), only what
    is filled in; without a French name, the agency's own name."""
    details = agency_details.get_details(db, agency_id)
    name = db.scalar(select(Agency.name).where(Agency.id == agency_id)) or ""
    block = {"name": (details.name_fr if details and details.name_fr else name)}
    if details is not None:
        for key in agency_details.FIELDS:
            value = getattr(details, key)
            if key != "name_fr" and value:
                block[key] = value
    return {k: v for k, v in block.items() if v}


def _next_number(
    db: Session, model: Any, agency_id: int, prefix: str, moment: datetime
) -> tuple[int, str]:
    """Under ``lock_clients``: read and used in the same transaction, so no gap and no reuse."""
    last = db.scalar(select(func.max(model.seq)).where(model.agency_id == agency_id))
    seq = int(last or 0) + 1
    return seq, f"{prefix}{moment:%y%m}-{seq:04d}"


def _versions(
    db: Session, agency_id: int, sales: Sequence[SaleRow]
) -> dict[int, list[tuple[str, str, str]]]:
    """``{sale id: [(ticket number, passenger, PNR)]}`` of the very versions the account read
    (a version never changes). One query."""
    wanted = [
        and_(SaleVersion.sale_id == s.sale_id, SaleVersion.version_no == s.version_no)
        for s in sales
    ]
    out: dict[int, list[tuple[str, str, str]]] = {}
    for sale_id, tickets in db.execute(
        select(SaleVersion.sale_id, SaleVersion.tickets).where(
            SaleVersion.agency_id == agency_id, or_(*wanted)
        )
    ):
        out[int(sale_id)] = [(t.doc_number, t.pax_name, t.rloc) for t in lines_from_json(tickets)]
    return out


def _cut(text: str | None, limit: int) -> str | None:
    found = " ".join((text or "").split())
    return found[:limit] or None


def create_invoice(
    db: Session,
    actor: User,
    client_id: int,
    *,
    sale_ids: Sequence[int],
    request_key: str,
    confirm_duplicates: bool = False,
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """« Créer une facture »: an invoice of the sales ``sale_ids`` of the client's account, as
    the account says them now. The same form posted twice returns the invoice already issued.
    A ticket already printed on another live invoice (``printed_tickets``) is refused unless
    ``confirm_duplicates`` (« Je confirme facturer ce billet de nouveau »)."""
    moment = now or utc_now()
    ca._require(db, actor, "create_client_invoice", moment, ip)
    key = ca.check_request_key(request_key)
    picked = sorted(set(sale_ids))
    if not picked:
        raise ClientAccountError(NOTHING_PICKED)
    if len(picked) > MAX_INVOICE_SALES:
        raise ClientAccountError(TOO_MANY)
    agency_id = actor.agency_id

    def existing() -> Written | None:
        row = ca._by_key(db, ClientInvoice, agency_id, key)
        if row is None:
            return None
        mine = set(
            db.scalars(
                select(Client.id).where(
                    Client.agency_id == agency_id, client_links.in_group(client_id)
                )
            )
        )
        if row.client_id not in mine:
            raise StaleRequestKey(ca.KEY_USED_ELSEWHERE)
        sales = set(
            db.scalars(
                select(ClientInvoiceSale.sale_id).where(
                    ClientInvoiceSale.agency_id == agency_id,
                    ClientInvoiceSale.invoice_id == row.id,
                )
            )
        )
        if sales != set(picked):
            raise StaleRequestKey(ca.KEY_REUSED)
        return Written(row, False)

    found = existing()
    if found is not None:
        return found
    client_links.lock_clients(db, agency_id)
    found = existing()  # a double click that waited behind the first one
    if found is not None:
        return found
    client = ca._active_client(db, agency_id, client_id)
    acc = ca._account(db, agency_id, client)
    held = live_holds(db, agency_id, picked)
    wanted = [s for s in acc.sales if s.sale_id in set(picked)]
    printed = printed_tickets(db, agency_id, wanted)
    by_sale = {c.sale.sale_id: c for c in candidates(acc, held, printed)}
    for sale_id in picked:
        candidate = by_sale.get(sale_id)
        if candidate is None:
            raise AccountConflict(GONE)
        if candidate.refusal is not None:
            raise AccountConflict(
                REFUSED_SALE.format(
                    day=date_fr(candidate.sale.day), tickets=_tickets_text(candidate.sale),
                    why=candidate.refusal,
                )
            )  # fmt: skip
    twins = [by_sale[i] for i in picked if by_sale[i].duplicates]
    if twins and not confirm_duplicates:
        named = " ".join(duplicate_text(c) for c in twins)
        raise AccountConflict(CONFIRM_DUPLICATE.format(found=named))
    figures = invoice_figures(acc.totals, picked)
    rows = {c.sale.sale_id: c.sale for c in by_sale.values()}
    tickets = _versions(db, agency_id, [rows[i] for i in picked])
    seq, number = _next_number(db, ClientInvoice, agency_id, CLIENT_INVOICE_PREFIX, moment)
    issued = moment.date()
    invoice = ClientInvoice(
        agency_id=agency_id, seq=seq, number=number, client_id=client.id, issued_on=issued,
        due_on=issued + timedelta(days=INVOICE_DUE_DAYS), total=figures.total,
        paid=figures.paid, remaining=figures.remaining, client_name=client.name,
        client_phone=client.phone, client_code=client.code,
        agency_block=_agency_block(db, agency_id), created_by_user_id=actor.id,
        request_key=key, created_at=moment,
    )  # fmt: skip
    ca._insert(db, [invoice])
    lines: list[Any] = []
    position = 0
    for item in figures.lines:
        found_tickets = tickets.get(item.sale_id) or [("", "", "")]
        for n, ((doc, pax, rloc), amount) in enumerate(
            zip(found_tickets, share(item.amount, len(found_tickets)), strict=True)
        ):
            position += 1
            first = n == 0
            lines.append(
                ClientInvoiceLine(
                    agency_id=agency_id, invoice_id=invoice.id, position=position,
                    sale_id=item.sale_id, sale_version=rows[item.sale_id].version_no,
                    sale_day=item.day, first_of_sale=first, doc_number=_cut(doc, MAX_DOC_NUMBER),
                    pax_name=_cut(pax, MAX_PAX_NAME), rloc=_cut(rloc, MAX_RLOC), amount=amount,
                    paid=item.paid if first else ZERO,
                    remaining=item.remaining if first else ZERO,
                )
            )  # fmt: skip
    lines.extend(
        ClientInvoiceSale(
            agency_id=agency_id, invoice_id=invoice.id, sale_id=sale_id, created_at=moment
        )
        for sale_id in picked
    )
    ca._insert(db, lines)
    ca._audit(
        db, audit.CLIENT_INVOICE_ISSUED, actor, moment, ip, client_id=client.id,
        invoice_id=invoice.id, number=number, sale_ids=picked, total=str(figures.total),
        paid=str(figures.paid), remaining=str(figures.remaining),
        issued_on=issued.isoformat(),
        **({"duplicate_sale_ids": [c.sale.sale_id for c in twins]} if twins else {}),
    )  # fmt: skip
    return Written(invoice, True)


# --- reading ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SaleToday:
    """One sale of an invoice as the account says it today (None: on no line of it)."""

    sale_id: int
    paid: Decimal | None
    remaining: Decimal | None
    differences: tuple[str, ...] = ()


@dataclass(frozen=True)
class InvoiceView:
    invoice: ClientInvoice
    owner: int  # the active client the invoice's client stands for now
    credit_note: ClientCreditNote | None
    pending: ClientCreditNoteRequest | None
    sale_ids: tuple[int, ...]  # the sales it holds (none once cancelled)
    paid_today: Decimal | None  # from the account, over its sales; None once cancelled
    remaining_today: Decimal | None
    lines: tuple[ClientInvoiceLine, ...] = ()  # loaded for the invoice and the pages' rows
    today: Mapping[int, SaleToday] = field(default_factory=dict)
    # live, and it asks for what its sales no longer owe: one of them does not count on the
    # account today (voided, partner, its price waiting, off the account), or what they ask
    # today (paid plus remaining) is less than it printed (a price lowered, paid or not).
    # « À annuler par un avoir »; G4 leaves it out of reminders
    to_cancel: bool = False

    @property
    def live(self) -> bool:
        return self.credit_note is None

    @property
    def status(self) -> str:
        if self.credit_note is not None:
            return STATUS_CANCELLED
        if self.pending is not None:
            return STATUS_CANCEL_PENDING
        if self.to_cancel:
            return STATUS_TO_CANCEL
        if not self.remaining_today:
            return STATUS_PAID
        return STATUS_PARTLY if self.paid_today else STATUS_UNPAID

    def overdue(self, today: date) -> bool:
        """Still owing after its due day. Never for an invoice to cancel or whose credit note
        waits for the manager (G5): « À annuler par un avoir » or « Annulation en attente du
        gérant » is what it says, not « Échue » (it must not be chased)."""
        return (
            self.live
            and not self.to_cancel
            and self.pending is None
            and bool(self.remaining_today)
            and self.invoice.due_on < today
        )

    @property
    def differences(self) -> tuple[tuple[int, str], ...]:
        """« ne correspond plus aux ventes »: (sale id, what differs), for a live invoice."""
        if not self.live:
            return ()
        return tuple((s, d) for s, t in sorted(self.today.items()) for d in t.differences)

    @property
    def changed(self) -> bool:
        return bool(self.differences)

    def sale_lines(self, sale_id: int) -> tuple[ClientInvoiceLine, ...]:
        return tuple(x for x in self.lines if x.sale_id == sale_id)

    @property
    def sales(self) -> tuple[int, ...]:
        """The sales of the invoice, in the order of its lines."""
        return tuple(dict.fromkeys(x.sale_id for x in self.lines))


def _client_roots(db: Session, agency_id: int, client_ids: Collection[int]) -> dict[int, int]:
    if not client_ids:
        return {}
    return {
        int(i): int(r)
        for i, r in db.execute(
            select(Client.id, root_id()).where(
                Client.agency_id == agency_id, Client.id.in_(sorted(client_ids))
            )
        )
    }


def _of(column: Any, ids: Sequence[int] | None) -> Any:
    """``column IN ids``; ``None``: every invoice of the agency (« Factures »)."""
    return column.is_not(None) if ids is None else column.in_(ids)


def _credit_notes(
    db: Session, agency_id: int, ids: Sequence[int] | None
) -> dict[int, ClientCreditNote]:
    return {
        n.invoice_id: n
        for n in db.scalars(
            select(ClientCreditNote).where(
                ClientCreditNote.agency_id == agency_id, _of(ClientCreditNote.invoice_id, ids)
            )
        )
    }


def _pending(
    db: Session, agency_id: int, ids: Sequence[int] | None
) -> dict[int, ClientCreditNoteRequest]:
    rows = db.scalars(
        select(ClientCreditNoteRequest)
        .outerjoin(
            ClientCreditNoteDecision,
            and_(
                ClientCreditNoteDecision.agency_id == ClientCreditNoteRequest.agency_id,
                ClientCreditNoteDecision.request_id == ClientCreditNoteRequest.id,
            ),
        )
        .where(
            ClientCreditNoteRequest.agency_id == agency_id,
            _of(ClientCreditNoteRequest.invoice_id, ids),
            ClientCreditNoteRequest.needs_approval.is_(True),
            ClientCreditNoteDecision.id.is_(None),
        )
    )
    return {r.invoice_id: r for r in rows}


def _holds(db: Session, agency_id: int, ids: Sequence[int] | None) -> dict[int, list[int]]:
    out: dict[int, list[int]] = defaultdict(list)
    for invoice_id, sale_id in db.execute(
        select(ClientInvoiceSale.invoice_id, ClientInvoiceSale.sale_id)
        .where(
            ClientInvoiceSale.agency_id == agency_id,
            _of(ClientInvoiceSale.invoice_id, ids),
            ClientInvoiceSale.released_at.is_(None),
        )
        .order_by(ClientInvoiceSale.sale_id)
    ):
        out[int(invoice_id)].append(int(sale_id))
    return out


def _lines(db: Session, agency_id: int, ids: Collection[int]) -> dict[int, list[ClientInvoiceLine]]:
    out: dict[int, list[ClientInvoiceLine]] = defaultdict(list)
    if not ids:
        return out
    for line in db.scalars(
        select(ClientInvoiceLine)
        .where(
            ClientInvoiceLine.agency_id == agency_id,
            ClientInvoiceLine.invoice_id.in_(sorted(ids)),
        )
        .order_by(ClientInvoiceLine.invoice_id, ClientInvoiceLine.position)
    ):
        out[line.invoice_id].append(line)
    return out


@dataclass(frozen=True)
class _Now:
    """The sales of some invoices as they are now: active direct ones, and the others' state."""

    rows: Mapping[int, SaleRow]
    gone: Mapping[int, str]  # sale id: DIFF_VOIDED or DIFF_PARTNER


def _sales_now(db: Session, agency_id: int, sale_ids: Collection[int]) -> _Now:
    """Three queries (none without a sale)."""
    if not sale_ids:
        return _Now({}, {})
    ids = sorted(set(sale_ids))
    rows = {s.sale_id: s for s in ca._sales(db, agency_id, Sale.id.in_(ids))}
    missing = [i for i in ids if i not in rows]
    gone: dict[int, str] = {}
    if missing:
        for sale_id, status in db.execute(
            select(Sale.id, Sale.status).where(Sale.agency_id == agency_id, Sale.id.in_(missing))
        ):
            gone[int(sale_id)] = DIFF_VOIDED if status == SALE_VOIDED else DIFF_PARTNER
    return _Now(rows, gone)


def differences(
    frozen: Sequence[ClientInvoiceLine], now: SaleRow | None, gone: str | None, owner: int
) -> tuple[str, ...]:
    """What differs between a sale as an invoice printed it (``frozen``, its lines) and as it is
    now; nothing when it is the same (pure)."""
    if gone is not None or now is None:
        return (gone or DIFF_VOIDED,)
    first = frozen[0]
    out: list[str] = []
    if now.to_correct:
        out.append(DIFF_CANCELLED)
    if now.pb != first.amount:
        out.append(DIFF_PRICE.format(before=money_fr(first.amount), now=money_fr(now.pb)))
    printed = [((x.doc_number or ""), (x.pax_name or "")) for x in frozen]
    current = [(_cut(d, MAX_DOC_NUMBER) or "", _cut(p, MAX_PAX_NAME) or "") for d, p in now.tickets]
    if printed != (current or [("", "")]):
        out.append(DIFF_TICKETS)
    if now.day != first.sale_day:
        out.append(DIFF_DAY.format(before=date_fr(first.sale_day), now=date_fr(now.day)))
    if now.owner != owner or not now.linked:
        out.append(DIFF_CLIENT)
    if now.client_changed:
        out.append(DIFF_IDENTITY)
    if now.item().said_paid:
        out.append(DIFF_SAID_PAID)
    return tuple(out)


def _today(
    invoice: ClientInvoice, sale_ids: Sequence[int], totals: AccountTotals | None
) -> tuple[Decimal, Decimal, bool]:
    """What the account says today was paid on these sales and still remains, and whether the
    invoice is to cancel (``InvoiceView.to_cancel``)."""
    paid = remaining = prices = ZERO
    gone = False
    for sale_id in sale_ids:
        line = None if totals is None else totals.line(KIND_SALE, sale_id)
        if line is None or not line.counted:
            gone = True
            continue
        paid += line.at_sale + line.paid
        remaining += line.remaining
        prices += line.price
    # Its sales are priced today below what it printed: a price lowered since, paid in full,
    # in part or not at all (« ne correspond plus aux ventes » alone would let a reminder ask
    # for the printed total). The prices, not what the lines ask (``paid + remaining``): a
    # counter debt on a line is not a ticket's price (G3) and would hide a price lowered,
    # showing « Payée » on a document asking for the old price (G5). A normal invoice has its
    # sales' prices equal to its total, a price raised more: never less.
    asks_less = prices < invoice.total
    return paid, remaining, bool(sale_ids) and (gone or asks_less)


def _views(
    db: Session,
    agency_id: int,
    invoices: Sequence[ClientInvoice],
    accounts: Mapping[int, AccountTotals],
    owners: Mapping[int, int],
    *,
    every: bool = False,
) -> list[InvoiceView]:
    """The invoices with their state today (no lines): three queries. ``every``: they are
    every invoice of the agency (or a part of them), read without a list of ids."""
    if not invoices:
        return []
    ids = None if every else [i.id for i in invoices]
    notes = _credit_notes(db, agency_id, ids)
    pending = _pending(db, agency_id, ids)
    holds = _holds(db, agency_id, ids)
    out = []
    for inv in invoices:
        owner = owners.get(inv.client_id, inv.client_id)
        note = notes.get(inv.id)
        if note is not None:
            out.append(InvoiceView(inv, owner, note, pending.get(inv.id), (), None, None))
            continue
        sale_ids = tuple(holds.get(inv.id, ()))
        paid, remaining, to_cancel = _today(inv, sale_ids, accounts.get(owner))
        out.append(
            InvoiceView(
                inv, owner, None, pending.get(inv.id), sale_ids, paid, remaining,
                to_cancel=to_cancel,
            )
        )  # fmt: skip
    return out


def _detailed(db: Session, agency_id: int, views: Sequence[InvoiceView]) -> list[InvoiceView]:
    """The views with their lines and what differs now: three queries, four when one of their
    sales is no longer an active direct sale (voided, or turned partner)."""
    if not views:
        return []
    lines = _lines(db, agency_id, [v.invoice.id for v in views])
    now = _sales_now(db, agency_id, {x.sale_id for v in views for x in lines[v.invoice.id]})
    out = []
    for v in views:
        mine = tuple(lines[v.invoice.id])
        today: dict[int, SaleToday] = {}
        for sale_id in dict.fromkeys(x.sale_id for x in mine):
            frozen = [x for x in mine if x.sale_id == sale_id]
            row = now.rows.get(sale_id)
            diff = differences(frozen, row, now.gone.get(sale_id), v.owner) if v.live else ()
            today[sale_id] = SaleToday(sale_id, None, None, diff)
        out.append(_with_lines(v, mine, today))
    return out


def _with_lines(
    v: InvoiceView, lines: tuple[ClientInvoiceLine, ...], today: dict[int, SaleToday]
) -> InvoiceView:
    return InvoiceView(
        v.invoice, v.owner, v.credit_note, v.pending, v.sale_ids, v.paid_today,
        v.remaining_today, lines, today, v.to_cancel,
    )  # fmt: skip


def _invoice(db: Session, agency_id: int, invoice_id: int) -> ClientInvoice:
    found = db.scalars(
        select(ClientInvoice)
        .where(ClientInvoice.agency_id == agency_id, ClientInvoice.id == invoice_id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if found is None:
        raise AccountNotFound(INVOICE_NOT_FOUND)
    return found


@dataclass(frozen=True)
class InvoicePage:
    view: InvoiceView
    acc: ca.ClientAccount  # the account of the invoice's client now (its group)
    client: Client

    def line_today(self, sale_id: int) -> Line | None:
        """The account's line of a sale of the invoice today, if it is on this account."""
        if self.acc.sale(sale_id) is None:
            return None
        return self.acc.line(sale_id)


def get_invoice(db: Session, actor: User, invoice_id: int) -> InvoicePage:
    """One invoice, its lines, and the state of its sales today on the client's account."""
    ca._require(db, actor, "client_invoice", utc_now(), None)
    agency_id = actor.agency_id
    invoice = _invoice(db, agency_id, invoice_id)
    member = ca._client(db, agency_id, invoice.client_id)
    client = ca._client(db, agency_id, client_links.root_of(member))
    acc = ca._account(db, agency_id, client)
    [view] = _views(
        db, agency_id, [invoice], {client.id: acc.totals}, {invoice.client_id: client.id}
    )
    [view] = _detailed(db, agency_id, [view])
    return InvoicePage(view, acc, client)


def invoices_of(db: Session, actor: User, acc: ca.ClientAccount) -> list[InvoiceView]:
    """The invoices of a client's account (its group), the live ones first, newest first, with
    their state today and what differs (the account page). A fixed number of queries."""
    agency_id = actor.agency_id
    invoices = list(
        db.scalars(
            select(ClientInvoice)
            .join(
                Client,
                and_(
                    Client.agency_id == ClientInvoice.agency_id,
                    Client.id == ClientInvoice.client_id,
                ),
            )
            .where(ClientInvoice.agency_id == agency_id, client_links.in_group(acc.client.id))
            .order_by(ClientInvoice.seq.desc())
        )
    )
    owners = {i.client_id: acc.client.id for i in invoices}
    views = _detailed(
        db, agency_id, _views(db, agency_id, invoices, {acc.client.id: acc.totals}, owners)
    )
    return sorted(views, key=lambda v: not v.live)


# --- the list ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class InvoiceList:
    rows: Sequence[InvoiceView]
    number: int
    total: int
    clients: Mapping[int, Client]
    changed: int  # live invoices on the page that no longer match their sales

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // PAGE_SIZE))


def _rank(today: date) -> Any:
    def key(v: InvoiceView) -> tuple[Any, ...]:
        unpaid = v.status in (STATUS_UNPAID, STATUS_PARTLY, STATUS_CANCEL_PENDING)
        if v.live and (v.to_cancel or (unpaid and v.remaining_today)):
            return (0, v.invoice.due_on, v.invoice.seq)  # unpaid first, the oldest due first
        if v.live:
            return (1, -v.invoice.seq)
        return (2, -v.invoice.seq)

    return key


def _states(
    db: Session, agency_id: int, rows: Sequence[Any], *, narrow: bool = False
) -> tuple[list[InvoiceView], dict[int, AccountTotals]]:
    """The invoices of ``rows`` (``(invoice, its client's root)``, every invoice of the agency
    or a part of them) with their state today, and the account of each of their clients: the
    accounts read as « Comptes clients » does, then three queries. ``narrow``: only the
    accounts of the clients of ``rows`` are read (their groups, as each account page reads its
    own), not the whole agency's. Their roots come with ``rows`` (read once) and are passed on
    as one bound value (``sql_ids.among``): never a list of ids that grows with the agency's
    history, and no selection recomputed inside each statement of the accounts (G5)."""
    invoices = [inv for inv, _r in rows]
    owners = {inv.client_id: int(r) for inv, r in rows}
    wanted_owners = set(owners.values())
    if not invoices:
        loaded = ca._Loaded()
    elif narrow:
        roots = sorted(wanted_owners)
        members = select(Client.id).where(
            Client.agency_id == agency_id,
            or_(among(Client.id, roots), among(Client.merged_into_id, roots)),
        )
        loaded = ca._load(db, agency_id, members)
    else:
        loaded = ca._load(db, agency_id, None)
    sales_of: dict[int, list[SaleRow]] = defaultdict(list)
    for s in loaded.sales:
        if s.owner in wanted_owners:
            sales_of[s.owner].append(s)
    payments_of: dict[int, list[ca.Payment]] = defaultdict(list)
    for p in loaded.payments:
        payments_of[p.owner].append(p)
    refunds_of: dict[int, list[ca.Refund]] = defaultdict(list)
    for r in loaded.refunds:
        refunds_of[r.owner].append(r)
    openings_of: dict[int, list[ca.Opening]] = defaultdict(list)
    for o in loaded.openings:
        openings_of[o.owner].append(o)
    accounts = {
        owner: ca._compute(
            sales_of[owner], payments_of[owner], refunds_of[owner], openings_of[owner]
        )
        for owner in wanted_owners
    }
    return _views(db, agency_id, invoices, accounts, owners, every=True), accounts


def agency_invoices(
    db: Session, agency_id: int, *, live_only: bool = False
) -> tuple[list[InvoiceView], dict[int, AccountTotals]]:
    """Every invoice of the agency with its state today (no lines), and the accounts of their
    clients (G4: « Factures impayées », the home page alerts, the chat). ``live_only``: the
    invoices without a credit note, and only the accounts of their clients (the home page reads
    them on every view: never the agency's whole client accounts). A fixed number of queries,
    whatever the number of invoices and clients; one when there is no invoice."""
    member = aliased(Client)
    wanted = [ClientInvoice.agency_id == agency_id]
    if live_only:
        wanted.append(_live(agency_id))
    rows = db.execute(
        select(ClientInvoice, root_id(member))
        .join(
            member,
            and_(member.agency_id == ClientInvoice.agency_id, member.id == ClientInvoice.client_id),
        )
        .where(*wanted)
        .order_by(ClientInvoice.seq)
    )
    return _states(db, agency_id, list(rows), narrow=live_only)


def _live(agency_id: int) -> Any:
    """SQL condition on ``ClientInvoice``: no credit note cancels it."""
    cancelled = select(ClientCreditNote.invoice_id).where(ClientCreditNote.agency_id == agency_id)
    return ClientInvoice.id.not_in(cancelled)


def invoice_list(
    db: Session, actor: User, query: str = "", page: int = 1, *, today: date | None = None
) -> InvoiceList:
    """« Factures »: every invoice of the agency, the unpaid first (the oldest due first), then
    the paid, then the cancelled; a search by number (FA…, AV…), or by the client's name, code
    or phone. A fixed number of queries, whatever the number of invoices."""
    ca._require(db, actor, "client_invoice_list", utc_now(), None)
    agency_id = actor.agency_id
    day = today or utc_now().date()
    member = aliased(Client)
    found = select(ClientInvoice, root_id(member)).join(
        member,
        and_(member.agency_id == ClientInvoice.agency_id, member.id == ClientInvoice.client_id),
    )
    wanted = [ClientInvoice.agency_id == agency_id]
    text = " ".join(query.split()).upper()
    if text:
        by_note = select(ClientCreditNote.invoice_id).where(
            ClientCreditNote.agency_id == agency_id,
            ClientCreditNote.number.startswith(text, autoescape=True),
        )
        either = [
            ClientInvoice.number.startswith(text, autoescape=True),
            ClientInvoice.id.in_(by_note),
        ]
        roots = ca._matching_roots(agency_id, query)
        if roots is not None:
            either.append(root_id(member).in_(roots))
        wanted.append(or_(*either))
    views, _accounts = _states(db, agency_id, list(db.execute(found.where(*wanted))))
    views = sorted(views, key=_rank(day))
    number = max(1, page)
    shown = _detailed(db, agency_id, views[(number - 1) * PAGE_SIZE : number * PAGE_SIZE])
    ids = {v.owner for v in shown}
    clients = (
        {
            c.id: c
            for c in db.scalars(
                select(Client).where(Client.agency_id == agency_id, Client.id.in_(ids))
            )
        }
        if ids
        else {}
    )
    return InvoiceList(shown, number, len(views), clients, sum(1 for v in shown if v.changed))


# --- credit notes -----------------------------------------------------------------------------


@dataclass(frozen=True)
class CreditNotePage:
    note: ClientCreditNote
    invoice: ClientInvoice
    lines: tuple[ClientInvoiceLine, ...]


def get_credit_note(db: Session, actor: User, note_id: int) -> CreditNotePage:
    ca._require(db, actor, "client_credit_note", utc_now(), None)
    agency_id = actor.agency_id
    note = db.scalars(
        select(ClientCreditNote).where(
            ClientCreditNote.agency_id == agency_id, ClientCreditNote.id == note_id
        )
    ).one_or_none()
    if note is None:
        raise AccountNotFound(INVOICE_NOT_FOUND)
    invoice = _invoice(db, agency_id, note.invoice_id)
    return CreditNotePage(note, invoice, tuple(_lines(db, agency_id, [invoice.id])[invoice.id]))


def _state_of(db: Session, agency_id: int, invoice_id: int) -> None:
    """Raises when the invoice is cancelled already or a cancellation waits for the manager."""
    if _credit_notes(db, agency_id, [invoice_id]):
        raise AccountConflict(ALREADY_CANCELLED)
    if _pending(db, agency_id, [invoice_id]):
        raise AccountConflict(CANCEL_PENDING)


def _issue_credit_note(
    db: Session,
    actor: User,
    invoice: ClientInvoice,
    request: ClientCreditNoteRequest,
    moment: datetime,
    ip: str | None,
) -> ClientCreditNote:
    """Under ``lock_clients``: the credit note of ``invoice``, numbered, and its sales
    released (a sale changed while it was held is matched again, as after a tick)."""
    agency_id = invoice.agency_id
    seq, number = _next_number(db, ClientCreditNote, agency_id, CLIENT_CREDIT_NOTE_PREFIX, moment)
    note = ClientCreditNote(
        agency_id=agency_id, seq=seq, number=number, invoice_id=invoice.id,
        request_id=request.id, issued_on=moment.date(), total=invoice.total,
        reason=request.reason, client_name=invoice.client_name,
        client_phone=invoice.client_phone, client_code=invoice.client_code,
        agency_block=_agency_block(db, agency_id), issued_by_user_id=actor.id, created_at=moment,
    )  # fmt: skip
    ca._insert(db, [note])
    holds = list(
        db.scalars(
            select(ClientInvoiceSale)
            .where(
                ClientInvoiceSale.agency_id == agency_id,
                ClientInvoiceSale.invoice_id == invoice.id,
                ClientInvoiceSale.released_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    )
    for hold in holds:
        hold.released_at, hold.released_by_user_id = moment, actor.id
        hold.released_reason = RELEASE_CREDIT_NOTE
    db.flush()
    released = sorted(h.sale_id for h in holds)
    client_links.recheck_released(db, agency_id, released)
    ca._audit(
        db, audit.CLIENT_CREDIT_NOTE_ISSUED, actor, moment, ip, invoice_id=invoice.id,
        credit_note_id=note.id, number=number, invoice_number=invoice.number,
        total=str(invoice.total), released_sale_ids=released,
    )  # fmt: skip
    return note


def request_credit_note(
    db: Session,
    actor: User,
    invoice_id: int,
    *,
    reason: str,
    request_key: str,
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """« Annuler par un avoir »: the whole invoice is cancelled by a credit note. The
    accountant's waits for the manager; the manager's counts at once (the credit note is
    issued). The same form posted twice returns the request already written."""
    moment = now or utc_now()
    ca._require(db, actor, "request_client_credit_note", moment, ip)
    key = ca.check_request_key(request_key)
    agency_id = actor.agency_id

    def existing() -> Written | None:
        row = ca._by_key(db, ClientCreditNoteRequest, agency_id, key)
        if row is None:
            return None
        if row.invoice_id != invoice_id:
            raise StaleRequestKey(ca.KEY_USED_ELSEWHERE)
        return Written(row, False)

    found = existing()
    if found is not None:
        return found
    clean = ca._reason(reason)
    waits = ca._check_approver(db, actor)
    client_links.lock_clients(db, agency_id)
    found = existing()
    if found is not None:
        return found
    invoice = _invoice(db, agency_id, invoice_id)
    _state_of(db, agency_id, invoice.id)
    row = ClientCreditNoteRequest(
        agency_id=agency_id, invoice_id=invoice.id, reason=clean, needs_approval=waits,
        created_by_user_id=actor.id, request_key=key, created_at=moment,
    )  # fmt: skip
    ca._insert(db, [row])
    ca._audit(
        db, audit.CLIENT_CREDIT_NOTE_REQUESTED, actor, moment, ip, invoice_id=invoice.id,
        request_id=row.id, number=invoice.number, needs_approval=waits,
    )  # fmt: skip
    if not waits:
        _issue_credit_note(db, actor, invoice, row, moment, ip)
    return Written(row, True)


def decide_credit_note(
    db: Session,
    actor: User,
    request_id: int,
    *,
    decision: str,
    note: str = "",
    now: datetime | None = None,
    ip: str | None = None,
) -> Written:
    """The manager approves (the credit note is issued) or rejects (with a reason) a credit
    note the accountant asked for. The same decision posted twice by the same person returns
    the first."""
    moment = now or utc_now()
    ca._require(db, actor, "decide_client_credit_note", moment, ip)
    if not permissions.can_approve_client_correction(actor):
        audit.refused(
            db, "decide_client_credit_note", agency_id=actor.agency_id, actor_user_id=actor.id,
            ip=ip, now=moment,
        )  # fmt: skip
        raise AccountForbidden(ca.NOT_MANAGER)
    if decision not in (DECISION_APPROVE, DECISION_REJECT):
        raise ClientAccountError(BAD_DECISION)
    agency_id = actor.agency_id
    client_links.lock_clients(db, agency_id)
    request = db.scalars(
        select(ClientCreditNoteRequest).where(
            ClientCreditNoteRequest.agency_id == agency_id, ClientCreditNoteRequest.id == request_id
        )
    ).one_or_none()
    if request is None:
        raise AccountNotFound(REQUEST_NOT_FOUND)
    if not request.needs_approval:
        raise AccountConflict(NO_DECISION_NEEDED)
    stored = db.scalars(
        select(ClientCreditNoteDecision)
        .where(
            ClientCreditNoteDecision.agency_id == agency_id,
            ClientCreditNoteDecision.request_id == request.id,
        )
        .execution_options(populate_existing=True)
    ).one_or_none()
    if stored is not None:
        if stored.decision == decision and stored.decided_by_user_id == actor.id:
            return Written(stored, False)
        raise AccountConflict(ALREADY_DECIDED)
    if request.created_by_user_id == actor.id:
        audit.refused(
            db, "decide_own_client_credit_note", agency_id=agency_id, actor_user_id=actor.id,
            ip=ip, now=moment,
        )  # fmt: skip
        raise AccountForbidden(ca.OWN_ITEM)
    try:
        clean = (
            reasons.required_reason(note)
            if decision == DECISION_REJECT
            else reasons.clean_reason(note)
        )
    except reasons.ReasonError as exc:
        raise ClientAccountError(str(exc)) from None
    invoice = _invoice(db, agency_id, request.invoice_id)
    if decision == DECISION_APPROVE and _credit_notes(db, agency_id, [invoice.id]):
        raise AccountConflict(ALREADY_CANCELLED)
    row = ClientCreditNoteDecision(
        agency_id=agency_id, request_id=request.id, decision=decision,
        decided_by_user_id=actor.id, note=clean, created_at=moment,
    )  # fmt: skip
    ca._insert(db, [row])
    ca._audit(
        db, audit.CLIENT_CREDIT_NOTE_DECIDED, actor, moment, ip, request_id=request.id,
        invoice_id=invoice.id, decision=decision,
    )  # fmt: skip
    if decision == DECISION_APPROVE:
        _issue_credit_note(db, actor, invoice, request, moment, ip)
    return Written(row, True)


@dataclass(frozen=True)
class WaitingNote:
    """A credit note the accountant asked for, waiting for the manager."""

    request: ClientCreditNoteRequest
    invoice: ClientInvoice
    client: Client  # the active client the invoice's client stands for


def waiting_requests(db: Session, actor: User) -> list[WaitingNote]:
    """« À approuver »: the credit notes that wait for the manager. Two queries."""
    ca._require(db, actor, "client_account_waiting", utc_now(), None)
    agency_id = actor.agency_id
    member = aliased(Client)
    root = aliased(Client)
    rows = db.execute(
        select(ClientCreditNoteRequest, ClientInvoice, root)
        .join(
            ClientInvoice,
            and_(
                ClientInvoice.agency_id == ClientCreditNoteRequest.agency_id,
                ClientInvoice.id == ClientCreditNoteRequest.invoice_id,
            ),
        )
        .join(
            member,
            and_(member.agency_id == ClientInvoice.agency_id, member.id == ClientInvoice.client_id),
        )
        .join(root, and_(root.agency_id == member.agency_id, root.id == root_id(member)))
        .outerjoin(
            ClientCreditNoteDecision,
            and_(
                ClientCreditNoteDecision.agency_id == ClientCreditNoteRequest.agency_id,
                ClientCreditNoteDecision.request_id == ClientCreditNoteRequest.id,
            ),
        )
        .where(
            ClientCreditNoteRequest.agency_id == agency_id,
            ClientCreditNoteRequest.needs_approval.is_(True),
            ClientCreditNoteDecision.id.is_(None),
        )
        .order_by(ClientCreditNoteRequest.id)
    )
    return [WaitingNote(r, i, c) for r, i, c in rows]


def printed_block(block: Mapping[str, Any]) -> dict[str, str]:
    """The agency's details as stored on a document, only the strings (a stored JSON)."""
    return {str(k): str(v) for k, v in block.items() if isinstance(v, str) and v}


__all__ = [
    "Candidate",
    "CreditNotePage",
    "InvoiceList",
    "InvoicePage",
    "InvoiceView",
    "NewInvoice",
    "SaleToday",
    "WaitingNote",
    "agency_invoices",
    "candidates",
    "create_invoice",
    "decide_credit_note",
    "differences",
    "duplicate_text",
    "get_credit_note",
    "get_invoice",
    "invoice_list",
    "invoiced_sales",
    "invoices_of",
    "live_holds",
    "new_invoice",
    "printed_block",
    "printed_tickets",
    "request_credit_note",
    "waiting_requests",
]

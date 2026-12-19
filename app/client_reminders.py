"""Prepared reminders to clients (phase G, slice G5; decision 8: « the app prepares the message;
a person sends it »). For one client, the text of a reminder of its unpaid invoices, which the
accountant copies or prints and sends herself. **The application sends nothing**: no e-mail, no
SMS, no call; nothing here writes.

Built from the very rows of « Factures impayées » (``client_reports.row_today`` and
``is_apart``, on the client's account as its page reads it):

* what is asked is **today's** remaining on each invoice (``remaining_today``, from the
  account's lines), never the printed total;
* an invoice to cancel by a credit note (« À annuler par un avoir »), or whose credit note waits
  for the manager, is **left out** (listed apart for the accountant, never in the text);
* the line of a sale that waits for a person (« vente à vérifier », ``provisional``) is skipped
  entirely: neither its amount nor its tickets; the page says how many;
* a sale said paid at the counter (``said_paid``) keeps its line (the debt stays owed, plan 17
  §3); « Dite payée au comptoir : enregistrez le paiement reçu » speaks to the accountant, so it
  is shown next to the line on the page only, never in the text or the letter the client gets;
* each invoice's number, date, due date and remaining, the overdue ones first, and the total.

Manager and accountant only (``permissions.can_record_client_payment``, through
``client_accounts.get_account``: an agent gets ``AccountForbidden`` and a ``permission_denied``
audit event); a client of another agency is ``AccountNotFound``, a merged one
``AccountConflict`` (the page sends the reader to the client kept). Every query filters on the
agency explicitly, on top of row-level security; a fixed number of queries, whatever the
number of invoices. P.B only, never a cost or a profit.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_reports as cr
from app.clock import utc_now
from app.formatting import date_fr, money_fr
from app.models import Client, ClientInvoice, User
from app.partner_ledger import ZERO

SUBJECT = "Objet : relance de factures impayées"
ALREADY_PAID = "Si vous avez déjà réglé, merci de ne pas tenir compte de ce message."
QUOTE_NUMBER = "Merci d'indiquer le numéro de la facture avec votre paiement."
# Unicode isolates around a name in the plain text (FSI … PDI): an Arabic name keeps its own
# direction inside a French sentence, in a chat or an e-mail the text is pasted into
_FSI, _PDI = "\u2068", "\u2069"


def _isolated(name: str) -> str:
    """``name`` in one FSI … PDI pair, without any control or format character (Cc, Cf) it may
    have been stored with: a PDI inside would close the isolate early, an override (U+202E)
    would reorder the rest of the message once pasted."""
    kept = "".join(c for c in name if unicodedata.category(c) not in ("Cc", "Cf"))
    return f"{_FSI}{kept}{_PDI}"


def _days(n: int) -> str:
    return f"{n} jour" if n == 1 else f"{n} jours"


@dataclass(frozen=True)
class Reminder:
    """What one client is reminded of on ``today``."""

    client: Client
    rows: tuple[cr.UnpaidRow, ...]  # overdue first (the most late first), then by due date
    apart: tuple[cr.UnpaidRow, ...]  # to cancel, or a credit note waiting: never reminded
    provisional: int  # sales waiting for a person, left out of every row
    balance: Decimal  # the account's balance today (everything owed, invoiced or not)
    today: date
    block: Mapping[str, str]  # the agency's details, as printed on its documents
    currency: str = "MRU"
    opening: Decimal = ZERO  # what the opening balance still owes (G6), in ``outside``

    @property
    def empty(self) -> bool:
        return not self.rows

    @property
    def total(self) -> Decimal:
        return sum((r.remaining for r in self.rows), ZERO)

    @property
    def overdue(self) -> int:
        return sum(1 for r in self.rows if r.days_overdue > 0)

    @property
    def said_paid(self) -> int:
        return sum(1 for r in self.rows if r.said_paid)

    @property
    def outside(self) -> Decimal:
        """What the account owes besides these invoices (sales not invoiced, cash given back
        beyond what a sale allows, invoices left out, the opening balance): the reminder does
        not ask for it."""
        return max(ZERO, self.balance - self.total)

    @property
    def text(self) -> str:
        """The plain text to copy, in French; empty when there is nothing to remind."""
        return reminder_text(self)


def line_text(row: cr.UnpaidRow, currency: str) -> str:
    inv: ClientInvoice = row.invoice
    parts = [f"Facture {inv.number} du {date_fr(inv.issued_on)}", f"échéance {date_fr(inv.due_on)}"]
    if row.days_overdue > 0:
        parts.append(f"en retard de {_days(row.days_overdue)}")
    return f"- {', '.join(parts)} : reste {money_fr(row.remaining)} {currency}"


def _pay_lines(block: Mapping[str, str]) -> list[str]:
    out = []
    if block.get("bank_name") or block.get("bank_account"):
        bank = f"Banque : {block.get('bank_name', '')}".rstrip(" :")
        if block.get("bank_account"):
            bank = f"{bank} · Compte : {block['bank_account']}"
        out.append(bank)
    for key, label in (("bankily", "Bankily"), ("masrvi", "Masrvi"), ("sedad", "Sedad")):
        if block.get(key):
            out.append(f"{label} : {block[key]}")
    return out


def reminder_text(found: Reminder) -> str:
    """The reminder as plain text (pure): what the accountant copies into a message."""
    if found.empty:
        return ""
    cur = found.currency
    agency = found.block.get("name", "")
    client = found.client
    out = [
        SUBJECT,
        "",
        f"Bonjour {_isolated(client.name)},",
        "",
        f"Sauf erreur de notre part, au {date_fr(found.today)}, les factures suivantes ne sont "
        "pas encore entièrement réglées :",
        "",
    ]
    out += [line_text(row, cur) for row in found.rows]
    out += ["", f"Total restant dû : {money_fr(found.total)} {cur}", ""]
    pay = _pay_lines(found.block)
    if pay:
        out += ["Pour payer :", *(f"- {x}" for x in pay), QUOTE_NUMBER, ""]
    out += [ALREADY_PAID, "", "Cordialement,", _isolated(agency)]
    if found.block.get("phones"):
        out.append(f"Tél. : {found.block['phones']}")
    out.append(f"Code client : {client.code}")
    return "\n".join(out)


def _order(row: cr.UnpaidRow) -> tuple[bool, int, date, int]:
    return (row.days_overdue == 0, -row.days_overdue, row.invoice.due_on, row.invoice.seq)


def prepare_reminder(
    db: Session, actor: User, client_id: int, *, today: date | None = None
) -> Reminder:
    """The reminder of an active client of the actor's agency on ``today``."""
    day = today or utc_now().date()
    acc = ca.get_account(db, actor, client_id)
    rows: list[cr.UnpaidRow] = []
    apart: list[cr.UnpaidRow] = []
    provisional = 0
    for v in ci.invoices_of(db, actor, acc):
        if not v.live:
            continue
        row = cr.row_today(v, acc.totals, day)
        if cr.is_apart(v):
            apart.append(row)
            continue
        provisional += row.provisional
        if row.remaining > 0:
            rows.append(row)
    rows.sort(key=_order)
    apart.sort(key=lambda r: r.invoice.seq)
    block = ci._agency_block(db, actor.agency_id)
    return Reminder(
        client=acc.client,
        rows=tuple(rows),
        apart=tuple(apart),
        provisional=provisional,
        balance=acc.balance,
        today=day,
        block=block,
        opening=acc.opening_owed,
    )


__all__ = [
    "ALREADY_PAID",
    "SUBJECT",
    "Reminder",
    "line_text",
    "prepare_reminder",
    "reminder_text",
]

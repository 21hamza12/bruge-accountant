"""Chat lookups on the client accounts (phase G, slice G4): what a client owes, the unpaid and
overdue invoices, and a client's statement figures. Registered in ``app.chat.tools.TOOLS`` (the
module is imported there, before « help »), under the same rules as every other lookup:

* read-only, run with the logged-in person's rights: the manager and the accountant
  (``permissions.can_record_client_payment``, the rule of the client pages); an agent gets the
  plain "not available" reply, a handler called directly checks again (``tools.tool``);
* the agency and the user come from ``ChatContext``, never from the message; every service used
  is the pages' (``client_accounts``, ``client_invoices``, ``client_reports``), which filter on
  the agency on top of row-level security;
* P.B figures only: a client account never holds a cost or a profit;
* a client is named by text (``client``, at most ``MAX_CLIENT_ARG`` characters), matched in
  Python against the agency's clients (their names, those of the clients merged into them, and
  their codes): the text never reaches a query. No match, or several, is answered so (the
  candidates are listed in the lines, at most ``MAX_ITEMS``);
* lists are bounded (``MAX_ITEMS`` rows, the rest is a link to the screen);
* names, phones and typed references go to the lines only, never to ``data``: ``data`` holds
  ids, counts, ISO dates and amounts as plain two-decimal strings; ``ai_prompt.sanitize`` lets
  the counts, dates and amounts through to a model, not the client and invoice ids. A client's
  name is a record, shown as data, never read as an instruction;
* a refusal of the client services (``ClientAccountError``: a merged client, a bad period) is
  the tool's normal refusal, its French message.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from sqlalchemy import select

from app import client_accounts as ca
from app import client_invoices as ci
from app import client_reports as cr
from app import permissions
from app.chat import reply as r
from app.chat.reply import Line, Reply
from app.chat.text import words
from app.chat.tools import MAX_ITEMS, ChatContext, Param, _amount, _currency, _days, tool
from app.client_accounts import ClientAccountError
from app.client_links import root_id
from app.formatting import date_fr, money_fr
from app.models import Client

NO_CLIENT = "Aucun client ne correspond à ce nom."
SEVERAL_CLIENTS = "Plusieurs clients correspondent à ce nom : lequel ?"
MIN_PART = 3  # letters of a name searched inside the clients' names


def _key(text: str) -> str:
    return " ".join(words(text))


def clients_named(ctx: ChatContext, name: str) -> list[Client]:
    """The active clients of the user's agency that ``name`` designates: the same name or code
    (a client merged into one stands for it), else the clients whose name holds it. Two queries;
    the text is never in them."""
    agency_id = ctx.user.agency_id
    wanted = _key(name)
    if not wanted:
        return []
    rows = list(
        ctx.db.execute(
            select(Client.name, Client.code, root_id()).where(Client.agency_id == agency_id)
        )
    )
    exact = {int(root) for n, code, root in rows if wanted in (_key(n), _key(code))}
    found = exact or (
        {int(root) for n, _c, root in rows if wanted in _key(n)}
        if len(wanted) >= MIN_PART
        else set()
    )
    if not found:
        return []
    clients = ctx.db.scalars(
        select(Client).where(
            Client.agency_id == agency_id,
            Client.id.in_(sorted(found)),
            Client.merged_into_id.is_(None),
        )
    )
    return sorted(clients, key=lambda c: (c.name.casefold(), c.id))


def _not_one(tool_name: str, found: list[Client]) -> Reply:
    if not found:
        return r.reply(
            tool_name,
            r.say(NO_CLIENT),
            r.link("Voir les comptes clients", "/client-accounts"),
            found=False,
            matches=0,
        )
    lines = [r.say(SEVERAL_CLIENTS)]
    lines += [r.link(f"{c.name} ({c.code})", f"/client-accounts/{c.id}") for c in found[:MAX_ITEMS]]
    if len(found) > MAX_ITEMS:
        lines.append(r.link(f"… et {len(found) - MAX_ITEMS} autre(s)", "/client-accounts"))
    return r.reply(tool_name, *lines, found=False, matches=len(found))


def _balance_words(balance: Any, cur: str) -> str:
    if balance > 0:
        return f"le client doit {money_fr(balance)} {cur}"
    if balance < 0:
        return f"crédit du client : {money_fr(-balance)} {cur}"
    return "compte soldé"


@tool(
    "client_balance",
    "Ce que doit un client, son plus ancien impayé et ses factures impayées (gérant et comptable).",
    permissions.can_record_client_payment,
    examples=("solde du client Client Test", "combien doit le client Client Test"),
    params=(Param("client", "client", "le nom ou le code du client", required=True),),
)
def client_balance(ctx: ChatContext, args: Mapping[str, Any]) -> Reply:
    found = clients_named(ctx, args["client"])
    if len(found) != 1:
        return _not_one("client_balance", found)
    client = found[0]
    try:
        acc = ca.get_account(ctx.db, ctx.user, client.id)
        views = [v for v in ci.invoices_of(ctx.db, ctx.user, acc) if v.live]
    except ClientAccountError as exc:
        return r.refuse(r.INVALID, r.say(str(exc)), tool="client_balance")
    rows = [cr.row_today(v, acc.totals, ctx.today) for v in views if not cr.is_apart(v)]
    unpaid = [x for x in rows if x.remaining > 0]
    overdue = [x for x in unpaid if x.days_overdue > 0]
    t = acc.totals
    cur = _currency(ctx)
    lines = [r.say(f"Compte de {client.name} ({client.code}) : {_balance_words(t.balance, cur)}.")]
    data: dict[str, Any] = {
        "found": True,
        "client_id": client.id,
        "balance": _amount(t.balance),
        "credit": _amount(t.credit),
        "invoices_unpaid": len(unpaid),
        "invoices_overdue": len(overdue),
        "said_paid": len(t.said_paid),
        "to_correct": len(t.to_correct),
    }
    if t.oldest_unpaid is not None:
        age = (ctx.today - t.oldest_unpaid).days
        lines.append(r.say(f"Plus ancien impayé : le {date_fr(t.oldest_unpaid)} ({_days(age)})."))
        data["oldest_unpaid"] = t.oldest_unpaid.isoformat()
        data["days_old"] = age
    if unpaid:
        lines.append(r.say(f"{len(unpaid)} facture(s) impayée(s), dont {len(overdue)} échue(s)."))
    if t.said_paid:
        lines.append(
            r.say(f"{len(t.said_paid)} vente(s) dite(s) payée(s) au comptoir sans paiement.")
        )
    if t.to_correct:
        lines.append(
            r.say(f"{len(t.to_correct)} vente(s) avec un billet annulé : prix à corriger.")
        )
    lines.append(r.link("Ouvrir le compte", f"/client-accounts/{client.id}"))
    lines.append(r.link("Situation de client", f"/client-reports/clients/{client.id}/situation"))
    return r.reply("client_balance", *lines, **data)


@tool(
    "client_unpaid_invoices",
    "Les factures clients impayées, les plus en retard d'abord, et celles à annuler par un avoir "
    "(gérant et comptable).",
    permissions.can_record_client_payment,
    examples=("factures impayées", "factures en retard"),
    params=(Param("late", "flag", "seulement les factures échues"),),
)
def client_unpaid_invoices(ctx: ChatContext, args: Mapping[str, Any]) -> Reply:
    try:
        found = cr.unpaid_invoices(ctx.db, ctx.user, today=ctx.today, details=False)
    except ClientAccountError as exc:
        return r.refuse(r.INVALID, r.say(str(exc)), tool="client_unpaid_invoices")
    clients = {g.client.id: g.client for g in found.groups}
    every = sorted(found.rows, key=lambda x: (-x.days_overdue, x.invoice.due_on, x.invoice.seq))
    shown = [x for x in every if x.days_overdue > 0] if args.get("late") else every
    to_cancel = len(found.apart)
    cur = _currency(ctx)
    data: dict[str, Any] = {
        "count": len(found.rows),
        "overdue": found.overdue,
        "to_cancel": to_cancel,
        "remaining": _amount(found.remaining),
    }
    lines: list[Line] = []
    if not found.rows:
        lines.append(r.say("Aucune facture client impayée."))
    else:
        lines.append(
            r.say(
                f"{len(found.rows)} facture(s) impayée(s), dont {found.overdue} échue(s) : "
                f"{money_fr(found.remaining)} {cur} restent dus aujourd'hui."
            )
        )
    for x in shown[:MAX_ITEMS]:
        owner = clients.get(x.view.owner)
        who = f"{owner.name} ({owner.code})" if owner is not None else x.invoice.client_code
        when = (
            "en retard de " + _days(x.days_overdue)
            if x.days_overdue
            else f"échéance le {date_fr(x.invoice.due_on)}"
        )
        flag = " · dite payée au comptoir" if x.said_paid else ""
        lines.append(
            r.link(
                f"{x.invoice.number} · {who} · reste {money_fr(x.remaining)} {cur} · {when}{flag}",
                f"/client-invoices/{x.invoice.id}",
            )
        )
    if len(shown) > MAX_ITEMS:
        lines.append(r.link(f"… et {len(shown) - MAX_ITEMS} autre(s)", "/client-reports/unpaid"))
    if to_cancel:
        lines.append(
            r.say(f"{to_cancel} facture(s) à annuler par un avoir (hors total, à ne pas relancer).")
        )
    lines.append(r.link("Voir les factures impayées", "/client-reports/unpaid"))
    data["invoices"] = [
        {
            "invoice_id": x.invoice.id,
            "client_id": x.view.owner,
            "remaining": _amount(x.remaining),
            "due": x.invoice.due_on.isoformat(),
            "days_late": x.days_overdue,
        }
        for x in shown[:MAX_ITEMS]
    ]
    return r.reply("client_unpaid_invoices", *lines, **data)


@tool(
    "client_statement",
    "La situation d'un client sur une période : solde au début, débits, crédits, solde à la fin, "
    "et le lien vers la page et son fichier Excel (gérant et comptable).",
    permissions.can_record_client_payment,
    examples=("situation de Client Test",),
    params=(
        Param("client", "client", "le nom ou le code du client", required=True),
        Param("start", "day", "le premier jour (par défaut le début du compte)"),
        Param("end", "day", "le dernier jour (par défaut aujourd'hui)"),
    ),
)
def client_statement(ctx: ChatContext, args: Mapping[str, Any]) -> Reply:
    found = clients_named(ctx, args["client"])
    if len(found) != 1:
        return _not_one("client_statement", found)
    client = found[0]
    start: date | None = args.get("start")
    end: date | None = args.get("end")
    try:
        page = cr.client_situation(
            ctx.db, ctx.user, client.id, start=start, end=end, today=ctx.today
        )
    except ClientAccountError as exc:
        return r.refuse(r.INVALID, r.say(str(exc)), tool="client_statement")
    s = page.situation
    cur = _currency(ctx)
    query = f"du={s.start.isoformat()}&au={s.end.isoformat()}"
    base = f"/client-reports/clients/{client.id}/situation"
    lines = [
        r.say(f"Situation de {client.name} ({client.code}) {cr.period_text(s)}."),
        r.say(
            f"Solde au début {money_fr(s.opening)} · débits {money_fr(s.debits)} · crédits "
            f"{money_fr(s.credits)} · solde à la fin {money_fr(s.closing)} {cur}."
        ),
        r.link("Voir la situation", f"{base}?{query}"),
        r.button(
            "Télécharger la situation (Excel)",
            f"/client-reports/clients/{client.id}/situation.xlsx?{query}",
        ),
    ]
    return r.reply(
        "client_statement",
        *lines,
        found=True,
        client_id=client.id,
        start=s.start.isoformat(),
        end=s.end.isoformat(),
        opening=_amount(s.opening),
        debits=_amount(s.debits),
        credits=_amount(s.credits),
        closing=_amount(s.closing),
        lines=len(s.movements),
        invoices=len(page.invoices),
    )


__all__ = ["client_balance", "client_statement", "client_unpaid_invoices", "clients_named"]

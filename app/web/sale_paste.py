"""From pasted Amadeus text to prefilled sale forms (B6 wiring). Nothing here writes.

``read_paste`` parses the text with ``parse_pnr_text`` and ``proposed_sales`` against the agency's
active partners plus their **approved** aliases, and turns each proposed sale into a ``SaleForm``
(``source="paste"``). The agency of such a form is a question the agent must answer
(``sale_forms.ASK_AGENCY``): the reader only suggests, and an unanswered question blocks the
read-back and the confirm on the server. The pasted text is never stored, logged or audited; only
what the agent confirms in the form is. Tickets issued before today are not proposed (a late
ticket is typed by hand), and a proposal without a client name is prefilled « CLIENT » (owner,
29 Oct 2026, decision 25 of docs/design/02-open-decisions.md).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

from sqlalchemy.orm import Session

from app import direct_label, partner_aliases, partners
from app.formatting import money
from app.issue_sig import IssueSigner
from app.parsing.pnr import MAX_TEXT_BYTES, parse_pnr_text
from app.parsing.pnr_sales import ProposedSale, proposed_sales
from app.sales_rules import DEFAULT_CLIENT
from app.web.sale_forms import DIRECT, SOURCE_PASTE, SOURCE_SCREENSHOT, SaleForm, TicketForm

TEXT_FIELD = "pnr_text"
EMPTY = "Collez le texte Amadeus de la réservation."
TOO_LONG = f"Texte trop long : {MAX_TEXT_BYTES // 1024} Ko au plus."
NOTHING = "Aucune vente lisible dans ce texte : vérifiez que vous avez copié tout l'écran."
W_NO_ISSUE_DATE = (
    "Date d'émission illisible : la vente sera classée à la journée d'aujourd'hui, "
    "sauf si le gérant ou la comptable choisit une autre journée."
)
# Tickets issued before today are not read (owner, 29 Oct 2026: decision 25): a late ticket is
# typed by hand. One notice names them; it replaces the old "Date d'émission ancienne" notice.
W_OLD_TICKETS = "{n} billet(s) émis avant aujourd'hui ignoré(s) : {docs}"
W_PB_PARTIAL = (
    "P.B lu sur la réservation entière : vérifiez qu'il ne compte pas les billets ignorés"
)
W_SOME_NO_ISSUE_DATE = "Billet {doc} : date d'émission illisible (ignorée pour la journée)."


@dataclass(frozen=True)
class Proposal:
    sale: ProposedSale
    form: SaleForm
    rp_sign: str | None


@dataclass(frozen=True)
class PasteResult:
    proposals: list[Proposal]
    reader_warnings: tuple[str, ...]
    error: str = ""


def check_text(raw: object) -> str:
    """The French message for text that must not be parsed (missing, empty, over 16 KB), or ''."""
    if not isinstance(raw, str) or not raw.strip():
        return EMPTY
    if len(raw.encode("utf-8", "replace")) > MAX_TEXT_BYTES:
        return TOO_LONG
    return ""


def _ag_fields(sale: ProposedSale) -> tuple[str, str]:
    """``(ag_proposed, ag_match)`` of a proposed sale: what the agent is asked about. The answer
    itself is never pre-filled, not even for an exact match: the agent confirms every sale."""
    if sale.ag_kind == "direct":
        proposed = DIRECT
    elif sale.ag_kind == "partner" and sale.partner_id is not None:
        proposed = str(sale.partner_id)
    elif sale.suggested_partner_id is not None:
        return str(sale.suggested_partner_id), "close"
    else:
        return "", sale.agency_match
    return proposed, sale.agency_match


def _signature(signer: IssueSigner | None, doc: str, day: date | None) -> str:
    return signer.sign(doc, day) if signer is not None and day is not None else ""


def form_from_sale(
    sale: ProposedSale,
    reader_warnings: tuple[str, ...] = (),
    source: str = SOURCE_PASTE,
    signer: IssueSigner | None = None,
) -> SaleForm:
    proposed, match = _ag_fields(sale)
    day = sale.issue_day
    return SaleForm(
        tickets=[
            TicketForm(
                doc_number=t.doc_number,
                airline=t.airline,
                total_doc=money(t.total_doc) if t.total_doc is not None else "",
                pax_name=t.pax_name,
                pax_type=t.pax_type,
                rloc=t.rloc,
                trnc=t.trnc,
                issue_date=t.issue_date.isoformat() if t.issue_date else "",
                issue_sig=_signature(signer, t.doc_number, t.issue_date),
            )
            for t in sale.tickets
        ]
        or [TicketForm()],
        pb=money(sale.pb) if sale.pb is not None else "",
        # « CLIENT » only for a booking read as a direct sale: an unknown agency may still be
        # answered "partner" (no client needed); the server stores « CLIENT » for any direct sale
        clt=sale.clt or (DEFAULT_CLIENT if sale.ag_kind == "direct" else ""),
        ap=sale.ap or "",
        staff_sign=sale.staff_sign or "",
        source=source,
        ag_proposed=proposed,
        ag_text=sale.agency_text or "",
        pb_read=money(sale.pb) if sale.pb is not None else "",
        ag_match=match,
        day=day.isoformat() if day else "",
        notices=[*reader_warnings, *sale.warnings, *_date_notices(sale)],
    )


def _date_notices(sale: ProposedSale) -> list[str]:
    """What the agent is told when a ticket's issue date could not be read (the sale then goes to
    today, as before)."""
    if sale.issue_day is None:
        return [W_NO_ISSUE_DATE] if sale.tickets else []
    return [
        W_SOME_NO_ISSUE_DATE.format(doc=t.doc_number) for t in sale.tickets if t.issue_date is None
    ]


def _issued_today_or_later(
    sales: list[ProposedSale], today: date
) -> tuple[list[ProposedSale], list[str]]:
    """The proposals without their tickets issued before ``today``, and the numbers of those
    tickets. A proposal left without tickets is dropped; a ticket with no readable date stays. A
    proposal that lost some tickets but keeps the RM price of the booking says the price may count
    them (``W_PB_PARTIAL``)."""
    kept: list[ProposedSale] = []
    old: list[str] = []
    for sale in sales:
        recent = tuple(t for t in sale.tickets if t.issue_date is None or t.issue_date >= today)
        old.extend(t.doc_number for t in sale.tickets if t not in recent)
        if not recent:
            continue
        if len(recent) == len(sale.tickets):
            kept.append(sale)
            continue
        warnings = (*sale.warnings, W_PB_PARTIAL) if sale.pb is not None else sale.warnings
        kept.append(replace(sale, tickets=recent, warnings=warnings))
    return kept, list(dict.fromkeys(old))


def read_paste(
    db: Session,
    agency_id: int,
    text: str,
    source: str = SOURCE_PASTE,
    nothing: str = NOTHING,
    signer: IssueSigner | None = None,
    today: date | None = None,
) -> PasteResult:
    """Parse ``text`` (already checked with ``check_text``) for this agency. ``source`` labels the
    forms (``paste``, or ``screenshot`` for the transcript of an image). With ``signer`` every issue
    date read is signed (see ``app/issue_sig.py``). With ``today`` (every caller passes it) the
    tickets issued before it are not proposed, and one notice names them (owner, decision 25);
    when every ticket is old, that notice is the whole answer."""
    reading = parse_pnr_text(text, transcript=source == SOURCE_SCREENSHOT)
    names = [(p.id, p.name) for p in partners.list_active(db, agency_id)]
    aliases = partner_aliases.approved_pairs(db, agency_id)
    label = direct_label.direct_label(db, agency_id)
    sales = proposed_sales(reading, names, aliases, label)
    warnings = reading.warnings
    if today is not None and sales:
        sales, old = _issued_today_or_later(sales, today)
        if old:
            notice = W_OLD_TICKETS.format(n=len(old), docs=", ".join(old))
            if not sales:  # every ticket is old: that notice only
                return PasteResult([], (), notice)
            warnings = (notice, *warnings)
    if not sales:
        return PasteResult([], warnings, nothing)
    return PasteResult(
        [
            Proposal(s, form_from_sale(s, warnings, source, signer), reading.agent_sign)
            for s in sales
        ],
        warnings,
    )


def matching_sign(rp_sign: str | None, signs: list[str]) -> str | None:
    """The one known sign the RP sign (``SV``) stands for (``0004SV``), else None."""
    if not rp_sign:
        return None
    wanted = rp_sign.strip().upper()
    found = [
        s for s in signs if s.upper() == wanted or (len(wanted) >= 2 and s.upper().endswith(wanted))
    ]
    return found[0] if len(found) == 1 else None

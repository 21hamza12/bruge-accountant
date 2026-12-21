"""The signed-in home page: a dashboard for managers, a work list for staff.

``GET /?date=YYYY-MM-DD``; without a date, the manager gets the agency's newest report day and
staff get the newest day with a ticket on their own signs (the agency's newest only when they
have none). Visibility
(docs/phase2-plan.md, decision 5): a manager sees every ticket of the agency; staff see only the
tickets of the staff signs linked to them, whatever date they ask for. The agency always comes
from the session, never from the request.

The manager and the accountant also get the partner accounts that are overdue or due soon and the
refunds proposed from the Amadeus report waiting for a decision (``app.partner_alerts``, phase F4:
a constant number of queries whatever the number of partners), and the client invoices overdue,
due within three days or to cancel, and what waits for the manager on the client accounts
(``app.client_alerts``, phase G4: counts only, a constant number of queries). Staff never get
them.

Above « Résumé du matin », the manager and the accountant get « Aujourd'hui »: the sales filed
under today as the day page counts them (``morning_summary.TodayFigures``); cost, profit and
margin for the manager only. Staff get no total of several sales, so no such block.

Phase I: both pages open on a hero (``_home_hero.html``): a composer that posts to the existing
``POST /chat`` (a plain form; the chat answers and redirects to ``/chat``), example questions taken
from the chat's own registry, three quick actions chosen by role, and the person's own questions
of today (``chat.store.recent_questions``: one more statement, only for who may chat).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import client_alerts, morning_summary, partner_alerts, permissions, sales
from app.chat import store as chat_store
from app.chat.tools import TOOLS, tools_for
from app.clock import Clock
from app.comparison import normalise_doc
from app.dashboard import chart_bars, is_cancelled, summarize
from app.models import User
from app.parsing.pnr import MAX_TEXT_BYTES
from app.repository import tickets_for_day
from app.web.deps import AuthContext, current_user, get_clock, get_session
from app.web.pages import page
from app.web.params import DayParam, parse_day
from app.web.shell import ACTIVE_HOME, Shell, shell_context

router = APIRouter()

STAFF_LIST_LIMIT = 50  # rows in the staff member's "Billets à saisir" list
NO_STORE = {"Cache-Control": "no-store"}
# The example prompts under the home composer: the first example of each of these chat tools that
# the user may use, in this order (the chat's own registry, so a prompt is always one it answers).
# An agent asks about their own tickets; the manager and the accountant, who see every sign, about
# what blocks and what is unpaid.
HINT_TOOLS = ("list_sales", "open_flags", "help")
HINT_TOOLS_ALL_SIGNS = ("open_flags", "client_unpaid_invoices", "help")


def composer_hints(user: User) -> tuple[str, ...]:
    """Two or three one-click questions the chat's rules answer for this user (no model)."""
    allowed = {t.name for t in tools_for(user)}
    wanted = HINT_TOOLS_ALL_SIGNS if permissions.sees_all_signs(user) else HINT_TOOLS
    return tuple(TOOLS[n].examples[0] for n in wanted if n in allowed and TOOLS[n].examples)


def _composer_context(db: Session, shell: Shell, now: datetime) -> dict[str, Any]:
    """The hero's composer and « Discussions récentes »: only for who may chat. The questions are
    the person's own, of today (``chat_store.recent_questions``: one query, agency and user from
    the session)."""
    if not shell.can_chat:
        return {"hints": (), "recent_questions": []}
    return {
        "hints": composer_hints(shell.user),
        "recent_questions": chat_store.recent_questions(db, shell.user, now),
        "max_paste_chars": MAX_TEXT_BYTES,
    }


def _manager_context(db: Session, shell: Shell, day: date | None, today: date) -> dict[str, Any]:
    summary = summarize(tickets_for_day(db, shell.agency.id, day)) if day else None
    partners_late = partner_alerts.partner_alerts(db, shell.user, today)
    clients_late = client_alerts.client_alerts(db, shell.user, today)
    return {
        "day": day,
        "summary": summary,
        "bars": chart_bars(summary.airlines) if summary else (),
        "owners": shell.owners,
        "partner_alerts": partners_late,
        "client_alerts": clients_late,
        "morning": morning_summary.morning_summary(
            db, shell.user, today, partner=partners_late, client=clients_late
        ),
    }


def _staff_context(db: Session, shell: Shell, day: date | None) -> dict[str, Any]:
    """The staff member's day: their tickets of the report, the sales they entered (the same
    signs, the same day) and the report tickets that no sale holds yet. No total of cost: an
    agent sees each ticket's cost, never their sum (``permissions.can_see_totals``, owner's
    decision of 30 Oct 2026), so the day summary is not even computed here."""
    mine = (
        tickets_for_day(db, shell.agency.id, day, shell.my_signs) if day and shell.my_signs else []
    )
    my_sales = (
        sales.sales_for_day_within(db, shell.user, day, shell.my_signs)
        if day is not None and shell.my_signs
        else []
    )
    # A report ticket is entered when any active sale of the agency holds it (the comparison's
    # rule): a sale typed by the manager, or under another sign, is not "à saisir" here.
    issued = [t for t in mine if not is_cancelled(t)]
    keys = [normalise_doc(t.ticket_no, t.airline) or t.ticket_no for t in issued]
    sold = sales.active_ticket_lookup(db, shell.agency.id, keys) if keys else {}
    missing = [t for t, key in zip(issued, keys, strict=True) if key not in sold]
    return {
        "day": day,
        "report_tickets": len(issued),  # a count, not money: cancelled lines left out
        "sale_count": len(my_sales),
        "missing": missing[:STAFF_LIST_LIMIT],
        "missing_count": len(missing),
        "hidden_count": max(0, len(missing) - STAFF_LIST_LIMIT),
    }


@router.get("/")
def home(
    db: Annotated[Session, Depends(get_session)],
    auth: Annotated[AuthContext, Depends(current_user)],
    clock: Annotated[Clock, Depends(get_clock)],
    day: DayParam = None,
) -> Response:
    requested = parse_day(day)
    context = shell_context(db, auth, ACTIVE_HOME)
    shell: Shell = context["shell"]
    chosen = requested or shell.latest_day
    now = clock()
    if shell.sees_all:  # accountants intentionally get the manager dashboard
        extra = _manager_context(db, shell, chosen, now.date())
        template = "home_manager.html"
    else:
        extra = _staff_context(db, shell, chosen)
        template = "home_staff.html"
    return page(template, headers=NO_STORE, **context, **extra, **_composer_context(db, shell, now))

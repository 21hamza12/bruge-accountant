"""« Conseil de la semaine » (phase H, slice H4), for the manager only.

``GET /weekly-advice`` shows the advice stored for the last complete week, if any, with the
button « Demander le conseil de la semaine »; ``POST /weekly-advice`` (CSRF, rate-limited by
``WEEKLY_ADVICE_USER``) asks for it, or with ``regenerate=1`` asks once more. Asking again the
same week shows the stored advice and calls nothing. Calls to the model are also capped per agency
(one a minute, five a day: ``app.weekly_advice``), with a plain message when spent. The accountant
and the agents get the 403 page and a ``permission_denied`` audit event: the payload holds the
profit. ``no-store``.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import weekly_advice
from app.auth import ratelimit
from app.models import WeeklyAdvice
from app.settings import Settings
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, require_permission
from app.web.pages import page
from app.web.sale_pages import Db, Now, Posted, throttle
from app.web.shell import ACTIVE_SALES_REPORT, shell_context

router = APIRouter(prefix="/weekly-advice", dependencies=[Depends(csrf_protect)])

NO_STORE = {"Cache-Control": "no-store"}
Manager = Annotated[AuthContext, Depends(require_permission(weekly_advice.may_see))]


def _page(
    db: Session,
    auth: AuthContext,
    today: date,
    advice: WeeklyAdvice | None,
    *,
    message: str = "",
) -> Response:
    week = weekly_advice.last_complete_week(today)
    return page(
        "weekly_advice/show.html",
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALES_REPORT),
        week=week,
        advice=advice,
        lines=weekly_advice.lines_of(advice) if advice is not None else (),
        may_regenerate=weekly_advice.may_regenerate(advice),
        label=weekly_advice.LABEL,
        message=message,
    )


@router.get("")
def weekly_advice_page(request: Request, db: Db, clock: Now, auth: Manager) -> Response:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.SALES_REPORT_READ_USER)
    today = clock().date()
    week = weekly_advice.last_complete_week(today)
    return _page(db, auth, today, weekly_advice.latest(db, auth.user, week.start))


@router.post("")
def weekly_advice_ask(
    request: Request, db: Db, clock: Now, auth: Manager, posted: Posted
) -> Response:
    throttle(db, request, auth, clock, write=True, limit=ratelimit.WEEKLY_ADVICE_USER)
    now = clock()
    settings: Settings = request.app.state.settings
    asked = weekly_advice.ask(
        db,
        auth.user,
        now,
        client=getattr(request.app.state, "chat_client", None),
        settings=settings,
        regenerate=posted.get("regenerate") == "1",
    )
    return _page(db, auth, now.date(), asked.advice, message=asked.message)


__all__ = ["router"]

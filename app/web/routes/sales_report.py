"""« Bilan des ventes » (phase H, slice H1), for the manager only (decision 29).

``GET /sales-report?period=today|week|month|last_month|custom&start=&end=`` and the same report as
Excel, ``GET /sales-report/export.xlsx``. The accountant and the agents get the 403 page and a
``permission_denied`` audit event, and no link. The agency is the session's. A period that cannot
be shown is a 400 page with a French message. Both are ``no-store`` and rate-limited
(``SALES_REPORT_READ_USER``, ``SALES_REPORT_EXPORT_USER``); a download is a
``sales_report_downloaded`` audit event holding the two dates only.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import audit, export_sales_report, permissions, sales_report
from app.auth import ratelimit
from app.models import Agency
from app.sales_report import Period, Report, ReportError
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, client_ip, require_permission
from app.web.pages import page
from app.web.params import parse_day
from app.web.sale_pages import Db, Now, throttle
from app.web.shell import ACTIVE_SALES_REPORT, shell_context

router = APIRouter(prefix="/sales-report", dependencies=[Depends(csrf_protect)])

NO_STORE = {"Cache-Control": "no-store"}
BAD_DATE = "Date invalide."

require_report_reader = require_permission(permissions.can_see_sales_report)
Reader = Annotated[AuthContext, Depends(require_report_reader)]
Text = Annotated[str | None, Query(max_length=32)]


def _date(raw: str | None) -> date | None:
    try:
        return parse_day(raw)
    except HTTPException:
        raise ReportError(BAD_DATE) from None


def _iso_or_blank(raw: str | None) -> str:
    try:
        found = _date(raw)
    except ReportError:
        return ""
    return found.isoformat() if found else ""


def _period(kind: str | None, start: str | None, end: str | None, today: date) -> Period:
    """The period of the query string (this month by default). The dates only matter for
    ``custom``."""
    wanted = kind or sales_report.MONTH
    if wanted != sales_report.CUSTOM:
        return sales_report.make_period(wanted, today)
    return sales_report.make_period(wanted, today, _date(start), _date(end))


def _page(
    db: Session,
    auth: AuthContext,
    *,
    report: Report | None,
    start: str,
    end: str,
    today: date,
    error: str = "",
) -> Response:
    return page(
        "sales_report/show.html",
        status_code=400 if error else 200,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_SALES_REPORT),
        report=report,
        rows=sales_report.compare_rows(report) if report else [],
        presets=sales_report.PRESETS,
        start=start,
        end=end,
        today=today,
        error=error,
    )


@router.get("")
def sales_report_page(
    request: Request,
    db: Db,
    clock: Now,
    auth: Reader,
    period: Text = None,
    start: Text = None,
    end: Text = None,
) -> Response:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.SALES_REPORT_READ_USER)
    today = clock().date()
    try:
        wanted = _period(period, start, end, today)
    except ReportError as exc:
        # Dates typed stay in the form; anything that is not a date is dropped.
        first, last = _iso_or_blank(start), _iso_or_blank(end)
        return _page(db, auth, report=None, start=first, end=last, today=today, error=str(exc))
    report = sales_report.build_report(db, auth.user, wanted, today=today)
    first = wanted.start.isoformat()
    last = min(wanted.end, today).isoformat()  # the form takes no date in the future
    return _page(db, auth, report=report, start=first, end=last, today=today)


@router.get("/export.xlsx")
def sales_report_export(
    request: Request,
    db: Db,
    clock: Now,
    auth: Reader,
    period: Text = None,
    start: Text = None,
    end: Text = None,
) -> Response:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.SALES_REPORT_EXPORT_USER)
    now = clock()
    today = now.date()
    try:
        wanted = _period(period, start, end, today)
    except ReportError as exc:
        return _page(db, auth, report=None, start="", end="", today=today, error=str(exc))
    report = sales_report.build_report(db, auth.user, wanted, today=today)
    agency = db.scalars(select(Agency).where(Agency.id == auth.user.agency_id)).one()
    content = export_sales_report.build_report_xlsx(
        report, agency_name=agency.name, currency=agency.currency
    )
    audit.record(
        db,
        audit.SALES_REPORT_DOWNLOADED,
        agency_id=auth.user.agency_id,
        actor_user_id=auth.user.id,
        ip=client_ip(request),
        details={"start": wanted.start.isoformat(), "end": wanted.end.isoformat()},
        now=now,
    )
    db.commit()
    name = export_sales_report.report_filename(report)
    return Response(
        content,
        media_type=export_sales_report.XLSX_MEDIA_TYPE,
        headers={
            **NO_STORE,
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


__all__ = ["router"]

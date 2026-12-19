"""« Ce qu'on nous doit, par ancienneté » and « Encaissements » (phase H, slice H2), for the manager
and the accountant (``permissions.can_see_totals``: amounts owed and received are not profit).

* ``GET /owed-by-age?au=AAAA-MM-JJ`` (today by default, not in the future, not before 2020) and
  the same as Excel, ``GET /owed-by-age/export.xlsx``;
* ``GET /money-received?period=today|week|month|last_month|custom&start=&end=`` (the period
  picker of the « Bilan des ventes ») and ``GET /money-received/export.xlsx``.

The agents get the 403 page and a ``permission_denied`` audit event, and no link. The agency is
the session's. A date that cannot be shown is a 400 page with a French message. Every response
is ``no-store`` and rate-limited (``MONEY_REPORT_READ_USER``, ``MONEY_REPORT_EXPORT_USER``); a
download is a ``money_report_downloaded`` audit event holding the report's name and dates only.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import audit, export_money_reports, permissions, sales_report
from app.auth import ratelimit
from app.client_accounts import ClientAccountError, parse_day
from app.models import Agency
from app.money_received import COLUMNS, GIVEN_BACK_LABEL, Received, money_received
from app.owed_by_age import BANDS, OwedReport, owed_report
from app.sales_report import Period, ReportError
from app.web.csrf import csrf_protect
from app.web.deps import AuthContext, client_ip, require_permission
from app.web.pages import page
from app.web.routes.sales_report import _iso_or_blank, _period
from app.web.sale_pages import Db, Now, throttle
from app.web.shell import shell_context

router = APIRouter(dependencies=[Depends(csrf_protect)])

ACTIVE_OWED = "owed_by_age"
ACTIVE_RECEIVED = "money_received"
NO_STORE = {"Cache-Control": "no-store"}
OWED, RECEIVED = "owed_by_age", "money_received"

require_reader = require_permission(permissions.can_see_totals)
Reader = Annotated[AuthContext, Depends(require_reader)]
Text = Annotated[str | None, Query(max_length=32)]


def _agency(db: Session, auth: AuthContext) -> Agency:
    return db.scalars(select(Agency).where(Agency.id == auth.user.agency_id)).one()


def _download(content: bytes, name: str) -> Response:
    return Response(
        content,
        media_type=export_money_reports.XLSX_MEDIA_TYPE,
        headers={
            **NO_STORE,
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _audit(
    db: Session, request: Request, auth: AuthContext, now: datetime, details: dict[str, str]
) -> None:
    audit.record(
        db,
        audit.MONEY_REPORT_DOWNLOADED,
        agency_id=auth.user.agency_id,
        actor_user_id=auth.user.id,
        ip=client_ip(request),
        details=details,
        now=now,
    )
    db.commit()


# --- « Ce qu'on nous doit, par ancienneté » ---------------------------------------------------


def _owed_page(
    db: Session,
    auth: AuthContext,
    *,
    report: OwedReport | None,
    au: str,
    today: date,
    error: str = "",
) -> Response:
    return page(
        "money_reports/owed.html",
        status_code=400 if error else 200,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_OWED),
        report=report,
        bands=BANDS,
        au=au,
        today=today,
        error=error,
    )


@router.get("/owed-by-age")
def owed_by_age_page(
    request: Request, db: Db, clock: Now, auth: Reader, au: Text = None
) -> Response:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.MONEY_REPORT_READ_USER)
    today = clock().date()
    try:
        day = parse_day(au, today)
    except ClientAccountError as exc:
        return _owed_page(db, auth, report=None, au="", today=today, error=str(exc))
    report = owed_report(db, auth.user.agency_id, day, today)
    return _owed_page(db, auth, report=report, au=day.isoformat(), today=today)


@router.get("/owed-by-age/export.xlsx")
def owed_by_age_export(
    request: Request, db: Db, clock: Now, auth: Reader, au: Text = None
) -> Response:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.MONEY_REPORT_EXPORT_USER)
    now = clock()
    today = now.date()
    try:
        day = parse_day(au, today)
    except ClientAccountError as exc:
        return _owed_page(db, auth, report=None, au="", today=today, error=str(exc))
    report = owed_report(db, auth.user.agency_id, day, today)
    agency = _agency(db, auth)
    content = export_money_reports.build_owed_xlsx(
        report, agency_name=agency.name, currency=agency.currency
    )
    _audit(db, request, auth, now, {"report": OWED, "au": day.isoformat()})
    return _download(content, export_money_reports.owed_filename(report))


# --- « Encaissements » ------------------------------------------------------------------------


def _received_page(
    db: Session,
    auth: AuthContext,
    *,
    report: Received | None,
    period: Period | None,
    start: str,
    end: str,
    today: date,
    error: str = "",
) -> Response:
    return page(
        "money_reports/received.html",
        status_code=400 if error else 200,
        headers=NO_STORE,
        **shell_context(db, auth, ACTIVE_RECEIVED),
        report=report,
        period=period,
        columns=COLUMNS,
        given_back_label=GIVEN_BACK_LABEL,
        presets=sales_report.PRESETS,
        start=start,
        end=end,
        today=today,
        error=error,
    )


def _received(db: Session, auth: AuthContext, wanted: Period, today: date) -> Received:
    # a named period that is not over (this week, this month) is read up to today
    return money_received(db, auth.user.agency_id, wanted.start, min(wanted.end, today))


@router.get("/money-received")
def money_received_page(
    request: Request,
    db: Db,
    clock: Now,
    auth: Reader,
    period: Text = None,
    start: Text = None,
    end: Text = None,
) -> Response:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.MONEY_REPORT_READ_USER)
    today = clock().date()
    try:
        wanted = _period(period, start, end, today)
    except ReportError as exc:
        first, last = _iso_or_blank(start), _iso_or_blank(end)
        return _received_page(
            db, auth, report=None, period=None, start=first, end=last, today=today,
            error=str(exc),
        )  # fmt: skip
    report = _received(db, auth, wanted, today)
    return _received_page(
        db, auth, report=report, period=wanted, start=report.start.isoformat(),
        end=report.end.isoformat(), today=today,
    )  # fmt: skip


@router.get("/money-received/export.xlsx")
def money_received_export(
    request: Request,
    db: Db,
    clock: Now,
    auth: Reader,
    period: Text = None,
    start: Text = None,
    end: Text = None,
) -> Response:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.MONEY_REPORT_EXPORT_USER)
    now = clock()
    today = now.date()
    try:
        wanted = _period(period, start, end, today)
    except ReportError as exc:
        return _received_page(
            db, auth, report=None, period=None, start="", end="", today=today, error=str(exc)
        )
    report = _received(db, auth, wanted, today)
    agency = _agency(db, auth)
    content = export_money_reports.build_received_xlsx(
        report, agency_name=agency.name, currency=agency.currency, today=today
    )
    details = {"report": RECEIVED, "start": report.start.isoformat(), "end": report.end.isoformat()}
    _audit(db, request, auth, now, details)
    return _download(content, export_money_reports.received_filename(report))


__all__ = ["router"]

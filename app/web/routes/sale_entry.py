"""The sale entry screens: the form, the read-back, the confirm, and the same three for an edit.

* **Who**: staff for their own signs, manager and accountant for the agency
  (``permissions.can_use_sales_screens``; the rules for each sale are the service's, in
  ``app/sales.py``). The agency is always the session's. A sale of another agency, or (staff) of
  another sign, is a 404 page, like one that does not exist.
* **Read-back, then confirm**: ``POST /sales/preview`` (and ``/sales/{id}/preview-edit``) call the
  service's ``preview_sale`` and write nothing. The page carries every posted value in hidden
  fields; ``POST /sales`` (and ``/sales/{id}``) take them as input to be validated and priced
  again by the service. Nothing computed travels, and nothing posted is believed: the agency, the
  sale id and any price of a partner sale are ignored or recomputed.
* **Mistakes**: a ``UserError`` of the service becomes a French message on the form (field errors
  next to the fields), never a 500: 400 for a mistake in the data, 403 for a refusal, 409 when the
  world moved (a duplicate ticket, a closed day, a sale changed meanwhile). The session is rolled
  back first.
* **Edits are built on a version**: the edit form carries ``version_no``; a missing, garbled or
  old one is refused ("rechargez la page"; the service checks again under its lock).
* **Double submit**: confirming twice (a double tap, a reload of the POST) finds its own sale again
  and redirects to it instead of reporting a duplicate (``_just_created``).
* **Several passengers in one paste**: the list of proposals travels in a signed hidden field
  (``app/web/paste_batch.py``) through the form, the read-back and the confirm. After a confirm
  that carries a valid list, the response IS that list again (rendered in the POST response, not
  a redirect: a redirect could only carry it in a URL or a server-side store, and the pasted
  data goes in neither); the sales already saved are « déjà saisie », decided from the ticket
  numbers stored. A reload of that response is the double submit above: the list again.
* Sale writes share one rate limit per user (``ratelimit.SALE_WRITE_USER``), read-backs a looser
  one (``SALE_PREVIEW_USER``). A client's name or phone is never logged or audited.
"""

from __future__ import annotations

import logging
import re
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.responses import Response

from app import client_links, partner_aliases, permissions, sales
from app.ai.images import MAX_IMAGE_BYTES
from app.ai.screenshots import (
    MAX_IMAGES,
    NO_IMAGE,
    TOO_MANY,
    ScreenshotError,
    read_screenshots,
)
from app.ai.screenshots import NOTHING as SCREENSHOT_NOTHING
from app.auth import ratelimit
from app.clock import Clock
from app.errors import UserError
from app.issue_sig import IssueSigner, signer_for
from app.models import User
from app.sales import DuplicateTicket, SaleView
from app.settings import Settings
from app.web import paste_batch, sale_forms, sale_paste
from app.web.csrf import CSRF_FIELD, CSRF_HEADER, csrf_protect, verify_origin, verify_token
from app.web.deps import AuthContext, client_ip, get_settings
from app.web.middleware import SCREENSHOT_BODY_BYTES
from app.web.params import DbId
from app.web.sale_forms import SaleForm
from app.web.sale_pages import (
    Auth,
    Db,
    Failure,
    Now,
    Posted,
    choose_page,
    detail_page,
    docs_of,
    failure_for,
    form_page,
    get_sale,
    go_to,
    numbers_of,
    readback_page,
    reason_problem,
    screenshot_available,
    sign_choice,
    stale_or_garbled,
    throttle,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/sales", dependencies=[Depends(csrf_protect)])
# The screenshot route has no router-level ``csrf_protect`` (it would parse the body before the
# gates); it checks Origin and the token itself. Included before ``router`` and ``sales``.
screenshot_router = APIRouter(prefix="/sales")
SCREENSHOT_MAX_FIELDS = 4  # the CSRF token, and room for a browser's extras
SCREENSHOT_MAX_FIELD_BYTES = 16 * 1024  # a field is a token; files are not limited by this
UNREADABLE = (
    f"L'envoi n'a pas pu être lu : {MAX_IMAGES} images au plus, 8 Mo chacune. "
    "Réessayez ou collez le texte Amadeus."
)

DOUBLE_SUBMIT_WINDOW = timedelta(seconds=120)
_INDEX = re.compile(r"\d{1,3}", re.ASCII)  # a proposal's index on the list page
LIST_GONE = (
    "La liste des ventes de ce texte n'est plus disponible : collez le texte à nouveau "
    "(les ventes déjà saisies seront signalées)."
)


def _enforced(settings: Settings, user: User) -> IssueSigner | None:
    """The signer that staff's issue dates are checked with (``sale_forms.read``); None for a
    manager or accountant, who choose their day and need no signature."""
    return None if permissions.can_edit_any_entry(user) else signer_for(settings, user)


def _just_created(
    db: Session, user: User, duplicate: DuplicateTicket, form: SaleForm, now: datetime
) -> SaleView | None:
    """The sale this very user created a moment ago with exactly these tickets, when ``duplicate``
    points at it: the second submit of the same confirmation. Only ever a redirect target; nothing
    is written."""
    if duplicate.sale_id is None:
        return None
    view = sales.get_sale_for(db, user, duplicate.sale_id)
    if view is None or view.created_by_user_id != user.id or view.version_no != 1:
        return None
    created = view.created_at if view.created_at.tzinfo else view.created_at.replace(tzinfo=UTC)
    if abs(now - created) > DOUBLE_SUBMIT_WINDOW:
        return None
    return view if numbers_of(view.tickets) == docs_of(form) else None


# --- new sale ---------------------------------------------------------------------------------


@router.get("/new")
def sale_new(db: Db, clock: Now, auth: Auth) -> Response:
    return form_page(db, auth, clock, SaleForm())


@router.post("/new")
def sale_new_again(
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Back from the read-back: the form with the values typed, nothing validated."""
    form = sale_forms.read(posted, signer=_enforced(settings, auth.user))
    return form_page(db, auth, clock, form)


@router.post("/paste")
def sale_paste_text(
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Read pasted Amadeus text and show what it proposes: the prefilled form (one passenger) or
    the list of proposed sales (several). Nothing is written, and the text is neither stored nor
    logged nor audited: it is read here and dropped."""
    throttle(db, request, auth, clock, write=False)
    raw = posted.get(sale_paste.TEXT_FIELD)
    error = sale_paste.check_text(raw)
    if error:
        return form_page(db, auth, clock, SaleForm(), paste_error=error, status_code=400)
    result = sale_paste.read_paste(
        db,
        auth.user.agency_id,
        raw if isinstance(raw, str) else "",
        signer=signer_for(settings, auth.user),
        today=clock().date(),
    )
    return _read_outcome(db, auth, clock, settings, result, screenshot=False)


def _read_outcome(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    settings: Settings,
    result: sale_paste.PasteResult,
    *,
    screenshot: bool,
) -> Response:
    """What a reading leads to, whether the text was pasted or came from an image: nothing
    readable (a message on the form), one passenger (the prefilled form) or several (the list)."""
    if not result.proposals:
        message = " ".join([result.error, *result.reader_warnings])
        if screenshot:
            return form_page(db, auth, clock, SaleForm(), screenshot_error=message, status_code=400)
        return form_page(db, auth, clock, SaleForm(), paste_error=message, status_code=400)
    mode, signs = sign_choice(db, auth.user)
    for proposal in result.proposals:
        _prefill_sign(proposal, mode, signs)
    if len(result.proposals) == 1:
        return form_page(db, auth, clock, result.proposals[0].form)
    forms = [p.form for p in result.proposals]
    warnings = list(result.reader_warnings)
    token = paste_batch.encode(
        settings.issue_key(), auth.user.agency_id, auth.user.id, clock(), forms, warnings
    )
    for form in forms:
        form.batch = token  # each proposal carries the whole list, to come back to it
    return choose_page(db, auth, forms, warnings)


def _batch_of(
    settings: Settings, auth: AuthContext, clock: Clock, token: object
) -> paste_batch.Batch | None:
    user = auth.user
    return paste_batch.decode(
        settings.issue_key(), user.agency_id, user.id, clock(), token, _enforced(settings, user)
    )


@router.post("/paste/list")
def sale_paste_list(
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Back to the list of proposals of a paste, from its signed hidden field. Nothing is read
    again (no text, no AI): a list that is not this server's, for this user, is refused."""
    throttle(db, request, auth, clock, write=False)
    batch = _batch_of(settings, auth, clock, posted.get(paste_batch.FIELD))
    if batch is None:
        return form_page(db, auth, clock, SaleForm(), paste_error=LIST_GONE, status_code=400)
    return choose_page(db, auth, batch.forms, batch.reader_warnings)


@router.post("/paste/open")
def sale_paste_open(
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """« Saisir cette vente » on the list: the prefilled form of proposal ``proposal`` of the
    signed list (the page carries the list once, each button only its index). The form is
    re-derived here from the verified list, never posted by the page; nothing is written."""
    throttle(db, request, auth, clock, write=False)
    batch = _batch_of(settings, auth, clock, posted.get(paste_batch.FIELD))
    raw = posted.get("proposal")
    index = int(raw) if isinstance(raw, str) and _INDEX.fullmatch(raw) else -1
    if batch is None or not 0 <= index < len(batch.forms):
        return form_page(db, auth, clock, SaleForm(), paste_error=LIST_GONE, status_code=400)
    return form_page(db, auth, clock, batch.forms[index])


def _after_save(
    db: Session,
    auth: AuthContext,
    clock: Clock,
    settings: Settings,
    form: SaleForm,
    sale_id: int,
) -> Response:
    """Where a confirmed new sale leads: back to the list of its paste when the form carried a
    valid one, else (one passenger, typed, list dropped) to the sale."""
    if form.from_paste and form.batch:
        batch = _batch_of(settings, auth, clock, form.batch)
        if batch is not None:
            return choose_page(db, auth, batch.forms, batch.reader_warnings, saved=sale_id)
    return go_to(sale_id)


# --- screenshot -------------------------------------------------------------------------------


class _InMemoryParser(MultiPartParser):
    """The multipart parser with files kept in memory, never in a temporary file. Used ONLY by the
    screenshot route, after login, Origin, CSRF header and rate limit; the body is capped by
    ``SCREENSHOT_BODY_BYTES`` before it gets here, so nothing can grow past it."""

    spool_max_size = SCREENSHOT_BODY_BYTES


async def _read_images(request: Request) -> tuple[FormData, list[UploadFile]]:
    """Parse the multipart body: at most ``MAX_IMAGES + 1`` files (one more than allowed proves
    "too many") and a few small fields (the CSRF token). Raises ``MultiPartException``."""
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        # no file can come this way (a form with only the token): Starlette's urlencoded parser,
        # fields in memory and bounded
        form = await request.form(
            max_fields=SCREENSHOT_MAX_FIELDS, max_part_size=SCREENSHOT_MAX_FIELD_BYTES
        )
        return form, []
    async with aclosing(request.stream()) as stream:
        parser = _InMemoryParser(
            request.headers,
            stream,
            max_files=MAX_IMAGES + 1,
            max_fields=SCREENSHOT_MAX_FIELDS,
            max_part_size=SCREENSHOT_MAX_FIELD_BYTES,
        )
        form = await parser.parse()
    files = [f for f in form.getlist("images") if isinstance(f, UploadFile) and f.filename]
    return form, files


@screenshot_router.post("/screenshot")
async def sale_screenshot(
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Read the screenshots of a booking (up to 4 images, the pages) and show what they propose,
    exactly as a paste does. The images are read into memory (never a temporary file), cleaned and
    sent once to the AI, and dropped; nothing of them or of the transcript is stored, logged or
    audited.

    Like ``POST /uploads`` this route declares no body parameter and is NOT under the router's
    ``csrf_protect`` (which would parse the body first). The body (up to 33 MB) is read only after:

    1. login and permission (the dependencies; the 404 when the feature is off for the agency),
    2. the Origin check,
    3. the CSRF token when it came as the ``X-CSRF-Token`` header (a plain form cannot set one),
    4. ONE hit on the hourly limit (``SCREENSHOT_USER``), counted and committed.

    Then the body is parsed, the CSRF form field is checked when there was no header (a wrong
    token gives the hit back), and each image beyond the first counts one more hit, so the limit
    is per image with a minimum of one for a request that sends none or too many."""
    if not await run_in_threadpool(screenshot_available, db, auth.user):
        raise HTTPException(status_code=404)  # no key, AI switched off, or the agency's switch
    await verify_origin(request, db, settings, clock, auth)
    header_token = request.headers.get(CSRF_HEADER)
    if header_token:
        await verify_token(request, db, clock, auth, header_token)
    await run_in_threadpool(_hit, db, request, auth, clock)
    form: FormData | None = None
    try:
        try:
            form, files = await _read_images(request)
        except MultiPartException:  # too many files, a field too big, a broken body
            return await run_in_threadpool(_screenshot_refused, db, auth, clock, UNREADABLE)
        if not header_token:
            token = form.get(CSRF_FIELD)
            try:
                await verify_token(
                    request, db, clock, auth, token if isinstance(token, str) else None
                )
            except HTTPException:
                await run_in_threadpool(_unhit, db, auth, clock)
                raise
        if len(files) > MAX_IMAGES:
            return await run_in_threadpool(_screenshot_refused, db, auth, clock, TOO_MANY)
        blobs = [await f.read(MAX_IMAGE_BYTES + 1) for f in files]  # one byte over proves "too big"
    finally:
        if form is not None:
            await form.close()
    return await run_in_threadpool(_screenshot_outcome, request, db, clock, auth, settings, blobs)


def _hit(db: Session, request: Request, auth: AuthContext, clock: Clock) -> None:
    throttle(db, request, auth, clock, write=False, limit=ratelimit.SCREENSHOT_USER)


def _unhit(db: Session, auth: AuthContext, clock: Clock) -> None:
    """Give back the hit of a request whose CSRF token turned out wrong."""
    ratelimit.refund(db, ratelimit.SCREENSHOT_USER, str(auth.user.id), clock())
    db.commit()


def _screenshot_refused(db: Session, auth: AuthContext, clock: Clock, message: str) -> Response:
    return form_page(db, auth, clock, SaleForm(), screenshot_error=message, status_code=400)


def _screenshot_outcome(
    request: Request,
    db: Session,
    clock: Clock,
    auth: AuthContext,
    settings: Settings,
    blobs: list[bytes],
) -> Response:
    if not blobs:
        return _screenshot_refused(db, auth, clock, NO_IMAGE)
    for _ in blobs[1:]:  # the first image was counted with the request
        throttle(db, request, auth, clock, write=False, limit=ratelimit.SCREENSHOT_USER)
    try:
        read = read_screenshots(
            db,
            client=request.app.state.ai_client,
            settings=settings,
            user=auth.user,
            now=clock(),
            images=blobs,
        )
    except ScreenshotError as exc:
        return form_page(
            db, auth, clock, SaleForm(), screenshot_error=exc.message, status_code=exc.status
        )
    finally:
        blobs.clear()  # drop the bytes
    error = sale_paste.check_text(read.text)
    if error:
        return _screenshot_refused(db, auth, clock, error)
    result = sale_paste.read_paste(
        db,
        auth.user.agency_id,
        read.text,
        source=sale_forms.SOURCE_SCREENSHOT,
        nothing=SCREENSHOT_NOTHING,
        signer=signer_for(settings, auth.user),
        today=clock().date(),
    )
    return _read_outcome(db, auth, clock, settings, result, screenshot=True)


def _prefill_sign(proposal: sale_paste.Proposal, mode: str, signs: list[str]) -> None:
    """The RP sign is a hint. Staff only ever enter their own sign (the form fixes or offers
    theirs); a manager or accountant gets the known sign it stands for."""
    form, rp = proposal.form, proposal.rp_sign
    mine = sale_paste.matching_sign(rp, signs)
    # for "fixed" the form page fills in their own sign; otherwise only a sign they may use
    form.staff_sign = mine if mine and mode in ("select", "free") else ""
    if rp and mine is None:
        form.notices.append(f"Signe du PNR : {rp[:8]}. Vérifiez le signe de la vente.")


@router.post("/preview")
def sale_preview(
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    throttle(db, request, auth, clock, write=False)
    form = sale_forms.read(posted, signer=_enforced(settings, auth.user))
    if form.add_row:
        return form_page(db, auth, clock, sale_forms.with_extra_row(form))
    user = auth.user
    if not permissions.can_edit_any_entry(user):
        form.day = ""  # staff never pick the day: derived fresh from the tickets, and shown
    built = sale_forms.to_input(form, choose_day=True)
    if built.problems:
        return form_page(
            db, auth, clock, form, problems=built.problems, rows=built.rows, status_code=400
        )
    try:
        result = sales.preview_sale(db, user, built.data, day=built.day, now=clock())
    except UserError as exc:
        db.rollback()
        return form_page(db, auth, clock, form, failure=failure_for(exc, built.rows))
    if isinstance(result, list):
        failure = Failure(400, errors=sale_forms.error_map(result, built.rows))
        return form_page(db, auth, clock, form, failure=failure)
    day = sales.filing_day(user, built.data, built.day, clock().date())
    return readback_page(db, auth, clock, form, result, new_day=day)


@router.post("")
def sale_create(
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    throttle(db, request, auth, clock, write=True)
    form = sale_forms.read(posted, signer=_enforced(settings, auth.user))
    user = auth.user
    built = sale_forms.to_input(form, choose_day=True)
    if built.problems:
        return form_page(
            db, auth, clock, form, problems=built.problems, rows=built.rows, status_code=400
        )
    now, ip = clock(), client_ip(request)
    try:
        created = sales.create_sale(
            db, user, built.data, day=built.day, now=now, ip=ip, source=form.source
        )
        _propose_alias(db, user, form, built.data.partner_id, now, ip)
        db.commit()
    except DuplicateTicket as exc:
        db.rollback()
        again = _just_created(db, user, exc, form, now)
        if again is not None:
            return _after_save(db, auth, clock, settings, form, again.id)
        return form_page(db, auth, clock, form, failure=failure_for(exc, built.rows))
    except UserError as exc:
        db.rollback()
        return form_page(db, auth, clock, form, failure=failure_for(exc, built.rows))
    # Saved and committed: finding its client can fail without any effect on the sale.
    sale_id = created.sale.id
    client_links.link_after_save(db, user.agency_id, sale_id, now)
    return _after_save(db, auth, clock, settings, form, sale_id)


def _propose_alias(
    db: Session, user: User, form: SaleForm, partner_id: int | None, now: datetime, ip: str | None
) -> None:
    """A sale from pasted text whose agency did not match exactly, confirmed with a partner: the
    agency text becomes a **pending** alias of that partner (never matching until a manager
    approves it). Never blocks the sale."""
    # an exact match is already known; a payment hint (FP) can be a client's name: no alias
    if not form.from_paste or form.ag_match in ("exact", "fp") or partner_id is None:
        return
    if not form.ag_text.strip():
        return
    try:
        with db.begin_nested():  # its own savepoint: a failure here never touches the sale
            partner_aliases.propose(db, user, partner_id, form.ag_text, now=now, ip=ip)
    except Exception:  # noqa: BLE001 - an alias is a convenience, never a reason to fail
        log.warning("alias proposal failed", extra={"partner_id": partner_id})  # never the text


# --- edit -------------------------------------------------------------------------------------


@router.get("/{sale_id}/edit")
def sale_edit(sale_id: DbId, db: Db, clock: Now, auth: Auth) -> Response:
    view = get_sale(db, auth, sale_id)
    form = sale_forms.from_view(view)
    built = sale_forms.to_input(form, choose_day=False)
    try:  # the service's own access rules (voided, closed day), without writing
        sales.preview_sale(db, auth.user, built.data, sale_id=view.id, now=clock())
    except UserError as exc:
        db.rollback()
        failure = failure_for(exc)
        return detail_page(db, auth, clock, view, error=failure.message, status_code=failure.status)
    return form_page(db, auth, clock, form, sale=view)


@router.post("/{sale_id}/edit")
def sale_edit_again(
    sale_id: DbId,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Back from the read-back of an edit: the form with the values typed, nothing validated."""
    view = get_sale(db, auth, sale_id)
    form = sale_forms.read(posted, new_sale=False, signer=_enforced(settings, auth.user))
    return form_page(db, auth, clock, form, sale=view)


@router.post("/{sale_id}/preview-edit")
def sale_preview_edit(
    sale_id: DbId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    throttle(db, request, auth, clock, write=False)
    view = get_sale(db, auth, sale_id)
    form = sale_forms.read(posted, new_sale=False, signer=_enforced(settings, auth.user))
    if form.add_row:
        return form_page(db, auth, clock, sale_forms.with_extra_row(form), sale=view)
    stale = stale_or_garbled(form, view)
    if stale is not None:
        return detail_page(db, auth, clock, view, error=stale.message, status_code=stale.status)
    user = auth.user
    built = sale_forms.to_input(form, choose_day=False)
    problems = list(built.problems)
    problem = reason_problem(user, form.reason, view.day, clock().date())
    if problem is not None:
        problems.append(problem)
    if problems:
        return form_page(
            db, auth, clock, form, sale=view, problems=problems, rows=built.rows, status_code=400
        )
    try:
        result = sales.preview_sale(db, user, built.data, sale_id=view.id, now=clock())
    except UserError as exc:
        db.rollback()
        return form_page(db, auth, clock, form, sale=view, failure=failure_for(exc, built.rows))
    if isinstance(result, list):
        failure = Failure(400, errors=sale_forms.error_map(result, built.rows))
        return form_page(db, auth, clock, form, sale=view, failure=failure)
    return readback_page(db, auth, clock, form, result, sale=view)


@router.post("/{sale_id}")
def sale_update(
    sale_id: DbId,
    request: Request,
    db: Db,
    clock: Now,
    auth: Auth,
    posted: Posted,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    throttle(db, request, auth, clock, write=True)
    view = get_sale(db, auth, sale_id)
    form = sale_forms.read(posted, new_sale=False, signer=_enforced(settings, auth.user))
    stale = stale_or_garbled(form, view)
    if stale is not None:
        return detail_page(db, auth, clock, view, error=stale.message, status_code=stale.status)
    user = auth.user
    built = sale_forms.to_input(form, choose_day=False)
    problem = reason_problem(user, form.reason, view.day, clock().date())
    if problem is not None:
        return form_page(db, auth, clock, form, sale=view, problems=[problem], status_code=400)
    try:
        sales.edit_sale(
            db,
            user,
            view.id,
            built.data,
            form.reason,
            now=clock(),
            ip=client_ip(request),
            expected_version=view.version_no,
        )
        db.commit()
    except UserError as exc:
        db.rollback()
        return form_page(db, auth, clock, form, sale=view, failure=failure_for(exc, built.rows))
    client_links.link_after_save(db, user.agency_id, view.id, clock())
    return go_to(view.id)


__all__ = ["router", "screenshot_router"]

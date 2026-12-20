"""Fixed-window rate limiter kept in the database, so every instance shares one count.

One atomic ``INSERT .. ON CONFLICT (key, window_start) DO UPDATE SET count = count + 1
RETURNING count`` both counts the hit and returns the new total: two requests (or two servers)
can never read the same number and both slip under the limit. ``rate_limit_buckets`` has no
agency, so it has no row-level security; the application role holds SELECT, INSERT, UPDATE and
DELETE on it (``app.db_roles.GRANTS``).

The key is ``<limit name>:<sha256 of the subject>``: the table holds no phone number or address
in clear. The clock is passed in (never read here), and the caller commits: a login attempt must
count even when the rest of the request fails, so the login route commits right after ``hit``.

Counting only failures: a route "reserves" its attempt with ``hit`` before it verifies anything
(so concurrent guesses cannot all slip under the limit, and the count survives a request that
raises), and gives it back when the attempt turns out to be fine: ``reset`` forgets a phone after
a successful login, ``refund`` takes one hit off a per-IP counter. The net effect is that only
failures count, so five successful logins in a row from one office (one NAT address) stay allowed.

Known trade-off of any per-phone limit: someone who knows a phone number can use up its five
attempts and delay the real owner by up to 15 minutes. The per-IP limit is what bounds how many
phones one client can do this to. The platform owner's sign-in avoids it: its tight limit is per
phone and address (``owner_login_subject``), with a high ceiling per phone across addresses and
the ``unlock-owner`` command to clear both.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, not_, or_, select, tuple_, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.models import RateLimitBucket

MAX_WINDOW_SECONDS = 3600  # the longest short window below; purge keeps one of them as a margin
PURGE_CHUNK = 10_000  # rows per DELETE statement, so a big backlog never holds a long lock


# A subject is one string, or a (group, member) pair: the pair's key starts with the group's
# hash, so every member of one group can be cleared at once (``reset_group``).
Subject = str | tuple[str, str]


@dataclass(frozen=True)
class Limit:
    name: str
    max_hits: int
    window_seconds: int

    def __post_init__(self) -> None:
        if self.max_hits <= 0 or self.window_seconds <= 0:
            raise ValueError("a limit needs a positive number of hits and a positive window")


LOGIN_PHONE = Limit("login_phone", 5, 15 * 60)
# A coarse flood guard, not a precision tool: a whole office shares one NAT address.
LOGIN_IP = Limit("login_ip", 100, 15 * 60)
# Uploads: 30 an hour for the whole agency, and 10 an hour for each user, so one staff member
# cannot use up the agency's budget.
UPLOAD_AGENCY = Limit("upload_agency", 30, 3600)
UPLOAD_USER = Limit("upload_user", 10, 3600)
# Sale writes (create, edit, void): 300 an hour for each user. A busy agent enters well under a
# hundred sales in a shift; the limit stops a script or a stuck client, not a person.
SALE_WRITE_USER = Limit("sale_write_user", 300, 3600)
# Read-backs (and the "add a ticket" re-renders): they write nothing but validate, price and look
# up duplicates, so they get a looser budget of their own.
SALE_PREVIEW_USER = Limit("sale_preview_user", 1000, 3600)
# Running the comparison of a day again by hand (manager, accountant): 30 an hour for each user.
COMPARISON_RUN_USER = Limit("comparison_run_user", 30, 3600)
# Closing and reopening a day: a handful a day is normal.
DAY_ACTION_USER = Limit("day_action_user", 60, 3600)
# Downloads of the TJQ APRES (stored or draft): a light budget.
EXPORT_USER = Limit("export_user", 120, 3600)
# The parallel-run comparison (an upload of the accountant's APRES, parsed in the sandbox): once a
# day is normal, 20 an hour for each user leaves room for retries.
APRES_COMPARE_USER = Limit("apres_compare_user", 20, 3600)
# Screenshots read by the AI: 60 images an hour for each user (each image counts once).
SCREENSHOT_USER = Limit("screenshot_user", 60, 3600)
# Chat messages (phase E): 60 an hour for each user, a person typing, not a script.
CHAT_USER = Limit("chat_user", 60, 3600)
# Chat messages that go to the AI (phase E part 2): 30 an hour for each user, on top of CHAT_USER.
CHAT_AI_USER = Limit("chat_ai_user", 30, 3600)
# ... and 120 an hour for the whole agency, so a few busy users cannot spend its budget.
CHAT_AI_AGENCY = Limit("chat_ai_agency", 120, 3600)
# Partner accounts (phase F): adding a line, deciding one, recording a payment. A busy
# accountant writes a few dozen a day; 120 an hour for each user stops a script, not a person.
PARTNER_ACCOUNT_WRITE_USER = Limit("partner_account_write_user", 120, 3600)
# Reading partner accounts (the list, one account, one period): each page computes balances, so
# 600 an hour for each user, a person clicking around, not a script polling.
PARTNER_ACCOUNT_READ_USER = Limit("partner_account_read_user", 600, 3600)
# Closing a partner period: twice a month per partner, so 30 an hour for each user is plenty.
PARTNER_PERIOD_CLOSE_USER = Limit("partner_period_close_user", 30, 3600)
# Downloads of a partner statement (Excel, F3): each one reads a period and builds a workbook;
# a few dozen a day is normal, 60 an hour for each user stops a script.
PARTNER_STATEMENT_USER = Limit("partner_statement_user", 60, 3600)
# « Bilan des ventes » (H1): a page may add up two years of sales, so 300 an hour for each user...
SALES_REPORT_READ_USER = Limit("sales_report_read_user", 300, 3600)
# ... and 60 downloads of it as Excel.
SALES_REPORT_EXPORT_USER = Limit("sales_report_export_user", 60, 3600)
# « Ce qu'on nous doit » and « Encaissements » (H2): every client and partner account is read,
# so the same budget as the « Bilan des ventes »: 300 pages and 60 downloads an hour per user.
MONEY_REPORT_READ_USER = Limit("money_report_read_user", 300, 3600)
MONEY_REPORT_EXPORT_USER = Limit("money_report_export_user", 60, 3600)
# Asking the AI for the weekly advice (H4), the page read apart: one call each at most.
WEEKLY_ADVICE_USER = Limit("weekly_advice_user", 10, 3600)
# ... for the whole agency, counted in ``app.weekly_advice`` right before each call to the model
# (whatever the answer): one a minute, so a double POST makes one paid call, not two ...
WEEKLY_ADVICE_AGENCY_BUSY = Limit("weekly_advice_agency_busy", 1, 60)
# ... and 5 a day (UTC day: the window starts at midnight UTC), the agency's AI budget aside.
WEEKLY_ADVICE_AGENCY_DAY = Limit("weekly_advice_agency_day", 5, 24 * 3600)
# Limits whose window is longer than MAX_WINDOW_SECONDS: the purge keeps their windows until they
# are over (plus the same margin), not one hour.
LONG_LIMITS = (WEEKLY_ADVICE_AGENCY_DAY,)
# Entering opening balances at the switch-over (F5): once per partner, a few dozen in one
# sitting from the bulk page; 60 an hour for each user.
PARTNER_OPENING_WRITE_USER = Limit("partner_opening_write_user", 60, 3600)
# Saving the agency's details (F3): a handful of times a year; 20 an hour for each user.
AGENCY_DETAILS_WRITE_USER = Limit("agency_details_write_user", 20, 3600)
# Reading the agency's details: a person opens the page now and then; 300 an hour per user.
AGENCY_DETAILS_READ_USER = Limit("agency_details_read_user", 300, 3600)
# Clients (phase G1). Reading: the lists, the searches and one client's sales.
CLIENT_READ_USER = Limit("client_read_user", 600, 3600)
# Attaching sales, renaming, merging: many in one sitting when the list is first cleaned up.
CLIENT_WRITE_USER = Limit("client_write_user", 300, 3600)
# Guesses at the current password of a logged-in account (stolen-session brute force).
PASSWORD_CHANGE_USER = Limit("password_change_user", 5, 15 * 60)
# The platform owner (phase I). Sign-in, failures only like the agencies' login, on top of the
# shared LOGIN_IP flood guard: 5 failures in 15 minutes per phone *and client address*
# (``owner_login_subject``), so somebody who knows the owner's phone and guesses from one address
# cannot keep the owner out when the owner signs in from another one ...
OWNER_LOGIN_PHONE = Limit("owner_login_phone", 5, 15 * 60)
# ... and 100 in 15 minutes per phone across every address, so guessing spread over many
# addresses stays bounded. When that ceiling locks the owner out, ``unlock-owner`` clears both.
OWNER_LOGIN_PHONE_ALL = Limit("owner_login_phone_all", 100, 15 * 60)


def owner_login_subject(phone: str, ip: str | None) -> Subject:
    """The subject of ``OWNER_LOGIN_PHONE``: the phone (the group, so ``reset_group`` can clear
    every address of one phone) and the client address. A connection without an address shares
    one bucket with the others that have none."""
    return (phone, ip or "-")


# Every owner write (add an agency, suspend, reactivate, record or cancel a payment): 120 an hour
# for each owner stops a script or a stuck client, not a person.
OWNER_WRITE = Limit("owner_write", 120, 3600)


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    count: int
    retry_after: int  # seconds until the window ends
    # True for exactly one hit per window: the first one over the limit. Callers write their
    # audit event on that hit only, so a flood leaves one row, not one per request.
    first_rejection: bool = False


def _check_aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("the rate limiter needs a timezone-aware clock")


def window_start(now: datetime, window_seconds: int) -> datetime:
    _check_aware(now)
    epoch = int(now.timestamp())
    return datetime.fromtimestamp(epoch - epoch % window_seconds, UTC)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def bucket_key(limit: Limit, subject: Subject) -> str:
    if isinstance(subject, tuple):
        group, member = subject
        return f"{limit.name}:{_digest(group)}:{_digest(member)}"
    return f"{limit.name}:{_digest(subject)}"


def _upsert(dialect_name: str, key: str, start: datetime) -> Any:
    if dialect_name == "postgresql":
        stmt: Any = postgresql.insert(RateLimitBucket)
    elif dialect_name == "sqlite":
        stmt = sqlite.insert(RateLimitBucket)
    else:
        raise NotImplementedError(f"rate limiting is not implemented for {dialect_name!r}")
    stmt = stmt.values(key=key, window_start=start, count=1)
    return stmt.on_conflict_do_update(
        index_elements=["key", "window_start"],
        set_={"count": RateLimitBucket.__table__.c.count + 1},
    ).returning(RateLimitBucket.__table__.c.count)


def hit(session: Session, limit: Limit, subject: Subject, now: datetime) -> RateDecision:
    """Count one attempt for ``subject`` and say whether it is within the limit."""
    start = window_start(now, limit.window_seconds)
    statement = _upsert(session.get_bind().dialect.name, bucket_key(limit, subject), start)
    count = int(session.execute(statement).scalar_one())
    remaining = (start + timedelta(seconds=limit.window_seconds) - now).total_seconds()
    return RateDecision(
        allowed=count <= limit.max_hits,
        count=count,
        retry_after=max(1, int(remaining)),
        first_rejection=count == limit.max_hits + 1,
    )


def refund(session: Session, limit: Limit, subject: Subject, now: datetime) -> None:
    """Give one hit back in the current window (never below zero). The caller commits."""
    session.execute(
        update(RateLimitBucket)
        .where(
            RateLimitBucket.key == bucket_key(limit, subject),
            RateLimitBucket.window_start == window_start(now, limit.window_seconds),
            RateLimitBucket.count > 0,
        )
        .values(count=RateLimitBucket.count - 1)
    )


def reset(session: Session, limit: Limit, subject: Subject) -> int:
    """Forget every window of one subject (a successful login clears the phone); returns how
    many rows went. The caller commits."""
    result = session.execute(
        delete(RateLimitBucket).where(RateLimitBucket.key == bucket_key(limit, subject))
    )
    return int(getattr(result, "rowcount", 0) or 0)


def reset_group(session: Session, limit: Limit, group: str) -> int:
    """Forget every window of every ``(group, member)`` subject of one group (``unlock-owner``
    clears one phone from every address); returns how many rows went. The caller commits."""
    prefix = f"{limit.name}:{_digest(group)}:"
    result = session.execute(
        delete(RateLimitBucket).where(RateLimitBucket.key.startswith(prefix, autoescape=True))
    )
    return int(getattr(result, "rowcount", 0) or 0)


def purge_expired_windows(session: Session, now: datetime) -> int:
    """Remove windows that ended more than ``MAX_WINDOW_SECONDS`` ago; returns how many. A window
    of one of ``LONG_LIMITS`` is kept until its own length plus that margin has passed.

    Deletes ``PURGE_CHUNK`` rows per statement and commits after each, so an hourly job that
    finds a big backlog never holds one long lock on a table every login writes to.
    """
    _check_aware(now)
    cutoff = now - timedelta(seconds=MAX_WINDOW_SECONDS)
    still_running = [
        and_(
            RateLimitBucket.key.startswith(f"{limit.name}:", autoescape=True),
            RateLimitBucket.window_start >= cutoff - timedelta(seconds=limit.window_seconds),
        )
        for limit in LONG_LIMITS
    ]
    total = 0
    while True:
        oldest = (
            select(RateLimitBucket.key, RateLimitBucket.window_start)
            .where(RateLimitBucket.window_start < cutoff, not_(or_(*still_running)))
            .order_by(RateLimitBucket.window_start)
            .limit(PURGE_CHUNK)
        )
        result = session.execute(
            delete(RateLimitBucket).where(
                tuple_(RateLimitBucket.key, RateLimitBucket.window_start).in_(oldest)
            )
        )
        removed = int(getattr(result, "rowcount", 0) or 0)
        session.commit()
        total += removed
        if removed < PURGE_CHUNK:
            return total

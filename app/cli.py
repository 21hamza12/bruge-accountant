"""Command line interface.

``python -m app <command>`` with command one of: init-db, add-agency, bootstrap-agency,
create-owner, unlock-owner, reset-owner-password, reset-password, ai-budget, ai-smoke,
grant-app-role, purge-expired, import, seed-demo, link-clients, clear-agency-data.

Exit codes: 0 success, 1 failure (database, file, parse), 2 usage or refusal (bad arguments, a
name already taken, a role that may not be used), 130 interrupted at the password prompt.
"""

import argparse
import dataclasses
import getpass
import json
import logging
import re
import sqlite3
import sys
import time
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from pydantic import ValidationError
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app import agency_data, alerting, audit, client_links, db_roles, models
from app.ai import budget as ai_budget
from app.ai import pricing as ai_pricing
from app.ai.chat_client import AnthropicChatClient, ChatRequest
from app.ai.client import AiUnavailable
from app.auth.passwords import hash_password, password_policy_error
from app.auth.phone import InvalidPhoneError, mask_phone, normalize_phone
from app.auth.ratelimit import purge_expired_windows
from app.auth.temp_passwords import TEMP_PASSWORD_TTL
from app.branding import PRODUCT_NAME
from app.clock import utc_now
from app.db import Base, default_database_url, make_engine, make_session_factory
from app.demo import (
    ALL_PHONES,
    OVERRIDE_FLAG,
    DemoCollisionError,
    demo_target_refusal,
    seed_demo,
)
from app.formatting import money
from app.ingest import IngestResult, check_bytes, ingest_report, sanitize_filename
from app.observability import quiet_libraries
from app.owner.auth import (
    OwnerExistsError,
    OwnerNotFoundError,
    create_owner,
    reset_owner_password,
    unlock_owner,
)
from app.parsing.amadeus import MAX_FILE_BYTES, ParseError, parse_report
from app.repository import (
    AlreadyExistsError,
    ResetRefusedError,
    bootstrap_agency,
    create_agency,
    get_agency_by_slug,
    purge_expired,
    reset_user_password,
)
from app.settings import Settings, environment_is_production
from app.tenancy import bind_tenant

MAX_AI_BUDGET_USD = Decimal(100000)
EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130  # the shell convention for Ctrl-C

_log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_NAME_LENGTH = 200  # agencies.name is VARCHAR(200); the manager name is capped alike
SLUG_RULE = "slug must be lowercase letters, digits and hyphens (max 63)"


def _iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a YYYY-MM-DD date") from exc


def _usd_amount(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("not an amount in USD") from exc
    if not amount.is_finite() or amount < 0 or amount > MAX_AI_BUDGET_USD:
        raise argparse.ArgumentTypeError(f"the budget must be between 0 and {MAX_AI_BUDGET_USD}")
    return amount


class _Parser(argparse.ArgumentParser):
    """argparse echoes the offending text ("unrecognized arguments: --pa hunter2"), which would
    put a password typed in the wrong place on the screen and in the terminal scrollback. So a
    command line error prints the usage and a generic message, never the tokens. Sub-parsers
    are built from the same class."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(
            EXIT_USAGE,
            f"error: invalid command line (exit code {EXIT_USAGE}). Run with --help for details.\n",
        )


def _build_parser() -> argparse.ArgumentParser:
    db_option = _Parser(add_help=False)
    db_option.add_argument(
        "--db",
        help=(
            "database URL (default: $DATABASE_URL, else sqlite:///bruge.db). Prefer "
            "DATABASE_URL: a URL typed here can contain a password and ends up in your "
            "shell history and in process listings"
        ),
    )

    parser = _Parser(prog="python -m app", description=PRODUCT_NAME)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", parents=[db_option], help="create or upgrade the database schema")

    add = sub.add_parser("add-agency", parents=[db_option], help="register an agency")
    add.add_argument("slug", help="short unique id, e.g. bruge-voyages")
    add.add_argument("name", help="display name")

    boot = sub.add_parser(
        "bootstrap-agency",
        parents=[db_option],
        allow_abbrev=False,
        help="create an agency and its first manager (needs the owner database connection)",
        description=(
            "Create an agency and its first manager in one transaction. The password is read "
            "from a prompt (asked twice) or, with --password-stdin, from the first line of "
            "standard input. It is never accepted as an argument. --password-stdin is the "
            "non-interactive path, and the only one that works from a pipe or a script on "
            "Windows: the prompt reads the console keyboard and ignores redirected input."
        ),
    )
    boot.add_argument("slug", help="short unique id, e.g. bruge-voyages")
    boot.add_argument("name", help="agency display name")
    boot.add_argument("--manager-phone", required=True, help="the manager's login phone number")
    boot.add_argument("--manager-name", required=True, help="the manager's display name")
    boot.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from the first line of standard input instead of prompting",
    )

    owner = sub.add_parser(
        "create-owner",
        parents=[db_option],
        allow_abbrev=False,
        help="create the platform owner's account (/owner; needs the owner database connection)",
        description=(
            "Create the account of the platform owner, who signs in at /owner/login and belongs "
            "to no agency. The password is read from a prompt (asked twice) or, with "
            "--password-stdin, from the first line of standard input; it is never accepted as "
            "an argument and never printed. The owner must choose a new password at the first "
            "sign-in. Run it with the owner connection like bootstrap-agency: "
            'DATABASE_URL="$MIGRATION_DATABASE_URL".'
        ),
    )
    owner.add_argument("--phone", required=True, help="the owner's login phone number")
    owner.add_argument("--name", required=True, help="the owner's display name")
    owner.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from the first line of standard input instead of prompting",
    )

    unlock = sub.add_parser(
        "unlock-owner",
        parents=[db_option],
        allow_abbrev=False,
        help="clear the platform owner's sign-in limits for one phone (owner connection)",
        description=(
            "Clear the counters of failed owner sign-ins for this phone, from every address, so "
            "the owner can sign in again at once (somebody who knows the phone may have used "
            "them up). Nothing else changes. Audited with the masked phone. Run it with the "
            'owner connection like create-owner: DATABASE_URL="$MIGRATION_DATABASE_URL".'
        ),
    )
    unlock.add_argument("--phone", required=True, help="the owner's login phone number")

    owner_reset = sub.add_parser(
        "reset-owner-password",
        parents=[db_option],
        allow_abbrev=False,
        help="set a new password for the platform owner (owner connection)",
        description=(
            "Set a new password for the owner with this phone: read from a prompt (asked twice) "
            "or, with --password-stdin, from the first line of standard input; never accepted "
            "as an argument and never printed. It must be changed at the next sign-in; every "
            "owner session is revoked and the sign-in limits of the phone are cleared. Run it "
            'with the owner connection like create-owner: DATABASE_URL="$MIGRATION_DATABASE_URL".'
        ),
    )
    owner_reset.add_argument("--phone", required=True, help="the owner's login phone number")
    owner_reset.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from the first line of standard input instead of prompting",
    )

    reset = sub.add_parser(
        "reset-password",
        parents=[db_option],
        allow_abbrev=False,
        help="issue a temporary password to any user, a manager included (owner connection)",
        description=(
            "Issue a temporary password to the active user with this phone number, whatever "
            "their role, revoke their sessions and audit it. This is how a locked-out manager "
            "gets back in: a manager can only reset staff from the web. The temporary password "
            "is printed ONCE on standard output (valid 30 minutes, usable once, the user must "
            "change it at login); it is never logged or stored in clear. Run it with the owner "
            'connection like bootstrap-agency: DATABASE_URL="$MIGRATION_DATABASE_URL".'
        ),
    )
    reset.add_argument("--phone", required=True, help="the user's login phone number")

    grant = sub.add_parser(
        "grant-app-role",
        parents=[db_option],
        help="(re)apply the app role's privileges (needs the owner database connection)",
        description=(
            "Grant the application role exactly its privileges (app.db_roles.GRANTS), e.g. for "
            "a role created after migration 0003 ran. Safe to repeat. Refuses a role that is a "
            "superuser or has BYPASSRLS."
        ),
    )
    grant.add_argument("role", help="the role name (lowercase letters, digits, underscore)")

    sub.add_parser(
        "ai-smoke",
        help="check the configured Anthropic key with one tiny call (no database)",
        description=(
            "One minimal chat call with a fixed question and no data, to prove the key and the "
            "model work. Prints ok or failed, the model and the token counts; never the key or "
            "the answer. Run it in Render Shell. Not metered against any agency's budget."
        ),
    )

    sub.add_parser(
        "purge-expired",
        parents=[db_option],
        help="delete expired sessions and temporary passwords and audit events past retention",
    )

    seed = sub.add_parser(
        "seed-demo",
        parents=[db_option],
        allow_abbrev=False,
        help="create two demo agencies with managers and staff (never in production)",
        description=(
            "Create the demo agencies demo-a and demo-b, each with a manager; demo-a also gets "
            "two staff linked to the signs 0004SV and 0009ER, and demo-b receives the fixture. "
            "One password for all four accounts is read from the first line of standard input "
            "(--password-stdin is required); it is never an argument and never printed. "
            "Everything is created in one transaction (all or nothing). Refuses when "
            "ENV=production, when any demo slug or phone is already taken (it names each one), "
            "and when the database is neither SQLite nor on this machine unless the override "
            "flag is given."
        ),
    )
    seed.add_argument(
        OVERRIDE_FLAG,
        action="store_true",
        dest="allow_remote",
        help="allow a database that is neither SQLite nor localhost (never ENV=production)",
    )
    seed.add_argument("--fixture", required=True, type=Path, help="an Amadeus report (.xlsx)")
    seed.add_argument(
        "--password-stdin",
        action="store_true",
        required=True,
        help="read the shared demo password from the first line of standard input",
    )

    ai = sub.add_parser(
        "ai-budget",
        parents=[db_option],
        allow_abbrev=False,
        help="set an agency's monthly AI budget, or switch its AI off (owner connection)",
        description=(
            "Set the monthly budget (in USD) of the AI screenshot reading for one agency, or "
            "switch it off for that agency with --disable (--enable switches it back on). With "
            "no row an agency has the default AI_MONTHLY_BUDGET_USD and the feature on. There is "
            "no operator screen yet, so this is the only way to change it. Run it with the owner "
            'connection like reset-password: DATABASE_URL="$MIGRATION_DATABASE_URL".'
        ),
    )
    ai.add_argument("slug", help="the agency's slug")
    ai.add_argument("--usd", type=_usd_amount, help="monthly budget in USD, e.g. 5 or 12.50")
    switch = ai.add_mutually_exclusive_group()
    switch.add_argument("--disable", action="store_true", help="switch the AI off for the agency")
    switch.add_argument("--enable", action="store_true", help="switch the AI back on")

    link = sub.add_parser(
        "link-clients",
        parents=[db_option],
        allow_abbrev=False,
        help="settle the client of one agency's waiting sales, in batches (counts only)",
        description=(
            "Find the client of every sale of the agency that is not settled yet (the sales "
            "stored before phase G, and any changed since), 100 per short transaction, under the "
            "same rule as the pages: a sale is linked only when nothing contradicts it, the "
            "others wait in « Ventes sans client ». Safe to run again, and while the agency "
            "works: a sale being edited is left for the next run. Prints counts only."
        ),
    )
    link.add_argument("--agency", required=True, help="the agency's slug")

    clear = sub.add_parser(
        "clear-agency-data",
        parents=[db_option],
        allow_abbrev=False,
        help="delete every trial of one agency, keeping the agency and its accounts (owner "
        "connection)",
        description=(
            "Delete the activity of one agency: sales, reports, days, exports, comparisons, "
            "clients and their accounts, invoices, partner movements and closings, the chat, "
            "the audit events of that activity and its users' sessions. The agency, its "
            "settings, its users and their passwords, the staff signs, the partners with their "
            "fees and aliases, the AI usage and the security audit trail stay. It must run in a "
            "terminal. Without --delete it is a dry run: it prints the rows per table "
            "and deletes nothing. With --delete it prints the same counts, asks you to type the "
            "agency's slug, and deletes everything in one transaction (all or nothing). It "
            "cannot be undone: take a backup first. Run it with the owner connection: "
            'DATABASE_URL="$MIGRATION_DATABASE_URL".'
        ),
    )
    clear.add_argument("--agency", required=True, help="the agency's slug")
    clear.add_argument(
        "--delete",
        action="store_true",
        help="really delete (asks for the slug first); without it, a dry run",
    )

    imp = sub.add_parser("import", parents=[db_option], help="import an Amadeus daily report")
    imp.add_argument("file", type=Path, help="Amadeus report (.xlsx)")
    imp.add_argument("--agency", required=True, help="agency slug (must already exist)")
    imp.add_argument(
        "--date", type=_iso_date, help="override the report date (YYYY-MM-DD) for this import"
    )
    return parser


def _json_default(value: object) -> Any:
    if isinstance(value, Decimal):
        return money(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"cannot serialise {type(value).__name__}")


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, default=_json_default, ensure_ascii=False, indent=2))


def _is_unique_violation(exc: IntegrityError) -> bool:
    """Only a UNIQUE violation means "already exists". A CHECK, NOT NULL or foreign key failure
    is a bug or bad data, and calling it a duplicate would hide it."""
    orig = exc.orig
    if getattr(orig, "sqlstate", None) == "23505":  # psycopg: unique_violation
        return True
    return isinstance(orig, sqlite3.IntegrityError) and "UNIQUE constraint failed" in str(orig)


def _fail(message: str, code: int) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code


_REVISION = re.compile(r"\d{4}", re.ASCII)


class UpgradeSkipped(RuntimeError):
    """Sent as an alert: ``init-db`` left a database newer than this release alone (a rollback).
    The text is fixed: no URL, no data."""


class NotOurDatabase(RuntimeError):
    """Sent as an alert: the database says it is newer, but lacks tables of this release."""


@dataclasses.dataclass(frozen=True)
class _Ahead:
    revisions: list[str]  # the database's, when every unknown one is simply later than our head
    missing: list[str]  # tables of this release (its models) the database does not have


def _ahead_of_scripts(cfg: Config, url: str) -> _Ahead:
    """When the database was migrated by a NEWER release: its revisions (every one unknown here,
    a four-digit number above our head, revisions being numbered in order) and the tables of this
    release it lacks. A newer release of ours only ever adds (expand-only migrations), so a
    database that is really ours has every table this release knows, the core ones and those of
    our own head. Empty revisions otherwise, also for an unknown revision that is not simply
    later: then the upgrade fails, as it should."""
    nothing = _Ahead([], [])
    script = ScriptDirectory.from_config(cfg)
    known = {r.revision for r in script.walk_revisions()}
    heads = script.get_heads()
    if not heads or not all(_REVISION.fullmatch(h) for h in heads):
        return nothing
    try:
        engine = make_engine(url)
        try:
            with engine.connect() as conn:
                current = MigrationContext.configure(conn).get_current_heads()
                present = set(inspect(conn).get_table_names())
        finally:
            engine.dispose()
    except SQLAlchemyError:
        return nothing  # the upgrade reports it
    unknown = [r for r in current if r not in known]
    newest = max(int(h) for h in heads)
    if unknown and all(_REVISION.fullmatch(r) and int(r) > newest for r in unknown):
        wanted = set(Base.metadata.tables) | {"alembic_version"}
        return _Ahead(list(current), sorted(wanted - present))
    return nothing


def _init_db(url: str) -> int:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    ahead = _ahead_of_scripts(cfg, url)
    if ahead.revisions:
        heads = ", ".join(ScriptDirectory.from_config(cfg).get_heads())
        revisions = ", ".join(ahead.revisions)
        if ahead.missing:
            shown = ", ".join(ahead.missing[:5])
            alerting.capture_exception(
                NotOurDatabase("init-db refused a database that lacks tables of this release"),
                job="init-db",
            )
            return _fail(
                f"the database is at revision {revisions}, unknown to this release ({heads}), "
                f"and lacks {len(ahead.missing)} of its tables ({shown}): it is not a newer "
                "database of this application. Check DATABASE_URL. Nothing was changed.",
                EXIT_FAILURE,
            )
        message = (
            f"warning: the database is at revision {revisions}, newer than this release "
            f"({heads}): a rollback. Nothing was changed."
        )
        print(message, file=sys.stderr)
        _log.warning("init-db: database ahead of this release, nothing changed")
        alerting.capture_exception(
            UpgradeSkipped("init-db skipped the upgrade: the database is newer than this release"),
            job="init-db",
        )
        return EXIT_OK
    try:
        command.upgrade(cfg, "head")
    except CommandError as exc:
        alerting.capture_exception(exc, job="init-db")
        return _fail(f"migration failed: {exc}", EXIT_FAILURE)
    print("database ready")
    return EXIT_OK


def _add_agency(url: str, slug: str, name: str) -> int:
    if not _SLUG_RE.match(slug):
        return _fail(SLUG_RULE, EXIT_USAGE)
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            if get_agency_by_slug(session, slug) is not None:
                return _fail(f"agency {slug!r} already exists", EXIT_USAGE)
            agency = create_agency(session, slug, name)
            _emit(
                {
                    "id": agency.id,
                    "slug": agency.slug,
                    "name": agency.name,
                    "currency": agency.currency,
                }
            )
    except IntegrityError as exc:
        if not _is_unique_violation(exc):
            raise
        return _fail(f"agency {slug!r} already exists", EXIT_USAGE)
    finally:
        engine.dispose()
    return EXIT_OK


class _PromptEnded(Exception):
    """The password prompt ended without a password (end of input, or Ctrl-C)."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _read_password(from_stdin: bool) -> str:
    """The password from stdin or from two hidden prompts; ValueError messages hold no secret."""
    if from_stdin:
        line = sys.stdin.readline()
        password = line.removesuffix("\n").removesuffix("\r")
        if not password:
            raise ValueError("no password received on standard input")
        return password
    try:
        password = getpass.getpass("Password: ")
        confirmation = getpass.getpass("Confirm password: ")
    except EOFError:
        raise _PromptEnded(
            "no password could be read (end of input). Without a terminal, e.g. in a script or "
            "on Windows from a pipe, use --password-stdin",
            EXIT_USAGE,
        ) from None
    except KeyboardInterrupt:
        raise _PromptEnded(
            "cancelled; nothing was created (--password-stdin skips the prompt)", EXIT_INTERRUPTED
        ) from None
    if confirmation != password:
        raise ValueError("the two passwords do not match")
    return password


def _operator() -> str:
    """Who is at the keyboard, for the audit trail (the OS user name; never a secret)."""
    try:
        return getpass.getuser()
    except (OSError, KeyError, ImportError):
        return "unknown"


def _bootstrap(url: str, args: argparse.Namespace) -> int:
    slug, name, manager = args.slug, args.name.strip(), args.manager_name.strip()
    if not _SLUG_RE.match(slug):
        return _fail(SLUG_RULE, EXIT_USAGE)
    if not name or len(name) > MAX_NAME_LENGTH:
        return _fail(f"agency name must be 1 to {MAX_NAME_LENGTH} characters", EXIT_USAGE)
    if not manager or len(manager) > MAX_NAME_LENGTH:
        return _fail(f"manager name must be 1 to {MAX_NAME_LENGTH} characters", EXIT_USAGE)
    try:
        phone = normalize_phone(args.manager_phone)
        password = _read_password(args.password_stdin)
    except _PromptEnded as exc:
        print(file=sys.stderr)  # the prompt left the cursor mid-line
        return _fail(str(exc), exc.code)
    except (InvalidPhoneError, ValueError) as exc:
        return _fail(str(exc), EXIT_USAGE)
    problem = password_policy_error(password, phone)
    if problem is not None:
        return _fail(problem, EXIT_USAGE)
    password_hash = hash_password(password)
    del password  # only the hash goes any further
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            created = bootstrap_agency(
                session, slug, name, phone, manager, password_hash, operator=_operator()
            )
    except AlreadyExistsError as exc:
        what = f"agency {slug!r}" if exc.what == "slug" else "a user with this phone number"
        return _fail(f"{what} already exists", EXIT_USAGE)
    except IntegrityError as exc:
        if not _is_unique_violation(exc):
            raise
        # Lost a race against a concurrent creation of the same slug or phone number.
        return _fail("the agency slug or the manager's phone number already exists", EXIT_USAGE)
    finally:
        engine.dispose()
    _emit({"agency_id": created.agency_id, "user_id": created.user_id})
    return EXIT_OK


def _create_owner(url: str, args: argparse.Namespace) -> int:
    name = " ".join(args.name.split())
    if not name or len(name) > 100:
        return _fail("the owner's name must be 1 to 100 characters", EXIT_USAGE)
    try:
        phone = normalize_phone(args.phone)
        password = _read_password(args.password_stdin)
    except _PromptEnded as exc:
        print(file=sys.stderr)  # the prompt left the cursor mid-line
        return _fail(str(exc), exc.code)
    except (InvalidPhoneError, ValueError) as exc:
        return _fail(str(exc), EXIT_USAGE)
    problem = password_policy_error(password, phone)
    if problem is not None:
        return _fail(problem, EXIT_USAGE)
    password_hash = hash_password(password)
    del password  # only the hash goes any further
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            owner_id = create_owner(
                session, phone, name, password_hash, utc_now(), operator=_operator()
            )
    except OwnerExistsError:
        return _fail("an owner with this phone number already exists", EXIT_USAGE)
    except IntegrityError as exc:
        if not _is_unique_violation(exc):
            raise
        return _fail("an owner with this phone number already exists", EXIT_USAGE)
    finally:
        engine.dispose()
    print(
        "Owner created. Sign in at /owner/login; a new password must be chosen at the first "
        "sign-in.",
        file=sys.stderr,
    )
    _emit({"owner_id": owner_id, "phone": mask_phone(phone)})
    return EXIT_OK


def _unlock_owner(url: str, args: argparse.Namespace) -> int:
    try:
        phone = normalize_phone(args.phone)
    except InvalidPhoneError as exc:
        return _fail(str(exc), EXIT_USAGE)
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            cleared = unlock_owner(session, phone, utc_now(), operator=_operator())
    except OwnerNotFoundError:
        return _fail("no owner has this phone number; nothing was changed", EXIT_USAGE)
    finally:
        engine.dispose()
    print("The owner can sign in again now.", file=sys.stderr)
    _emit({"phone": mask_phone(phone), "counters_cleared": cleared})
    return EXIT_OK


def _reset_owner_password(url: str, args: argparse.Namespace) -> int:
    try:
        phone = normalize_phone(args.phone)
        password = _read_password(args.password_stdin)
    except _PromptEnded as exc:
        print(file=sys.stderr)  # the prompt left the cursor mid-line
        return _fail(str(exc), exc.code)
    except (InvalidPhoneError, ValueError) as exc:
        return _fail(str(exc), EXIT_USAGE)
    problem = password_policy_error(password, phone)
    if problem is not None:
        return _fail(problem, EXIT_USAGE)
    password_hash = hash_password(password)
    del password  # only the hash goes any further
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            owner_id = reset_owner_password(
                session, phone, password_hash, utc_now(), operator=_operator()
            )
    except OwnerNotFoundError:
        return _fail("no owner has this phone number; nothing was changed", EXIT_USAGE)
    finally:
        engine.dispose()
    print(
        "Password set. Sign in at /owner/login; a new password must be chosen at that sign-in. "
        "Every owner session was revoked.",
        file=sys.stderr,
    )
    _emit({"owner_id": owner_id, "phone": mask_phone(phone)})
    return EXIT_OK


def _reset_password(url: str, args: argparse.Namespace) -> int:
    try:
        phone = normalize_phone(args.phone)
    except InvalidPhoneError as exc:
        return _fail(str(exc), EXIT_USAGE)
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            result = reset_user_password(session, phone, utc_now(), operator=_operator())
    except ResetRefusedError as exc:
        if exc.reason == "inactive":
            return _fail("this account is deactivated; nothing was changed", EXIT_USAGE)
        return _fail("no user has this phone number; nothing was changed", EXIT_USAGE)
    finally:
        engine.dispose()
    print(
        "The temporary password below is shown ONCE. Give it to the user now; it is valid for "
        f"{int(TEMP_PASSWORD_TTL.total_seconds() // 60)} minutes and works once, and they must "
        "choose a new password at login. Their other sessions were revoked.",
        file=sys.stderr,
    )
    _emit(
        {
            "user_id": result.user_id,
            "agency_id": result.agency_id,
            "role": result.role,
            "phone": mask_phone(phone),
            "valid_minutes": int(TEMP_PASSWORD_TTL.total_seconds() // 60),
            "temporary_password": result.temporary_password,
        }
    )
    return EXIT_OK


def _ai_budget(url: str, args: argparse.Namespace) -> int:
    if args.usd is None and not args.disable and not args.enable:
        return _fail("give --usd N, --disable or --enable", EXIT_USAGE)
    enabled = False if args.disable else (True if args.enable else None)
    settings = Settings()
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            agency = get_agency_by_slug(session, args.slug)
            if agency is None:
                return _fail(f"no agency has the slug {args.slug!r}", EXIT_USAGE)
            bind_tenant(session, agency.id)
            now = utc_now()
            row = ai_budget.set_limits(
                session,
                agency.id,
                budget_usd=args.usd,
                enabled=enabled,
                default_budget_usd=settings.ai_monthly_budget_usd,
                now=now,
            )
            audit.record(
                session,
                audit.AI_BUDGET_SET,
                agency_id=agency.id,
                details={
                    "budget_micro_usd": row.monthly_budget_micro_usd,
                    "enabled": row.enabled,
                    "operator": _operator(),
                },
                now=now,
            )
            spent = ai_budget.month_to_date_micro(session, agency.id, now)
            session.commit()
            _emit(
                {
                    "agency": agency.slug,
                    "enabled": bool(row.enabled),
                    "monthly_budget_usd": ai_pricing.micro_to_usd_text(
                        int(row.monthly_budget_micro_usd)
                    ),
                    "spent_this_month_usd": ai_pricing.micro_to_usd_text(spent),
                }
            )
    finally:
        engine.dispose()
    return EXIT_OK


def _grant_app_role(url: str, role: str) -> int:
    try:
        db_roles.validate_role_name(role)
    except ValueError as exc:
        return _fail(str(exc), EXIT_USAGE)
    engine = make_engine(url)
    try:
        if engine.dialect.name != "postgresql":
            return _fail("grants only exist on PostgreSQL; there is nothing to do here", EXIT_USAGE)
        try:
            with engine.begin() as connection:
                db_roles.apply_grants(connection, role)
        except RuntimeError as exc:  # includes PrivilegedRoleError
            return _fail(str(exc), EXIT_USAGE)
    finally:
        engine.dispose()
    _emit({"role": role, "tables": sorted(db_roles.GRANTS)})
    return EXIT_OK


def _purge_expired(url: str) -> int:
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            counts = purge_expired(session)
            windows = purge_expired_windows(session, utc_now())
            session.commit()
    finally:
        engine.dispose()
    _emit(
        {
            **dataclasses.asdict(counts),
            "rate_limit_buckets": windows,
            "total": counts.total + windows,
        }
    )
    return EXIT_OK


def _seed_demo(url: str, args: argparse.Namespace) -> int:
    refusal = demo_target_refusal(url, allow_remote=args.allow_remote)
    if refusal is not None:
        return _fail(refusal, EXIT_USAGE)
    try:
        password = _read_password(True)
    except ValueError as exc:
        return _fail(str(exc), EXIT_USAGE)
    for phone in ALL_PHONES:
        problem = password_policy_error(password, phone)
        if problem is not None:
            return _fail(problem, EXIT_USAGE)
    fixture: Path = args.fixture
    try:
        with fixture.open("rb") as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
        check_bytes(data)
        parsed = parse_report(data)  # a bad fixture is refused before anything is written
    except OSError as exc:
        return _fail(f"cannot read {fixture}: {exc.strerror or exc}", EXIT_FAILURE)
    except ParseError as exc:
        return _fail(str(exc), EXIT_FAILURE)
    engine = make_engine(url)
    try:
        seeded = seed_demo(
            make_session_factory(engine),
            parsed,
            data,
            sanitize_filename(fixture.name),
            password,
            _operator(),
        )
    except DemoCollisionError as exc:
        return _fail(
            f"the demo accounts already exist ({', '.join(exc.fields)} already taken); "
            "nothing was changed",
            EXIT_USAGE,
        )
    finally:
        engine.dispose()
    _emit(
        {
            "demo-a": {
                "agency_id": seeded.agency_a,
                "manager_id": seeded.manager_a,
                "staff_ids": [seeded.staff_sv, seeded.staff_er],
            },
            "demo-b": {
                "agency_id": seeded.agency_b,
                "manager_id": seeded.manager_b,
                "upload_id": seeded.upload_b,
            },
        }
    )
    return EXIT_OK


def _password_argument_error(argv: Sequence[str]) -> str | None:
    """A password typed on the command line lands in shell history and process listings.

    argparse would echo the offending text back ("unrecognized arguments: --password x"), so
    anything that looks like a password option is refused here, before argparse sees it.
    """
    for token in argv:
        flag = token.split("=", 1)[0]
        long_form = flag.startswith("--pass") and flag != "--password-stdin"
        short_form = flag.startswith("-p") and not flag.startswith("--")  # -p x, -pX, -p=x
        if long_form or short_form:
            return (
                "the password is never accepted as an argument; use --password-stdin or the prompt"
            )
    return None


def _date_warning(result: IngestResult) -> str | None:
    """A sentence when some tickets of this import belong to a day other than ``report_date``."""
    if not result.dates_differ:
        return None
    days = ", ".join(f"{day.isoformat()} ({count})" for day, count in result.ticket_dates)
    return (
        f"the report date is {result.report_date.isoformat()}, but tickets that already existed "
        f"keep their original day: the tickets of this import belong to {days}"
    )


LINK_PAUSE_S = 0.1  # between two batches: the lock is free for the pages and the sale forms
LINK_RETRIES = 3  # a batch that lost a lock race is tried again this many times


def _link_clients(url: str, slug: str) -> int:
    """Settle the client of every waiting sale of one agency, in batches of
    ``client_links.BATCH``, each its own short transaction under the agency's clients lock.
    Safe to run again and while the agency works: a sale being edited is skipped (the next run or
    page takes it), a save never waits for it. Prints counts only, never a name or a phone."""
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            agency = get_agency_by_slug(session, slug)
            if agency is None:
                return _fail(f"unknown agency {slug!r}", EXIT_USAGE)
            agency_id = agency.id
            bind_tenant(session, agency_id)  # row-level security: everything below is this agency
            before = client_links.pending_count(session, agency_id)
            session.commit()
            looked = batches = retries = 0
            limit = before // client_links.BATCH + 10  # new sales keep coming: never endless
            while batches < limit:
                try:
                    done = client_links.sync_sales(
                        session, agency_id, utc_now(), limit=client_links.BATCH
                    )
                    session.commit()
                except DBAPIError as exc:
                    session.rollback()
                    if not client_links.lost_lock(exc) or retries >= LINK_RETRIES:
                        raise
                    retries += 1
                    time.sleep(LINK_PAUSE_S * 10)
                    continue
                batches += 1
                looked += done
                if done < client_links.BATCH:
                    break
                time.sleep(LINK_PAUSE_S)
            status = models.SaleClient.status
            by_status = dict(
                session.execute(
                    select(status, func.count())
                    .where(models.SaleClient.agency_id == agency_id)
                    .group_by(status)
                ).all()
            )
            clients = session.scalar(
                select(func.count())
                .select_from(models.Client)
                .where(models.Client.agency_id == agency_id, models.Client.merged_into_id.is_(None))
            )
            left = client_links.pending_count(session, agency_id)
            session.commit()
    finally:
        engine.dispose()
    _emit(
        {
            "agency": slug,
            "batches": batches,
            "sales_settled": looked,
            "to_settle_before": before,
            "to_settle_now": left,
            "links": {str(k): int(v) for k, v in sorted(by_status.items())},
            "active_clients": int(clients or 0),
        }
    )
    return EXIT_OK


def _stdin_is_terminal() -> bool:
    """Whether a person can type the confirmation (the tests replace this seam)."""
    isatty = getattr(sys.stdin, "isatty", None)
    return bool(callable(isatty) and isatty())


def _read_confirmation(slug: str) -> str:
    """The line the operator types (visible), without its line ending; empty at end of input."""
    print(
        f"This deletes the data above for good. Type the agency's slug ({slug}) to confirm: ",
        end="",
        file=sys.stderr,
        flush=True,
    )
    try:
        line = sys.stdin.readline()
    except KeyboardInterrupt:
        raise _PromptEnded("cancelled; nothing was deleted", EXIT_INTERRUPTED) from None
    return line.removesuffix("\n").removesuffix("\r")


NOTHING_DELETED = "nothing was deleted (the transaction was rolled back)"


def _clear_in_one_transaction(
    session: Session, agency_id: int
) -> tuple[dict[str, int], agency_data.Plan]:
    """The delete, the audit event, the final check and the commit: all or nothing."""
    now = utc_now()
    deleted = agency_data.clear(session, agency_id)
    audit.record(
        session,
        audit.AGENCY_DATA_CLEARED,
        agency_id=agency_id,
        details={"operator": _operator(), "deleted": deleted},
        now=now,
    )
    remaining = agency_data.plan(session, agency_id)
    if remaining.total:
        raise agency_data.ClearError("rows are left after the clear")
    session.commit()
    return deleted, remaining


def _clear_agency_data(url: str, slug: str, really: bool) -> int:
    """A dry run, or (``really``) the counts, the typed slug, then one all-or-nothing delete."""
    if really and not _stdin_is_terminal():
        return _fail(
            "--delete asks you to type the agency's slug, so it must run in a terminal (standard "
            "input is not one); nothing was deleted",
            EXIT_USAGE,
        )
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            agency = get_agency_by_slug(session, slug)
            if agency is None:
                return _fail(f"unknown agency {slug!r}; nothing was changed", EXIT_USAGE)
            agency_id = agency.id
            bind_tenant(session, agency_id)  # row-level security: everything below is this agency
            plan = agency_data.plan(session, agency_id)
            session.rollback()  # no transaction stays open while the operator reads and types
            _emit(
                {
                    "agency": slug,
                    "mode": "plan" if really else "dry-run",
                    "delete": plan.delete,
                    "total_to_delete": plan.total,
                    "keep": plan.keep,
                }
            )
            if not really:
                print("Dry run: nothing was deleted. Add --delete to delete.", file=sys.stderr)
                return EXIT_OK
            sys.stdout.flush()
            try:
                typed = _read_confirmation(slug)
            except _PromptEnded as exc:
                print(file=sys.stderr)
                return _fail(str(exc), exc.code)
            if typed != slug:
                print(file=sys.stderr)
                return _fail("the slug typed does not match; nothing was deleted", EXIT_USAGE)
            try:
                deleted, remaining = _clear_in_one_transaction(session, agency_id)
            except KeyboardInterrupt:
                session.rollback()
                return _fail(f"interrupted; {NOTHING_DELETED}", EXIT_INTERRUPTED)
            except SQLAlchemyError:
                session.rollback()
                print(f"error: the clear failed; {NOTHING_DELETED}", file=sys.stderr)
                raise  # main() prints the database error and exits 1
            except Exception as exc:  # db_roles' RuntimeError, ClearError, anything else
                session.rollback()
                return _fail(f"{type(exc).__name__}: {exc}; {NOTHING_DELETED}", EXIT_FAILURE)
    finally:
        engine.dispose()
    print("The agency's data was deleted. Its users sign in again.", file=sys.stderr)
    _emit(
        {
            "agency": slug,
            "mode": "deleted",
            "deleted": deleted,
            "total_deleted": sum(deleted.values()),
            "remaining": remaining.delete,
            "keep": remaining.keep,
        }
    )
    return EXIT_OK


def _import(url: str, file: Path, slug: str, override: date | None) -> int:
    engine = make_engine(url)
    try:
        with make_session_factory(engine)() as session:
            agency = get_agency_by_slug(session, slug)
            if agency is None:
                return _fail(
                    f"unknown agency {slug!r}; create it first with: add-agency {slug} <name>",
                    EXIT_USAGE,
                )
            try:
                with file.open("rb") as fh:
                    data = fh.read(MAX_FILE_BYTES + 1)
            except OSError as exc:
                return _fail(f"cannot read {file}: {exc.strerror or exc}", EXIT_FAILURE)
            bind_tenant(session, agency.id)  # row-level security: everything below is this agency
            result = ingest_report(
                session, agency.id, data, file.name, report_date_override=override
            )
            report_date = result.report_date
            _emit(
                {
                    "agency": agency.slug,
                    "report_date": report_date,
                    "ticket_dates": {day.isoformat(): count for day, count in result.ticket_dates},
                    "date_warning": _date_warning(result),
                    "upload_id": result.upload_id,
                    "inserted": result.inserted,
                    "updated": result.updated,
                    "warnings": list(result.warnings),
                }
            )
    except ParseError as exc:
        return _fail(str(exc), EXIT_FAILURE)
    finally:
        engine.dispose()
    return EXIT_OK


def _database_failure(exc: SQLAlchemyError) -> int:
    if not isinstance(exc, DBAPIError):
        return _fail("invalid database URL or configuration", EXIT_FAILURE)
    detail = str(exc.orig)
    lowered = detail.lower()
    if "no such table" in lowered or "does not exist" in lowered:
        return _fail("database is not ready; run: init-db", EXIT_FAILURE)
    if (
        "permission denied" in lowered
        or "row-level security" in lowered
        or "must be owner" in lowered
    ):
        return _fail(
            f"database error: {detail}\nAdministrative commands (add-agency, bootstrap-agency, "
            "create-owner, unlock-owner, reset-owner-password, ai-budget, clear-agency-data) need "
            "the owner "
            "connection, not the web application's role: "
            "run them with DATABASE_URL set to the value of MIGRATION_DATABASE_URL.",
            EXIT_FAILURE,
        )
    return _fail(f"database error: {detail}", EXIT_FAILURE)


def _use_utf8_output() -> None:
    # Names may be Arabic/French; never crash on a legacy console codepage.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")


OWNER_COMMANDS = frozenset({"init-db", "grant-app-role"})


def _default_url_for(command_name: str) -> str:
    """init-db and grant-app-role act as the owner role when MIGRATION_DATABASE_URL is set."""
    settings = Settings()
    if command_name in OWNER_COMMANDS and settings.migration_database_url is not None:
        owner_url = settings.migration_database_url.get_secret_value()
        if owner_url:
            return owner_url
    return settings.database_url.get_secret_value() or default_database_url()


# Run by Render, or by the operator on a deploy day: a failure must alert.
JOB_COMMANDS = frozenset({"init-db", "purge-expired", "link-clients"})


def _start_alerting() -> bool:
    """Error alerts for a job, when SENTRY_DSN is set. A configuration that does not load has
    already been reported by the command itself, so it simply stays off here."""
    try:
        return alerting.init_alerting(Settings())
    except ValidationError:
        return False


def _config_problems(exc: ValidationError) -> str:
    # Messages only: the offending values (URLs with passwords) are never echoed.
    return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())


SMOKE_QUESTION = "ping"
SMOKE_MAX_TOKENS = 128


def _ai_smoke() -> int:
    try:
        settings = Settings()
    except ValidationError as exc:
        return _fail(f"invalid configuration: {_config_problems(exc)}", EXIT_FAILURE)
    if not settings.has_ai_key or settings.anthropic_api_key is None:
        return _fail("ai-smoke: ANTHROPIC_API_KEY is not set", EXIT_FAILURE)
    if settings.ai_enabled is False:
        return _fail("ai-smoke: AI_ENABLED=false (the AI is switched off)", EXIT_FAILURE)
    model = settings.ai_chat_model
    client = AnthropicChatClient(
        settings.anthropic_api_key.get_secret_value().strip(),
        timeout_s=settings.ai_chat_timeout_s,
        max_retries=settings.ai_chat_max_retries,
    )
    quiet_libraries()  # the SDK was just imported: it may have lowered its loggers
    noop_tool = {
        "name": "noop",
        "description": "Unused: present only so the request has the same shape as the chat's.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "strict": True,
    }
    request = ChatRequest(
        model=model,
        system="This is a connectivity check. Answer with the single word: ok.",
        tools=[noop_tool],
        messages=[{"role": "user", "content": SMOKE_QUESTION}],
        tool_choice={"type": "none"},
        max_tokens=SMOKE_MAX_TOKENS,
    )
    try:
        response = client.complete(request)
    except AiUnavailable as exc:
        return _fail(f"ai-smoke: failed kind={exc.kind} model={model}", EXIT_FAILURE)
    # Only counts are printed: the answer is dropped on purpose.
    print(
        f"ai-smoke: ok model={model} input_tokens={response.input_tokens} "
        f"output_tokens={response.output_tokens}"
    )
    return EXIT_OK


def _dispatch(args: argparse.Namespace, url: str) -> int:
    if args.command == "init-db":
        return _init_db(url)
    if args.command == "add-agency":
        return _add_agency(url, args.slug, args.name)
    if args.command == "bootstrap-agency":
        return _bootstrap(url, args)
    if args.command == "create-owner":
        return _create_owner(url, args)
    if args.command == "unlock-owner":
        return _unlock_owner(url, args)
    if args.command == "reset-owner-password":
        return _reset_owner_password(url, args)
    if args.command == "reset-password":
        return _reset_password(url, args)
    if args.command == "ai-budget":
        return _ai_budget(url, args)
    if args.command == "grant-app-role":
        return _grant_app_role(url, args.role)
    if args.command == "purge-expired":
        return _purge_expired(url)
    if args.command == "seed-demo":
        return _seed_demo(url, args)
    if args.command == "link-clients":
        return _link_clients(url, args.agency)
    if args.command == "clear-agency-data":
        return _clear_agency_data(url, args.agency, args.delete)
    return _import(url, args.file, args.agency, args.date)


def main(argv: Sequence[str] | None = None) -> int:
    _use_utf8_output()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv[:1] == ["seed-demo"] and environment_is_production():
        return _fail("seed-demo never runs in production (ENV=production)", EXIT_USAGE)
    if raw_argv[:1] in (
        ["bootstrap-agency"],
        ["seed-demo"],
        ["create-owner"],
        ["reset-owner-password"],
    ):
        refusal = _password_argument_error(raw_argv)
        if refusal is not None:
            return _fail(refusal, EXIT_USAGE)
    args = _build_parser().parse_args(argv)
    if args.command == "ai-smoke":
        return _ai_smoke()
    try:
        url: str = args.db or _default_url_for(args.command)
    except ValidationError as exc:
        # Messages only: the offending values (URLs with passwords) are never echoed.
        return _fail(f"invalid configuration: {_config_problems(exc)}", EXIT_FAILURE)
    alerting_on = args.command in JOB_COMMANDS and _start_alerting()
    try:
        return _dispatch(args, url)
    except SQLAlchemyError as exc:
        if alerting_on:
            alerting.capture_exception(exc, job=args.command)
        return _database_failure(exc)
    except Exception as exc:
        if alerting_on:
            alerting.capture_exception(exc, job=args.command)
        raise
    finally:
        if alerting_on:
            alerting.flush()

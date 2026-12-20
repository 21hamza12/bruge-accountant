"""CLI ``create-owner``, ``unlock-owner`` and ``reset-owner-password`` (phase I): the platform
owner's account, made and repaired only from the command line, the password read from a prompt
or standard input and never echoed. Every name and number is invented."""

from __future__ import annotations

import io
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.auth import ratelimit
from app.auth.passwords import TOO_SHORT, verify_password
from app.auth.sessions import SessionPolicy
from app.cli import main
from app.clock import utc_now
from app.models import AuditEvent, OwnerSession, PlatformOwner, RateLimitBucket
from app.owner.auth import create_session, find_owner_by_phone
from app.tenancy import bind_owner
from tests.web_support import owner_session

PASSWORD = "Owner-pass-2026!"  # noqa: S105
PHONE = "+22299887766"


@pytest.fixture
def ready_db(db_url: str) -> str:
    assert main(["init-db", "--db", db_url]) == 0
    return db_url


def create(db: str, monkeypatch: pytest.MonkeyPatch, *extra: str, password: str = PASSWORD) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(password + "\n"))
    args = ["create-owner", "--db", db, "--phone", "99 88 77 66", "--name", "Propriétaire Test"]
    return main([*args, "--password-stdin", *extra])


def test_create_owner_makes_an_account_that_must_change_its_password(
    ready_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create(ready_db, monkeypatch) == 0
    out, err = capsys.readouterr()
    assert PASSWORD not in out + err and PHONE not in out + err  # the phone is masked
    printed = json.loads(out)
    assert printed["phone"] == "+222******66"
    with owner_session(ready_db) as s:
        found = find_owner_by_phone(s, PHONE)
        assert found is not None and found.id == printed["owner_id"]
        bind_owner(s, found.id)
        owner = s.scalars(select(PlatformOwner)).one()
        assert owner.must_change_password and owner.is_active
        assert owner.password_hash and verify_password(PASSWORD, owner.password_hash)
        assert owner.display_name == "Propriétaire Test"


def test_a_second_owner_with_the_same_phone_is_refused(
    ready_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create(ready_db, monkeypatch) == 0
    capsys.readouterr()
    assert create(ready_db, monkeypatch) == 2
    assert "already exists" in capsys.readouterr().err


def test_a_weak_password_is_refused_and_nothing_is_written(
    ready_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create(ready_db, monkeypatch, password="court") == 2  # noqa: S106
    assert TOO_SHORT in capsys.readouterr().err
    with owner_session(ready_db) as s:
        assert find_owner_by_phone(s, PHONE) is None


@pytest.mark.parametrize("flag", ["--password=Owner-pass-2026!", "--pass", "-pOwner"])
def test_the_password_is_never_an_argument(
    ready_db: str, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["create-owner", "--db", ready_db, "--phone", "99887766", "--name", "X", flag])
    assert code == 2
    _out, err = capsys.readouterr()
    assert "never accepted as an argument" in err and "Owner-pass" not in err


def test_unlock_owner_refuses_a_phone_that_is_no_owners(
    ready_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["unlock-owner", "--db", ready_db, "--phone", "99 88 77 00"]) == 2
    assert "no owner has this phone number" in capsys.readouterr().err


def test_unlock_owner_is_audited_with_the_masked_phone(
    ready_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create(ready_db, monkeypatch) == 0
    with owner_session(ready_db) as s:
        now = utc_now()
        ratelimit.hit(
            s, ratelimit.OWNER_LOGIN_PHONE, ratelimit.owner_login_subject(PHONE, "a"), now
        )
        ratelimit.hit(s, ratelimit.OWNER_LOGIN_PHONE_ALL, PHONE, now)
        ratelimit.hit(s, ratelimit.LOGIN_PHONE, PHONE, now)  # an agency limit: left alone
        s.commit()
    capsys.readouterr()
    assert main(["unlock-owner", "--db", ready_db, "--phone", "99887766"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {"phone": "+222******66", "counters_cleared": 2}
    with owner_session(ready_db) as s:
        keys = set(s.scalars(select(RateLimitBucket.key)))
        assert keys == {ratelimit.bucket_key(ratelimit.LOGIN_PHONE, PHONE)}
        events = s.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "owner_unlocked")
        ).all()
    if not ready_db.startswith("sqlite"):
        assert events == []  # an event without an agency is never readable back on Postgres
        return
    (event,) = events
    assert event.agency_id is None
    assert event.details["phone"] == "+222******66" and PHONE not in json.dumps(event.details)


def test_reset_owner_password_forces_a_change_and_revokes_the_sessions(
    ready_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert create(ready_db, monkeypatch) == 0
    with owner_session(ready_db) as s:
        owner = find_owner_by_phone(s, PHONE)
        assert owner is not None
        owner_id = owner.id
        bind_owner(s, owner_id)
        owner = s.scalars(select(PlatformOwner)).one()
        owner.must_change_password = False
        create_session(
            s, owner, utc_now(), SessionPolicy(idle=timedelta(hours=12), absolute=timedelta(days=7))
        )
        s.commit()
    capsys.readouterr()
    new_password = "Brand-new-owner-77"  # noqa: S105
    monkeypatch.setattr("sys.stdin", io.StringIO(new_password + "\n"))
    code = main(
        ["reset-owner-password", "--db", ready_db, "--phone", "99887766", "--password-stdin"]
    )
    assert code == 0
    out, err = capsys.readouterr()
    assert new_password not in out + err and PHONE not in out + err
    assert json.loads(out) == {"owner_id": owner_id, "phone": "+222******66"}
    with owner_session(ready_db) as s:
        bind_owner(s, owner_id)
        owner = s.scalars(select(PlatformOwner)).one()
        assert owner.must_change_password
        assert owner.password_hash and verify_password(new_password, owner.password_hash)
        assert all(row.revoked_at is not None for row in s.scalars(select(OwnerSession)))
        events = s.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "owner_password_reset")
        ).all()
    if not ready_db.startswith("sqlite"):
        assert events == []  # an event without an agency is never readable back on Postgres
        return
    (event,) = events
    assert new_password not in json.dumps(event.details)
    assert "hash" not in json.dumps(event.details)


def test_reset_owner_password_refuses_an_unknown_phone_and_a_weak_password(
    ready_db: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    args = ["reset-owner-password", "--db", ready_db, "--phone", "99887766", "--password-stdin"]
    assert main(args) == 2
    assert "no owner has this phone number" in capsys.readouterr().err
    assert create(ready_db, monkeypatch) == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("court\n"))
    assert main(args) == 2
    assert TOO_SHORT in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--password=Owner-pass-2026!", "--pass", "-pOwner"])
def test_reset_owner_password_never_takes_the_password_as_an_argument(
    ready_db: str, flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["reset-owner-password", "--db", ready_db, "--phone", "99887766", flag])
    assert code == 2
    _out, err = capsys.readouterr()
    assert "never accepted as an argument" in err and "Owner-pass" not in err

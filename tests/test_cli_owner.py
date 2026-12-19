"""CLI ``create-owner`` (phase I): the platform owner's account, made only from the command line,
the password read from a prompt or standard input and never echoed. Every name and number is
invented."""

from __future__ import annotations

import io
import json

import pytest
from sqlalchemy import select

from app.auth.passwords import TOO_SHORT, verify_password
from app.cli import main
from app.models import PlatformOwner
from app.owner.auth import find_owner_by_phone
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

"""``init-db`` on a database migrated by a NEWER release (a rollback to this one): a clear warning,
nothing changed, exit 0. A revision that is not simply "later" (not a four-digit number above our
head, or one missing in between) still fails, as before."""

from __future__ import annotations

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.cli import main
from tests.conftest import alembic_config


def _is_postgres(url: str) -> bool:
    return make_url(url).get_backend_name() == "postgresql"


def _head() -> str:
    [head] = ScriptDirectory.from_config(alembic_config("sqlite://")).get_heads()
    return head


def _stamp(url: str, revision: str) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = :r"), {"r": revision})
    finally:
        engine.dispose()


def _state(url: str) -> tuple[list[str], list[str]]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            versions = [
                str(v) for v in conn.scalars(text("SELECT version_num FROM alembic_version"))
            ]
        return versions, sorted(inspect(engine).get_table_names())
    finally:
        engine.dispose()


@pytest.fixture
def migrated(db_url: str, capsys: pytest.CaptureFixture[str]) -> str:
    if _is_postgres(db_url):
        pytest.skip("the revision is rewritten by hand: a scratch SQLite file")
    assert main(["init-db", "--db", db_url]) == 0
    capsys.readouterr()
    return db_url


def test_a_database_ahead_of_this_release_is_left_alone(
    migrated: str, capsys: pytest.CaptureFixture[str]
) -> None:
    later = f"{int(_head()) + 3:04d}"
    _stamp(migrated, later)
    before = _state(migrated)
    assert main(["init-db", "--db", migrated]) == 0
    err = capsys.readouterr().err
    assert "warning" in err and later in err and _head() in err
    assert "Traceback" not in err
    assert _state(migrated) == before == ([later], before[1])


@pytest.mark.parametrize("revision", ["abcd", "00x1", "21", "0021a", "99999"])
def test_an_unknown_revision_still_fails(
    migrated: str, capsys: pytest.CaptureFixture[str], revision: str
) -> None:
    _stamp(migrated, revision)
    assert main(["init-db", "--db", migrated]) == 1
    err = capsys.readouterr().err
    assert "migration failed" in err and "warning" not in err


def test_a_missing_older_revision_still_fails(
    migrated: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _stamp(migrated, "0000")  # below our head yet unknown: a broken database, not a newer one
    assert main(["init-db", "--db", migrated]) == 1
    assert "migration failed" in capsys.readouterr().err


def test_the_head_itself_is_an_ordinary_run(
    migrated: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["init-db", "--db", migrated]) == 0
    captured = capsys.readouterr()
    assert "database ready" in captured.out and "warning" not in captured.err


def test_skipping_the_upgrade_sends_an_alert(
    migrated: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[BaseException, dict[str, str]]] = []
    monkeypatch.setattr(
        "app.cli.alerting.capture_exception", lambda exc, **tags: sent.append((exc, tags))
    )
    _stamp(migrated, f"{int(_head()) + 1:04d}")
    assert main(["init-db", "--db", migrated]) == 0
    [(alert, tags)] = sent
    assert type(alert).__name__ == "UpgradeSkipped" and tags == {"job": "init-db"}
    assert migrated not in str(alert)


@pytest.mark.parametrize("table", ["agencies", "sales", "clients", "client_alias_events"])
def test_a_newer_revision_on_a_database_that_is_not_ours_fails(
    migrated: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
) -> None:
    """A core table, or one of our own head's, is missing: not a newer database of ours."""
    sent: list[BaseException] = []
    monkeypatch.setattr("app.cli.alerting.capture_exception", lambda exc, **_: sent.append(exc))
    later = f"{int(_head()) + 2:04d}"
    _stamp(migrated, later)
    engine = create_engine(migrated)
    try:
        with engine.begin() as conn:
            conn.execute(text("PRAGMA foreign_keys = OFF"))
            conn.execute(text(f"DROP TABLE {table}"))
    finally:
        engine.dispose()
    before = _state(migrated)
    assert main(["init-db", "--db", migrated]) == 1
    err = capsys.readouterr().err
    assert "not a newer database of this application" in err and table in err
    assert "warning" not in err
    assert _state(migrated) == before
    assert [type(e).__name__ for e in sent] == ["NotOurDatabase"]

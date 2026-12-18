"""``python -m app link-clients --agency <slug>``: the existing sales of one agency settled in
batches on the deploy day of phase G1. Safe to run again, counts only on the output."""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest

from app import client_links
from app.cli import main
from app.db import make_engine, make_session_factory
from tests.client_support import P1, Office


@pytest.fixture
def office(db_url: str, capsys: pytest.CaptureFixture[str]) -> Iterator[Office]:
    assert main(["init-db", "--db", db_url]) == 0
    capsys.readouterr()
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        yield Office(s)
    engine.dispose()


def run(url: str, capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    assert main(["link-clients", "--agency", "agence-g", "--db", url]) == 0
    out = capsys.readouterr().out
    assert "Synth" not in out and "3000000" not in out  # counts only
    found: dict[str, object] = json.loads(out)
    return found


def test_the_waiting_sales_are_settled_in_batches_and_only_once(
    office: Office, db_url: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_links, "BATCH", 2)
    monkeypatch.setattr("app.cli.LINK_PAUSE_S", 0)
    for name, phone in (("Alpha Synth", P1), ("Alpha Synth", P1), ("Beta Synth", None)):
        office.sell(name, phone)
    office.sell("Gamma Synth", P1)  # Alpha's phone, another name: waits
    office.sell(None)
    first = run(db_url, capsys)
    assert first["to_settle_before"] == 5 and first["to_settle_now"] == 0
    assert first["sales_settled"] == 5 and first["batches"] == 3
    assert first["links"] == {"linked": 3, "no_name": 1, "same_phone": 1}
    assert first["active_clients"] == 2
    again = run(db_url, capsys)
    assert (again["sales_settled"], again["to_settle_before"], again["batches"]) == (0, 0, 1)
    assert again["links"] == first["links"] and again["active_clients"] == 2


def test_an_unknown_agency_is_refused(
    office: Office, db_url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["link-clients", "--agency", "nulle-part", "--db", db_url]) == 2
    assert "unknown agency" in capsys.readouterr().err

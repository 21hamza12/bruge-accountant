"""Payments agencies make to the platform owner (phase I): recorded by hand, append-only, cancelled
by a second row, idempotent against double submits, totalled per currency. Through the real
service on the database of the run (SQLite locally: migrated, with its triggers; Postgres in CI),
then through the pages. Every name and number is invented."""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from app.db import make_engine, make_session_factory
from app.models import OwnerPayment, OwnerPaymentCancellation, PlatformOwner
from app.owner import payments as op
from app.owner.payments import OwnerConflict, OwnerError, OwnerNotFound
from app.tenancy import bind_owner
from tests.conftest import migrate
from tests.owner_support import OwnerEnv, make_owner, owner_post
from tests.web_support import Seeded, WebDb, seed

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
D = Decimal


class Desk:
    def __init__(self, s: Session, seeded: Seeded, owner: PlatformOwner) -> None:
        self.db, self.seeded, self.owner = s, seeded, owner

    def pay(self, amount: str = "15 000", *, agency: int | None = None, **kw: Any) -> Any:
        written = op.record_payment(
            self.db, self.owner, agency or self.seeded.agency_a, amount=amount,
            method=kw.pop("method", "cash"), request_key=kw.pop("request_key", key()), now=NOW,
            **kw,
        )  # fmt: skip
        self.db.commit()
        return written

    def cancel(self, payment_id: int, reason: str = "saisi deux fois", **kw: Any) -> Any:
        written = op.cancel_payment(
            self.db, self.owner, kw.pop("agency", self.seeded.agency_a), payment_id,
            reason=reason, now=NOW,
        )  # fmt: skip
        self.db.commit()
        return written


def key() -> str:
    return secrets.token_urlsafe(24)


@pytest.fixture
def desk(db_url: str) -> Iterator[Desk]:
    migrate(db_url)
    seeded = seed(db_url)
    owner_id = make_owner(db_url)
    engine = make_engine(db_url)
    with make_session_factory(engine)() as s:
        bind_owner(s, owner_id)
        owner = s.scalars(select(PlatformOwner).where(PlatformOwner.id == owner_id)).one()
        yield Desk(s, seeded, owner)
    engine.dispose()


def test_a_payment_is_recorded_with_the_agencys_currency_by_default(desk: Desk) -> None:
    written = desk.pay(
        "15 000,50",
        paid_on="2026-12-01",
        method="mobile_money",
        period_from="2026-12-01",
        period_to="2026-12-31",
        note="  décembre  ",
    )
    row = written.row
    assert written.created
    assert (row.amount, row.currency, row.paid_on, row.method) == (
        D("15000.50"), "MRU", date(2026, 12, 1), "mobile_money",
    )  # fmt: skip
    assert (row.period_from, row.period_to, row.note) == (
        date(2026, 12, 1), date(2026, 12, 31), "décembre",
    )  # fmt: skip
    assert desk.pay("20", currency="eur").row.currency == "EUR"
    assert desk.pay("5").row.paid_on == NOW.date()  # an empty date is today


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"amount": "0"}, op.ZERO_AMOUNT),
        ({"amount": "-5"}, "négatif"),
        ({"amount": "1,500"}, "1500"),
        ({"amount": "abc"}, "pas valide"),
        ({"currency": "EURO"}, op.BAD_CURRENCY),
        ({"method": "card"}, op.BAD_METHOD),
        ({"paid_on": "2027-01-01"}, op.FUTURE_DATE),
        ({"paid_on": "2019-12-31"}, op.TOO_OLD),
        ({"paid_on": "01/12/2026"}, op.BAD_DATE),
        ({"period_from": "2026-12-01"}, op.HALF_PERIOD),
        ({"period_from": "2026-12-31", "period_to": "2026-12-01"}, op.PERIOD_ORDER),
        ({"note": "x" * 201}, op.NOTE_TOO_LONG),
        ({"request_key": "short"}, op.BAD_REQUEST_KEY),
    ],
    ids=str,
)
def test_a_wrong_payment_is_refused_with_a_french_message(
    desk: Desk, kw: dict[str, str], message: str
) -> None:
    amount = kw.pop("amount", "100")
    with pytest.raises(OwnerError, match=re.escape(message)):
        desk.pay(amount, **kw)
    desk.db.rollback()
    assert desk.db.scalars(select(OwnerPayment)).all() == []


def test_an_unknown_agency_is_not_found(desk: Desk) -> None:
    with pytest.raises(OwnerNotFound):
        desk.pay("100", agency=999_999)


def test_the_same_form_posted_twice_records_one_payment(desk: Desk) -> None:
    k = key()
    first = desk.pay("100", request_key=k)
    again = desk.pay("100", request_key=k)
    assert first.created and not again.created and again.row.id == first.row.id
    with pytest.raises(OwnerConflict, match="autres valeurs"):
        desk.pay("200", request_key=k)
    desk.db.rollback()
    with pytest.raises(OwnerConflict, match="autre agence"):
        desk.pay("100", request_key=k, agency=desk.seeded.agency_b)
    desk.db.rollback()
    assert len(desk.db.scalars(select(OwnerPayment)).all()) == 1


def test_a_cancellation_is_a_second_row_once_and_the_payment_never_changes(desk: Desk) -> None:
    payment = desk.pay("100").row
    pid, amount = payment.id, payment.amount
    with pytest.raises(OwnerError, match="5 caractères"):
        desk.cancel(pid, "non")
    desk.db.rollback()
    first = desk.cancel(pid)
    assert first.created
    assert not desk.cancel(pid).created  # the same cancellation posted again
    with pytest.raises(OwnerConflict, match=op.ALREADY_CANCELLED):
        desk.cancel(pid, "une autre raison")
    desk.db.rollback()
    with pytest.raises(OwnerNotFound):  # the payment belongs to agency A, not B
        desk.cancel(pid, agency=desk.seeded.agency_b)
    desk.db.rollback()
    assert desk.db.scalars(select(OwnerPayment.amount)).all() == [amount]
    assert len(desk.db.scalars(select(OwnerPaymentCancellation)).all()) == 1


def test_totals_are_per_currency_and_leave_cancelled_payments_out(desk: Desk) -> None:
    a, b = desk.seeded.agency_a, desk.seeded.agency_b
    desk.pay("1 000", paid_on="2026-11-01")
    desk.pay("2 000,25", paid_on="2026-12-01")
    gone = desk.pay("9 999", paid_on="2026-12-02").row.id
    desk.cancel(gone)
    desk.pay("50", currency="EUR", paid_on="2026-12-03")
    desk.pay("700", agency=b, paid_on="2026-12-04")
    assert op.totals(desk.db, agency_id=a) == [
        op.CurrencyTotal("EUR", D("50.00"), 1),
        op.CurrencyTotal("MRU", D("3000.25"), 2),
    ]
    assert op.totals(desk.db) == [
        op.CurrencyTotal("EUR", D("50.00"), 1),
        op.CurrencyTotal("MRU", D("3700.25"), 3),
    ]
    december = op.totals(desk.db, date_from=date(2026, 12, 1), date_to=date(2026, 12, 3))
    assert december == [
        op.CurrencyTotal("EUR", D("50.00"), 1),
        op.CurrencyTotal("MRU", D("2000.25"), 1),
    ]
    by_agency = op.totals_by_agency(desk.db)
    assert by_agency[b] == [op.CurrencyTotal("MRU", D("700.00"), 1)]
    last = op.last_by_agency(desk.db)
    assert last[a].paid_on == date(2026, 12, 3) and last[b].amount == D("700.00")
    listed = op.list_payments(desk.db, agency_id=a)
    assert [p.row.paid_on.day for p in listed] == [3, 2, 1, 1]
    assert [p.cancelled for p in listed] == [False, True, False, False]


def _is_postgres(s: Session) -> bool:
    return make_url(str(s.get_bind().engine.url)).get_backend_name() == "postgresql"


def _refused(s: Session, owner_id: int, statement: str) -> None:
    """The statement changes nothing: SQLite's triggers refuse it; on Postgres a table with no
    UPDATE or DELETE policy hides every row from it (zero rows), or the app role has no grant."""
    try:
        done = s.execute(text(statement))
    except (IntegrityError, ProgrammingError):
        touched = None
    except Exception as exc:  # the Postgres trigger: a check_violation
        assert "append-only" in str(exc), exc
        touched = None
    else:
        touched = done.rowcount  # type: ignore[attr-defined]
    s.rollback()
    if touched is not None:
        assert _is_postgres(s), statement
        assert touched == 0, statement
    bind_owner(s, owner_id)


def test_payments_and_cancellations_are_append_only(desk: Desk) -> None:
    pid = desk.pay("100").row.id
    desk.cancel(pid)
    for statement in (
        "UPDATE owner_payments SET amount = 1",
        "UPDATE owner_payments SET agency_id = agency_id",
        "DELETE FROM owner_payments",
        "UPDATE owner_payment_cancellations SET reason = 'autre raison'",
        "DELETE FROM owner_payment_cancellations",
    ):
        _refused(desk.db, desk.owner.id, statement)
    assert desk.db.scalars(select(OwnerPayment.amount)).all() == [D("100.00")]
    assert desk.db.scalars(select(OwnerPaymentCancellation.reason)).all() == ["saisi deux fois"]


def test_the_method_labels_follow_the_models() -> None:
    from app.models import OWNER_PAYMENT_METHODS

    assert tuple(op.METHOD_LABELS) == OWNER_PAYMENT_METHODS


# --- through the pages ------------------------------------------------------------------------


@pytest.fixture
def env(web_db: WebDb) -> OwnerEnv:
    return OwnerEnv(web_db)


KEY = re.compile(r'name="request_key" value="([^"]+)"')


def test_recording_and_cancelling_from_the_agency_page(env: OwnerEnv) -> None:
    a = env.seeded.agency_a
    with env.owner() as c:
        page = c.get(f"/owner/agencies/{a}")
        k = KEY.search(page.text)
        assert k
        data = {"amount": "25 000", "method": "transfer", "paid_on": "2026-10-01",
                "note": "octobre", "request_key": k.group(1)}  # fmt: skip
        assert owner_post(c, f"/owner/agencies/{a}/payments", **data).status_code == 303
        assert owner_post(c, f"/owner/agencies/{a}/payments", **data).status_code == 303  # again
        changed = owner_post(c, f"/owner/agencies/{a}/payments", **{**data, "amount": "1"})
        assert changed.status_code == 409 and "autres valeurs" in changed.text
        bad = owner_post(c, f"/owner/agencies/{a}/payments", **{**data, "request_key": "x" * 20,
                                                                  "amount": "0"})  # fmt: skip
        assert bad.status_code == 400 and op.ZERO_AMOUNT in bad.text
        html = c.get(f"/owner/agencies/{a}").text
        assert html.count("<td>Virement</td>") == 1 and "25\u202f000 MRU" in html
        pid = re.search(r"/payments/(\d+)/cancel", html)
        assert pid
        cancel = f"/owner/agencies/{a}/payments/{pid.group(1)}/cancel"
        assert owner_post(c, cancel, reason="erreur de saisie").status_code == 303
        assert owner_post(c, cancel, reason="autre chose").status_code == 409
        other = f"/owner/agencies/{env.seeded.agency_b}/payments/{pid.group(1)}/cancel"
        assert owner_post(c, other, reason="erreur de saisie").status_code == 404
        listing = c.get("/owner/payments").text
        assert "Annulé" in listing and "erreur de saisie" in listing
        assert c.get(f"/owner/payments?agency={a}&from=2026-10-01&to=2026-10-31").status_code == 200
        assert c.get("/owner/payments?agency=abc").status_code == 400
        assert c.get("/owner/payments?from=01-10-2026").status_code == 400


def test_the_payments_page_totals_per_currency(env: OwnerEnv) -> None:
    a, b = env.seeded.agency_a, env.seeded.agency_b
    with env.owner() as c:
        for agency, amount, currency in ((a, "100", "MRU"), (b, "200", "MRU"), (b, "30", "EUR")):
            page = c.get(f"/owner/agencies/{agency}")
            k = KEY.search(page.text)
            assert k
            response = owner_post(
                c, f"/owner/agencies/{agency}/payments", amount=amount, currency=currency,
                method="cash", request_key=k.group(1),
            )  # fmt: skip
            assert response.status_code == 303
        html = c.get("/owner/payments").text
        dashboard = c.get("/owner").text
    assert "300 MRU" in html and "30 EUR" in html  # never added across currencies
    assert "300 MRU" in dashboard and "30 EUR" in dashboard
    assert "330" not in html and "330" not in dashboard

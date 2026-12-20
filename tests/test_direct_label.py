"""The direct-sale label of an agency (``agencies.direct_label``, migration 0027): NULL keeps
BRUGE; an agency labelled otherwise sees its own label on the sale form, the read-back, the sale
page, the day page and the TJQ APRES export, a pasted booking naming that label is a direct sale
(BRUGE then is not), and no partner may take the label. Every name and number is invented."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from app import direct_label, export_apres, partners, sales
from app.models import AG_DIRECT, AG_LABEL_DIRECT, Agency, User
from app.parsing.pnr import parse_pnr_text
from app.parsing.pnr_sales import proposed_sales
from app.partners import NAME_IS_DIRECT_SALE, NAME_RESERVED, PartnerError, clean_name
from app.repository import create_agency
from app.sales_rules import SaleInput, TicketInput, ValidatedSale, ValidationContext, validate
from app.tenancy import bind_owner, rebind_tenant
from tests.owner_support import OwnerEnv, make_owner, owner_post
from tests.page_support import Env
from tests.test_export_apres import (
    D20,
    FIRST_ROW,
    close,
    exports,
    open_book,
    sell_line,
    upload_20oct,
)
from tests.test_sale_pages import SIGN, accountant, enter, form, post, tk
from tests.web_support import WebDb, owner_session

LABEL = "SAHEL"
FIXTURES = Path(__file__).parent / "fixtures" / "pnr"
NOW = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)


def pnr(agency_text: str) -> str:
    text = (FIXTURES / "three_adults_rm.txt").read_text(encoding="utf-8")
    return text.replace("- BRUGE -", f"- {agency_text} -")


# --- the rules ----------------------------------------------------------------------------------


def test_null_is_bruge_and_a_label_is_its_own() -> None:
    assert direct_label.label_of(None) == AG_LABEL_DIRECT == "BRUGE"
    assert direct_label.label_of(LABEL) == LABEL
    assert Agency(slug="x", name="X").sale_label == "BRUGE"
    assert Agency(slug="x", name="X", direct_label=LABEL).sale_label == LABEL


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("sahel", "SAHEL"),
        ("  Sahel   Voyages ", "SAHEL VOYAGES"),
        ("AGENCE 22", "AGENCE 22"),
        ("A" * 20, "A" * 20),
        ("", None),
        ("   ", None),
        ("A" * 21, None),
        ("SAHÉL", None),  # ASCII only: the AG column and the paste key stay plain
        ("SAHEL-VOYAGES", None),
        ("SAHEL\tVOYAGES\nX", "SAHEL VOYAGES X"),
        ("<b>", None),
    ],
)
def test_the_label_is_cleaned_or_refused(raw: str, stored: str | None) -> None:
    assert direct_label.clean_label(raw) == stored


def ticket() -> TicketInput:
    return TicketInput("1234567890", "199", "20000", "SYNTH/ONE", "ADT", "ABC123", "TKTT")


def test_a_direct_sale_takes_the_label_of_the_context() -> None:
    data = SaleInput(tickets=[ticket()], pb="21000", payment_method="cash")
    old = validate(data, ValidationContext(day=date(2026, 10, 20)))
    new = validate(data, ValidationContext(day=date(2026, 10, 20), direct_label=LABEL))
    assert isinstance(old, ValidatedSale) and isinstance(new, ValidatedSale)
    assert (old.ag_kind, old.ag_label) == (AG_DIRECT, "BRUGE")
    assert (new.ag_kind, new.ag_label) == (AG_DIRECT, LABEL)


def test_a_paste_is_direct_for_the_agencys_own_label_only() -> None:
    def kinds(agency_text: str, label: str | None = None) -> set[str | None]:
        reading = parse_pnr_text(pnr(agency_text))
        found = (
            proposed_sales(reading, [])
            if label is None
            else proposed_sales(reading, [], direct_label=label)
        )
        return {s.ag_kind for s in found}

    assert kinds("BRUGE") == {AG_DIRECT}  # the default is the old behaviour
    assert kinds("BRUGE", "BRUGE") == {AG_DIRECT}
    assert kinds("Sahel", LABEL) == {AG_DIRECT}
    assert kinds("S A H E L", LABEL) == {AG_DIRECT}  # spaces ignored, as for BRUGE
    assert kinds("SAHEL VOYAGES", "SAHEL VOYAGES") == {AG_DIRECT}
    assert kinds("BRUGE", LABEL) == {None}  # another agency's word is an unknown agency
    assert kinds("SAHEL") == {None}
    reading = parse_pnr_text(pnr("BRUGE"))
    (first, *_rest) = proposed_sales(reading, [], direct_label=LABEL)
    assert any("agence inconnue : BRUGE" in w for w in first.warnings)


def test_a_partner_cannot_take_the_agencys_label() -> None:
    with pytest.raises(PartnerError) as default:
        clean_name("Bruge")
    assert str(default.value) == NAME_IS_DIRECT_SALE  # unchanged for the pilot agency
    with pytest.raises(PartnerError) as own:
        clean_name(" sahel ", LABEL)
    assert str(own.value) == (
        "Ce nom est réservé : SAHEL désigne une vente directe, pas un partenaire."
    )
    with pytest.raises(PartnerError, match="SAHEL VOYAGES"):
        clean_name("Sahel  voyages", "SAHEL VOYAGES")
    with pytest.raises(PartnerError) as bruge:
        clean_name("bruge", LABEL)  # the database refuses it in every agency
    assert str(bruge.value) == NAME_RESERVED
    assert clean_name("Sahel", "BRUGE") == ("Sahel", "sahel")


# --- the services, on the database of the run ---------------------------------------------------


class World:
    def __init__(self, session: Session) -> None:
        self.db = session
        self.agency_id = create_agency(session, "agence-s", "Agence S", direct_label=LABEL).id
        self.manager = User(agency_id=self.agency_id, phone="+22212380101", role="manager")
        session.add(self.manager)
        session.commit()
        rebind_tenant(session, self.agency_id)


@pytest.fixture
def w(session: Session) -> World:
    return World(session)


def test_the_services_use_the_agencys_label(w: World) -> None:
    assert direct_label.direct_label(w.db, w.agency_id) == LABEL
    data = SaleInput(tickets=[ticket()], pb="21000", payment_method="cash", staff_sign="0004SV")
    created = sales.create_sale(w.db, w.manager, data, day=date(2026, 10, 20), now=NOW)
    assert created.sale.ag_label == LABEL
    with pytest.raises(PartnerError, match="SAHEL désigne une vente directe"):
        partners.create_partner(w.db, w.manager, "Sahel", now=NOW)
    w.db.rollback()
    rebind_tenant(w.db, w.agency_id)
    assert partners.create_partner(w.db, w.manager, "Bruge Partenaire", now=NOW).name


def test_the_label_is_read_once_per_session(w: World) -> None:
    seen: list[str] = []
    w.db.info.pop(direct_label.INFO_KEY, None)
    engine = w.db.get_bind()

    def listener(*args: object) -> None:
        seen.append(str(args[2]))

    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert direct_label.direct_label(w.db, w.agency_id) == LABEL
        assert direct_label.direct_label(w.db, w.agency_id) == LABEL
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert len([s for s in seen if "direct_label" in s]) == 1


# --- the pages ----------------------------------------------------------------------------------


def label_agency(env: Env, agency_id: int, label: str) -> None:
    """Set an agency's label as only the platform owner may (RESTRICTIVE update policy)."""
    owner_id = make_owner(env.db.owner_url)
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, owner_id)
        s.execute(update(Agency).where(Agency.id == agency_id).values(direct_label=label))
        s.commit()


@pytest.fixture
def env(web_db: WebDb) -> Env:
    e = Env(web_db)
    e.link(e.seeded.staff_a, SIGN)
    return e


@pytest.fixture
def sahel(env: Env) -> Env:
    label_agency(env, env.seeded.agency_a, LABEL)
    return env


def test_without_a_label_the_pages_say_bruge(env: Env) -> None:
    c = env.manager_a()
    html = c.get("/sales/new").text
    assert "BRUGE (vente directe)" in html
    assert "P.B (prix de vente, vente directe)" in html and "prix Bruge" not in html
    sale_id = enter(c, tk(), staff_sign=SIGN)
    assert "<dd>BRUGE</dd>" in c.get(f"/sales/{sale_id}").text


def test_the_form_read_back_and_sale_page_show_the_label(sahel: Env) -> None:
    c = sahel.manager_a()
    html = c.get("/sales/new").text
    assert "SAHEL (vente directe)" in html and "BRUGE" not in html
    assert "P.B (prix de vente, vente directe)" in html
    preview = post(c, "/sales/preview", form(tk(), staff_sign=SIGN))
    assert preview.status_code == 200
    assert "<dd>SAHEL</dd>" in preview.text and "BRUGE" not in preview.text
    sale_id = enter(c, tk(), staff_sign=SIGN)
    page = c.get(f"/sales/{sale_id}").text
    assert "<dd>SAHEL</dd>" in page and "BRUGE" not in page
    other = sahel.manager_b().get("/sales/new").text  # agency B keeps the default label
    assert "BRUGE (vente directe)" in other and "SAHEL" not in other


def test_a_pasted_booking_naming_the_label_is_a_direct_sale(sahel: Env) -> None:
    sahel.clock.now = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)  # the fixture's issue day
    c = sahel.manager_a()
    own = post(c, "/sales/paste", {"pnr_text": pnr("Sahel")})
    assert own.status_code == 200
    assert "SAHEL (vente directe)" in own.text  # the list of the three proposals
    bruge = post(c, "/sales/paste", {"pnr_text": pnr("BRUGE")})
    assert bruge.status_code == 200
    assert "agence inconnue : BRUGE" in bruge.text and "SAHEL (vente directe)" not in bruge.text


def test_a_partner_named_like_the_label_is_refused(sahel: Env) -> None:
    c = sahel.manager_a()
    r = post(c, "/partners", {"name": "sahel"}, via="/partners")
    assert r.status_code == 400
    assert "SAHEL désigne une vente directe" in r.text


@pytest.fixture
def sahel_closed_day(sahel: Env, gate_open: None) -> Iterator[tuple[Env, TestClient]]:
    upload_20oct(sahel)
    acc = accountant(sahel)
    sell_line(acc, 0)
    sell_line(acc, 1)
    assert close(acc).status_code == 303
    yield sahel, acc


def test_the_day_page_and_the_export_carry_the_label(
    sahel_closed_day: tuple[Env, TestClient],
) -> None:
    env, acc = sahel_closed_day
    page = acc.get(f"/days/{D20}").text
    assert re.search(r"<td>\s*SAHEL\s*</td>", page) and "BRUGE" not in page
    (stored,) = exports(env)
    ws = open_book(stored.content)
    assert ws.cell(row=FIRST_ROW, column=10).value == LABEL
    assert ws.cell(row=FIRST_ROW + 1, column=10).value == LABEL
    download = acc.get(f"/days/{D20}/apres.xlsx")
    assert download.status_code == 200
    assert download.content == export_apres.without_margin(stored.content)
    assert open_book(download.content).cell(row=FIRST_ROW, column=10).value == LABEL


# --- the owner's form ---------------------------------------------------------------------------


@pytest.fixture
def owner_env(web_db: WebDb) -> OwnerEnv:
    return OwnerEnv(web_db)


def add(c: TestClient, **overrides: str) -> object:
    data = {
        "name": "Agence Delta",
        "slug": "agence-delta",
        "currency": "MRU",
        "direct_label": "  delta   voyages ",
        "manager_name": "Responsable Delta",
        "manager_phone": "12 34 56 91",
        **overrides,
    }
    return owner_post(c, "/owner/agencies", **data)


def stored_label(env: OwnerEnv, slug: str) -> tuple[bool, str | None]:
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        found = s.execute(select(Agency.direct_label).where(Agency.slug == slug)).one_or_none()
        return (found is not None, found[0] if found is not None else None)


def test_the_owner_form_asks_for_the_label(owner_env: OwnerEnv) -> None:
    with owner_env.owner() as c:
        html = c.get("/owner/agencies/new").text
    assert "Nom pour les ventes directes (colonne AG)" in html
    assert 'name="direct_label"' in html and "required" in html


@pytest.mark.parametrize("bad", ["", "   ", "DELTA-VOYAGES", "DÉLTA", "D" * 21])
def test_a_missing_or_bad_label_is_refused_and_writes_nothing(
    owner_env: OwnerEnv, bad: str
) -> None:
    with owner_env.owner() as c:
        r = add(c, direct_label=bad)
    assert r.status_code == 400  # type: ignore[attr-defined]
    text = r.text  # type: ignore[attr-defined]
    assert "Le nom pour les ventes directes est obligatoire" in text and "secret" not in text
    assert stored_label(owner_env, "agence-delta") == (False, None)


def test_the_label_is_stored_cleaned_and_shown_on_the_agency_page(owner_env: OwnerEnv) -> None:
    with owner_env.owner() as c:
        r = add(c)
        assert r.status_code == 200  # type: ignore[attr-defined]
        assert stored_label(owner_env, "agence-delta") == (True, "DELTA VOYAGES")
        with owner_session(owner_env.db.owner_url) as s:
            bind_owner(s, owner_env.owner_id)
            agency_id = s.scalars(select(Agency.id).where(Agency.slug == "agence-delta")).one()
            pilot = s.scalars(select(Agency).where(Agency.id == owner_env.seeded.agency_a)).one()
            assert pilot.direct_label is None and pilot.sale_label == "BRUGE"
        page = c.get(f"/owner/agencies/{agency_id}").text
        assert "Nom pour les ventes directes (colonne AG)" in page
        assert "<code>DELTA VOYAGES</code>" in page
        pilot_page = c.get(f"/owner/agencies/{owner_env.seeded.agency_a}").text
        assert "<code>BRUGE</code>" in pilot_page

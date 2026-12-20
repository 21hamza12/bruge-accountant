"""The owner adds, suspends and reactivates agencies (phase I), through the pages, under row-level
security on the database of the run. Every name and number is invented."""

from __future__ import annotations

import re

import httpx2 as httpx
import pytest
from sqlalchemy import select

from app import audit
from app.cli import _SLUG_RE
from app.models import Agency, AuditEvent, TemporaryPassword, User
from app.owner import agencies as owner_agencies
from app.tenancy import bind_owner, rebind_tenant
from tests.owner_support import OwnerEnv, owner_post, owner_token
from tests.web_support import (
    NEW_PASSWORD,
    PASSWORD_A,
    PHONE_A,
    PHONE_B,
    WebDb,
    csrf_for,
    login,
    owner_session,
)

SECRET = re.compile(r'<p class="secret"><code>([A-Za-z0-9]+)</code></p>')
EXPECTED = re.compile(r'name="expected_temp_id" value="(\d+)"')
NEW_PHONE = "+22212345690"
REASON = "Abonnement impayé depuis deux mois"


def agency_name(env: OwnerEnv, agency_id: int) -> str:
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        return s.scalars(select(Agency.name).where(Agency.id == agency_id)).one()


@pytest.fixture
def env(web_db: WebDb) -> OwnerEnv:
    return OwnerEnv(web_db)


def create(env: OwnerEnv, c: object, **overrides: str) -> httpx.Response:
    data = {
        "name": "Agence Gamma",
        "slug": "agence-gamma",
        "currency": "mru",
        "direct_label": "gamma",
        "manager_name": "Responsable Gamma",
        "manager_phone": "12 34 56 90",
        **overrides,
    }
    return owner_post(c, "/owner/agencies", **data)  # type: ignore[arg-type]


def agency_by_slug(env: OwnerEnv, slug: str) -> Agency | None:
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        return s.scalars(select(Agency).where(Agency.slug == slug)).one_or_none()


def expected_temp_id(page: httpx.Response) -> str:
    match = EXPECTED.search(page.text)
    assert match, "no expected_temp_id on the page"
    return match.group(1)


def test_the_slug_rule_is_the_clis() -> None:
    assert owner_agencies.SLUG_RE.pattern == _SLUG_RE.pattern


def test_adding_an_agency_shows_the_managers_temporary_password_once(env: OwnerEnv) -> None:
    with env.owner() as c:
        response = create(env, c)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    match = SECRET.search(response.text)
    assert match, "no temporary password on the page"
    temp = match.group(1)
    assert NEW_PHONE in response.text and "Responsable Gamma" in response.text
    agency = agency_by_slug(env, "agence-gamma")
    assert agency is not None and agency.currency == "MRU" and agency.name == "Agence Gamma"
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, agency.id)
        manager = s.scalars(select(User).where(User.agency_id == agency.id)).one()
        assert manager.role == "manager" and manager.password_hash is None
        assert manager.must_change_password
        stored = s.scalars(select(TemporaryPassword)).all()
        assert len(stored) == 1 and temp not in stored[0].password_hash
    # The manager signs in with it on the usual page and must choose a new password.
    m = env.factory()
    first = login(m, NEW_PHONE, temp)
    assert first.status_code == 303
    assert m.get("/", follow_redirects=False).headers["location"] == "/password/change"
    token = csrf_for(m, "/password/change")
    changed = m.post(
        "/password/change",
        data={
            "csrf_token": token,
            "current_password": temp,
            "new_password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303
    assert m.get("/staff").status_code == 200  # a manager of the new agency, and only of it
    # Used once: it cannot sign in a second time.
    assert login(env.factory(), NEW_PHONE, temp).status_code == 401


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"slug": "agence-a"}, "Une agence utilise déjà cet identifiant."),
        ({"manager_phone": PHONE_B}, "Un compte utilise déjà ce numéro de téléphone."),
        ({"slug": "Agence A"}, "L'identifiant doit contenir"),
        ({"name": "  "}, "Le nom de l'agence est obligatoire"),
        ({"currency": "euros"}, "La devise doit être un code de trois lettres"),
        ({"manager_phone": "123"}, "Ce numéro de téléphone n'est pas valide"),
        ({"manager_name": ""}, "Le nom est obligatoire"),
    ],
)
def test_a_refused_agency_writes_nothing(
    env: OwnerEnv, overrides: dict[str, str], message: str
) -> None:
    with env.owner() as c:
        response = create(env, c, **overrides)
    assert response.status_code == 400
    assert message.replace("'", "&#39;") in response.text or message in response.text
    assert "secret" not in response.text
    assert agency_by_slug(env, overrides.get("slug", "agence-gamma")) is None or (
        overrides.get("slug") == "agence-a"
    )
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        assert s.scalar(select(Agency.id).where(Agency.slug == "agence-gamma")) is None


def test_a_double_submit_creates_one_agency_and_the_second_says_why(env: OwnerEnv) -> None:
    with env.owner() as c:
        assert create(env, c).status_code == 200
        again = create(env, c)
    assert again.status_code == 400 and "secret" not in again.text
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        assert len(s.scalars(select(Agency).where(Agency.slug == "agence-gamma")).all()) == 1


def test_a_lost_temporary_password_is_issued_again_for_a_manager_who_never_signed_in(
    env: OwnerEnv,
) -> None:
    with env.owner() as c:
        first = SECRET.search(create(env, c).text)
        assert first
        agency = agency_by_slug(env, "agence-gamma")
        assert agency is not None
        page = c.get(f"/owner/agencies/{agency.id}")
        assert "Responsables sans mot de passe" in page.text
        user_id = re.search(r"/managers/(\d+)/temp-password", page.text)
        assert user_id
        again = owner_post(
            c,
            f"/owner/agencies/{agency.id}/managers/{user_id.group(1)}/temp-password",
            expected_temp_id=expected_temp_id(page),
        )
        assert again.status_code == 200 and again.headers["cache-control"] == "no-store"
        second = SECRET.search(again.text)
        assert second and second.group(1) != first.group(1)
        # Agency A's manager has a password: not a target, the same 404 as nobody.
        refused = owner_post(
            c,
            f"/owner/agencies/{env.seeded.agency_a}/managers/{env.seeded.manager_a}/temp-password",
        )
        assert refused.status_code == 404
        wrong_agency = owner_post(
            c,
            f"/owner/agencies/{env.seeded.agency_b}/managers/{user_id.group(1)}/temp-password",
        )
        assert wrong_agency.status_code == 404
    assert login(env.factory(), NEW_PHONE, first.group(1)).status_code == 401  # retired
    assert login(env.factory(), NEW_PHONE, second.group(1)).status_code == 303


def test_two_identical_reissue_posts_issue_exactly_one_password(env: OwnerEnv) -> None:
    """A reload or a double click of « Nouveau mot de passe temporaire » (review I1, L3): the
    second POST carries the same page's id, finds a newer password and issues nothing."""
    with env.owner() as c:
        first = SECRET.search(create(env, c).text)
        assert first
        agency = agency_by_slug(env, "agence-gamma")
        assert agency is not None
        page = c.get(f"/owner/agencies/{agency.id}")
        user_id = re.search(r"/managers/(\d+)/temp-password", page.text)
        assert user_id
        path = f"/owner/agencies/{agency.id}/managers/{user_id.group(1)}/temp-password"
        data = {"csrf_token": owner_token(c), "expected_temp_id": expected_temp_id(page)}
        one = c.post(path, data=data, follow_redirects=False)
        two = c.post(path, data=data, follow_redirects=False)
        assert one.status_code == 200
        issued = SECRET.search(one.text)
        assert issued
        assert two.status_code == 409 and SECRET.search(two.text) is None
        assert "a déjà été émis" in two.text
        # A form without the id is refused the same way.
        bare = c.post(path, data={"csrf_token": data["csrf_token"]}, follow_redirects=False)
        assert bare.status_code == 409
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, agency.id)
        assert len(s.scalars(select(TemporaryPassword)).all()) == 2  # the creation's and one more
    assert login(env.factory(), NEW_PHONE, issued.group(1)).status_code == 303  # still valid


def test_a_suspended_agencys_users_are_refused_and_come_back_on_reactivation(
    env: OwnerEnv,
) -> None:
    manager = env.manager_a()
    assert manager.get("/staff").status_code == 200
    with env.owner() as c:
        path = f"/owner/agencies/{env.seeded.agency_a}"
        assert owner_post(c, f"{path}/suspend", reason=REASON).status_code == 303
        assert "Suspendue depuis le" in c.get(path).text
        again = owner_post(c, f"{path}/suspend", reason=REASON)
        assert again.status_code == 303  # again: nothing changes
    # The open session stops at once; a new sign-in gets the generic failure.
    assert manager.get("/staff", follow_redirects=False).headers["location"] == "/login"
    refused = login(env.factory(), PHONE_A, PASSWORD_A)
    assert refused.status_code == 401
    assert "Numéro de téléphone ou mot de passe incorrect." in refused.text
    # Agency B is untouched.
    assert login(env.factory(), PHONE_B, "Bravo-pass-2026!").status_code == 303
    with env.owner() as c:
        assert owner_post(c, f"/owner/agencies/{env.seeded.agency_a}/reactivate").status_code == 303
    assert manager.get("/staff").status_code == 200  # the session had not expired
    assert login(env.factory(), PHONE_A, PASSWORD_A).status_code == 303


def test_suspending_an_unknown_agency_is_a_404(env: OwnerEnv) -> None:
    with env.owner() as c:
        assert owner_post(c, "/owner/agencies/999999/suspend", reason=REASON).status_code == 404
        assert c.get("/owner/agencies/999999/suspend").status_code == 404
        assert owner_post(c, "/owner/agencies/999999/reactivate").status_code == 404


# --- suspending takes two steps -------------------------------------------------------------------


def test_the_suspend_button_leads_to_a_confirmation_page(env: OwnerEnv) -> None:
    path = f"/owner/agencies/{env.seeded.agency_a}"
    with env.owner() as c:
        detail = c.get(path).text
        # the agency's page links to the confirmation; it posts nothing itself
        assert f'href="{path}/suspend"' in detail
        assert f'action="{path}/suspend"' not in detail
        page = c.get(f"{path}/suspend")
        assert page.status_code == 200
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page.text))
        name = agency_name(env, env.seeded.agency_a)
        assert name in text
        staff = re.search(r'<dt>Comptes actifs</dt><dd class="num">(\d+)</dd>', detail)
        assert staff and int(staff.group(1)) >= 2
        assert f"{staff.group(1)} comptes actifs seront déconnectés" in text, text
        assert "Oui, suspendre l'agence" in text and "Annuler" in text
        assert f'action="{path}/suspend"' in page.text
        assert re.search(r'<textarea[^>]*name="reason"[^>]*required', page.text)
        assert f'href="{path}"' in page.text  # « Annuler » goes back
        assert "style=" not in page.text and "<script>" not in page.text
    # nothing changed by opening it
    assert env.manager_a().get("/staff").status_code == 200


@pytest.mark.parametrize("reason", ["", "   ", "abcd", "x" * 201])
def test_a_suspension_without_a_proper_reason_is_refused(env: OwnerEnv, reason: str) -> None:
    path = f"/owner/agencies/{env.seeded.agency_a}"
    with env.owner() as c:
        r = owner_post(c, f"{path}/suspend", reason=reason)
        assert r.status_code == 400
        assert "Indiquez la raison de la suspension (5 à 200 caractères)." in r.text
        assert "Oui, suspendre l'agence" in r.text  # the confirmation page again
        assert "Suspendue depuis le" not in c.get(path).text
    assert env.manager_a().get("/staff").status_code == 200  # still signed in


def test_the_reason_is_kept_in_the_owner_audit_event(env: OwnerEnv) -> None:
    path = f"/owner/agencies/{env.seeded.agency_a}"
    with env.owner() as c:
        assert owner_post(c, f"{path}/suspend", reason=f"  {REASON}  ").status_code == 303
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        rows = s.scalars(
            select(AuditEvent).where(AuditEvent.event_type == audit.OWNER_AGENCY_SUSPENDED)
        ).all()
    if env.db.mode != "sqlite":
        return  # an unscoped row is never readable back on Postgres (test_owner_access)
    [event] = rows
    assert event.details["reason"] == REASON
    assert event.details["agency_id"] == env.seeded.agency_a


def test_reactivation_stays_one_click(env: OwnerEnv) -> None:
    path = f"/owner/agencies/{env.seeded.agency_a}"
    with env.owner() as c:
        assert owner_post(c, f"{path}/suspend", reason=REASON).status_code == 303
        detail = c.get(path).text
        assert f'action="{path}/reactivate"' in detail
        assert owner_post(c, f"{path}/reactivate").status_code == 303
        assert "Suspendue depuis le" not in c.get(path).text


def test_the_dashboard_shows_counts_and_dates_only(env: OwnerEnv) -> None:
    env.manager_a().get("/")  # some activity in agency A
    with env.owner() as c:
        html = c.get("/owner").text
    assert "Agence A" in html and "Agence B" in html
    assert "agence-a" in html and "MRU" in html
    assert PHONE_A not in html and "Manager A" not in html  # no person of an agency
    row_a = html.split("Agence A</a>")[1].split("</tr>")[0]
    assert '<td class="num">3</td>' in row_a  # manager, staff and accountant
    assert "18 octobre 2026" in row_a  # created and last active on the fake clock's day

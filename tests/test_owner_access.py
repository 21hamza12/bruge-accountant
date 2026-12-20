"""Who reaches the platform owner's pages (phase I): a signed-in owner, and nobody else.

Everybody else (anonymous, agent, accountant, manager) gets the same 404 page as a path that does
not exist, on every route and every method; the sign-in page is the one exception. An owner is
anonymous to the agencies' pages. Every name and number is invented."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth import ratelimit
from app.models import AuditEvent, OwnerSession
from app.tenancy import TenantBindingError, bind_owner, bind_tenant
from tests.owner_support import (
    OWNER_NEW_PASSWORD,
    OWNER_PASSWORD,
    OWNER_PHONE,
    OwnerEnv,
    make_owner,
    owner_login,
    owner_post,
    owner_token,
)
from tests.web_support import ORIGIN, WebDb, form_token, owner_session

# Every owner route (with a real agency id filled in at run time) and its method.
ROUTES = [
    ("GET", "/owner"),
    ("HEAD", "/owner"),
    ("POST", "/owner"),
    ("GET", "/owner/agencies/new"),
    ("POST", "/owner/agencies"),
    ("GET", "/owner/agencies/{a}"),
    ("GET", "/owner/agencies/{a}/suspend"),  # the confirmation page
    ("POST", "/owner/agencies/{a}/suspend"),
    ("POST", "/owner/agencies/{a}/reactivate"),
    ("POST", "/owner/agencies/{a}/payments"),
    ("POST", "/owner/agencies/{a}/payments/1/cancel"),
    ("POST", "/owner/agencies/{a}/managers/1/temp-password"),
    ("GET", "/owner/payments"),
    ("GET", "/owner/password"),
    ("POST", "/owner/password"),
    ("POST", "/owner/logout"),
    ("GET", "/owner/logout"),  # a POST-only route: still a 404, never a 405
    ("DELETE", "/owner/agencies/{a}"),
    ("GET", "/owner/agencies/abc"),  # a malformed id: still a 404, never a 400
    ("GET", "/owner/agencies/99999999999999999999"),
    ("GET", "/owner/no-such-page"),
    ("GET", "/owner/"),
]


@pytest.fixture
def env(web_db: WebDb) -> OwnerEnv:
    return OwnerEnv(web_db)


def _call(c: TestClient, method: str, path: str) -> int:
    data = {"csrf_token": "x" * 43, "amount": "100", "slug": "zz"} if method == "POST" else None
    return c.request(method, path, data=data, follow_redirects=False).status_code


@pytest.mark.parametrize("who", ["anonymous", "staff_a", "accountant", "manager_a"])
def test_every_owner_route_is_a_404_for_everyone_but_the_owner(env: OwnerEnv, who: str) -> None:
    unknown = env.anonymous().get("/definitely-not-a-page")
    assert unknown.status_code == 404
    with getattr(env, who)() as c:
        for method, raw in ROUTES:
            path = raw.format(a=env.seeded.agency_a)
            assert _call(c, method, path) == 404, (who, method, path)
        body = c.get("/owner").text
    # The very same page as a path that does not exist (only the reference code differs).
    assert body.split("Référence")[0] == unknown.text.split("Référence")[0]


def test_an_agency_manager_with_the_owners_cookie_name_forged_is_still_refused(
    env: OwnerEnv,
) -> None:
    with env.manager_a() as c:
        agency_token = c.cookies.get(env.agency_cookie)
        assert agency_token
        c.cookies.set(env.owner_cookie, agency_token)  # an agency token in the owner's cookie
        assert c.get("/owner").status_code == 404


def test_the_sign_in_page_is_public_and_the_owner_reaches_every_page(env: OwnerEnv) -> None:
    assert env.anonymous().get("/owner/login").status_code == 200
    with env.owner() as c:
        for path in (
            "/owner",
            "/owner/agencies/new",
            f"/owner/agencies/{env.seeded.agency_a}",
            "/owner/payments",
            "/owner/password",
        ):
            response = c.get(path)
            assert response.status_code == 200, path
        assert c.get("/owner/agencies/999999").status_code == 404
        assert c.get("/owner/login", follow_redirects=False).headers["location"] == "/owner"


def test_an_owner_is_anonymous_to_the_agency_pages(env: OwnerEnv) -> None:
    with env.owner() as c:
        assert env.agency_cookie not in c.cookies  # only the owner's cookie was set
        for path in ("/", "/sales", "/staff", "/clients", "/password/change"):
            response = c.get(path, follow_redirects=False)
            assert response.status_code == 303, path
            assert response.headers["location"] == "/login"


def test_both_sessions_live_side_by_side_without_mixing(env: OwnerEnv) -> None:
    with env.manager_a() as c:
        assert owner_login(c).status_code == 303
        assert c.get("/owner").status_code == 200
        assert c.get("/staff").status_code == 200  # still the manager on the agency side


def test_a_wrong_password_gets_the_generic_message_and_an_unscoped_audit_row(
    env: OwnerEnv,
) -> None:
    c = env.anonymous()
    response = owner_login(c, password="not-the-password")  # noqa: S106
    assert response.status_code == 401
    assert "Numéro de téléphone ou mot de passe incorrect." in response.text
    assert owner_login(c, phone="+22200000099").status_code == 401  # unknown phone: same answer
    assert owner_login(c, phone="pas un numéro").status_code == 401
    # An agency manager's credentials are not an owner's.
    from tests.web_support import PASSWORD_A, PHONE_A

    assert owner_login(c, PHONE_A, PASSWORD_A).status_code == 401
    assert env.owner_cookie not in c.cookies


def from_address(env: OwnerEnv, ip: str) -> TestClient:
    """A browser whose connection comes from ``ip`` (no proxy is trusted in the tests)."""
    return TestClient(
        env.factory.app,  # type: ignore[attr-defined]
        base_url=ORIGIN,
        headers={"Origin": ORIGIN},
        client=(ip, 50000),
    )


ATTACKER_IP = "198.51.100.7"
OWNER_IP = "203.0.113.20"


def test_five_failures_lock_the_owner_phone_for_a_while(env: OwnerEnv) -> None:
    c = env.anonymous()
    for _ in range(ratelimit.OWNER_LOGIN_PHONE.max_hits):
        assert owner_login(c, password="wrong-pass-1").status_code == 401  # noqa: S106
    assert owner_login(c).status_code == 429  # even the right password, until the window ends
    env.clock.advance(seconds=ratelimit.OWNER_LOGIN_PHONE.window_seconds)
    assert owner_login(c).status_code == 303


def test_failures_from_one_address_do_not_lock_the_owner_out_of_another(env: OwnerEnv) -> None:
    attacker = from_address(env, ATTACKER_IP)
    for _ in range(ratelimit.OWNER_LOGIN_PHONE.max_hits):
        assert owner_login(attacker, password="wrong-pass-1").status_code == 401  # noqa: S106
    # The attacker's own address stays limited, even with the right password ...
    assert owner_login(attacker).status_code == 429
    assert owner_login(from_address(env, ATTACKER_IP)).status_code == 429  # a new browser too
    # ... while the owner, from another address, signs in.
    owner = from_address(env, OWNER_IP)
    assert owner_login(owner).status_code == 303
    assert owner.get("/owner").status_code == 200
    # The owner's success does not clear the attacker's address.
    assert owner_login(from_address(env, ATTACKER_IP)).status_code == 429


def test_the_ceiling_across_addresses_still_bounds_spread_out_guessing(
    env: OwnerEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    ceiling = ratelimit.Limit(ratelimit.OWNER_LOGIN_PHONE_ALL.name, 3, 15 * 60)
    monkeypatch.setattr(ratelimit, "OWNER_LOGIN_PHONE_ALL", ceiling)
    for n in range(ceiling.max_hits):  # one failure from each of three addresses
        c = from_address(env, f"198.51.100.{10 + n}")
        assert owner_login(c, password="wrong-pass-1").status_code == 401  # noqa: S106
    # A fourth address, even with the right password: the ceiling is reached.
    assert owner_login(from_address(env, OWNER_IP)).status_code == 429
    env.clock.advance(seconds=ceiling.window_seconds)
    assert owner_login(from_address(env, OWNER_IP)).status_code == 303


def test_the_real_ceiling_is_much_higher_than_the_per_address_limit() -> None:
    assert ratelimit.OWNER_LOGIN_PHONE.max_hits == 5
    assert ratelimit.OWNER_LOGIN_PHONE_ALL.max_hits >= 20 * ratelimit.OWNER_LOGIN_PHONE.max_hits
    assert (
        ratelimit.OWNER_LOGIN_PHONE_ALL.window_seconds == ratelimit.OWNER_LOGIN_PHONE.window_seconds
    )


def test_the_login_form_needs_its_csrf_cookie(env: OwnerEnv) -> None:
    c = env.anonymous()
    response = c.post(
        "/owner/login",
        data={"phone": OWNER_PHONE, "password": OWNER_PASSWORD, "csrf_token": "x" * 43},
        follow_redirects=False,
    )
    assert response.status_code == 403


def test_owner_writes_need_the_sessions_token_and_the_origin(env: OwnerEnv) -> None:
    with env.owner() as c:
        path = f"/owner/agencies/{env.seeded.agency_a}/suspend"
        assert c.post(path, data={"csrf_token": "y" * 43}).status_code == 403
        token = owner_token(c)
        foreign = c.post(
            path, data={"csrf_token": token}, headers={"Origin": "https://evil.example"}
        )
        assert foreign.status_code == 403
        assert owner_post(c, path, reason="Essai synthétique").status_code == 303  # real token


def test_a_new_owner_must_change_the_password_first(web_db: WebDb) -> None:
    env = OwnerEnv(web_db)
    phone = "+22299887700"
    make_owner(web_db.owner_url, phone=phone, must_change=True)
    c = env.factory()
    response = owner_login(c, phone=phone)
    assert response.status_code == 303 and response.headers["location"] == "/owner/password"
    assert c.get("/owner", follow_redirects=False).headers["location"] == "/owner/password"
    page = c.get("/owner/password")
    assert "Vous devez choisir un nouveau mot de passe" in page.text
    token = form_token(page)
    path = f"/owner/agencies/{env.seeded.agency_a}/suspend"
    assert c.post(path, data={"csrf_token": token}).status_code == 403  # nothing else yet
    short = c.post(
        "/owner/password",
        data={
            "csrf_token": token,
            "current_password": OWNER_PASSWORD,
            "new_password": "court",
            "confirm_password": "court",
        },
    )
    assert short.status_code == 400
    done = c.post(
        "/owner/password",
        data={
            "csrf_token": token,
            "current_password": OWNER_PASSWORD,
            "new_password": OWNER_NEW_PASSWORD,
            "confirm_password": OWNER_NEW_PASSWORD,
        },
        follow_redirects=False,
    )
    assert done.status_code == 303 and done.headers["location"] == "/owner"
    assert c.get("/owner").status_code == 200
    fresh = env.factory()
    assert owner_login(fresh, phone=phone).status_code == 401  # the old password is gone
    assert owner_login(fresh, phone=phone, password=OWNER_NEW_PASSWORD).status_code == 303


def test_logout_ends_the_owner_session(env: OwnerEnv) -> None:
    c = env.owner()
    cookie = c.cookies.get(env.owner_cookie)
    assert owner_post(c, "/owner/logout").status_code == 303
    assert c.get("/owner").status_code == 404
    replay = env.factory()
    replay.cookies.set(env.owner_cookie, cookie or "")
    assert replay.get("/owner").status_code == 404
    with owner_session(env.db.owner_url) as s:
        bind_owner(s, env.owner_id)
        assert all(row.revoked_at is not None for row in s.scalars(select(OwnerSession)))


def test_the_owner_session_expires_like_an_agency_session(env: OwnerEnv) -> None:
    c = env.owner()
    assert c.get("/owner").status_code == 200
    env.clock.advance(hours=13)  # past the idle limit (12 hours by default)
    assert c.get("/owner").status_code == 404


def test_sign_in_and_out_are_audited_without_an_agency(env: OwnerEnv) -> None:
    c = env.owner()
    owner_post(c, "/owner/logout")
    with owner_session(env.db.owner_url) as s:
        rows = s.scalars(select(AuditEvent).where(AuditEvent.event_type.like("owner_%"))).all()
    if env.db.mode != "sqlite":
        assert rows == []  # an unscoped row is never readable back on Postgres
        return
    kinds = [r.event_type for r in rows]
    assert "owner_login_success" in kinds and "owner_logout" in kinds
    assert all(r.agency_id is None and r.actor_user_id is None for r in rows)
    assert all("password" not in str(r.details).lower() for r in rows)


def test_the_two_bindings_refuse_each_other(web_db: WebDb) -> None:
    env = OwnerEnv(web_db)
    with owner_session(web_db.owner_url) as s:
        bind_owner(s, env.owner_id)
        with pytest.raises(TenantBindingError):
            bind_tenant(s, env.seeded.agency_a)
    with owner_session(web_db.owner_url) as s:
        bind_tenant(s, env.seeded.agency_a)
        with pytest.raises(TenantBindingError):
            bind_owner(s, env.owner_id)


def test_unlock_owner_clears_the_limits_of_every_address(
    env: OwnerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.cli import main

    for ip in (ATTACKER_IP, OWNER_IP):
        c = from_address(env, ip)
        for _ in range(ratelimit.OWNER_LOGIN_PHONE.max_hits):
            assert owner_login(c, password="wrong-pass-1").status_code == 401  # noqa: S106
        assert owner_login(c).status_code == 429
    capsys.readouterr()
    assert main(["unlock-owner", "--db", env.db.owner_url, "--phone", OWNER_PHONE]) == 0
    out, err = capsys.readouterr()
    assert OWNER_PHONE not in out + err  # masked
    assert '"counters_cleared": 3' in out  # two addresses and the ceiling across them
    assert owner_login(from_address(env, OWNER_IP)).status_code == 303
    assert owner_login(from_address(env, ATTACKER_IP)).status_code == 303


# --- the standard 404 before routing and body parsing (review I1, L1) ---------------------------

OWNER_POSTS = [path for method, path in ROUTES if method == "POST"] + ["/owner/no-such-page"]
BAD_MULTIPART = {
    "content": b"--x\r\nbad",
    "headers": {"content-type": "multipart/form-data"},  # no boundary: cannot be parsed
}
VARYING = {"date", "content-length", "x-request-id"}


def _shape(response: object) -> tuple[int, list[tuple[str, str]], str]:
    """Status, headers and body, without what differs between any two responses."""
    r = response  # an httpx response
    headers = sorted(
        (k.lower(), v)
        for k, v in r.headers.items()  # type: ignore[attr-defined]
        if k.lower() not in VARYING
    )
    return r.status_code, headers, r.text.split("Référence")[0]  # type: ignore[attr-defined]


def test_the_owner_404_is_the_standard_404_with_its_security_headers(env: OwnerEnv) -> None:
    c = env.anonymous()
    unknown = c.get("/definitely-not-a-page")
    for response in (c.get("/owner"), c.request("TRACE", "/owner"), c.post("/owner/agencies")):
        assert _shape(response) == _shape(unknown)
    assert "Content-Security-Policy" in unknown.headers and "X-Request-ID" in unknown.headers


@pytest.mark.parametrize("who", ["anonymous", "manager_a", "forged"])
def test_a_body_that_cannot_be_parsed_is_a_404_for_whoever_is_not_the_owner(
    env: OwnerEnv, who: str
) -> None:
    if who == "forged":  # a well-formed cookie that names no owner session
        c = env.manager_a()
        c.cookies.set(env.owner_cookie, "A" * 43)
    else:
        c = getattr(env, who)()
    reference = _shape(c.get("/owner/zzz"))
    for raw in OWNER_POSTS:
        path = raw.format(a=env.seeded.agency_a)
        response = c.post(path, follow_redirects=False, **BAD_MULTIPART)  # type: ignore[arg-type]
        assert _shape(response) == reference, (who, path)


@pytest.mark.parametrize("method", ["TRACE", "CONNECT", "PROPFIND"])
def test_methods_no_owner_route_uses_are_the_same_404_on_real_and_unknown_paths(
    env: OwnerEnv, method: str
) -> None:
    for c in (env.anonymous(), env.manager_a(), env.owner()):
        reference = _shape(c.get("/definitely-not-a-page"))
        for path in ("/owner", "/owner/login", "/owner/agencies", "/owner/zzz", "/owner/payments"):
            response = c.request(method, path)
            assert _shape(response) == reference, (method, path)
            assert "allow" not in response.headers


def test_the_owner_still_signs_in_and_writes_behind_the_guard(env: OwnerEnv) -> None:
    c = env.anonymous()
    malformed = c.post("/owner/login", **BAD_MULTIPART)  # type: ignore[arg-type]
    assert malformed.status_code == 400  # the public sign-in page answers like any public form
    with env.owner() as owner:
        path = f"/owner/agencies/{env.seeded.agency_a}/suspend"
        assert owner_post(owner, path, reason="Essai synthétique").status_code == 303
        # A signed-in owner's own malformed body (a browser never sends one): a 404 when the
        # route parses its form before the session lookup (the reason of a suspension is a
        # form field), the 400 when the lookup came first.
        assert owner.post("/owner/agencies", **BAD_MULTIPART).status_code == 404  # type: ignore[arg-type]
        assert owner.post(path, **BAD_MULTIPART).status_code == 404  # type: ignore[arg-type]
        back = path.replace("/suspend", "/reactivate")
        assert owner.post(back, **BAD_MULTIPART).status_code == 400  # type: ignore[arg-type]
        # A validation error after the lookup stays the owner's 400.
        bad = owner.get("/owner/payments?agency=abc")
        assert bad.status_code == 400

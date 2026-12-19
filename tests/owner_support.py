"""Helpers for the platform owner's tests (phase I): an owner account, a signed-in owner browser,
and the agencies of ``tests.web_support.seed``. Every name and number is invented."""

from __future__ import annotations

from datetime import datetime

import httpx2 as httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import PlatformOwner
from app.owner.auth import create_owner
from app.tenancy import bind_owner
from tests.web_support import (
    PASSWORD_A,
    PASSWORD_S,
    PHONE_A,
    PHONE_STAFF_A,
    T0,
    FakeClock,
    Seeded,
    WebDb,
    add_user,
    form_token,
    hashed,
    login,
    make_client,
    owner_session,
    seed,
)

OWNER_PHONE = "+22299887766"
OWNER_PASSWORD = "Owner-pass-2026!"  # noqa: S105
OWNER_NEW_PASSWORD = "Owner-new-pass-77"  # noqa: S105
ACCOUNTANT_PHONE_A = "+22212345641"


def make_owner(
    owner_url: str,
    *,
    phone: str = OWNER_PHONE,
    password: str = OWNER_PASSWORD,
    must_change: bool = False,
    now: datetime = T0,
) -> int:
    """An owner account (as the ``create-owner`` command makes it), optionally past its forced
    change already."""
    with owner_session(owner_url) as s:
        owner_id = create_owner(s, phone, "Propriétaire Test", hashed(password), now, "pytest")
    if not must_change:
        with owner_session(owner_url) as s:
            bind_owner(s, owner_id)
            owner = s.scalars(select(PlatformOwner).where(PlatformOwner.id == owner_id)).one()
            owner.must_change_password = False
            s.commit()
    return owner_id


def owner_login(
    client: TestClient, phone: str = OWNER_PHONE, password: str = OWNER_PASSWORD
) -> httpx.Response:
    page = client.get("/owner/login")
    assert page.status_code == 200
    response: httpx.Response = client.post(
        "/owner/login",
        data={"phone": phone, "password": password, "csrf_token": form_token(page)},
        follow_redirects=False,
    )
    return response


class OwnerEnv:
    """Two agencies (``seed``), an accountant in agency A, an owner, and browsers for each."""

    def __init__(self, web_db: WebDb) -> None:
        self.db = web_db
        self.seeded: Seeded = seed(web_db.owner_url)
        self.accountant_a = add_user(
            web_db.owner_url,
            self.seeded.agency_a,
            ACCOUNTANT_PHONE_A,
            role="accountant",
            display_name="Comptable A",
        )
        self.owner_id = make_owner(web_db.owner_url)
        self.clock = FakeClock()
        self.factory = make_client(web_db, self.clock)

    @property
    def agency_cookie(self) -> str:
        from app.web.cookies import session_cookie_name

        return session_cookie_name(self.factory.app.state.settings)  # type: ignore[attr-defined]

    @property
    def owner_cookie(self) -> str:
        from app.web.cookies import owner_session_cookie_name

        return owner_session_cookie_name(self.factory.app.state.settings)  # type: ignore[attr-defined]

    def owner(self) -> TestClient:
        c = self.factory()
        assert owner_login(c).status_code == 303
        return c

    def anonymous(self) -> TestClient:
        return self.factory()

    def manager_a(self) -> TestClient:
        c = self.factory()
        assert login(c, PHONE_A, PASSWORD_A).status_code == 303
        return c

    def staff_a(self) -> TestClient:
        c = self.factory()
        assert login(c, PHONE_STAFF_A, PASSWORD_S).status_code == 303
        return c

    def accountant(self) -> TestClient:
        c = self.factory()
        assert login(c, ACCOUNTANT_PHONE_A, PASSWORD_S).status_code == 303
        return c


def owner_token(client: TestClient, path: str = "/owner") -> str:
    from tests.web_support import page_token

    page = client.get(path)
    assert page.status_code == 200, page.status_code
    return page_token(page)


def owner_post(client: TestClient, path: str, **data: str) -> httpx.Response:
    token = owner_token(client)
    response: httpx.Response = client.post(
        path, data={**data, "csrf_token": token}, follow_redirects=False
    )
    return response

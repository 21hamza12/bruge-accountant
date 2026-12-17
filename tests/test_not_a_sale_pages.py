"""« Pas une vente » through the browser (decision 27): the button next to « Saisir cette vente »,
the validation screen, the day page, the close confirmation and the parallel-run page.

Page level, on the made-up 20 October report. Same rules as every flag action: CSRF, the sale
write rate limit, French text, escaped user text, no inline style or script.
"""

from __future__ import annotations

import html
import re
from typing import Any

import pytest
from sqlalchemy import select

from app.auth import ratelimit
from app.models import User
from tests.flag_support import FlagWeb
from tests.test_approval_pages import (
    DAY,
    OWN,
    XSS,
    accountant,
    decisions,
    flag_of,
    post,
    setup_diff,
    status_of,
    tenant_session,
)
from tests.web_support import WebDb, csrf_for

REASON = "Réservation abandonnée par le client"
LIST = f"/flags?date={DAY}"


@pytest.fixture
def world(web_db: WebDb) -> FlagWeb:
    return FlagWeb(web_db)


def not_sent(world: FlagWeb) -> int:
    """The report sold but ``OWN[0]``, uploaded by the manager: one ``not_sent`` flag."""
    setup_diff(world, OWN[1], extra=0, skip=(OWN[0],))
    return flag_of(world, OWN[0], "not_sent").id


def no_inline_code(text: str) -> None:
    assert " style=" not in text and "onclick" not in text
    assert not re.search(r"<script(?![^>]*\bsrc=)", text)


def set_aside(world: FlagWeb, flag_id: int, reason: str = REASON) -> None:
    with world.staff() as c:
        done = post(c, f"/flags/{flag_id}/answer", LIST, choice="not_a_sale", reason=reason)
        assert done.status_code == 303
    with accountant(world) as a:
        ok = post(a, f"/flags/{flag_id}/validate", "/flags/validate", decision="approve")
        assert ok.status_code == 303


def test_the_button_sits_next_to_enter_this_sale(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    with world.staff() as c:
        page = c.get(LIST)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    text = page.text
    assert f'href="/flags/{flag_id}/enter"' in text and "Saisir cette vente" in text
    assert "Pas une vente" in text
    assert 'name="choice" value="not_a_sale"' in text
    field = re.search(rf'<input id="not-sale-{flag_id}"[^>]*>', text)
    assert field is not None
    assert 'name="reason"' in field.group(0) and "required" in field.group(0)
    assert 'minlength="5"' in field.group(0) and 'maxlength="500"' in field.group(0)
    assert 'name="csrf_token"' in text
    no_inline_code(text)


def test_staff_set_it_aside_and_the_accountant_approves(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    with world.staff() as c:
        none = post(c, f"/flags/{flag_id}/answer", LIST, choice="not_a_sale")
        assert none.status_code == 400 and "Indiquez le motif" in none.text
        blank = post(c, f"/flags/{flag_id}/answer", LIST, choice="not_a_sale", reason="     ")
        assert blank.status_code == 400
        assert status_of(world, flag_id) == "open"
        ok = post(c, f"/flags/{flag_id}/answer", LIST, choice="not_a_sale", reason=REASON)
        assert ok.status_code == 303 and ok.headers["location"] == LIST
        page = c.get(LIST)
        assert "En attente de validation" in page.text
        assert 'value="not_a_sale"' not in page.text  # nothing left to answer
    assert status_of(world, flag_id) == "answered"
    with accountant(world) as a:
        queue = a.get("/flags/validate")
        assert queue.status_code == 200
        assert OWN[0] in queue.text and "Pas une vente" in queue.text
        assert html.escape(REASON, quote=False) in queue.text or REASON in queue.text
        assert f'action="/flags/{flag_id}/validate"' in queue.text
        assert "Approuver" in queue.text and "Rejeter" in queue.text
        no_inline_code(queue.text)
        done = post(a, f"/flags/{flag_id}/validate", "/flags/validate", decision="approve")
        assert done.status_code == 303
    assert status_of(world, flag_id) == "resolved"
    assert [(d.stage, d.choice) for d in decisions(world)] == [
        ("agent", "not_a_sale"),
        ("validator", "validated"),
    ]


def test_the_answerer_cannot_validate_on_the_page(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    with world.manager() as c:
        assert (
            post(
                c, f"/flags/{flag_id}/answer", LIST, choice="not_a_sale", reason=REASON
            ).status_code
            == 303
        )
        queue = c.get("/flags/validate")
        assert "Votre réponse" in queue.text
        own = post(c, f"/flags/{flag_id}/validate", "/flags/validate", decision="approve")
        assert own.status_code == 403
    assert status_of(world, flag_id) == "answered"


def test_a_rejection_reopens_it_and_the_agent_sees_why(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    with world.staff() as c:
        post(c, f"/flags/{flag_id}/answer", LIST, choice="not_a_sale", reason=REASON)
    with accountant(world) as a:
        bare = post(a, f"/flags/{flag_id}/validate", "/flags/validate", decision="reject")
        assert bare.status_code == 400
        done = post(
            a, f"/flags/{flag_id}/validate", "/flags/validate",
            decision="reject", reason="Le client a payé, saisissez la vente",
        )  # fmt: skip
        assert done.status_code == 303
    assert status_of(world, flag_id) == "open"
    with world.staff() as c:
        page = c.get(LIST)
    assert "Rejeté : Le client a payé, saisissez la vente" in html.unescape(page.text)
    assert 'value="not_a_sale"' in page.text  # may be answered again


def test_the_day_page_and_the_close_list_the_set_aside_tickets(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    with world.manager() as c:
        before = c.get(f"/days/{DAY}")
        assert "Billets écartés (pas une vente)" not in before.text
        assert "1 écart bloquant reste à traiter." in before.text
    set_aside(world, flag_id)
    with world.manager() as c:
        day = c.get(f"/days/{DAY}")
        confirm = c.get(f"/days/{DAY}/close")
    for page in (day, confirm):
        assert page.status_code == 200
        section = page.text.split("Billets écartés (pas une vente)", 1)
        assert len(section) == 2, "the section is missing"
        assert OWN[0] in section[1] and REASON in html.unescape(section[1])
        no_inline_code(page.text)
    assert "Tout est réglé : la journée peut être clôturée." in day.text
    # the partner list of the day is another thing: it does not hold this ticket
    partner = day.text.split("Billets partenaires absents du rapport", 1)[1].split("</dl>", 1)[0]
    assert OWN[0] not in partner
    with accountant(world) as a:
        closed = post(a, f"/days/{DAY}/close", f"/days/{DAY}")
        assert closed.status_code == 303
        after = a.get(f"/days/{DAY}")
    assert "Billets écartés (pas une vente)" in after.text and OWN[0] in after.text


def test_staff_see_the_set_aside_tickets_of_their_own_signs_only(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    set_aside(world, flag_id)
    with world.staff() as c:
        mine = c.get(f"/days/{DAY}")
    assert "Billets écartés (pas une vente)" in mine.text and OWN[0] in mine.text


def test_the_parallel_run_page_says_the_set_aside_tickets_are_left_out(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    set_aside(world, flag_id)
    with accountant(world) as a:
        assert post(a, f"/days/{DAY}/close", f"/days/{DAY}").status_code == 303
        page = a.get(f"/days/{DAY}/compare")
    assert page.status_code == 200
    assert "Billets écartés (pas une vente)" in page.text and OWN[0] in page.text
    no_inline_code(page.text)


def test_the_reason_is_escaped_everywhere(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    set_aside(world, flag_id, reason=XSS)
    with world.manager() as c:
        day = c.get(f"/days/{DAY}")
        flags_page = c.get(LIST)
    for page in (day, flags_page):
        assert XSS not in page.text
        assert "&lt;script&gt;" in page.text


def test_the_answer_needs_a_csrf_token(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    with world.staff() as c:
        none = c.post(
            f"/flags/{flag_id}/answer",
            data={"choice": "not_a_sale", "reason": REASON},
            follow_redirects=False,
        )
    assert none.status_code == 403 and status_of(world, flag_id) == "open"


def test_the_answer_shares_the_sale_write_rate_limit(
    world: FlagWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag_id = not_sent(world)
    monkeypatch.setattr(ratelimit, "SALE_WRITE_USER", ratelimit.Limit("sale_write_user", 1, 3600))
    with world.staff() as c:
        token = csrf_for(c, LIST)
        first = c.post(
            f"/flags/{flag_id}/answer",
            data={"csrf_token": token, "choice": "not_a_sale", "reason": "ab"},
            follow_redirects=False,
        )
        second = c.post(
            f"/flags/{flag_id}/answer",
            data={"csrf_token": token, "choice": "not_a_sale", "reason": REASON},
            follow_redirects=False,
        )
    assert first.status_code == 400 and second.status_code == 429
    assert status_of(world, flag_id) == "open"


def test_a_deactivated_staff_member_cannot_answer(world: FlagWeb) -> None:
    flag_id = not_sent(world)
    c: Any = world.staff()
    token = csrf_for(c, LIST)
    with tenant_session(world) as s:
        user = s.scalars(select(User).where(User.id == world.seeded.staff_a)).one()
        user.is_active = False
        s.commit()
    refused = c.post(
        f"/flags/{flag_id}/answer",
        data={"csrf_token": token, "choice": "not_a_sale", "reason": REASON},
        follow_redirects=False,
    )
    c.close()
    assert refused.status_code in (303, 401, 403)
    assert status_of(world, flag_id) == "open" and decisions(world) == []

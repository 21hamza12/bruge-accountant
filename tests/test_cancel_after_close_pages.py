"""« Annuler après clôture » through the browser: the button (manager only), the confirmation page,
the one POST, what the sale page and the day page say afterwards, the refusals.

Page level, on the made-up 20 October report. Same rules as the sibling POSTs: CSRF, the day
action rate limit, French text, no inline style or script, another agency's sale is a 404.
"""

from __future__ import annotations

import html
import re
from typing import Any

import pytest
from sqlalchemy import select

from app.models import DayExport, ReportDay, Sale, SaleClient, SaleTicket
from tests.flag_support import FlagWeb
from tests.test_approval_pages import DAY, OWN, accountant, post, tenant_session
from tests.web_support import WebDb, audit_events

REASON = "Le client a renoncé au voyage"


@pytest.fixture
def world(web_db: WebDb) -> FlagWeb:
    world = FlagWeb(web_db)
    world.link_staff("0004SV")
    world.sell_report()
    with world.manager() as c:
        assert world.upload(c).status_code == 303
    with accountant(world) as a:
        assert post(a, f"/days/{DAY}/close", f"/days/{DAY}").status_code == 303
    return world


def sale_of(world: FlagWeb, doc: str) -> int:
    with tenant_session(world) as s:
        found = s.scalars(select(SaleTicket.sale_id).where(SaleTicket.doc_number == doc)).first()
    assert found is not None
    return found


def sale_row(world: FlagWeb, sale_id: int) -> tuple[str, int]:
    with tenant_session(world) as s:
        row = s.get(Sale, sale_id)
        assert row is not None
        return row.status, row.current_version


def day_status(world: FlagWeb) -> str:
    with tenant_session(world) as s:
        return s.scalars(select(ReportDay.status)).one()


def versions(world: FlagWeb) -> list[int]:
    with tenant_session(world) as s:
        return sorted(s.scalars(select(DayExport.version)))


def no_inline_code(text: str) -> None:
    assert " style=" not in text and "onclick" not in text
    assert not re.search(r"<script(?![^>]*\bsrc=)", text)


def confirm(c: Any, sale_id: int, reason: str = REASON) -> Any:
    page = c.get(f"/sales/{sale_id}/cancel-after-close")
    assert page.status_code == 200
    version = re.search(r'name="version_no" value="(\d+)"', page.text)
    assert version is not None
    return post(
        c,
        f"/sales/{sale_id}/cancel-after-close",
        f"/sales/{sale_id}",
        reason=reason,
        version_no=version.group(1),
    )


def test_only_the_manager_gets_the_button(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    link = f'href="/sales/{sale_id}/cancel-after-close"'
    with world.manager() as c:
        page = c.get(f"/sales/{sale_id}")
        assert page.status_code == 200 and link in page.text
        assert "Annuler après clôture" in page.text
        no_inline_code(page.text)
    with accountant(world) as a:
        assert link not in a.get(f"/sales/{sale_id}").text
        assert a.get(f"/sales/{sale_id}/cancel-after-close").status_code == 403
    with world.staff() as s:
        assert link not in s.get(f"/sales/{sale_id}").text
        assert s.get(f"/sales/{sale_id}/cancel-after-close").status_code == 403


def test_the_confirmation_page_explains_and_asks_one_reason(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.manager() as c:
        page = c.get(f"/sales/{sale_id}/cancel-after-close")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    text = html.unescape(page.text)
    assert OWN[0] in text
    assert "la journée est rouverte" in text and "Pas une vente" in text
    assert "clôturée à nouveau" in text and "rien n'est changé" in text
    field = re.search(r'<input id="reason"[^>]*>', page.text)
    assert field is not None and "required" in field.group(0)
    assert 'minlength="5"' in field.group(0) and 'maxlength="500"' in field.group(0)
    assert 'name="csrf_token"' in page.text and 'name="version_no"' in page.text
    no_inline_code(page.text)
    assert day_status(world) == "closed"  # a GET changes nothing


def test_the_manager_cancels_in_one_step(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.manager() as c:
        assert c.get("/client-accounts").status_code == 200  # the sale gets its client
        done = confirm(c, sale_id)
        assert done.status_code == 303
        assert done.headers["location"] == f"/sales/{sale_id}?fait=annulee-apres-cloture"
        after = c.get(done.headers["location"])
        day = c.get(f"/days/{DAY}")
    assert sale_row(world, sale_id)[0] == "voided"
    assert day_status(world) == "closed" and versions(world) == [1, 2]
    text = html.unescape(after.text)
    assert "Vente annulée après la clôture." in text
    with tenant_session(world) as s:
        link = s.get(SaleClient, (world.seeded.agency_a, sale_id))
    assert link is not None and link.client_id is not None
    assert f'href="/client-accounts/{link.client_id}"' in after.text
    assert f'href="/sales/{sale_id}/cancel-after-close"' not in after.text
    no_inline_code(after.text)
    section = html.unescape(day.text).split("Billets écartés (pas une vente)", 1)
    assert len(section) == 2, "the set-aside section is missing"
    assert OWN[0] in section[1] and REASON in section[1]
    assert "sans deuxième validation" in section[1]
    history = html.unescape(day.text).split("Historique de la journée", 1)[1]
    assert f"Annulation après clôture de la vente {sale_id} : {REASON}" in history
    events = [e.event_type for e in audit_events(world.db.owner_url, world.seeded.agency_a)]
    assert events.count("sale_cancelled_after_close") == 1


def test_the_staff_member_sees_no_refund_link(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.manager() as c:
        assert c.get("/client-accounts").status_code == 200
        assert confirm(c, sale_id).status_code == 303
    with world.staff() as s:
        page = s.get(f"/sales/{sale_id}?fait=annulee-apres-cloture")
    assert page.status_code == 200 and "/client-accounts/" not in page.text


def test_a_second_submit_finds_the_sale_cancelled(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.manager() as c:
        page = c.get(f"/sales/{sale_id}/cancel-after-close")
        version = re.search(r'name="version_no" value="(\d+)"', page.text)
        assert version is not None
        data = {"reason": REASON, "version_no": version.group(1)}
        first = post(c, f"/sales/{sale_id}/cancel-after-close", f"/sales/{sale_id}", **data)
        again = post(c, f"/sales/{sale_id}/cancel-after-close", f"/sales/{sale_id}", **data)
        get_again = c.get(f"/sales/{sale_id}/cancel-after-close")
    assert first.status_code == 303
    assert again.status_code == 409 and "Cette vente est annulée." in again.text
    assert get_again.status_code == 409
    assert versions(world) == [1, 2]


def test_a_short_reason_is_refused_and_nothing_changes(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.manager() as c:
        refused = confirm(c, sale_id, reason="non")
    assert refused.status_code == 400 and "Indiquez le motif" in html.unescape(refused.text)
    assert sale_row(world, sale_id)[0] == "active" and day_status(world) == "closed"
    assert versions(world) == [1]


def test_no_csrf_no_change(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.manager() as c:
        bare = c.post(
            f"/sales/{sale_id}/cancel-after-close",
            data={"reason": REASON, "version_no": "1"},
            follow_redirects=False,
        )
    assert bare.status_code == 403
    assert sale_row(world, sale_id)[0] == "active" and versions(world) == [1]


def test_the_accountant_and_staff_post_is_refused(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with accountant(world) as a:
        refused = post(
            a, f"/sales/{sale_id}/cancel-after-close", f"/sales/{sale_id}",
            reason=REASON, version_no="1",
        )  # fmt: skip
        assert refused.status_code == 403
    with world.staff() as s:
        refused = post(
            s, f"/sales/{sale_id}/cancel-after-close", f"/sales/{sale_id}",
            reason=REASON, version_no="1",
        )  # fmt: skip
        assert refused.status_code == 403
    assert sale_row(world, sale_id)[0] == "active" and versions(world) == [1]
    denied = audit_events(world.db.owner_url, world.seeded.agency_a, "permission_denied")
    assert len(denied) >= 2


def test_another_agencys_sale_is_a_404(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.other_manager() as b:
        assert b.get(f"/sales/{sale_id}/cancel-after-close").status_code == 404
        refused = post(
            b, f"/sales/{sale_id}/cancel-after-close", "/sales",
            reason=REASON, version_no="1",
        )  # fmt: skip
        assert refused.status_code == 404
    assert sale_row(world, sale_id)[0] == "active"


def test_an_open_day_has_no_button_and_is_refused(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    with world.manager() as c:
        reopen = post(c, f"/days/{DAY}/reopen", f"/days/{DAY}", reason="Vérification du prix")
        assert reopen.status_code == 303
        page = c.get(f"/sales/{sale_id}")
        assert "/cancel-after-close" not in page.text
        assert f'href="/sales/{sale_id}/void"' in page.text  # the normal cancel
        refused = c.get(f"/sales/{sale_id}/cancel-after-close")
    assert refused.status_code == 409
    assert "utilisez « Annuler la vente »" in html.unescape(refused.text)


def test_the_banner_is_only_for_a_sale_this_action_cancelled(world: FlagWeb) -> None:
    sale_id = sale_of(world, OWN[0])
    other = sale_of(world, OWN[1])
    with world.manager() as c:
        assert confirm(c, sale_id).status_code == 303
        reopen = post(c, f"/days/{DAY}/reopen", f"/days/{DAY}", reason="Vérification du prix")
        assert reopen.status_code == 303
        page = c.get(f"/sales/{other}/void")
        version = re.search(r'name="version_no" value="(\d+)"', page.text)
        assert version is not None
        voided = post(
            c, f"/sales/{other}/void", f"/sales/{other}", reason=REASON,
            version_no=version.group(1),
        )  # fmt: skip
        assert voided.status_code == 303
        guided = c.get(f"/sales/{sale_id}?fait=annulee-apres-cloture")
        normal = c.get(f"/sales/{other}?fait=annulee-apres-cloture")
    assert "Vente annulée après la clôture." in guided.text
    assert normal.status_code == 200 and "Vente annulée après la clôture." not in normal.text

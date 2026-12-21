"""The top of the home pages (phase I, the « Iris » screen) and the slim rail around every page:
the rail's names and current page, the hero, the composer that posts to the chat, the quick
actions per role, and « Discussions récentes » (the person's own questions only). Synthetic."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app import permissions
from app.chat import store
from app.chat.router import parse_message
from app.models import User
from app.tenancy import rebind_tenant
from tests.page_support import Env
from tests.test_sale_pages import accountant
from tests.web_support import WebDb, csrf_for, owner_session

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app" / "web" / "static" / "app.css").read_text(encoding="utf-8")
PNR = (ROOT / "tests" / "fixtures" / "pnr" / "three_adults_rm.txt").read_text("utf-8")


@pytest.fixture
def env(web_db: WebDb) -> Env:
    return Env(web_db)


def squash(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def sidebar(html: str) -> str:
    return html.split('<div class="sidebar">')[1].split('<div class="content-col">')[0]


def hero(html: str) -> str:
    return html.split('<section class="hero"')[1].split('<h2 class="home-below-title">')[0]


def say(c: TestClient, text: str) -> Any:
    data = {"text": text, "csrf_token": csrf_for(c, "/chat")}
    return c.post("/chat", data=data, follow_redirects=False)


# --- the rail -----------------------------------------------------------------------------------


def test_every_rail_link_keeps_its_words_as_its_name_and_a_title(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        side = sidebar(c.get("/").text)
    links = re.findall(r'<a class="nav-link" href="([^"]+)"[^>]*>(.*?)</a>', side, re.S)
    assert len(links) >= 12
    for href, inner in links:
        text = re.search(r'<span class="nav-text">([^<]+)</span>', inner)
        assert text and text.group(1).strip(), href  # in the DOM, so the link's name
        title = re.search(r'<span class="nav-label" title="([^"]+)">', inner)
        assert title and title.group(1) == text.group(1), href
    # the words are clipped while collapsed, never display:none
    assert re.search(
        r"\.rail :is\(\.nav-text, \.brand-text\)\s*\{[^}]*clip-path: inset\(50%\)", CSS
    )
    assert not re.search(r"\.nav-text[^{]*\{[^}]*display:\s*none", CSS)
    assert re.search(
        r"\.rail:is\(:hover, :focus-within\)\s*\{[^}]*inline-size: var\(--sidebar\)", CSS
    )


def test_the_rail_marks_the_current_page_and_groups_its_links(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        home, days = c.get("/").text, c.get("/days").text
    assert re.search(r'<a class="nav-link" href="/" aria-current="page">', sidebar(home))
    assert re.search(r'<a class="nav-link" href="/days" aria-current="page">', sidebar(days))
    assert sidebar(days).count('aria-current="page"') == 1
    assert sidebar(home).count('<div class="nav-group">') == 3  # daily work, reports, settings
    assert 'class="brand-name">Agence A<' in sidebar(home)  # the agency, shown when widened


def test_staff_get_two_groups_and_no_empty_one(env: Env) -> None:
    env.load()
    with env.staff_a() as c:
        side = sidebar(c.get("/").text)
    assert side.count('<div class="nav-group">') == 2
    assert not re.search(r'<div class="nav-group">\s*</div>', side)


def test_the_rail_widens_over_the_page_and_holds_still_under_reduced_motion() -> None:
    assert re.search(r"\.rail\s*\{[^}]*position: absolute", CSS)
    assert re.search(r"\.sidebar\s*\{[^}]*inline-size: var\(--rail\)", CSS)
    reduced = CSS.split("@media (prefers-reduced-motion: reduce)")[1].split("}\n}")[0]
    assert re.search(r"\.rail\s*\{\s*transition: none", reduced)


def test_the_top_bar_has_the_person_and_the_sign_out_post(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        html = c.get("/").text
    tools = html.split('class="topbar-tools"')[1].split("</header>")[0]
    assert 'class="user-block"' in tools and 'class="avatar" aria-hidden="true"' in tools
    form = re.search(
        r'<form class="inline-form" method="post" action="/logout">(.*?)</form>', tools, re.S
    )
    assert form and 'name="csrf_token"' in form.group(1)


# --- the hero -----------------------------------------------------------------------------------


def test_the_hero_greets_by_name_and_asks_the_question(env: Env) -> None:
    env.load()
    env.link(env.seeded.staff_a, "0009ER")
    with env.manager_a() as m, env.staff_a() as s:
        manager, staff = hero(m.get("/").text), hero(s.get("/").text)
    assert '<span class="orb orb-hero" aria-hidden="true"></span>' in manager
    assert '<h2 class="hero-title" id="hero-title">Que voulez-vous faire ?</h2>' in manager
    assert re.search(r'<p class="hero-greeting">Bonjour, [^<]+</p>', manager)
    # staff: the page's h1 already says « Bonjour, Staff A », the hero line is not read twice
    assert '<p class="hero-greeting" aria-hidden="true">Bonjour, Staff A</p>' in staff
    assert re.search(r"\.hero-title\s*\{[^}]*text-transform: uppercase", CSS)


def test_the_greeting_without_a_name_is_just_bonjour(env: Env) -> None:
    env.load()
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        s.execute(update(User).where(User.id == env.seeded.manager_a).values(display_name=None))
        s.commit()
    with env.manager_a() as c:
        assert '<p class="hero-greeting">Bonjour</p>' in c.get("/").text


# --- the composer -------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["manager", "staff"])
def test_the_composer_posts_to_the_chat_with_the_token(env: Env, who: str) -> None:
    env.load()
    with env.manager_a() if who == "manager" else env.staff_a() as c:
        html = c.get("/").text
    form = re.search(
        r'<form class="composer-form" id="home-composer" method="post" action="/chat">(.*?)</form>',
        html,
        re.S,
    )
    assert form, who
    assert re.search(r'name="csrf_token" value="[^"]+"', form.group(1))
    assert 'name="text"' in form.group(1) and 'maxlength="16384"' in form.group(1)
    assert "hx-post" not in form.group(0)  # a plain post: the chat answers it and opens /chat
    assert '<button class="composer-send" type="submit" form="home-composer"' in html
    assert 'class="chat-entry"' in html
    for fake in ("Voice", "Deep Think", 'type="file"'):
        assert fake not in hero(html), fake


def test_a_message_sent_from_the_home_lands_answered_on_the_chat(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        token = re.search(
            r'id="home-composer"[^>]*>\s*<input type="hidden" name="csrf_token" value="([^"]+)"',
            c.get("/").text,
        )
        assert token
        r = c.post(
            "/chat", data={"text": "aide", "csrf_token": token.group(1)}, follow_redirects=False
        )
        assert r.status_code == 303 and r.headers["location"] == "/chat#chat-form"
        chat = c.get("/chat").text
    assert "Voici ce que je sais faire" in chat


def test_the_example_prompts_are_ones_the_chat_answers_by_its_rules(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        html = c.get("/").text
    chips = re.findall(
        r'<button class="hint-chip" type="submit" name="text" value="([^"]+)">', html
    )
    assert 2 <= len(chips) <= 3
    for chip in chips:
        assert parse_message(chip.replace("&#39;", "'"), date(2026, 10, 1)).tool is not None, chip
    forms = re.findall(
        r'<form class="hint-form" method="post" action="/chat">(.*?)</form>', html, re.S
    )
    assert len(forms) == len(chips) and all('name="csrf_token"' in f for f in forms)


def test_the_example_prompts_suit_the_role(env: Env) -> None:
    """An agent's own question (« mes billets d'aujourd'hui ») is not offered to the manager or
    the accountant: they get the questions of their work, all from the chat's registry."""
    env.load()
    env.link(env.seeded.staff_a, "0009ER")
    clients = {"manager": env.manager_a(), "accountant": accountant(env), "staff": env.staff_a()}
    for who, c in clients.items():
        with c:
            html = c.get("/").text
        chips = [
            chip.replace("&#39;", "'")
            for chip in re.findall(
                r'<button class="hint-chip" type="submit" name="text" value="([^"]+)">', html
            )
        ]
        for chip in chips:
            assert parse_message(chip, date(2026, 10, 1)).tool is not None, (who, chip)
        if who == "staff":
            assert chips[0] == "mes billets d'aujourd'hui", chips
        else:
            assert chips == ["qu'est-ce qui bloque ?", "factures impayées", "aide"], (who, chips)


def test_who_cannot_chat_gets_the_hero_without_the_composer(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.load()
    monkeypatch.setattr(permissions, "can_use_chat", lambda user: False)
    with env.manager_a() as c:
        html = c.get("/").text
    assert '<h2 class="hero-title" id="hero-title">' in html
    assert 'id="home-composer"' not in html and 'class="hint-chip"' not in html
    assert 'class="chat-entry"' not in html and 'class="recent"' not in html


# --- quick actions ------------------------------------------------------------------------------


def quick_links(html: str) -> list[str]:
    nav = html.split('<nav class="quick-actions"')[1].split("</nav>")[0]
    return re.findall(r'<a class="card-link quick-card" href="([^"]+)">', nav)


def test_quick_actions_per_role_link_only_to_pages_the_role_opens(env: Env) -> None:
    env.load()
    env.link(env.seeded.staff_a, "0009ER")
    clients = {"manager": env.manager_a(), "staff": env.staff_a(), "accountant": accountant(env)}
    expected = {
        "manager": ["/sales-report", "/flags", "/days"],
        "staff": ["/sales/new", "/flags", "/days"],
        "accountant": ["/flags/validate", "/flags", "/days"],
    }
    for who, c in clients.items():
        with c:
            html = c.get("/").text
            links = quick_links(html)
            assert links == expected[who], who
            side = sidebar(html)
            for href in links:
                assert f'href="{href}"' in side, (who, href)  # already in their menu
                assert c.get(href).status_code == 200, (who, href)


def test_a_quick_card_is_an_icon_a_title_a_hairline_and_a_caption(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        nav = c.get("/").text.split('<nav class="quick-actions"')[1].split("</nav>")[0]
    assert nav.count('class="qa-icon') == 3 and nav.count('class="qa-caption"') == 3
    assert re.search(r"\.qa-head\s*\{[^}]*border-block-end: 1px solid", CSS)
    assert re.search(r"\.quick-card::after\s*\{[^}]*rotate\(var\(--chevron-forward\)\)", CSS)


# --- recent conversations -----------------------------------------------------------------------


def test_recent_conversations_are_the_persons_own_questions_escaped(env: Env) -> None:
    env.load()
    mine, colleague, other_agency = env.manager_a(), env.staff_a(), env.manager_b()
    assert say(mine, "aide").status_code == 303
    assert say(mine, "<b>gras</b> qu'est-ce qui bloque ?").status_code == 303
    assert say(colleague, "question du collègue").status_code == 303
    assert say(other_agency, "question d'une autre agence").status_code == 303
    html = mine.get("/").text
    block = html.split('<section class="recent"')[1].split("</section>")[0]
    texts = re.findall(r'<span class="recent-text">([^<]*)</span>', block)
    assert texts == ["&lt;b&gt;gras&lt;/b&gt; qu&#39;est-ce qui bloque ?", "aide"]  # newest first
    assert "<b>gras</b>" not in html
    assert "collègue" not in html and "autre agence" not in html
    assert 'href="/chat">Voir plus</a>' in block
    assert re.search(
        r'<time class="recent-time" datetime="[^"]+">Aujourd(&#39;|\')hui, \d\d:\d\d</time>', block
    )
    # the colleague sees only their own
    colleague_html = colleague.get("/").text
    assert "question du collègue" in colleague_html and "gras" not in colleague_html
    for c in (mine, colleague, other_agency):
        c.close()


def test_no_question_today_means_no_recent_block(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        html = c.get("/").text
    assert 'class="recent"' not in html and "Discussions récentes" not in html


def test_a_pasted_screen_is_not_listed(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        assert say(c, PNR).status_code == 200  # the hand-off page; the chat keeps the placeholder
        html = c.get("/").text
    assert store.PASTE_PLACEHOLDER not in html and 'class="recent"' not in html

"""The visual system as a contract: the CSP is untouched, nothing is styled inline, the stylesheet
is mirror-safe and responsive without JavaScript, and every page uses the shell or the bare card."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.web.security import CSP
from app.web.templating import TEMPLATES_DIR, render
from tests.page_support import Env
from tests.web_support import PASSWORD_S, WebDb, add_user, login

WEB_DIR = Path(__file__).resolve().parent.parent / "app" / "web"
STATIC = WEB_DIR / "static"
CSS = (STATIC / "app.css").read_text(encoding="utf-8")

EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


@pytest.fixture
def env(web_db: WebDb) -> Env:
    return Env(web_db)


def no_inline_style(html: str) -> None:
    assert not re.search(r"\sstyle\s*=", html, re.I)
    assert not re.search(r"<style", html, re.I)
    assert not re.findall(r"<script(?![^>]*\bsrc=)", html)
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)


# --- the CSP and the headers ---------------------------------------------------------------------


def test_the_csp_is_exactly_the_strict_one() -> None:
    assert CSP == EXPECTED_CSP


def test_pages_keep_the_security_headers(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        for path in ("/", "/uploads", "/uploads/new", "/staff", "/password/change"):
            response = c.get(path)
            assert response.status_code == 200, path
            assert response.headers["content-security-policy"] == EXPECTED_CSP, path
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["cache-control"] == "no-store", path
            no_inline_style(response.text)


FONT = "/static/fonts/geist-latin-400-normal.woff2"
IMMUTABLE = "public, max-age=31536000, immutable"


def test_the_changeable_assets_are_cached_by_validation_only(client: TestClient) -> None:
    """A deploy that changes one of these must reach the user at once: ``no-cache`` plus an ETag."""
    for path in (
        "/static/app.css",
        "/static/htmx.min.js",
        "/static/register-sw.js",
        "/static/manifest.webmanifest",
        "/sw.js",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-cache", path
        assert response.headers["content-security-policy"] == EXPECTED_CSP, path


def test_a_font_is_cached_for_a_year_and_revalidates_with_its_etag(client: TestClient) -> None:
    """A font never changes in place (a new font gets a new file name, which the hash test in
    test_pwa_assets pins), so the browser may keep it for a year without asking."""
    first = client.get(FONT)
    assert first.status_code == 200
    assert first.headers["content-type"] == "font/woff2"
    assert first.headers["cache-control"] == IMMUTABLE
    assert first.headers["content-security-policy"] == EXPECTED_CSP
    assert first.headers["x-content-type-options"] == "nosniff"
    etag = first.headers["etag"]
    assert etag and first.content[:4] == b"wOF2"
    again = client.get(FONT, headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == etag
    assert again.headers["cache-control"] == IMMUTABLE
    other = client.get(FONT, headers={"If-None-Match": '"something-else"'})
    assert other.status_code == 200


def test_every_shipped_woff2_is_immutable_and_only_fonts_are(client: TestClient) -> None:
    fonts = sorted((STATIC / "fonts").glob("*.woff2"))
    assert len(fonts) == 8  # Geist 3, Geist Mono 2, Inter Tight 3 (phase I)
    for font in fonts:
        assert client.get(f"/static/fonts/{font.name}").headers["cache-control"] == IMMUTABLE
    licence = client.get("/static/fonts/OFL-geist.txt")  # text that may be edited in place
    assert licence.status_code == 200 and licence.headers["cache-control"] == "no-cache"
    assert client.get("/static/icon-192.png").headers["cache-control"] == "no-cache"


def test_vendored_md_says_fonts_are_immutable_and_how_to_change_one() -> None:
    text = (WEB_DIR / "VENDORED.md").read_text(encoding="utf-8")
    assert "immutable" in text and "new file name" in text


# --- templates and rendered pages ---------------------------------------------------------------


def test_no_template_styles_anything_inline() -> None:
    for path in TEMPLATES_DIR.rglob("*.html"):
        src = path.read_text(encoding="utf-8")
        assert not re.search(r"\sstyle\s*=", src, re.I), path
        assert not re.search(r"<style", src, re.I), path
        assert "fonts.googleapis" not in src and "fonts.gstatic" not in src, path
        assert not re.search(r"https?://", src.replace("http://www.w3.org", "")), path


@pytest.mark.parametrize(
    "template",
    [
        "auth/login.html",
        "offline.html",
        "errors/400.html",
        "errors/401.html",
        "errors/403.html",
        "errors/404.html",
        "errors/405.html",
        "errors/413.html",
        "errors/429.html",
        "errors/500.html",
        "errors/503.html",
    ],
)
def test_signed_out_pages_are_one_centered_card_with_the_mark(template: str) -> None:
    html = render(template, ref="ABCD1234", status=500, csrf_token=None, form_token="t")  # noqa: S106
    no_inline_style(html)
    assert '<main class="bare" id="main">' in html
    assert 'class="brand-mark"' in html
    assert html.count("<h1") == 1
    assert "sidebar" not in html and 'class="tabbar"' not in html
    assert '<link rel="stylesheet" href="/static/app.css">' in html


def test_error_pages_still_show_the_reference_and_a_way_out() -> None:
    html = render("errors/404.html", ref="ABCD1234")
    assert "Référence : <code>ABCD1234</code>" in html
    assert 'href="/"' in html


def test_the_offline_page_is_restyled_and_french() -> None:
    html = render("offline.html")
    assert '<h1 class="bare-title">Vous êtes hors ligne</h1>' in html
    assert re.search(r"Cette page n(&#39;|')est pas disponible sans connexion", html)


def test_the_document_language_and_direction_follow_the_language() -> None:
    assert '<html lang="fr" dir="ltr">' in render("offline.html")
    assert '<html lang="ar" dir="rtl">' in render("offline.html", lang="ar")
    assert '<html lang="ar" dir="rtl">' in render("auth/login.html", lang="ar-MR", form_token="x")  # noqa: S106


def test_the_login_page_form_is_unchanged_in_behaviour() -> None:
    html = render(
        "auth/login.html",
        form_token="tok",  # noqa: S106
        error="Identifiants incorrects.",
    )
    assert 'action="/login"' in html and 'method="post"' in html
    assert 'name="csrf_token" value="tok"' in html
    assert 'name="phone"' in html and 'name="password"' in html
    assert 'role="alert"' in html and "Identifiants incorrects." in html


# --- signed-in pages ----------------------------------------------------------------------------


def test_upload_pages_use_the_shell_and_the_cards(env: Env) -> None:
    env.load()
    with env.staff_a() as c:
        form = c.get("/uploads/new").text
        listing = c.get("/uploads").text
    assert (
        '<div class="sidebar">' in form and '<h1 class="page-title">Envoyer un rapport</h1>' in form
    )
    assert 'enctype="multipart/form-data"' in form and 'type="file"' in form
    assert 'name="csrf_token"' in form
    assert '<h1 class="page-title">Rapports récents</h1>' in listing
    assert 'class="table-wrap"' in listing or "Aucun rapport envoyé" in listing
    for html in (form, listing):
        no_inline_style(html)


def test_staff_pages_use_the_shell(env: Env) -> None:
    with env.manager_a() as c:
        listing = c.get("/staff").text
        detail = c.get(f"/staff/{env.seeded.staff_a}").text
    assert '<h1 class="page-title">Équipe</h1>' in listing
    assert 'class="table-wrap"' in listing and 'class="pill pill-green"' in listing
    assert (
        'aria-current="page"'
        in listing.split('<div class="sidebar">')[1].split('<div class="content-col">')[0]
    )
    assert "Codes agent Amadeus" in detail and 'class="btn btn-danger"' in detail
    for html in (listing, detail):
        no_inline_style(html)
        assert html.count("<h1") == 1


def test_the_temporary_password_page_keeps_its_markup_and_is_not_cached(env: Env) -> None:
    from tests.web_support import csrf_for

    with env.manager_a() as c:
        token = csrf_for(c, "/staff")
        response = c.post(
            "/staff",
            data={
                "csrf_token": token,
                "display_name": "New Person",
                "phone": "+22212349999",
                "role": "staff",
            },
        )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert re.search(r'<p class="secret"><code>[A-Za-z0-9]+</code></p>', response.text)
    no_inline_style(response.text)


def test_the_profile_page_shows_the_account_and_the_password_form(env: Env) -> None:
    with env.staff_a() as c:
        response = c.get("/password/change")
    html = response.text
    assert response.status_code == 200
    assert '<div class="sidebar">' in html
    assert "Staff A" in html and "+22212345603" in html
    assert 'action="/password/change"' in html and 'action="/logout"' in html
    assert 'aria-current="page"' in html.split('<nav class="tabbar"')[1]


def test_a_forced_password_change_is_a_bare_card_without_navigation(env: Env) -> None:
    phone = "+22212345631"
    add_user(env.db.owner_url, env.seeded.agency_a, phone, must_change=True)
    c = env.factory()
    assert login(c, phone, PASSWORD_S).status_code == 303
    html = c.get("/password/change").text
    assert '<main class="bare" id="main">' in html
    assert "sidebar" not in html and 'class="tabbar"' not in html
    assert "Vous devez choisir un nouveau mot de passe" in html
    assert 'action="/logout"' in html
    no_inline_style(html)


def test_error_pages_are_bare_even_for_signed_in_users(env: Env) -> None:
    with env.staff_a() as c:
        missing = c.get("/uploads/999999")
        denied = c.get("/staff")
    assert missing.status_code == 404 and denied.status_code == 403
    for response in (missing, denied):
        assert '<main class="bare" id="main">' in response.text
        assert "Référence" in response.text


# --- the stylesheet -----------------------------------------------------------------------------


DARK_TOKENS = {
    "--bg": "#0e0e0e",
    "--surface": "#161616",
    "--raised": "#1c1c1f",
    "--field": "#111113",
    "--border": "#2c2c30",
    "--text": "#ededf0",
    "--text-2": "#c2c2cb",
    "--text-3": "#9d9da9",
    "--accent": "#8f9bff",
    "--accent-1": "#2c66f5",
    "--accent-2": "#5a4cf5",
    "--accent-soft": "#1f2346",
    "--amber": "#f0b357",
    "--amber-soft": "#2b2112",
    "--green": "#5fd394",
    "--green-soft": "#11291c",
    "--red": "#ff8f8f",
    "--red-soft": "#321717",
    "--radius": "14px",
    "--tap": "2.75rem",
}


def root_block() -> str:
    match = re.search(r":root\s*\{([^}]*)\}", CSS)
    assert match
    return match.group(1)


def test_the_stylesheet_defines_the_design_tokens() -> None:
    """Phase I: the dark « Iris » look. The values live in the first ``:root`` block."""
    root = root_block()
    for token, value in DARK_TOKENS.items():
        assert re.search(rf"{re.escape(token)}:\s*{re.escape(value)}", root), token
    assert re.search(r"color-scheme:\s*dark", root)
    assert "--gradient: linear-gradient(135deg, var(--accent-1), var(--accent-2))" in root
    assert '"Inter Tight"' in CSS and '"Geist"' in CSS and '"Geist Mono"' in CSS
    assert re.search(r'--font:\s*"Inter Tight", "Geist",', root)  # one line to change the face
    assert re.search(r'--mono:\s*"Geist Mono",', root)
    assert "font-variant-numeric: tabular-nums" in CSS


def test_the_stylesheet_uses_logical_properties_only() -> None:
    rules = re.sub(r"@media[^{]*", "", CSS)  # media conditions may say max-width
    physical = re.findall(
        r"(?:margin|padding|border)-(?:left|right|top|bottom)"
        r"|(?<![\w-])(?:left|right|top|bottom)\s*:"
        r"|text-align:\s*(?:left|right)"
        r"|float:\s*(?:left|right)"
        r"|(?<![\w-])(?:min-|max-)?(?:width|height)\s*:",
        rules,
    )
    assert physical == []


def test_the_layout_is_responsive_without_javascript() -> None:
    assert re.search(r"@media \(max-width: 767\.98px\)", CSS)
    mobile = CSS.split("@media (max-width: 767.98px)")[1]
    assert re.search(r"\.sidebar\s*\{\s*display:\s*none", mobile)
    assert re.search(r"\.tabbar\s*\{\s*display:\s*flex", mobile)
    assert re.search(r"\.tabbar\s*\{\s*display:\s*none", CSS.split("@media")[0])
    assert re.search(r"\.table-wrap\s*\{[^}]*overflow-x:\s*auto", CSS)
    assert re.search(r"\.kpis\s*\{[^}]*auto-fit", CSS)
    assert "<script" not in render("offline.html").replace("<script src=", "")


def test_touch_targets_are_at_least_44px() -> None:
    assert "--tap: 2.75rem" in CSS  # 44px
    for selector in (".btn", ".nav-link", ".agent-link", ".card-link", ".tab", ".search"):
        block = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", CSS)
        assert block, selector
        assert "var(--tap)" in block.group(1) or "3rem" in block.group(1), selector


def test_the_stylesheet_has_no_remote_resources_and_no_important() -> None:
    assert not re.search(r"https?://|@import|!important", CSS)
    assert 'url("/static/fonts/' in CSS


def test_the_home_page_is_reachable_from_every_nav_link(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        side = (
            c.get("/").text.split('<div class="sidebar">')[1].split('<div class="content-col">')[0]
        )
        hrefs = set(re.findall(r'href="(/[^"#?]*)', side))
        for href in sorted(hrefs):
            assert c.get(href).status_code == 200, href
    assert {"/", "/uploads", "/staff", "/password/change"} <= hrefs


def test_the_manifest_and_the_meta_tag_share_the_page_colour(client: TestClient) -> None:
    """Phase I: the browser's bar is the dark page itself (it was the accent on the light theme)."""
    manifest = client.get("/static/manifest.webmanifest").json()
    meta = re.search(r'<meta name="theme-color" content="([^"]+)">', render("offline.html"))
    assert meta
    assert manifest["theme_color"] == meta.group(1) == DARK_TOKENS["--bg"]
    assert manifest["background_color"] == DARK_TOKENS["--bg"]


# --- phase I: contrast of the dark theme, computed from the tokens -------------------------------


def luminance(colour: str) -> float:
    channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(foreground: str, background: str) -> float:
    lighter, darker = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def tokens_of(block: str) -> dict[str, str]:
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\b", block))


DARK = tokens_of(root_block())
SURFACES = ("bg", "surface", "raised", "subtle", "hover", "field", "border-soft")


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("name", ["text", "text-2", "text-3", "text-4", "accent"])
def test_dark_text_reaches_4_5_to_1_on_every_dark_surface(name: str, surface: str) -> None:
    assert contrast(DARK[f"--{name}"], DARK[f"--{surface}"]) >= 4.5, (name, surface)


def test_the_main_text_on_the_page_is_well_above_aa() -> None:
    assert contrast(DARK["--text"], DARK["--bg"]) >= 7.0
    assert contrast(DARK["--text"], DARK["--surface"]) >= 7.0


@pytest.mark.parametrize("status", ["amber", "green", "red", "accent"])
def test_status_colours_reach_4_5_to_1_on_their_tint_and_on_the_surfaces(status: str) -> None:
    assert contrast(DARK[f"--{status}"], DARK[f"--{status}-soft"]) >= 4.5, status
    for surface in SURFACES:
        assert contrast(DARK[f"--{status}"], DARK[f"--{surface}"]) >= 4.5, (status, surface)


@pytest.mark.parametrize("stop", ["--accent-1", "--accent-2"])
def test_white_text_on_the_gradient_reaches_4_5_to_1_on_both_stops(stop: str) -> None:
    assert DARK["--accent-ink"] == "#ffffff"
    assert contrast(DARK["--accent-ink"], DARK[stop]) >= 4.5, stop


@pytest.mark.parametrize("surface", ["surface", "subtle", "field", "bg", "raised"])
def test_dark_control_edges_reach_3_to_1(surface: str) -> None:
    assert contrast(DARK["--border-input"], DARK[f"--{surface}"]) >= 3.0, surface
    assert contrast(DARK["--red-edge"], DARK["--surface"]) >= 3.0  # the danger button


def test_the_chat_composer_gradient_hairline_reaches_3_to_1() -> None:
    for stop in ("--accent-1", "--accent-2"):
        assert contrast(DARK[stop], DARK["--field"]) >= 3.0, stop
        assert contrast(DARK[stop], DARK["--surface"]) >= 3.0, stop
    rule = re.search(r"\.chat-form textarea:not\(:focus-visible\)\s*\{([^}]*)\}", CSS)
    assert rule and "var(--gradient) border-box" in rule.group(1)


def test_the_focus_ring_is_the_readable_accent() -> None:
    assert re.search(r":focus-visible\s*\{\s*outline:\s*2px solid var\(--accent\)", CSS)
    assert contrast(DARK["--accent"], DARK["--bg"]) >= 3.0


# --- phase I: paper stays white -----------------------------------------------------------------

PRINT_TEMPLATES = (
    "client_invoices/print.html",
    "client_reports/reminder_print.html",
    "client_reports/situation_print.html",
    "client_reports/unpaid_print.html",
)


def doc_body_block() -> str:
    match = re.search(r"\n\.doc-body\s*\{([^}]*)\}", CSS)
    assert match
    return match.group(1)


def print_root_block() -> str:
    media = CSS.split("@media print {")[1]
    match = re.search(r":root\s*\{([^}]*)\}", media)
    assert match
    return match.group(1)


@pytest.mark.parametrize("block", [doc_body_block, print_root_block], ids=["screen", "paper"])
def test_printed_documents_take_back_the_light_tokens(block: Callable[[], str]) -> None:
    text = block()
    assert re.search(r"color-scheme:\s*light", text)
    light = tokens_of(text)
    for name in ("--bg", "--surface", "--raised", "--field"):
        assert light[name] == "#ffffff", name
    assert light["--text"] == "#17171c" and light["--border"] == "#ececef"  # as before phase I
    for name in ("--text", "--text-2", "--text-3", "--text-4"):
        assert contrast(light[name], "#ffffff") >= 4.5, name
    for status in ("amber", "green", "red", "accent"):  # the pills of the reminder tables
        assert contrast(light[f"--{status}"], light[f"--{status}-soft"]) >= 4.5, status
    # every dark token a document uses is taken back
    used = set(re.findall(r"var\((--[\w-]+)\)", CSS.split("/* --- Printable documents")[1]))
    used |= {"--amber", "--amber-soft", "--red", "--red-soft", "--text-3"}  # pills, .muted
    assert used - {"--mono", "--font", "--radius", "--radius-md", "--radius-sm", "--tap"} <= set(
        light
    ) | {"--shadow"}


def test_the_paper_page_itself_is_light() -> None:
    assert re.search(r"html:has\(> \.doc-body\)\s*\{[^}]*color-scheme:\s*light", CSS)
    assert re.search(r"\.doc-body\s*\{[^}]*background:\s*var\(--surface\)", CSS)


@pytest.mark.parametrize("template", PRINT_TEMPLATES)
def test_each_print_template_is_a_doc_body_without_the_dark_decoration(template: str) -> None:
    source = (TEMPLATES_DIR / template).read_text(encoding="utf-8")
    assert '<body class="doc-body">' in source
    assert 'class="orb"' not in source and '{% extends "base.html" %}' not in source
    assert '<link rel="stylesheet" href="/static/app.css">' in source


# --- phase I: the product's name, the shell and the decoration -----------------------------------


def test_the_product_is_called_lyam_through_one_constant(client: TestClient) -> None:
    from app.branding import PRODUCT_NAME
    from app.web.templating import ENV

    assert PRODUCT_NAME == "LYAM"
    page = ENV.from_string('{% extends "base.html" %}').render(lang="fr", dir="ltr")
    assert f"<title>{PRODUCT_NAME}</title>" in page
    card = render("auth/login.html", form_token="t")  # noqa: S106
    assert f'<span class="brand-name">{PRODUCT_NAME}</span>' in card
    assert f'<span class="brand-mark" aria-hidden="true">{PRODUCT_NAME[0]}</span>' in card
    manifest = client.get("/static/manifest.webmanifest").json()
    assert manifest["name"] == manifest["short_name"] == PRODUCT_NAME
    assert f'const CACHE = "{PRODUCT_NAME.lower()}-static-v' in (WEB_DIR / "sw.js").read_text(
        encoding="utf-8"
    )
    for path in [*TEMPLATES_DIR.rglob("*.html"), STATIC / "manifest.webmanifest"]:
        assert "Bruge Accountant" not in path.read_text(encoding="utf-8"), path


def test_the_signed_out_card_has_the_decorative_orb() -> None:
    html = render("offline.html")
    assert '<span class="orb" aria-hidden="true"></span>' in html
    assert re.search(r"\.orb::before\s*\{[^}]*conic-gradient", CSS)
    assert re.search(r"\.orb::after\s*\{[^}]*radial-gradient", CSS)
    reduced = CSS.split("@media (prefers-reduced-motion: reduce)")[1].split("}\n}")[0]
    assert re.search(r"\.orb::before\s*\{\s*animation:\s*none", reduced)


def test_the_top_bar_has_breadcrumbs_with_the_product_the_agency_and_the_page(env: Env) -> None:
    env.load()
    with env.manager_a() as c:
        html = c.get("/uploads").text
    top = html.split('<header class="topbar">')[1].split("</header>")[0]
    crumbs = re.search(
        r'<nav class="crumbs" aria-label="Fil d(?:&#39;|\')Ariane">(.*?)</nav>', top, re.S
    )
    assert crumbs
    items = [
        re.sub(r"<[^>]+>", "", li).strip() for li in re.findall(r"<li>(.*?)</li>", crumbs.group(1))
    ]
    assert items == ["LYAM", "Agence A", "Rapports récents"]
    assert '<h1 class="page-title">Rapports récents</h1>' in top
    assert re.search(r"\.crumbs li \+ li::before\s*\{[^}]*rotate\(var\(--chevron-forward\)\)", CSS)


def test_the_home_pages_have_quick_action_cards(env: Env) -> None:
    env.load()
    with env.manager_a() as m, env.staff_a() as s:
        pages = {"manager": m.get("/").text, "staff": s.get("/").text}
    for who, html in pages.items():
        quick = html.split('<nav class="quick-actions"')[1].split("</nav>")[0]
        assert 'class="card-link quick-card" href="/days"' in quick, who
        no_inline_style(html)
    assert re.search(r"\.quick-card\s*\{[^}]*min-block-size:\s*3\.5rem", CSS)


def test_the_active_nav_item_has_the_gradient_tick_on_the_start_side() -> None:
    rule = re.search(r'\.nav-link\[aria-current="page"\]::before\s*\{([^}]*)\}', CSS)
    assert rule and "inset-inline-start: 0" in rule.group(1)
    assert "var(--gradient)" in rule.group(1)

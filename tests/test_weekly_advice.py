"""« Conseil de la semaine » (phase H, slice H4): what the AI receives (totals only, by whitelist),
when it is called, the budget, who may, how the answer is kept and shown. Made-up data only; the
AI is always the project's fake client: no real call is ever made."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import weekly_advice as wa
from app.ai.chat_client import MAX_OUTPUT_TOKENS, AnthropicChatClient, ChatRequest
from app.ai.client import AiUnavailable
from app.ai.fake import FakeChatClient, fake_response, fake_text
from app.airlines import AIRLINES
from app.auth import ratelimit
from app.models import AgencyAiSettings, AiUsage, WeeklyAdvice
from app.sales_report import Figures
from app.tenancy import rebind_tenant
from tests.page_support import Env
from tests.test_sale_pages import SIGN, SIGN2, accountant, enter, make_partner, post, tk
from tests.web_support import WebDb, add_user, owner_session

URL = "/weekly-advice"
WEEK = (date(2026, 10, 5), date(2026, 10, 11))  # the last complete week before Sunday 18 October
IN_WEEK, IN_WEEK2, WEEK_BEFORE = "2026-10-07", "2026-10-10", "2026-10-01"
PARTNER = "Zephyrine Voyages Partenaire"
CLIENT = "Bartholomea Quenchworth"
PAX = "XYLOPHANE/OCTAVIENNE"
RLOC = "QZX9KW"
AGENT = "Ophelianne Qorvath"
DOCS = ("3940077771", "3940077772", "3940077773")
DISTINCT = (PARTNER, CLIENT, PAX, "XYLOPHANE", "OCTAVIENNE", RLOC, AGENT, "Qorvath", *DOCS)
SAFE_ANSWER = "Semaine provisoire.\nLes ventes directes portent la semaine."


@pytest.fixture
def env(web_db: WebDb) -> Env:
    e = Env(web_db)
    e.link(e.seeded.staff_a, SIGN)
    agent = add_user(e.db.owner_url, e.seeded.agency_a, "+22236000777", display_name=AGENT)
    e.link(agent, SIGN2)
    return e


def with_ai(env: Env, replies: Any) -> FakeChatClient:
    fake = FakeChatClient(replies)
    env.factory.app.state.chat_client = fake  # type: ignore[attr-defined]
    return fake


def seed_week(env: Env) -> TestClient:
    """A direct sale and a partner sale in the last complete week, a direct sale the week before,
    all with distinctive names, ticket numbers and PNR."""
    c = env.manager_a()
    pid = make_partner(env, PARTNER, "500")
    ticket = {"pax_name": PAX, "rloc": RLOC}
    enter(c, tk(DOCS[0], "20000", **ticket), staff_sign=SIGN2, day=IN_WEEK, clt=CLIENT)
    enter(
        c,
        tk(DOCS[1], "10000", airline="147", **ticket),
        staff_sign=SIGN,
        day=IN_WEEK2,
        ag=str(pid),
        clt=CLIENT,
    )
    enter(c, tk(DOCS[2], "9000", **ticket), staff_sign=SIGN2, day=WEEK_BEFORE, clt=CLIENT)
    return c


def ask(c: TestClient, **fields: str) -> Any:
    return post(c, URL, dict(fields), via=URL)


def stored(env: Env, agency_id: int | None = None) -> list[WeeklyAdvice]:
    agency = agency_id or env.seeded.agency_a
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, agency)
        found = list(
            s.scalars(
                select(WeeklyAdvice)
                .where(WeeklyAdvice.agency_id == agency)
                .order_by(WeeklyAdvice.attempt)
            )
        )
        s.expunge_all()
        return found


def usage(env: Env) -> list[AiUsage]:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        found = list(s.scalars(select(AiUsage).order_by(AiUsage.id)))
        s.expunge_all()
        return found


def ai_settings(env: Env, **fields: Any) -> None:
    with owner_session(env.db.owner_url) as s:
        rebind_tenant(s, env.seeded.agency_a)
        values = {"enabled": True, "monthly_budget_micro_usd": 5_000_000, **fields}
        s.add(AgencyAiSettings(agency_id=env.seeded.agency_a, **values))
        s.commit()


def sent_payload(request: ChatRequest) -> dict[str, Any]:
    (message,) = request.messages
    text = message["content"][0]["text"]
    found = re.search(r"\{.*\}", text, re.S)
    assert found
    payload: dict[str, Any] = json.loads(found.group())
    return payload


# --- what the model receives -------------------------------------------------------------------

KEYS = {
    "semaine", "semaine_precedente", "evolution", "debut", "fin", "provisoire",
    "jours_non_clotures", "ventes_a_corriger", "totaux", "par_jour", "par_compagnie",
    "ventes_directes", "partenaires", "origine_inconnue", "jour", "date", "compagnie",
    "nom_compagnie",
    "ventes", "billets", "chiffre_affaires", "cout", "commission", "profit", "marge_pourcent",
    "remboursements", "montant_rembourse", "chiffre_affaires_pourcent", "profit_pourcent",
    "ventes_pourcent", "cout_pourcent",
}  # fmt: skip
ISO = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _walk(value: Any, keys: set[str], strings: list[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(key)
            _walk(item, keys, strings)
    elif isinstance(value, list):
        for item in value:
            _walk(item, keys, strings)
    elif isinstance(value, str):
        strings.append(value)
    else:
        assert value is None or isinstance(value, bool | int | float), value


def test_the_model_receives_totals_only_never_a_name_a_ticket_or_a_pnr(env: Env) -> None:
    c = seed_week(env)
    fake = with_ai(env, [fake_text(SAFE_ANSWER)])
    r = ask(c)
    assert r.status_code == 200, r.text[:500]
    (request,) = fake.requests
    sent = json.dumps(
        {"system": request.system, "tools": request.tools, "messages": request.messages},
        ensure_ascii=False,
    )
    for secret in DISTINCT:
        assert secret not in sent, secret
        assert secret.lower() not in sent.lower(), secret
    assert request.tools == [] and dict(request.tool_choice) == {"type": "none"}
    assert request.max_tokens == MAX_OUTPUT_TOKENS
    assert request.model == env.factory.app.state.settings.ai_chat_model  # type: ignore[attr-defined]
    keys: set[str] = set()
    strings: list[str] = []
    _walk(sent_payload(request), keys, strings)
    assert keys <= KEYS, keys - KEYS
    for value in strings:
        assert (
            ISO.fullmatch(value)
            or value in wa.WEEKDAYS
            or value in wa.FIXED_AIRLINE_LABELS
            or value in AIRLINES  # a code of the application's airline table ...
            or value in AIRLINES.values()  # ... or its name there, never text of the database
        ), value


def test_the_payload_holds_the_week_and_the_week_before(env: Env) -> None:
    c = seed_week(env)
    fake = with_ai(env, [fake_text(SAFE_ANSWER)])
    ask(c)
    payload = sent_payload(fake.requests[0])
    week, before = payload["semaine"], payload["semaine_precedente"]
    assert (week["debut"], week["fin"]) == tuple(d.isoformat() for d in WEEK)
    assert (before["debut"], before["fin"]) == ("2026-09-28", "2026-10-04")
    assert week["totaux"]["ventes"] == 2 and before["totaux"]["ventes"] == 1
    assert week["totaux"]["chiffre_affaires"] == 24000 + 10500
    assert week["totaux"]["cout"] == 30000
    assert week["totaux"]["profit"] == 4500
    assert week["partenaires"]["chiffre_affaires"] == 10500  # partners as one total
    assert week["ventes_directes"]["chiffre_affaires"] == 24000
    assert [d["jour"] for d in week["par_jour"]] == list(wa.WEEKDAYS)
    assert {a["compagnie"]: a["nom_compagnie"] for a in week["par_compagnie"]} == {
        "199": "Tunisair",
        "147": "Royal Air Maroc",
    }
    assert week["provisoire"] is True  # no day of it was closed
    assert payload["evolution"]["ventes_pourcent"] == 100.0


def test_a_payload_is_built_from_named_fields_only() -> None:
    """Whitelist: every field of the payload is a number, a date, a weekday, a fixed label or an
    airline code of ``app.airlines`` with its name there; any other airline key (a code the table
    does not know, a refund without airline, anything unexpected) becomes a fixed label."""
    figures = Figures(sales=1, tickets=1)
    lines = [
        SimpleNamespace(key=key, figures=figures)
        for key in ("147", "MRX", "JD", "", "?", "<b>Nom</b>")
    ]
    found = wa._airlines(lines)  # type: ignore[arg-type]
    assert [(a.compagnie, a.nom) for a in found] == [
        ("147", "Royal Air Maroc"),
        (wa.NOT_GIVEN, None),
        (wa.SEVERAL, None),
    ]
    assert found[1].totaux.ventes == 4
    assert [a.as_dict().get("nom_compagnie") for a in found] == ["Royal Air Maroc", None, None]
    assert "nom_compagnie" not in found[1].as_dict()


# --- the answer -----------------------------------------------------------------------------------


def test_the_advice_is_shown_with_its_label_week_and_time_and_stored_once(env: Env) -> None:
    c = seed_week(env)
    fake = with_ai(env, [fake_text(SAFE_ANSWER), fake_text("Les ventes directes portent tout.")])
    page = c.get(URL)
    assert page.status_code == 200 and "Demander le conseil de la semaine" in page.text
    r = ask(c)
    assert wa.LABEL.replace("'", "&#39;") in r.text
    assert "5 octobre 2026" in r.text and "11 octobre 2026" in r.text
    assert "conseil généré le" in r.text and "Semaine provisoire." in r.text
    (advice,) = stored(env)
    assert advice.week_start == WEEK[0] and advice.attempt == 1 and advice.provisional
    assert advice.text == SAFE_ANSWER and advice.created_by_user_id == env.seeded.manager_a
    # Asked again the same week: the stored advice, no second call.
    again = ask(c)
    assert "Semaine provisoire." in again.text and len(fake.requests) == 1
    assert "Semaine provisoire." in c.get(URL).text
    # Regenerated once (a minute later: one call per agency per minute) ...
    env.clock.advance(seconds=61)
    regenerated = ask(c, regenerate="1")
    assert "Les ventes directes portent tout." in regenerated.text and len(fake.requests) == 2
    assert [a.attempt for a in stored(env)] == [1, 2]
    assert "Régénérer" not in regenerated.text
    # ... and only once.
    refused = ask(c, regenerate="1")
    assert wa.NO_MORE in refused.text and len(fake.requests) == 2
    (row1, row2) = usage(env)
    assert (row1.purpose, row1.outcome, row2.outcome) == ("chat", "ok", "ok")


def test_the_answer_is_plain_escaped_text(env: Env) -> None:
    c = seed_week(env)
    nasty = (
        "<script>alert(1)</script> **Semaine** [voir](https://exemple.invalid/x)\n"
        "‮Ligne​ cachée\x07\n- Les coûts montent."
    )
    with_ai(env, [fake_text(nasty)])
    r = ask(c)
    assert "<script>alert" not in r.text and "exemple.invalid" not in r.text
    (advice,) = stored(env)
    assert advice.text == "scriptalert(1)/script Semaine voir(\nLigne cachée\nLes coûts montent."
    assert not any(ch in advice.text for ch in "‮​\x07<>*[]")


def test_a_long_answer_is_cut() -> None:
    lines = wa.clean_answer("\n".join("x" * 900 for _ in range(20)))
    assert len(lines) <= wa.MAX_LINES and all(len(line) <= wa.MAX_LINE_CHARS for line in lines)
    assert len("\n".join(lines)) <= 2000


@pytest.mark.parametrize(
    "answer",
    [
        "Le chiffre d'affaires est de 999999.",  # a number the totals do not hold
        "Fixez le prix du billet à 34500.",  # a price, even with a number of the totals
        "Augmentez vos tarifs le week-end.",  # a price change without a number
        "Visez une marge de 5 %.",  # a small number is never a free percentage
    ],
)
def test_an_answer_with_a_made_up_figure_or_a_price_is_not_stored(env: Env, answer: str) -> None:
    c = seed_week(env)
    with_ai(env, [fake_text(answer)])
    r = ask(c)
    assert wa.REJECTED.replace("'", "&#39;") in r.text and answer not in r.text
    assert stored(env) == []
    assert "Demander le conseil de la semaine" in r.text


def test_figures_of_the_totals_pass(env: Env) -> None:
    c = seed_week(env)
    answer = (
        "Semaine provisoire : 2 ventes.\nChiffre d'affaires de 34 500, profit de 4500.\n"
        "Les ventes progressent de 100 %."
    )
    with_ai(env, [fake_text(answer)])
    ask(c)
    (advice,) = stored(env)
    assert advice.text == answer


def _payload(**totals: int) -> wa.AdvicePayload:
    """A payload whose week holds ``totals`` and one airline, Royal Air Maroc (147)."""
    week, before, evolution = _empty_weeks()
    filled = {**wa.Totals.of(Figures()).as_dict(), **totals}
    shown = wa.Totals(**filled)
    airline = wa.AirlineTotals("147", "Royal Air Maroc", shown)
    week = dataclasses.replace(week, totaux=shown, par_compagnie=(airline,))
    return wa.AdvicePayload(week, before, evolution)


@pytest.mark.parametrize(
    "line",
    [
        "Vendez les billets moins cher le mardi.",
        "Augmentez vos frais de service le lundi.",
        "Accordez une remise de quinze pour cent aux clients fidèles.",
        "Marge de ¹⁵ %.",  # superscript digits are digits (NFKC)
        "Visez une marge de 15 pour cent.",
        "Visez une marge de 15 pourcents.",
        "Gagnez 3 points de marge.",
        "Gagnez trois points de marge.",
        "Visez vingt-cinq % de marge.",
        "Proposez un rabais aux groupes.",
        "Une promotion le mercredi attirerait du monde.",
        "Appliquez une majoration le week-end.",
        "Un billet plus cher passerait.",
        "Le P.B de deux billets peut monter.",
        "Royal Air Maroc fait 147 % de plus.",  # an airline code is never a percentage
    ],
)
def test_price_advice_and_made_up_percentages_are_refused(line: str) -> None:
    assert not wa.acceptable([line], _payload(ventes=12, chiffre_affaires=134500))


@pytest.mark.parametrize(
    "line",
    [
        "Le mardi concentre 12 ventes pour 134 500 de chiffre d'affaires.",
        "Le mardi concentre 12 ventes pour 134 500 de chiffre d'affaires.",  # no-break spaces
        "Une semaine plus chargée que la précédente.",
        "Royal Air Maroc (147) porte 134 500 de chiffre d'affaires.",  # its code is a known number
        "Deux jours sans vente.",
    ],
)
def test_observations_on_the_payload_figures_pass(line: str) -> None:
    assert wa.acceptable([line], _payload(ventes=12, chiffre_affaires=134500))


def test_the_model_is_told_to_name_airlines_and_write_labels_in_french() -> None:
    assert "nom_compagnie" in wa.SYSTEM and "plusieurs compagnies" in wa.SYSTEM
    assert wa.clean_answer("Les plusieurs_compagnies et autres_compagnies.") == (
        "Les plusieurs compagnies et autres compagnies.",
    )


def test_an_answer_naming_an_airline_by_its_code_is_stored(env: Env) -> None:
    c = seed_week(env)
    answer = "Royal Air Maroc (147) porte 10 500 de chiffre d'affaires."
    with_ai(env, [fake_text(answer)])
    ask(c)
    (advice,) = stored(env)
    assert advice.text == answer


def test_one_call_per_agency_per_minute(env: Env) -> None:
    """A second POST while the first is still being answered (or right after a refused answer)
    calls nothing: the agency's one-minute window is spent."""
    c = seed_week(env)
    fake = with_ai(env, [fake_text("Le chiffre d'affaires est de 999999."), fake_text(SAFE_ANSWER)])
    ask(c)
    busy = ask(c)
    assert wa.BUSY_MESSAGE.replace("'", "&#39;") in busy.text and len(fake.requests) == 1
    env.clock.advance(seconds=61)
    assert "Semaine provisoire." in ask(c).text and len(fake.requests) == 2


def test_at_most_five_calls_per_agency_a_day(env: Env) -> None:
    c = seed_week(env)
    refused = fake_text("Le chiffre d'affaires est de 999999.")
    fake = with_ai(env, [refused] * 5 + [fake_text(SAFE_ANSWER)] * 2)
    for _ in range(5):
        assert wa.REJECTED.replace("'", "&#39;") in ask(c).text
        env.clock.advance(seconds=61)
    capped = ask(c)
    assert wa.CAPPED_MESSAGE.replace("'", "&#39;") in capped.text
    assert len(fake.requests) == 5 and stored(env) == []
    # Another agency keeps its own count ...
    assert "Semaine provisoire." in post(env.manager_b(), URL, {}, via=URL).text
    # ... and the next day (UTC) the count starts again: 12:05 + 11 h 59 is past midnight.
    env.clock.advance(hours=11, minutes=59)
    assert "Semaine provisoire." in ask(c).text and len(fake.requests) == 7


# --- budget, switch, failures -------------------------------------------------------------------


def test_over_budget_nothing_is_asked_or_stored(env: Env) -> None:
    c = seed_week(env)
    ai_settings(env, monthly_budget_micro_usd=0)
    fake = with_ai(env, [fake_text(SAFE_ANSWER)])
    r = ask(c)
    assert (
        wa.OVER_BUDGET.replace("'", "&#39;") in r.text and fake.requests == [] and stored(env) == []
    )
    assert [(u.outcome, u.cost_micro_usd) for u in usage(env)] == [("refused_budget", 0)]


def test_ai_switched_off_for_the_agency(env: Env) -> None:
    c = seed_week(env)
    ai_settings(env, enabled=False)
    fake = with_ai(env, [fake_text(SAFE_ANSWER)])
    r = ask(c)
    assert wa.AI_OFF.replace("'", "&#39;") in r.text
    assert fake.requests == [] and stored(env) == [] and usage(env) == []


def test_without_a_client_the_page_says_so(env: Env) -> None:
    c = seed_week(env)
    assert env.factory.app.state.chat_client is None  # type: ignore[attr-defined]
    r = ask(c)
    assert wa.NOT_CONFIGURED.replace("'", "&#39;") in r.text and stored(env) == []


@pytest.mark.parametrize(
    "reply",
    [
        AiUnavailable("timeout"),
        AiUnavailable("server"),
        RuntimeError("client bug"),
        fake_response("refusal", "Je ne peux pas."),
        fake_response("max_tokens", "Semaine"),
        fake_text("   \n​"),
    ],
    ids=["timeout", "server", "bug", "refusal", "cut", "empty"],
)
def test_an_error_stores_nothing_and_logs_no_content(
    env: Env, reply: Any, caplog: pytest.LogCaptureFixture
) -> None:
    c = seed_week(env)
    with_ai(env, [reply])
    with caplog.at_level(logging.INFO):
        r = ask(c)
    assert r.status_code == 200 and wa.FAILED.replace("'", "&#39;") in r.text
    assert stored(env) == []
    (row,) = usage(env)
    assert row.outcome in ("error", "ok")
    mine = [rec for rec in caplog.records if rec.getMessage() == "weekly advice not stored"]
    assert len(mine) == 1 and mine[0].agency_id == env.seeded.agency_a  # type: ignore[attr-defined]
    logged = " ".join(f"{rec.getMessage()} {rec.__dict__}" for rec in caplog.records)
    for secret in (*DISTINCT, "chiffre_affaires", "Je ne peux pas", "Semaine"):
        assert secret not in logged, secret


# --- who, which agency, CSRF, rate limit ---------------------------------------------------------


@pytest.mark.parametrize("role", ["accountant", "staff"])
def test_the_accountant_and_the_agents_get_a_403_and_no_link(env: Env, role: str) -> None:
    seed_week(env)
    fake = with_ai(env, [fake_text(SAFE_ANSWER)])
    c = accountant(env) if role == "accountant" else env.staff_a()
    assert c.get(URL).status_code == 403
    token = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/").text)
    assert token
    r = c.post(URL, data={"csrf_token": token.group(1)}, follow_redirects=False)
    assert r.status_code == 403 and fake.requests == [] and stored(env) == []
    for page in ("/", "/sales"):
        assert URL not in c.get(page).text


def test_the_manager_finds_it_from_the_sales_report(env: Env) -> None:
    html = env.manager_a().get("/sales-report").text
    assert f'href="{URL}"' in html


def test_another_agency_sees_and_sends_none_of_it(env: Env) -> None:
    c = seed_week(env)
    fake = with_ai(env, [fake_text(SAFE_ANSWER), fake_text("Aucune vente cette semaine.")])
    ask(c)
    b = env.manager_b()
    page = b.get(URL).text
    assert "Semaine provisoire." not in page and "Demander le conseil de la semaine" in page
    r = post(b, URL, {}, via=URL)
    assert "Aucune vente cette semaine." in r.text
    payload = sent_payload(fake.requests[1])
    assert payload["semaine"]["totaux"]["ventes"] == 0
    assert payload["semaine_precedente"]["totaux"]["chiffre_affaires"] == 0
    assert [a.agency_id for a in stored(env, env.seeded.agency_b)] == [env.seeded.agency_b]
    assert len(stored(env)) == 1


def test_a_post_without_its_token_is_refused(env: Env) -> None:
    c = seed_week(env)
    fake = with_ai(env, [fake_text(SAFE_ANSWER)])
    r = c.post(URL, data={}, follow_redirects=False)
    assert r.status_code == 403 and fake.requests == [] and stored(env) == []


def test_asking_is_rate_limited(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    c = seed_week(env)
    monkeypatch.setattr(
        ratelimit, "WEEKLY_ADVICE_USER", ratelimit.Limit("weekly_advice_t", 1, 3600)
    )
    fake = with_ai(env, [fake_text(SAFE_ANSWER)])
    assert ask(c).status_code == 200
    assert ask(c, regenerate="1").status_code == 429
    assert len(fake.requests) == 1


# --- the real client sends no tool when there is none ---------------------------------------------


def test_the_real_client_sends_no_tool_choice_without_tools() -> None:
    import anthropic

    calls: dict[str, Any] = {}

    def create(**kwargs: Any) -> Any:
        calls.update(kwargs)
        usage = SimpleNamespace(
            input_tokens=10,
            output_tokens=5,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        block = anthropic.types.TextBlock(type="text", text="ok", citations=None)
        return SimpleNamespace(content=[block], usage=usage, stop_reason="end_turn")

    client = AnthropicChatClient("sk-test-not-real", timeout_s=5, max_retries=0)
    client._client = SimpleNamespace(messages=SimpleNamespace(create=create))  # type: ignore[assignment]
    payload = wa.AdvicePayload(*_empty_weeks())
    client.complete(wa.request_for(payload, "claude-haiku-5-5"))
    assert "tools" not in calls and "tool_choice" not in calls
    assert calls["max_tokens"] == MAX_OUTPUT_TOKENS


def _empty_weeks() -> tuple[wa.WeekPayload, wa.WeekPayload, wa.Evolution]:
    zero = wa.Totals.of(Figures())
    week = wa.WeekPayload(WEEK[0], WEEK[1], False, (), 0, zero, (), (), zero, zero, zero)
    return week, week, wa.Evolution(None, None, None, None)

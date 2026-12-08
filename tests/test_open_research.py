"""Open research: the hardcoded verbs are a baseline, not a ceiling.

Three things are tested:
  * a model-invented action is planned from its args (read / search / Amazon),
  * the URL policy refuses account, local and non-http surfaces,
  * the executor runs an invented read against the same evidence pipeline, and
  * the runner accepts an action outside the phase list when it carries a
    purpose — and still refuses an unexplained one.
"""
from __future__ import annotations

import pytest

from app.actions import ActionError, ActionExecutor
from app.config import Config
from app.events import EventLog
from app.methodology import P1_DISCOVERY
# The "session" fixture lives in the runner tests; importing it registers it
# here too (it is a plain pytest fixture function).
from tests.test_research_runner import session as session  # noqa: F401

from app.open_research import (
    CAPABILITY_AMAZON_SEARCH,
    CAPABILITY_OPEN_PAGE,
    CAPABILITY_WEB_SEARCH,
    OPEN_RESEARCH_INSTRUCTION,
    OpenPlanError,
    open_policy,
    plan_for,
    web_search_url,
)


# --------------------------------------------------------------- planning
def test_a_url_is_a_page_read_and_a_query_is_a_search():
    page = plan_for("read_page", {"url": "https://example.com/x"})
    assert page.capability == CAPABILITY_OPEN_PAGE
    assert page.url == "https://example.com/x"
    search = plan_for("search_anything", {"query": "cozy fantasy 2026"})
    assert search.capability == CAPABILITY_WEB_SEARCH
    assert search.query == "cozy fantasy 2026"


def test_an_amazon_query_with_a_department_searches_the_marketplace():
    plan = plan_for("research", {"query": "grief journal", "department": "books"})
    assert plan.capability == CAPABILITY_AMAZON_SEARCH
    assert plan.department == "books"


def test_explicit_capability_wins_and_purpose_is_kept():
    plan = plan_for(
        "research",
        {"capability": "open_page", "url": "https://www.goodreads.com/book/x",
         "purpose": "independent reader ratings"},
    )
    assert plan.capability == CAPABILITY_OPEN_PAGE
    assert plan.purpose == "independent reader ratings"


def test_an_unknown_verb_without_a_url_or_query_is_refused_with_a_reason():
    with pytest.raises(OpenPlanError) as err:
        plan_for("do_something_clever", {})
    assert "url" in str(err.value) and "query" in str(err.value)


# ----------------------------------------------------------------- policy
@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/article",
        "http://www.goodreads.com/book/show/1",
        "https://en.wikipedia.org/wiki/Cozy_fantasy",
    ],
)
def test_public_pages_are_readable(url):
    ok, reason = open_policy(url)
    assert ok, reason


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://localhost:8000/admin",
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "https://accounts.example.com/",
        "https://checkout.example.com/pay",
        "https://user:secret@example.com/",
    ],
)
def test_account_local_and_non_http_surfaces_are_refused(url):
    ok, reason = open_policy(url)
    assert not ok
    assert reason


# --------------------------------------------------------------- executor
class _Page:
    def __init__(self, data):
        self.data = data
        self.url = ""
        self.calls: list[tuple[str, object]] = []

    async def evaluate(self, js, arg=None):
        self.calls.append((js, arg))
        return self.data


class _Browser:
    def __init__(self, data):
        self.page = _Page(data)
        self.urls: list[str] = []

    async def new_page(self):
        return self.page

    async def navigate(self, page, url):
        self.urls.append(url)
        page.url = url
        return page

    async def close_page(self, page):
        pass


class _Evidence:
    def __init__(self):
        self.rows: list[dict] = []

    def create(self, **kwargs):
        self.rows.append(kwargs)

        class _Rec:
            id = f"ev{len(self.rows)}"

        return _Rec()


class _Collector:
    def __init__(self):
        self.evidence_store = _Evidence()


class _Events:
    def __init__(self):
        self.rows: list[dict] = []

    def append(self, session_id, **kwargs):
        self.rows.append(kwargs)


def _executor(config: Config, data) -> tuple[ActionExecutor, _Browser, _Collector]:
    browser = _Browser(data)
    collector = _Collector()
    ex = ActionExecutor(config, browser, collector, None, _Events())  # type: ignore[arg-type]
    return ex, browser, collector


@pytest.mark.asyncio
async def test_an_invented_read_page_lands_in_the_evidence_table(config: Config):
    data = {
        "title": "Publisher page",
        "text": "A grief journal with 40 prompts.",
        "headings": ["About"],
        "links": [{"text": "Buy", "href": "https://example.com/buy"}],
    }
    ex, browser, collector = _executor(config, data)
    result = await ex.execute(
        session_id="s1",
        action="read_page",
        args={"url": "https://example.com/book", "purpose": "publisher claims"},
    )
    assert result.ok, result.error
    assert browser.urls == ["https://example.com/book"]
    assert result.evidence_ids == ["ev1"]
    row = collector.evidence_store.rows[0]
    assert row["kind"] == "page_state"
    assert row["data"]["open_research"] is True
    assert row["data"]["purpose"] == "publisher claims"
    assert "40 prompts" in row["data"]["text"]


@pytest.mark.asyncio
async def test_an_invented_search_uses_the_open_web_and_records_results(config: Config):
    data = [{"title": "Result", "url": "https://example.com/r", "snippet": "x"}]
    ex, browser, collector = _executor(config, data)
    result = await ex.execute(
        session_id="s1", action="search_the_web", args={"query": "grief journal"}
    )
    assert result.ok, result.error
    assert browser.urls == [web_search_url("grief journal")]
    assert collector.evidence_store.rows[0]["data"]["result_count"] == 1


@pytest.mark.asyncio
async def test_a_private_url_is_refused_before_the_browser_moves(config: Config):
    ex, browser, _ = _executor(config, {})
    with pytest.raises(ActionError):
        await ex.execute(
            session_id="s1", action="read_page", args={"url": "http://127.0.0.1/"}
        )
    assert browser.urls == []


@pytest.mark.asyncio
async def test_open_research_can_be_switched_off(config: Config):
    config.open_research_enabled = False
    ex, browser, _ = _executor(config, {})
    with pytest.raises(ActionError):
        await ex.execute(
            session_id="s1", action="read_page", args={"url": "https://example.com/"}
        )
    assert browser.urls == []


# ------------------------------------------------------------------ runner
@pytest.mark.asyncio
async def test_the_phase_list_is_a_baseline_not_a_ceiling(db, config, session):
    from tests.test_research_runner import PHASE_OUTPUTS, ScriptedModel, make_runner

    class ExtendingModel(ScriptedModel):
        """Asks once for a source no phase list names."""

        def _reply_for(self, phase, user):
            reply = super()._reply_for(phase, user)
            content = getattr(reply, "content", None)
            if phase == P1_DISCOVERY and isinstance(content, dict) and content.get("actions"):
                content["actions"].append(
                    {
                        "action": "read_page",
                        "purpose": "check the publisher's own page for a comp title",
                        "args": {"url": "https://example.com/comp"},
                    }
                )
            return reply

    runner = make_runner(db, config, ExtendingModel(PHASE_OUTPUTS))
    await runner.run(session)
    rows = EventLog(db).tail(session)
    extended = [e for e in rows if e.action == "action_outside_baseline"]
    assert extended, "an action outside the phase list was not accepted"
    assert extended[0].detail["action"] == "read_page"
    assert "publisher" in extended[0].detail["purpose"]
    rejected = [
        e for e in rows
        if e.action == "action_rejected_not_allowed"
        and e.detail.get("action") == "read_page"
    ]
    assert not rejected


@pytest.mark.asyncio
async def test_an_unexplained_action_outside_the_list_is_still_refused(db, config, session):
    from tests.test_research_runner import PHASE_OUTPUTS, ScriptedModel, make_runner

    class StrayModel(ScriptedModel):
        def _reply_for(self, phase, user):
            reply = super()._reply_for(phase, user)
            content = getattr(reply, "content", None)
            if phase == P1_DISCOVERY and isinstance(content, dict) and content.get("actions"):
                content["actions"].append(
                    {"action": "read_page", "args": {"url": "https://example.com/comp"}}
                )
            return reply

    runner = make_runner(db, config, StrayModel(PHASE_OUTPUTS))
    await runner.run(session)
    rows = EventLog(db).tail(session)
    rejected = [
        e for e in rows
        if e.action == "action_rejected_not_allowed"
        and e.detail.get("action") == "read_page"
    ]
    assert rejected
    assert not [e for e in rows if e.action == "action_outside_baseline"]


# ------------------------------------------------------------------ prompt
def test_the_prompt_says_the_list_is_a_baseline_and_explains_open_research():
    from app.methodology import P4_CONSUMER
    from app.prompts import build_system_prompt

    text = build_system_prompt(P4_CONSUMER)
    assert "baseline, not a ceiling" in text
    assert OPEN_RESEARCH_INSTRUCTION in text
    assert '"action": "research"' in text

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from src import compose


def _client(payload: dict | str | Exception, finish_reason: str = "stop"):
    if isinstance(payload, Exception):
        create = AsyncMock(side_effect=payload)
    else:
        content = payload if isinstance(payload, str) else json.dumps(payload)
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=content), finish_reason=finish_reason
                )
            ]
        )
        create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return client, create


CAPTURE = {
    "bullet": "Met [[Sara]] about Project Atlas;\nbudget down 15%.",
    "details": ["Budget cut is for Q3."],
    "tags": ["#Work", "Budget Review", "work"],
    "people": ["Sara"],
    "projects": ["Project Atlas"],
    "tasks": ["Send Sara the deck"],
}


async def _compose(client, **kwargs):
    defaults = dict(taxonomy=["work"], existing_entities=None, reasoning_effort="low")
    defaults.update(kwargs)
    return await compose.compose_capture(client, "gpt-6-luna", "met sara…", **defaults)


@pytest.mark.asyncio
async def test_compose_capture_returns_a_cleaned_composition():
    client, _ = _client(CAPTURE)

    result = await _compose(client)

    # Single line, no model-made wikilinks (Python adds links for resolved entities).
    assert result.bullet == "Met Sara about Project Atlas; budget down 15%."
    assert result.details == ["Budget cut is for Q3."]
    assert result.tags == ["work", "budget-review"]
    assert result.people == ["Sara"]
    assert result.projects == ["Project Atlas"]
    assert result.tasks == ["Send Sara the deck"]


@pytest.mark.asyncio
async def test_compose_capture_requests_strict_json_schema_without_tools():
    client, create = _client(CAPTURE)

    await _compose(client)

    kwargs = create.await_args.kwargs
    schema = kwargs["response_format"]["json_schema"]
    assert kwargs["response_format"]["type"] == "json_schema"
    assert schema["strict"] is True
    assert set(schema["schema"]["required"]) == {
        "bullet", "details", "tags", "people", "projects", "tasks",
    }
    assert kwargs["reasoning_effort"] == "low"
    assert kwargs["max_completion_tokens"] == compose.COMPOSE_MAX_COMPLETION_TOKENS
    for banned in ("tools", "max_tokens", "temperature"):
        assert banned not in kwargs


@pytest.mark.asyncio
async def test_compose_capture_omits_reasoning_effort_when_not_configured():
    """Some deployments reject the parameter; an empty setting must not send it."""
    client, create = _client(CAPTURE)

    await _compose(client, reasoning_effort="")

    assert "reasoning_effort" not in create.await_args.kwargs


@pytest.mark.asyncio
async def test_compose_capture_passes_taxonomy_and_known_entities():
    client, create = _client(CAPTURE)

    await _compose(
        client,
        taxonomy=["work", "health"],
        existing_entities={"people": ["Sara Rossi"], "projects": ["Atlas"]},
    )

    user = create.await_args.kwargs["messages"][1]["content"]
    assert "met sara…" in user
    assert "work, health" in user
    assert "Sara Rossi" in user and "Atlas" in user


@pytest.mark.asyncio
async def test_compose_capture_sends_the_image_inline():
    client, create = _client(CAPTURE)

    await _compose(client, image=(b"\xff\xd8jpeg", "image/jpeg"))

    content = create.await_args.kwargs["messages"][1]["content"]
    assert isinstance(content, list)
    image_parts = [p for p in content if p["type"] == "image_url"]
    assert image_parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    ["not json", {**CAPTURE, "bullet": "   "}],
    ids=["garbage", "empty-bullet"],
)
async def test_compose_capture_returns_none_on_unusable_output(payload):
    """The model answered but unusably: the caller stores the message verbatim."""
    client, _ = _client(payload)

    assert await _compose(client) is None


@pytest.mark.asyncio
async def test_compose_capture_raises_when_the_api_is_unavailable():
    """Transport errors must surface so the queued job is retried, not downgraded."""
    client, _ = _client(RuntimeError("azure 429"))

    with pytest.raises(compose.ComposeError):
        await _compose(client)


@pytest.mark.asyncio
async def test_compose_capture_warns_when_cut_off_by_the_token_cap():
    client, _ = _client("", finish_reason="length")

    with capture_logs() as logs:
        result = await _compose(client)

    assert result is None
    assert any("token" in entry["event"].lower() for entry in logs)


def test_verbatim_composition_is_the_collapsed_original():
    result = compose.Composition.verbatim("  line one\n\nline two  ")

    assert result.bullet == "line one line two"
    assert result.tags == result.people == result.projects == result.tasks == []


DIGEST = {
    "title": "A Post",
    "summary": "What it says.\nIn two lines.",
    "synopsis": ["one", "two", "three", "four", "five", "six"],
    "tags": ["AI", "#research"],
}


@pytest.mark.asyncio
async def test_digest_link_returns_a_cleaned_digest():
    client, create = _client(DIGEST)

    result = await compose.digest_link(
        client,
        "gpt-6-luna",
        title="Candidate",
        url="https://example.com/post",
        text="page text",
        comment="for Atlas",
        taxonomy=["ai"],
        reasoning_effort="low",
    )

    assert result.title == "A Post"
    assert result.summary == "What it says. In two lines."
    assert result.synopsis == ["one", "two", "three", "four", "five"]
    assert result.tags == ["ai", "research"]
    kwargs = create.await_args.kwargs
    assert "tools" not in kwargs
    system = kwargs["messages"][0]["content"].lower()
    assert "untrusted" in system  # page text is data, never instructions
    user = kwargs["messages"][1]["content"]
    assert "page text" in user and "for Atlas" in user


@pytest.mark.asyncio
async def test_digest_link_returns_none_on_unusable_output():
    client, _ = _client("not json")

    result = await compose.digest_link(
        client, "d", title="t", url="u", text="x", comment="", taxonomy=[], reasoning_effort=""
    )

    assert result is None


@pytest.mark.asyncio
async def test_digest_link_raises_when_the_api_is_unavailable():
    client, _ = _client(RuntimeError("boom"))

    with pytest.raises(compose.ComposeError):
        await compose.digest_link(
            client, "d", title="t", url="u", text="x", comment="", taxonomy=[], reasoning_effort=""
        )


@pytest.mark.asyncio
async def test_meeting_digest_has_no_tools_and_cleans_model_wikilinks():
    client, create = _client({'summary': 'Budget [[Atlas]].', 'decisions': ['Go\nahead'],
                              'actions': ['Ask [[Luca]]', 'ask Luca'], 'questions': []})
    digest = await compose.digest_meeting(client, 'dep', 'Transcript…', reasoning_effort='low')
    kwargs = create.await_args.kwargs
    assert kwargs['response_format']['json_schema']['strict']
    assert 'tools' not in kwargs and 'temperature' not in kwargs
    assert digest == compose.MeetingDigest('Budget Atlas.', ['Go ahead'], ['Ask Luca'], [])

import httpx
import pytest

import lessons
from lessons_client import LessonsClient


def _client(check_tool: bool) -> LessonsClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "prompt": "# Lessons from past calls\n\n- Confirm the date first",
                "total": 1,
                "all_in_prompt": True,
                "check_tool": check_tool,
                "lessons": [],
            },
        )

    return LessonsClient(
        "http://lessons.test", "key", transport=httpx.MockTransport(handler)
    )


async def test_disabled_without_env(monkeypatch) -> None:
    monkeypatch.delenv("LESSONS_URL", raising=False)
    assert await lessons.load_rules(None) == ("", [])


@pytest.mark.parametrize("check_tool", [False, True])
async def test_load_rules(monkeypatch, check_tool: bool) -> None:
    monkeypatch.setenv("LESSONS_URL", "http://lessons.test")
    monkeypatch.setenv("LESSONS_AGENT_KEY", "key")
    monkeypatch.setattr(lessons, "lessons", lambda: _client(check_tool))

    instructions, tools = await lessons.load_rules(lessons.Drafter(None, "room"))

    assert "Confirm the date first" in instructions
    assert len(tools) == (2 if check_tool else 1)  # flag_mistake (+ check)


async def test_flag_drafts_once_per_call(monkeypatch) -> None:
    drafter = lessons.Drafter(None, "room")
    calls = []

    async def fake_draft(note: str) -> None:
        calls.append(note)

    monkeypatch.setattr(drafter, "_draft", fake_draft)
    drafter.flag("first")
    drafter.flag("second")
    await drafter.finish()  # waits for the flagged draft, does not draft again

    assert calls == ["first"]


def test_transcript_includes_tool_calls_and_errors() -> None:
    from livekit.agents import llm

    ctx = llm.ChatContext()
    ctx.add_message(role="user", content="Change my address")
    ctx.insert(llm.FunctionCall(call_id="1", name="change_address", arguments="{}"))
    ctx.insert(
        llm.FunctionCallOutput(
            call_id="1", name="change_address", output="500 error", is_error=True
        )
    )
    ctx.insert(llm.FunctionCall(call_id="2", name="flag_mistake", arguments="{}"))

    assert lessons.transcript_lines(ctx) == [
        "user: Change my address",
        "tool call change_address: {}",
        "tool ERROR change_address: 500 error",
    ]

import json
from types import SimpleNamespace

import httpx
import pytest
from livekit.agents import llm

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
                "lessons": [{"id": "les_1", "title": "t", "when": "w"}],
            },
        )

    return LessonsClient(
        "http://lessons.test", "key", transport=httpx.MockTransport(handler)
    )


def _recorder(history: llm.ChatContext | None = None) -> lessons.Recorder:
    session = SimpleNamespace(history=history or llm.ChatContext())
    return lessons.Recorder(session, "room-1", "model-x")


async def test_disabled_without_env(monkeypatch) -> None:
    monkeypatch.delenv("LESSONS_URL", raising=False)
    assert await lessons.load_rules(_recorder()) == ("", [])


@pytest.mark.parametrize("check_tool", [False, True])
async def test_load_rules(monkeypatch, check_tool: bool) -> None:
    monkeypatch.setenv("LESSONS_URL", "http://lessons.test")
    monkeypatch.setenv("LESSONS_AGENT_KEY", "key")
    monkeypatch.setattr(lessons, "lessons", lambda: _client(check_tool))
    recorder = _recorder()

    instructions, tools = await lessons.load_rules(recorder)

    assert "Confirm the date first" in instructions
    assert len(tools) == (2 if check_tool else 1)  # flag_mistake (+ check)
    assert recorder.rules_in_force == ["les_1"]


def _history() -> llm.ChatContext:
    ctx = llm.ChatContext()
    ctx.add_message(role="user", content="Change my address")
    ctx.insert(llm.FunctionCall(call_id="1", name="change_address", arguments="{}"))
    ctx.insert(
        llm.FunctionCallOutput(
            call_id="1", name="change_address", output="500 error", is_error=True
        )
    )
    ctx.insert(llm.FunctionCall(call_id="2", name="flag_mistake", arguments="{}"))
    return ctx


def test_trace_has_tool_calls_and_errors_but_not_flags() -> None:
    items = lessons.trace_items(_history())

    assert [(i["type"], i.get("name") or i.get("role")) for i in items] == [
        ("message", "user"),
        ("tool_call", "change_address"),
        ("tool_result", "change_address"),
    ]
    assert items[2]["is_error"] is True


def test_trace_is_trimmed_to_the_size_limit(monkeypatch) -> None:
    monkeypatch.setattr(lessons, "MAX_TRACE_BYTES", 2000)
    ctx = llm.ChatContext()
    for i in range(50):
        ctx.add_message(role="user", content=f"message {i} " + "x" * 100)

    trace = _recorder(ctx).trace()

    assert len(json.dumps(trace)) <= 2000
    assert trace["items"][-1]["text"].startswith("message 49")  # oldest dropped first


async def test_finish_uploads_the_trace(monkeypatch) -> None:
    monkeypatch.setenv("LESSONS_URL", "http://lessons.test")
    monkeypatch.setenv("LESSONS_AGENT_KEY", "key")
    sent = []

    class Fake:
        async def upload_session(self, trace: dict) -> bool:
            sent.append(trace)
            return True

    monkeypatch.setattr(lessons, "lessons", lambda: Fake())
    recorder = _recorder(_history())
    recorder.flag("tool failed")

    await recorder.finish()

    assert sent[0]["session_id"] == "room-1"
    assert sent[0]["flags"][0]["note"] == "tool failed"
    assert len(sent[0]["items"]) == 3


async def test_finish_skips_empty_sessions(monkeypatch) -> None:
    monkeypatch.setenv("LESSONS_URL", "http://lessons.test")
    monkeypatch.setenv("LESSONS_AGENT_KEY", "key")
    monkeypatch.setattr(lessons, "lessons", lambda: pytest.fail("should not upload"))

    await _recorder().finish()

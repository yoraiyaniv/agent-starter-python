import json
from types import SimpleNamespace

import httpx
import pytest
from livekit.agents import function_tool, llm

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


def _agent(instructions: str, tools: list, extra: str = ""):
    full = instructions + ("\n\n" + extra if extra else "")
    return SimpleNamespace(instructions=full, tools=tools)


@function_tool
async def lookup(city: str) -> str:
    """Look something up.

    Args:
        city: The city.
    """
    return city


def test_config_id_ignores_the_rules_and_changes_with_the_config() -> None:
    base = "You are an assistant."
    flag = "\n# Mistakes\n- Flag them."
    rules_a = "# Lessons\n\n- Confirm the date"
    rules_b = "# Lessons\n\n- Something else"

    def config(instructions=base, tools=(lookup,), model="m", rules=rules_a):
        extra = rules + flag
        agent = _agent(instructions, list(tools), extra)
        return lessons.build_config(agent, model, extra, rules)

    ids = [
        lessons.config_id(c)
        for c in (
            config(),
            config(rules=rules_b),  # other rules, same agent
            config(instructions=base + " Be brief."),
            config(tools=()),
            config(model="n"),
        )
    ]
    assert ids[0] == ids[1]
    assert len(set(ids)) == 4


def test_config_splits_the_prompt_so_a_test_can_rebuild_it_exactly() -> None:
    import sandbox

    rules = "# Lessons\n\n- Confirm the date"
    extra = rules + "\n# Mistakes\n- Flag them."
    config = lessons.build_config(
        _agent("You are an assistant.", [lookup], extra), "m", extra, rules
    )

    assert config["instructions"] == "You are an assistant."
    assert config["lessons_template"].startswith(lessons.RULES_SLOT)
    assert (
        sandbox.compose_instructions(config, rules)
        == "You are an assistant.\n\n" + extra
    )
    # the same agent with other rules: only the rules block differs
    assert "- New rule" in sandbox.compose_instructions(config, "- New rule")


async def test_finish_registers_the_config_once_and_references_it(monkeypatch) -> None:
    monkeypatch.setenv("LESSONS_URL", "http://lessons.test")
    monkeypatch.setenv("LESSONS_AGENT_KEY", "key")
    monkeypatch.setattr(lessons, "_registered", set())
    registered, sent = [], []

    class Fake:
        async def register_config(self, config_id: str, config: dict) -> bool:
            registered.append(config_id)
            return True

        async def upload_session(self, trace: dict) -> bool:
            sent.append(trace)
            return True

    monkeypatch.setattr(lessons, "lessons", lambda: Fake())
    for _ in range(2):
        recorder = _recorder(_history())
        recorder.set_config(_agent("You are an assistant.", [lookup]))
        await recorder.finish()

    assert len(registered) == 1
    assert sent[0]["config_id"] == sent[1]["config_id"] == registered[0]


async def test_client_reads_the_service_answers_for_configs() -> None:
    """The service answers PUT with 204 (no body) and wraps GET as
    {config_id, config, first_seen, last_seen}."""
    config = {"instructions": "be brief", "tools": [], "model_options": {}}
    cid = lessons.config_id(config)
    stored: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            stored["config"] = json.loads(request.content)
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "config_id": cid,
                "config": stored["config"],
                "first_seen": 1.0,
                "last_seen": 1.0,
            },
        )

    client = LessonsClient(
        "http://lessons.test", "key", transport=httpx.MockTransport(handler)
    )
    assert await client.register_config(cid, config) is True
    got = await client.get_config(cid)
    assert got == config
    assert lessons.config_id(got) == cid


async def test_active_for_test_refuses_an_empty_test_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not reach the service")

    client = LessonsClient(
        "http://lessons.test", "key", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ValueError):
        await client.active_for_test("")

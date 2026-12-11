import ast
import contextlib
import pathlib
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer
from livekit.agents import ToolError

import lessons
import sandbox

CONFIG = {
    "model": "m",
    "model_options": {},
    "instructions": "You are an assistant.",
    "lessons_template": lessons.RULES_SLOT + "\n# Mistakes\n- Flag them.",
    "tools": [
        {
            "name": "sap_grades",
            "description": "Grades.",
            "parameters": {"type": "object"},
        },
        {"name": "other", "description": "Other.", "parameters": {"type": "object"}},
        {
            "name": "check_before_action",
            "description": "Check.",
            "parameters": {"type": "object"},
        },
    ],
    "livekit_agents": sandbox.version("livekit-agents"),
}
CONFIG_ID = lessons.config_id(CONFIG)


class FakeClient:
    def __init__(self, config=CONFIG, rules="# Lessons\n\n- Rule A") -> None:
        self.config, self.rules, self.checks = config, rules, []

    async def get_config(self, config_id: str) -> dict:
        return self.config

    async def active_for_test(self, test_id: str):
        return SimpleNamespace(prompt=self.rules, lessons=[{"id": "les_1"}])

    async def check(self, action: str, details: str = "", test_id: str = ""):
        self.checks.append((action, test_id))
        return SimpleNamespace(result="Rule B applies", lesson_ids=["les_2"], ok=True)


def _request(**extra) -> dict:
    return {
        "test_id": "tst_1",
        "config_id": CONFIG_ID,
        "mode": "with_rule",
        "turns": [{"text": "hi"}, {"text": "grade?"}],
        **extra,
    }


async def _fake_converse(config, instructions, tools, turns, warnings):
    sap = next(t for t in tools if t.info.name == "sap_grades")
    with contextlib.suppress(ToolError):
        await sap(raw_arguments={})
    return [
        {
            "t": "2026-01-01T00:00:00+00:00",
            "type": "message",
            "role": "user",
            "text": turns[0],
        }
    ], "turns_done"


async def test_stand_ins_replay_recorded_outputs_and_call_check_for_real(
    monkeypatch,
) -> None:
    unstubbed, calls = [], []
    stubs = [
        {"name": "sap_grades", "output": "error: expired", "is_error": True},
        {"name": "sap_grades", "output": "98"},
    ]
    sandbox_lessons = FakeClient()
    monkeypatch.setattr(sandbox, "lessons", lambda: sandbox_lessons)

    tools = {
        t.info.name: t
        for t in sandbox.make_tools(CONFIG, stubs, "tst_1", unstubbed, calls)
    }
    with pytest.raises(ToolError, match="expired"):
        await tools["sap_grades"](raw_arguments={})
    assert await tools["sap_grades"](raw_arguments={}) == "98"
    with pytest.raises(ToolError):  # recorded outputs used up
        await tools["sap_grades"](raw_arguments={})
    with pytest.raises(ToolError):  # never recorded
        await tools["other"](raw_arguments={})
    assert (
        await tools["check_before_action"](raw_arguments={"action": "quote fee"})
        == "Rule B applies"
    )

    assert unstubbed == ["sap_grades", "other"]
    assert sandbox_lessons.checks == [("quote fee", "tst_1")]
    assert calls[0]["lesson_ids"] == ["les_2"]


async def test_run_test_returns_a_log(monkeypatch) -> None:
    monkeypatch.setattr(sandbox, "lessons", lambda: FakeClient())
    monkeypatch.setattr(sandbox, "converse", _fake_converse)

    result = await sandbox.run_test(
        _request(tool_stubs=[{"name": "sap_grades", "output": "98"}])
    )

    assert result["status"] == "ok"
    assert result["ended_reason"] == "turns_done"
    by_type = {e["type"]: e for e in result["log"]}
    assert by_type["user"]["text"] == "hi"
    assert by_type["lessons_call"]["endpoint"] == "active"
    assert by_type["lessons_call"]["lesson_ids"] == ["les_1"]


async def test_run_test_refuses_a_config_that_does_not_match_its_id(
    monkeypatch,
) -> None:
    other = {**CONFIG, "instructions": "Something else."}
    monkeypatch.setattr(sandbox, "lessons", lambda: FakeClient(config=other))

    result = await sandbox.run_test(_request())

    assert result["status"] == "error"
    assert "does not match" in result["error"]


async def test_http_requires_the_secret(monkeypatch) -> None:
    monkeypatch.setenv("SANDBOX_SECRET", "s3cret")
    monkeypatch.setattr(sandbox, "lessons", lambda: FakeClient())
    monkeypatch.setattr(sandbox, "converse", _fake_converse)

    async with TestClient(TestServer(sandbox.make_app())) as client:
        assert (await client.post("/run", json=_request())).status == 401
        bad = {"Authorization": "Bearer wrong"}
        assert (await client.post("/run", json=_request(), headers=bad)).status == 401
        good = {"Authorization": "Bearer s3cret"}
        assert (
            await client.post("/run", json={"test_id": "x"}, headers=good)
        ).status == 400
        ok = await client.post("/run", json=_request(), headers=good)
        assert ok.status == 200
        assert (await ok.json())["status"] == "ok"


def test_the_sandbox_never_imports_real_tools() -> None:
    """Safety: the sandbox process must not be able to reach a real tool or browser."""
    tree = ast.parse(pathlib.Path(sandbox.__file__).read_text())
    imported = {
        (node.module or "").split(".")[0]
        if isinstance(node, ast.ImportFrom)
        else alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }
    assert not {"technion", "agent", "playwright"} & imported


def test_check_heard_flags_a_turn_the_model_misheard() -> None:
    from livekit.agents import llm

    history = llm.ChatContext()
    history.add_message(role="user", content=" Hi, please log me in")
    history.add_message(role="assistant", content="Sure.")
    history.add_message(role="user", content="what is the grade")
    warnings: list[str] = []

    sandbox.check_heard(
        history,
        ["Hi, please log me in", "Okay, so what is my grade?", "Thanks"],
        warnings,
    )

    assert len(warnings) == 2  # turn 2 misheard, turn 3 never heard
    assert warnings[0].startswith("turn 2") and warnings[1].startswith("turn 3")

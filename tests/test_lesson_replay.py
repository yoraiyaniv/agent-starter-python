from types import SimpleNamespace

import pytest
from livekit.agents import ToolError

import lesson_replay
from agent import Assistant
from technion.tools import TECHNION_TOOLS


def _names(tools: list) -> list[str]:
    return [t.info.name for t in tools]


def test_test_job_id() -> None:
    job = lambda metadata: SimpleNamespace(job=SimpleNamespace(metadata=metadata))  # noqa: E731
    assert lesson_replay.test_job_id(job('{"lesson_test_id": "tst_1"}')) == "tst_1"
    assert lesson_replay.test_job_id(job("")) is None
    assert lesson_replay.test_job_id(job("not json")) is None
    assert lesson_replay.test_job_id(job('{"other": 1}')) is None


def test_candidate_block() -> None:
    block = lesson_replay.candidate_block({"title": "Say so", "when": "a tool fails"})
    assert "- Say so (when: a tool fails)" in block
    assert lesson_replay.candidate_block(None) == ""


def test_stand_ins_copy_every_real_tool_name() -> None:
    stand_ins = lesson_replay.make_stand_ins(TECHNION_TOOLS, [], [])
    assert _names(stand_ins) == _names(TECHNION_TOOLS)


async def test_stand_ins_replay_recorded_outputs_in_order() -> None:
    unstubbed: list[str] = []
    stubs = [
        {"name": "sap_grades", "output": "error: session expired", "is_error": True},
        {"name": "sap_grades", "output": "98"},
    ]
    tools = lesson_replay.make_stand_ins(TECHNION_TOOLS, stubs, unstubbed)
    grades = next(t for t in tools if t.info.name == "sap_grades")
    deadlines = next(t for t in tools if t.info.name == "moodle_upcoming_deadlines")

    with pytest.raises(ToolError, match="session expired"):
        await grades(raw_arguments={})
    assert await grades(raw_arguments={}) == "98"
    with pytest.raises(ToolError):  # no recorded output left
        await grades(raw_arguments={})
    with pytest.raises(ToolError):  # never recorded at all
        await deadlines(raw_arguments={})

    assert unstubbed == ["sap_grades", "moodle_upcoming_deadlines"]


def test_test_mode_agent_has_no_real_tool() -> None:
    """Safety: in a lesson test no real Technion tool may be reachable."""
    stand_ins = lesson_replay.make_stand_ins(TECHNION_TOOLS, [], [])

    agent = Assistant("", stand_ins, real_tools=[])

    assert not any(real in agent.tools for real in TECHNION_TOOLS)
    assert _names(agent.tools) == _names(TECHNION_TOOLS)

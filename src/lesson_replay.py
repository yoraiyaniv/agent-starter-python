"""Test mode: the lessons service asks this agent to replay a session with a candidate rule.

The service dispatches a job whose metadata is {"lesson_test_id": "..."}. The agent then
- fetches the test spec from the service (never from the metadata, which holds no rules,
  no secrets, and no URL, so the agent key is only ever sent to LESSONS_URL),
- runs a text-only session with the candidate rule added to its instructions,
- replaces EVERY tool with a stand-in that returns the outputs recorded in the original
  session, so a test can never touch a real account,
- plays the caller with an LLM, and posts the resulting trace back.

If the spec cannot be fetched the job ends. It never falls back to normal mode.
"""

import asyncio
import json
import logging
import os
from collections.abc import Callable

from livekit.agents import (
    Agent,
    AgentSession,
    JobContext,
    ToolError,
    function_tool,
    inference,
    llm,
)
from livekit.agents.llm import utils as llm_utils

from lessons import MAX_NOTE, Recorder, _iso, build_trace, enabled, lessons, load_rules

logger = logging.getLogger("lesson_replay")

# Tests run on a text model: the production realtime model has no text mode here.
DEFAULT_TEST_LLM = "google/gemma-4-31b-it"
END = "[END]"

CALLER_PROMPT = """You play a caller in a test conversation with a voice assistant.
Persona: {persona}
Goal: {goal}
Behavior: {behavior}

Speak as the caller would on the phone: short, natural, one message at a time.
React to what the assistant actually says. Do not help the assistant or hint at its mistakes.
When your goal is met, or you give up, reply with exactly {end} and nothing else.
Reply with only the caller's next message."""


def test_job_id(ctx: JobContext) -> str | None:
    """The test id if this job is a lesson test, else None."""
    try:
        return json.loads(ctx.job.metadata or "{}").get("lesson_test_id") or None
    except (ValueError, AttributeError):
        return None


def candidate_block(rule: dict | None) -> str:
    if not rule or not rule.get("title"):
        return ""
    when = f" (when: {rule['when']})" if rule.get("when") else ""
    return f"\n\n# Lessons from past calls\n\n- {rule['title']}{when}"


def make_stand_ins(real_tools: list, stubs: list[dict], unstubbed: list[str]) -> list:
    """One stand-in per real tool, with the real tool's name and schema.

    A stand-in returns the recorded outputs for its tool, in call order. When there are
    none left it fails with "unavailable in test" and the tool name is recorded.
    """
    by_name: dict[str, list[dict]] = {}
    for stub in stubs:
        by_name.setdefault(stub["name"], []).append(stub)

    stand_ins = []
    for real in real_tools:
        schema = llm_utils.build_legacy_openai_schema(real)["function"]
        stand_ins.append(
            _stand_in(schema, list(by_name.get(schema["name"], [])), unstubbed)
        )
    return stand_ins


def _stand_in(schema: dict, queue: list[dict], unstubbed: list[str]):
    @function_tool(raw_schema=schema)
    async def stand_in(raw_arguments: dict) -> str:
        if not queue:
            unstubbed.append(schema["name"])
            raise ToolError("This tool is unavailable in the test.")
        stub = queue.pop(0)
        if stub.get("is_error"):
            raise ToolError(stub.get("output", ""))
        return stub.get("output", "")

    return stand_in


def _messages(session: AgentSession) -> list[tuple[str, str]]:
    return [
        (m.role, m.text_content)
        for m in session.history.messages()
        if m.role in ("user", "assistant") and m.text_content
    ]


async def _caller_line(caller_llm: llm.LLM, caller: dict, session: AgentSession) -> str:
    """The simulated caller's next line, or END."""
    ctx = llm.ChatContext()
    ctx.add_message(
        role="system",
        content=CALLER_PROMPT.format(
            persona=caller.get("persona", "A customer"),
            goal=caller.get("goal", "Get help"),
            behavior=caller.get("behavior", "Polite and brief."),
            end=END,
        ),
    )
    for role, text in _messages(session):
        # From the caller's side the roles are swapped: the assistant speaks to it.
        ctx.add_message(role="assistant" if role == "user" else "user", content=text)
    reply = await caller_llm.chat(chat_ctx=ctx).collect()
    return (reply.text or END).strip()


async def _converse(session: AgentSession, caller_llm: llm.LLM, spec: dict) -> str:
    """Run the replay conversation. Returns the end reason."""
    caller = spec.get("caller", {})
    max_turns = int(spec.get("max_turns", 12))
    line = caller.get("opening") or await _caller_line(caller_llm, caller, session)
    for _ in range(max_turns):
        if line.startswith(END):
            return "caller_done"
        await session.run(user_input=line)
        line = await _caller_line(caller_llm, caller, session)
    return "max_turns"


async def run_lesson_test(
    ctx: JobContext,
    test_id: str,
    make_agent: Callable[[str, list], Agent],
    real_tools: list,
) -> None:
    """Run one test and post the result. `real_tools` are used only to copy their schemas."""
    try:
        if not enabled():
            logger.error("lesson test %s but lessons are not configured", test_id)
            return
        spec = await lessons().get_test(test_id)
        if not spec:
            return  # never fall back to normal behavior

        unstubbed: list[str] = []
        started_at = _iso()
        model = os.environ.get("LESSONS_TEST_LLM") or DEFAULT_TEST_LLM
        session = AgentSession(llm=inference.LLM(model=model))
        recorder = Recorder(session, session_id=f"test-{test_id}", model=model)

        instructions, flag_tools = await load_rules(recorder)
        if spec.get("mode") == "with_rule":
            instructions += candidate_block(spec.get("candidate_rule"))
        tools = [
            *make_stand_ins(real_tools, spec.get("tool_stubs", []), unstubbed),
            *flag_tools,
        ]

        status, ended = "ok", "agent_error"
        try:
            async with session:
                await session.start(make_agent(instructions, tools))
                ended = await asyncio.wait_for(
                    _converse(session, inference.LLM(model=model), spec),
                    timeout=float(spec.get("deadline_seconds", 90)),
                )
        except asyncio.TimeoutError:
            ended = "timeout"
        except Exception as e:
            logger.exception("lesson test %s failed", test_id)
            status, ended = "error", "agent_error"
            spec["error"] = repr(e)[:MAX_NOTE]

        trace = build_trace(
            session.history,
            session_id=f"test-{test_id}",
            model=model,
            started_at=started_at,
            rules_in_force=recorder.rules_in_force,
            flags=[],
            ended_reason=ended,
        )
        await lessons().post_test_result(
            test_id,
            {
                "test_id": test_id,
                "status": status,
                "ended_reason": ended,
                "agent_version": trace["agent_version"],
                "trace": trace,
                "unstubbed_tool_calls": unstubbed,
                **({"error": spec["error"]} if "error" in spec else {}),
            },
        )
    finally:
        ctx.shutdown(reason="lesson test finished")

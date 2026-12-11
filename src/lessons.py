"""Connects the agent to the lessons service.

The agent only reports. It never writes lessons itself (see the investigator spec):
1. Call start: approved rules are added to the instructions.
2. During the call: an optional `check_before_action` tool, which a person turns on
   per company, and `flag_mistake`, which only marks the session as worth a look.
3. Call end: the full session trace is uploaded; the service investigates it.

Disabled (no-ops) when LESSONS_URL or LESSONS_AGENT_KEY is not set.
"""

import json
import logging
import os
from datetime import datetime, timezone
from functools import cache

from livekit.agents import AgentSession, RunContext, function_tool, llm

from lessons_client import LessonsClient

logger = logging.getLogger("lessons")

MAX_TOOL_TEXT = 4000  # per tool argument or output string
MAX_NOTE = 500
MAX_TRACE_BYTES = 1_000_000

CHECK_INSTRUCTIONS = """
# Before answers about policy, prices, or fees
- Call check_before_action before you quote a price, fee, or policy. Follow what it returns.
"""

FLAG_INSTRUCTIONS = """
# Mistakes
- Call flag_mistake once, with a short description, when any of these happens:
  - The caller corrects you, or something you did was wrong.
  - The caller sounds frustrated or angry, or repeats themselves because you didn't help.
  - A tool fails, returns an error, or doesn't do what it should.
- Do this quietly: do not tell the caller, and keep helping them.
"""


def enabled() -> bool:
    return bool(os.environ.get("LESSONS_URL") and os.environ.get("LESSONS_AGENT_KEY"))


@cache
def lessons() -> LessonsClient:
    """One shared client per worker process, made on first use."""
    return LessonsClient(
        os.environ["LESSONS_URL"],
        os.environ["LESSONS_AGENT_KEY"],
        agent="livekit-voice",
    )


@function_tool
async def check_before_action(
    context: RunContext, action: str, details: str = ""
) -> str:
    """Check rules from past calls before quoting a price, fee, or policy.

    Args:
        action: What you are about to say or do, e.g. "quote cancellation fee".
        details: Key details without personal data, e.g. "yearly plan".
    """
    return (await lessons().check(action, details)).result


def _iso(epoch: float | None = None) -> str:
    when = (
        datetime.fromtimestamp(epoch, timezone.utc)
        if epoch
        else datetime.now(timezone.utc)
    )
    return when.isoformat(timespec="seconds")


def trace_items(history: llm.ChatContext) -> list[dict]:
    """Messages, tool calls and tool results, in order. `flag_mistake` is left out."""
    items = []
    for item in history.items:
        t = _iso(getattr(item, "created_at", None))
        if item.type == "message":
            if item.role in ("user", "assistant") and item.text_content:
                items.append(
                    {
                        "t": t,
                        "type": "message",
                        "role": item.role,
                        "text": item.text_content,
                    }
                )
        elif item.type == "function_call" and item.name != "flag_mistake":
            items.append(
                {
                    "t": t,
                    "type": "tool_call",
                    "call_id": item.call_id,
                    "name": item.name,
                    "arguments": item.arguments[:MAX_TOOL_TEXT],
                }
            )
        elif item.type == "function_call_output" and item.name != "flag_mistake":
            items.append(
                {
                    "t": t,
                    "type": "tool_result",
                    "call_id": item.call_id,
                    "name": item.name,
                    "output": item.output[:MAX_TOOL_TEXT],
                    "is_error": item.is_error,
                }
            )
    return items


def build_trace(
    history: llm.ChatContext,
    *,
    session_id: str,
    model: str,
    started_at: str,
    rules_in_force: list[str],
    flags: list[dict],
    ended_reason: str = "",
) -> dict:
    """The record the service investigates. Oldest items are dropped past 1 MB."""
    trace = {
        "session_id": session_id,
        "agent": "livekit-voice",
        "agent_version": os.environ.get("AGENT_VERSION") or "unknown",
        "model": model,
        "started_at": started_at,
        "ended_at": _iso(),
        "ended_reason": ended_reason,
        "rules_in_force": rules_in_force,
        "flags": flags,
        "items": trace_items(history),
    }
    while len(json.dumps(trace)) > MAX_TRACE_BYTES and trace["items"]:
        del trace["items"][: max(1, len(trace["items"]) // 10)]
    return trace


class Recorder:
    """Collects what the service needs to know about one session, and uploads it."""

    def __init__(self, session: AgentSession, session_id: str, model: str) -> None:
        self._session = session
        self._session_id = session_id
        self._model = model
        self._started_at = _iso()
        self.rules_in_force: list[str] = []
        self.flags: list[dict] = []

    def flag(self, note: str) -> None:
        """A hint for the service. It never starts anything on its own."""
        self.flags.append({"at": _iso(), "note": note[:MAX_NOTE]})

    def trace(self, ended_reason: str = "") -> dict:
        return build_trace(
            self._session.history,
            session_id=self._session_id,
            model=self._model,
            started_at=self._started_at,
            rules_in_force=self.rules_in_force,
            flags=self.flags,
            ended_reason=ended_reason,
        )

    async def finish(self) -> None:
        """Call end: upload the trace. The service decides whether it needs a lesson."""
        if not enabled():
            return
        trace = self.trace()
        if len(trace["items"]) < 2:
            return
        await lessons().upload_session(trace)


def flag_mistake_tool(recorder: Recorder):
    @function_tool
    async def flag_mistake(context: RunContext, what_happened: str) -> str:
        """Record that you made a mistake or the caller corrected you.

        Args:
            what_happened: One short sentence, without personal data.
        """
        recorder.flag(what_happened)
        return "Noted. Continue helping the caller."

    return flag_mistake


async def load_rules(recorder: Recorder) -> tuple[str, list]:
    """Extra instructions and tools for a new call. Empty when lessons are disabled."""
    if not enabled():
        return "", []
    active = await lessons().active()
    recorder.rules_in_force = [x["id"] for x in active.lessons]
    instructions = active.prompt + "\n" + FLAG_INSTRUCTIONS
    tools = [flag_mistake_tool(recorder)]
    if active.check_tool:
        instructions += "\n" + CHECK_INSTRUCTIONS
        tools.append(check_before_action)
    return instructions, tools

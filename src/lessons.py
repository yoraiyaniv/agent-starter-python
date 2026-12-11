"""Connects the agent to the lessons service.

Three pieces (see lessons-service/README.md in talmoffie/ai-club-startup):
1. Call start: approved rules are added to the instructions.
2. During the call: an optional `check_before_action` tool, which a person turns on
   per company. Risky tools should call `lessons().check(...)` inside their own code.
3. Mistakes: the LLM can call `flag_mistake` mid-call, and at call end a draft is made
   if none was. Drafts wait for a person to approve them (one draft per call).

Disabled (no-ops) when LESSONS_URL or LESSONS_AGENT_KEY is not set.
"""

import asyncio
import json
import logging
import os
from functools import cache

from livekit.agents import AgentSession, RunContext, function_tool, inference, llm

from lessons_client import LessonsClient

logger = logging.getLogger("lessons")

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

DRAFT_PROMPT = """You review a support call and write at most one rule, only if \
the agent made a mistake or a customer had to correct it. Most calls need no rule.

Reply with JSON only. If there is no rule: {"rule": null}
Otherwise: {"rule": {"title": "<imperative sentence>", "when": "<situation it applies to>", \
"why": "<what went wrong>", "triggers": ["<up to 6 short keywords>"], \
"evidence": "<short quote or summary>"}}

{note}Never include names, phone numbers, emails, addresses or other personal data.

Transcript (tool calls and results are included; a tool ERROR or a result that \
contradicts what the agent told the caller is a mistake worth a rule):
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


MAX_TOOL_TEXT = 500


def transcript_lines(history: llm.ChatContext) -> list[str]:
    """Messages plus tool calls and their results (errors marked), in order."""
    lines = []
    for item in history.items:
        if item.type == "message":
            if item.role in ("user", "assistant") and item.text_content:
                lines.append(f"{item.role}: {item.text_content}")
        elif item.type == "function_call" and item.name != "flag_mistake":
            lines.append(f"tool call {item.name}: {item.arguments[:MAX_TOOL_TEXT]}")
        elif item.type == "function_call_output" and item.name != "flag_mistake":
            status = "ERROR" if item.is_error else "result"
            lines.append(f"tool {status} {item.name}: {item.output[:MAX_TOOL_TEXT]}")
    return lines


class Drafter:
    """Turns a call's transcript into at most one draft rule per call."""

    def __init__(self, session: AgentSession, source: str) -> None:
        self._session = session
        self._source = source
        self._started = False
        self._task: asyncio.Task | None = None

    def flag(self, note: str) -> None:
        """Mid-call trigger. Drafts in the background, once per call."""
        if self._started:
            return
        self._started = True
        self._task = asyncio.create_task(self._draft(note))

    async def finish(self) -> None:
        """Call end. Waits for a flagged draft, or drafts now if nothing was flagged."""
        if self._task:
            await self._task
        elif not self._started:
            self._started = True
            await self._draft("")

    async def _draft(self, note: str) -> None:
        lines = transcript_lines(self._session.history)
        if len(lines) < 2:
            return
        try:
            hint = f"The agent flagged a mistake: {note}\n\n" if note else ""
            ctx = llm.ChatContext()
            ctx.add_message(
                role="user",
                content=DRAFT_PROMPT.format(note=hint) + "\n".join(lines),
            )
            raw = (
                await inference.LLM(model="google/gemma-4-31b-it")
                .chat(chat_ctx=ctx)
                .collect()
            )
            text = (raw.text or "").strip().removeprefix("```json").removesuffix("```")
            rule = json.loads(text).get("rule")
            if not rule:
                return
            await lessons().draft(
                title=rule["title"],
                when=rule.get("when", ""),
                why=rule.get("why", ""),
                triggers=rule.get("triggers"),
                evidence=rule.get("evidence", ""),
                source=self._source,
            )
        except Exception:
            logger.exception("could not draft a lesson from the call")


def flag_mistake_tool(drafter: Drafter):
    @function_tool
    async def flag_mistake(context: RunContext, what_happened: str) -> str:
        """Record that you made a mistake or the caller corrected you.

        Args:
            what_happened: One short sentence, without personal data.
        """
        drafter.flag(what_happened)
        return "Noted. Continue helping the caller."

    return flag_mistake


async def load_rules(drafter: Drafter) -> tuple[str, list]:
    """Extra instructions and tools for a new call. Empty when lessons are disabled."""
    if not enabled():
        return "", []
    active = await lessons().active()
    instructions = active.prompt + "\n" + FLAG_INSTRUCTIONS
    tools = [flag_mistake_tool(drafter)]
    if active.check_tool:
        instructions += "\n" + CHECK_INSTRUCTIONS
        tools.append(check_before_action)
    return instructions, tools

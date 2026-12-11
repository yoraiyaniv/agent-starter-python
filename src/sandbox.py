"""Sandbox: replays a failing session on the exact agent config that produced it.

Run it as its own process (`uv run src/sandbox.py`), separate from the live agent. The
lessons service calls POST /run with scripted user turns and recorded tool outputs. The
sandbox
- fetches the agent config by id and builds the agent from THAT, not from current code,
  and refuses to run if the stored config does not hash to the requested id,
- gets its lessons from the service with the test id, so the service decides whether the
  candidate lesson is in the bank (and records whether matching surfaced it),
- gives the model the recorded tool schemas, with every tool a stand-in that returns the
  recorded outputs. It imports none of the real tools, so no real account can be reached,
- answers with a log of what the agent said and did.

Settings: LESSONS_URL, LESSONS_AGENT_KEY (the same agent key as the live agent),
SANDBOX_SECRET (the service sends it as a bearer token), PORT (default 8081).
"""

import asyncio
import difflib
import hmac
import logging
import os
import time
from importlib.metadata import version

from aiohttp import web
from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentSession,
    ToolError,
    function_tool,
    inference,
    llm,
)
from livekit.agents.utils import http_context
from livekit.agents.voice import io

from lessons import RULES_SLOT, _iso, config_id, enabled, lessons, trace_items

load_dotenv(".env.local")
logger = logging.getLogger("sandbox")

RATE, CHUNK = 24000, 480  # microphone: 24 kHz mono, 20 ms frames
SETTLE_TIMEOUT = 40.0  # per turn
START_WAIT = 3.0  # the model session needs a moment before it can hear
HEARD_MIN_RATIO = 0.8
TTS_MODEL = os.environ.get("SANDBOX_TTS_MODEL") or "fishaudio/s2.1-pro"
TTS_VOICE = os.environ.get("SANDBOX_TTS_VOICE") or "fa4c9eb3dccc4806b382b40d61c6b10a"
MAX_PARALLEL_RUNS = 3
DEFAULT_MAX_TURNS = 12
DEFAULT_DEADLINE = 90.0


def compose_instructions(config: dict, rules_prompt: str) -> str:
    """The prompt the live agent had: its own instructions, then what lessons.py added."""
    template = config.get("lessons_template", "")
    if template:
        return (
            config["instructions"] + "\n\n" + template.replace(RULES_SLOT, rules_prompt)
        )
    return config["instructions"] + (f"\n\n{rules_prompt}" if rules_prompt else "")


def make_tools(
    config: dict,
    stubs: list[dict],
    test_id: str,
    unstubbed: list[str],
    calls: list[dict],
) -> list:
    """One stand-in per recorded tool, with its recorded name, description and schema."""
    queues: dict[str, list[dict]] = {}
    for stub in stubs:
        queues.setdefault(stub["name"], []).append(stub)

    tools = []
    for schema in config["tools"]:
        raw_schema = {k: schema[k] for k in ("name", "description", "parameters")}
        tools.append(
            _stand_in(
                raw_schema, queues.get(schema["name"], []), test_id, unstubbed, calls
            )
        )
    return tools


def _stand_in(
    schema: dict,
    queue: list[dict],
    test_id: str,
    unstubbed: list[str],
    calls: list[dict],
):
    name = schema["name"]

    @function_tool(raw_schema=schema)
    async def stand_in(raw_arguments: dict) -> str:
        if name == "flag_mistake":
            return "Noted. Continue helping the caller."
        if name == "check_before_action":
            # The one real call: matching must run for real, against the test's bank.
            result = await lessons().check(
                raw_arguments.get("action", ""),
                raw_arguments.get("details", ""),
                test_id,
            )
            calls.append(
                {
                    "t": _iso(),
                    "type": "lessons_call",
                    "endpoint": "check",
                    "lesson_ids": result.lesson_ids,
                    "ok": result.ok,
                }
            )
            return result.result
        if not queue:
            unstubbed.append(name)
            raise ToolError("This tool is unavailable in the test.")
        stub = queue.pop(0)
        if stub.get("is_error"):
            raise ToolError(stub.get("output", ""))
        return stub.get("output", "")

    return stand_in


class SpeechInput(io.AudioInput):
    """A microphone: silence, or speech queued with `speak`, paced like real time.

    A full-duplex model such as gpt-live-1 runs on the clock of its incoming audio, and
    only delegates work to its tool-calling backend after it HEARS a request. Typed turns
    never trigger that, so each recorded user turn is spoken to it with TTS. The voice
    only has to be understood: the model's own transcript of what it heard is compared
    with the original text.
    """

    def __init__(self) -> None:
        super().__init__(label="speech")
        self._queue: list[bytes] = []

    async def __anext__(self) -> rtc.AudioFrame:
        await asyncio.sleep(0.02)
        data = self._queue.pop(0) if self._queue else bytes(CHUNK * 2)
        return rtc.AudioFrame(
            data=data,
            sample_rate=RATE,
            num_channels=1,
            samples_per_channel=CHUNK,
        )

    async def speak(self, tts: inference.TTS, text: str) -> None:
        """Queue the speech, and return once it has been played into the session."""
        pcm, resampler = bytearray(), None
        async for audio in tts.synthesize(text):
            frame = audio.frame
            if (frame.sample_rate, frame.num_channels) == (RATE, 1):
                frames = [frame]
            else:
                resampler = resampler or rtc.AudioResampler(
                    frame.sample_rate, RATE, num_channels=frame.num_channels
                )
                frames = resampler.push(frame)
            pcm += b"".join(bytes(f.data) for f in frames)
        if resampler:
            pcm += b"".join(bytes(f.data) for f in resampler.flush())
        step = CHUNK * 2
        self._queue += [
            bytes(pcm[i : i + step]).ljust(step, b"\0")
            for i in range(0, len(pcm), step)
        ]
        while self._queue:
            await asyncio.sleep(0.05)


class NullAudioOutput(io.AudioOutput):
    """Swallows the model's speech and reports it as fully played."""

    def __init__(self) -> None:
        super().__init__(
            label="null",
            capabilities=io.AudioOutputCapabilities(pause=False),
            sample_rate=None,
        )
        self._pushed = 0.0

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)
        self._pushed += frame.duration

    def flush(self) -> None:
        super().flush()
        pushed, self._pushed = self._pushed, 0.0
        self.on_playback_finished(playback_position=pushed, interrupted=False)

    def clear_buffer(self) -> None:
        pass


async def settle(session: AgentSession, agent: Agent, quiet: float = 4.0) -> None:
    """Wait until the agent is done with a turn.

    A model like gpt-live-1 hands tool work to a backend that runs in the background and
    speaks about the result when it is done. Without waiting, the next turn (or the end of
    the run) would cut that work off, and its tool calls would be missing from the log.
    Done means: no background work, and nothing new in the history for `quiet` seconds.
    """
    last, quiet_since = len(session.history.items), time.monotonic()
    for _ in range(int(SETTLE_TIMEOUT / 0.25)):
        await asyncio.sleep(0.25)
        try:
            busy = agent.duplex_session.background_work_running
        except RuntimeError:  # not a duplex model: the turn has already finished
            return
        size = len(session.history.items)
        if busy or size != last:
            last, quiet_since = size, time.monotonic()
        elif time.monotonic() - quiet_since >= quiet:
            return


def _words(text: str) -> list[str]:
    return "".join(c.lower() if c.isalnum() else " " for c in text).split()


def check_heard(
    history: llm.ChatContext, turns: list[str], warnings: list[str]
) -> None:
    """Warn when the model's transcript of a spoken turn differs from the original text.

    The transcript of a turn can land in the history after the model has started
    answering, so this runs once at the end, matching user messages to turns in order.
    """
    heard = [
        m.text_content
        for m in history.messages()
        if m.role == "user" and m.text_content
    ]
    for i, said in enumerate(turns):
        got = heard[i] if i < len(heard) else ""
        ratio = difflib.SequenceMatcher(None, _words(said), _words(got)).ratio()
        if ratio < HEARD_MIN_RATIO:
            warnings.append(
                f"turn {i + 1}: the model heard {got!r} instead of {said!r}"
            )


async def converse(
    config: dict,
    instructions: str,
    tools: list,
    turns: list[str],
    warnings: list[str],
) -> tuple[list[dict], str]:
    """Run the scripted turns on the recorded model. Returns trace items and end reason.

    A realtime model hears each turn spoken. Any other model is sent the text.
    """
    session = AgentSession(llm=config["model"])
    realtime = isinstance(session.llm, llm.RealtimeModel)
    if realtime:
        mic = SpeechInput()
        session.input.audio = mic
        session.output.audio = NullAudioOutput()
    agent = Agent(instructions=instructions, tools=tools)
    async with http_context.open(), session:
        await session.start(agent)
        if realtime:
            await asyncio.sleep(START_WAIT)
            tts = inference.TTS(model=TTS_MODEL, voice=TTS_VOICE)
        for text in turns:
            if not realtime:
                await session.run(user_input=text)
            else:
                before = len(session.history.items)
                await mic.speak(tts, text)
                await _wait_for_reply(session, before)
            await settle(session, agent)
    if realtime:
        check_heard(session.history, turns, warnings)
    return trace_items(session.history), "turns_done"


async def _wait_for_reply(session: AgentSession, since: int) -> None:
    """Wait until the model has started answering the turn just spoken."""
    for _ in range(int(SETTLE_TIMEOUT / 0.25)):
        await asyncio.sleep(0.25)
        new = session.history.items[since:]
        if any(i.type == "message" and i.role == "assistant" for i in new):
            return


def to_log(items: list[dict], calls: list[dict]) -> list[dict]:
    log = []
    for item in items:
        if item["type"] == "message":
            log.append({"t": item["t"], "type": item["role"], "text": item["text"]})
        else:
            log.append({k: v for k, v in item.items() if k != "call_id"})
    return sorted([*log, *calls], key=lambda entry: entry["t"])


async def run_test(request: dict) -> dict:
    """Run one test. Never raises: a failure comes back as status "error"."""
    test_id, wanted = request["test_id"], request["config_id"]
    result = {
        "test_id": test_id,
        "config_id": wanted,
        "status": "error",
        "log": [],
        "ended_reason": "agent_error",
        "unstubbed_tool_calls": [],
        "warnings": [],
    }
    try:
        client = lessons()
        config = await client.get_config(wanted)
        if config_id(config) != wanted:
            result["error"] = "the stored config does not match the requested config_id"
            return result
        if config["model_options"]:
            result["error"] = "model_options are not supported by the sandbox yet"
            return result
        if config["livekit_agents"] != version("livekit-agents"):
            result["warnings"].append(
                f"config was recorded on livekit-agents {config['livekit_agents']}, "
                f"the sandbox runs {version('livekit-agents')}"
            )

        active = await client.active_for_test(test_id)
        calls = [
            {
                "t": _iso(),
                "type": "lessons_call",
                "endpoint": "active",
                "lesson_ids": [x["id"] for x in active.lessons],
                "ok": True,
            }
        ]
        unstubbed: list[str] = []
        tools = make_tools(
            config, request.get("tool_stubs", []), test_id, unstubbed, calls
        )
        instructions = compose_instructions(config, active.prompt)

        max_turns = int(request.get("max_turns", DEFAULT_MAX_TURNS))
        turns = [t["text"] for t in request["turns"]][:max_turns]
        deadline = float(request.get("deadline_seconds", DEFAULT_DEADLINE))
        try:
            items, ended = await asyncio.wait_for(
                converse(config, instructions, tools, turns, result["warnings"]),
                timeout=deadline,
            )
            if len(request["turns"]) > max_turns:
                ended = "max_turns"
        except asyncio.TimeoutError:
            items, ended = [], "timeout"

        result.update(
            status="ok",
            ended_reason=ended,
            log=to_log(items, calls),
            unstubbed_tool_calls=unstubbed,
        )
    except Exception as e:
        logger.exception("sandbox test %s failed", test_id)
        result["error"] = f"{type(e).__name__}: {e}"[:500]
    return result


_slots = asyncio.Semaphore(MAX_PARALLEL_RUNS)


async def handle_run(request: web.Request) -> web.Response:
    secret = os.environ["SANDBOX_SECRET"]
    sent = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not hmac.compare_digest(sent.encode(), secret.encode()):
        raise web.HTTPUnauthorized()
    try:
        body = await request.json()
        body["test_id"], body["config_id"], body["turns"]
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(
            text="test_id, config_id and turns are required"
        ) from None
    async with _slots:
        return web.json_response(await run_test(body))


def make_app() -> web.Application:
    app = web.Application()
    app.add_routes([web.post("/run", handle_run)])
    return app


if __name__ == "__main__":
    if not (os.environ.get("SANDBOX_SECRET") and enabled()):
        raise SystemExit("Set SANDBOX_SECRET, LESSONS_URL and LESSONS_AGENT_KEY first.")
    web.run_app(make_app(), port=int(os.environ.get("PORT", 8081)))

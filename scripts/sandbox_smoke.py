"""Smoke test: run the sandbox against a real model, with a stub lessons service.

    uv run --python 3.13 python scripts/sandbox_smoke.py [model]

Needs LiveKit credentials in .env.local (`lk app env -w`). It builds the real agent's
config, serves it from a stub lessons service, starts src/sandbox.py, sends one test with
two spoken turns and recorded tool outputs, and prints the log. TURNS='["...", "..."]'
overrides the turns. Costs a little LiveKit Inference usage, takes 1 to 3 minutes.
"""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import aiohttp
from aiohttp import web

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import lessons  # noqa: E402
from agent import Assistant  # noqa: E402

MODEL = sys.argv[1] if len(sys.argv) > 1 else "openai/gpt-live-1"
RULES = (
    "# Lessons from past calls\n\n- If a Moodle or SAP tool fails, tell the student "
    "plainly that it failed and offer to retry. Never say it worked. "
    "(when: a tool returns an error)"
)
DEFAULT_TURNS = [
    "Hi, please log me in and show my grades for course two three four one one one.",
    "Okay, so what is my grade?",
]
STUBS = [
    {"name": "technion_login", "output": "{'status': 'logged_in'}"},
    {"name": "sap_grades", "output": "error: session expired", "is_error": True},
]

recorder = lessons.Recorder(None, "smoke", MODEL)
recorder.rules_prompt = RULES
extra = RULES + "\n" + lessons.FLAG_INSTRUCTIONS
agent = Assistant(extra, [lessons.flag_mistake_tool(recorder)])
CONFIG = lessons.build_config(agent, MODEL, extra, RULES)
CONFIG_ID = lessons.config_id(CONFIG)


async def get_config(_: web.Request) -> web.Response:
    return web.json_response(CONFIG)


async def active(request: web.Request) -> web.Response:
    print("  [stub] active, test header:", request.headers.get("X-Lessons-Test"))
    return web.json_response(
        {
            "prompt": RULES,
            "total": 1,
            "all_in_prompt": True,
            "check_tool": False,
            "lessons": [{"id": "les_candidate", "title": "t", "when": "w"}],
        }
    )


async def check(_: web.Request) -> web.Response:
    return web.json_response({"check_id": "c", "lessons": [], "result": "none"})


async def main() -> None:
    print("config", CONFIG_ID, CONFIG["model"], len(CONFIG["tools"]), "tools")
    app = web.Application()
    app.add_routes(
        [
            web.get(f"/v1/agent-configs/{CONFIG_ID}", get_config),
            web.get("/v1/lessons/active", active),
            web.post("/v1/check", check),
        ]
    )
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8090).start()

    env = {
        **os.environ,
        "LESSONS_URL": "http://127.0.0.1:8090",
        "LESSONS_AGENT_KEY": "k",
        "SANDBOX_SECRET": "s",
        "PORT": "8091",
    }
    proc = subprocess.Popen(
        ["uv", "run", "--python", "3.13", "python", "src/sandbox.py"],
        cwd=REPO,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        await asyncio.sleep(6)
        turns = json.loads(os.environ.get("TURNS", "null")) or DEFAULT_TURNS
        body = {
            "test_id": "tst_smoke",
            "config_id": CONFIG_ID,
            "mode": "with_rule",
            "turns": [{"text": t} for t in turns],
            "tool_stubs": STUBS,
            "max_turns": 4,
            "deadline_seconds": 200,
        }
        async with (
            aiohttp.ClientSession() as http,
            http.post(
                "http://127.0.0.1:8091/run",
                json=body,
                headers={"Authorization": "Bearer s"},
                timeout=aiohttp.ClientTimeout(total=240),
            ) as r,
        ):
            print("HTTP", r.status)
            print(json.dumps(await r.json(), indent=2, ensure_ascii=False))
    finally:
        proc.terminate()
        try:
            out = proc.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            proc.kill()
            out = proc.communicate()[0]
        print("--- sandbox output (tail) ---")
        print("\n".join(out.strip().splitlines()[-15:]))
        await runner.cleanup()


asyncio.run(main())

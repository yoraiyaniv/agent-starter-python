# Lessons loop: handoff

Status as of 2026-12-16. Read this first. It says what exists, what has and has not been
run, what we learned the hard way, and what to do next.

## The idea

A support agent makes a mistake on a call. We want "one mistake, never again": a lesson,
approved by a person, that every later call follows.

The agent that made the mistake is the wrong author of the lesson, so it only **reports**.
A **lessons service** (Tal's repo, `talmoffie/ai-club-startup`, folder `lessons-service/`)
investigates, writes a candidate lesson, and **tests it** by replaying the original
session on a **sandbox** copy of this agent, once without the lesson and once with it. The
test includes the lesson in the service's matching, so we also learn whether it is
**detected**. A person approves it only after that.

```
live agent --uploads trace--> lessons service --test request--> sandbox (this repo)
                                 |  investigator + judge            |  same model + config,
                                 |  keeps lessons, review page      |  stand-in tools
                                 +<------------ log ----------------+
```

## What is in this repo

| Path | What it does |
| --- | --- |
| `src/lessons.py` | Live-agent side. `load_rules` adds approved rules to the instructions. `Recorder` collects the session and, at call end, registers the config and uploads the trace. `flag_mistake` only marks the trace. `build_config` / `config_id` define the agent's config and its hash. |
| `src/lessons_client.py` | Copy of the service's client, plus `upload_session`, `register_config`, `get_config`, `active_for_test`, and an `X-Lessons-Test` header on `check`. Tal's copy needs the same methods. |
| `src/sandbox.py` | Separate process (`uv run src/sandbox.py`). `POST /run` replays a session on the exact recorded config. Never imports the real tools (a test enforces this). |
| `src/agent.py` | The Technion agent, now with the recorder wired in. |
| `scripts/sandbox_smoke.py` | Runs the sandbox on the real model against a stub service. Needs LiveKit credentials in `.env.local`. |
| `tests/test_lessons.py`, `tests/test_sandbox.py` | 16 unit tests, no network. |
| `docs/lessons-loop/service-brief*.md` | The instructions given to Tal's agent: the main brief, a follow-up with corrections, and a reply to its report. |

Design and rationale: the spec in Docs, https://claude.ai/artifact/Dexbn8GJd4vY23JFtHq4FX
(sections 7 and 8 there are **out of date**: they describe a LiveKit dispatch protocol and an
LLM-simulated caller. Both were replaced by the HTTP sandbox below).

## How it works

**Config id.** `build_config` records the model, the agent's own instructions, a
`lessons_template` (what lessons.py appends, with the rules block replaced by `{{RULES}}`),
the tool schemas, and the `livekit-agents` version. `config_id` is `cfg_` plus 16 hex chars
of a SHA-256 of it. Rules, times and the git sha are left out, so the same agent always has
the same id. The agent registers the config once per process (`PUT /v1/agent-configs/{id}`)
and every trace carries only the id. A test names a `config_id` so it runs on the model and
prompt that failed.

**Trace.** At call end the recorder uploads `POST /v1/sessions` with messages, tool calls and
results, flags, the ids of the rules in force, and the `config_id`. Max 1 MB; oldest items
are dropped first. Nothing happens if `LESSONS_URL` or `LESSONS_AGENT_KEY` is unset.

**Sandbox request** (from the service, bearer `SANDBOX_SECRET`):
`{test_id, config_id, mode, turns:[{text}], tool_stubs:[{name, output, is_error}], max_turns, deadline_seconds}`.
It fetches the config, **re-hashes it and refuses to run if it does not match the id**,
rebuilds the exact prompt, gets lessons from the service with the `X-Lessons-Test` header
(so the service decides whether the candidate is in the bank, and records whether matching
surfaced it), replaces every tool with a stand-in that returns the recorded outputs in
order, and runs the turns. The answer is a log (`user`, `assistant`, `tool_call`,
`tool_result`, `lessons_call`), `unstubbed_tool_calls`, `warnings`, and `status`/`error`.
`mode` is ignored: the service controls what the lessons endpoints return per test id.

## What was verified, and how

- 16 unit tests pass and ruff is clean.
- **Run on the real model** (`openai/gpt-live-1`, real Technion config, stub service): the
  hash check passes, the test header reaches the service, the candidate comes back in the
  `active` call, the model calls `technion_login` and `sap_grades` with the recorded error
  and tells the caller about the failure. Two full runs, both fine.

## What was NOT verified

- Nothing has run against the real lessons service. Tal's agent reports the service side is
  built (investigator, test loop, judge, review page) but says nothing has run against a
  real sandbox, LLM endpoint or agent either. The first integration run will find problems.
- `check_before_action` with a real `/v1/check` and the candidate surfacing through matching:
  the model never called the check tool in either real run.
- Run-to-run variance. The model is not deterministic; two runs is not a measurement.
- The merged agent on a live call (the MFA auto-submit and the recorder together).
- `model_options` is always `{}`, so GPT-Live backend options are not captured in the
  config, and the sandbox refuses configs that set them.

## Things we learned (read before changing the sandbox)

1. **GPT-Live runs on the clock of its incoming audio.** With no microphone it never speaks,
   even when asked (`RealtimeError: the model did not start speaking when asked`). The
   sandbox gives it a paced microphone (silence when idle) and a null speaker.
2. **Typed turns do not trigger tool calls.** The plugin delivers a typed turn as a "reply to
   the caller now" instruction, so the voice model answers in its own words and never hands
   the work to its tool-calling backend. Of about 11 typed probes, 1 called a tool. Forcing
   `duplex_session.delegate()` did not help either. Spoken turns worked 2 of 2 and in the
   full sandbox runs. So the sandbox **speaks each recorded user turn with TTS**
   (`SANDBOX_TTS_MODEL`, default `fishaudio/s2.1-pro`); the voice only needs to be
   understood. It compares the model's own transcript with the original text and adds a
   warning when they differ. Non-realtime models are sent the text.
3. **Tool work is asynchronous.** The backend runs in the background and speaks about the
   result when done, so the sandbox waits (no background work, and 4 s with nothing new in
   the history) after each turn.
4. **The agent calls tools more often than the recording did** (it logs in again). Extra calls
   get "This tool is unavailable in the test." and are listed in `unstubbed_tool_calls`.
5. **The Technion agent sets no delegation guidance and no backend instructions.** The docs
   say the voice model never sees the tools and needs to be told what to delegate. This may
   already make tool use less reliable on real calls, whatever the sandbox does. Worth
   checking in a live call.
6. TTS outside a worker needs `http_context.open()` (the sandbox does this).
7. The project needs Python < 3.15; this machine's default is 3.15. Use
   `uv run --python 3.13 ...`.

## Known gaps in the sandbox (decided to leave for now)

- Listens on all interfaces (`0.0.0.0:8091`). Do not run it anywhere public.
- No caps on `max_turns`, `deadline_seconds` or request size.
- Default deadline is 90 s but real runs take 1 to 3 minutes; the service sends 180.
- Not deployed, no Dockerfile. It needs its own public HTTPS address and the LiveKit
  credentials as secrets. A deployed LiveKit Cloud agent has no public address; LiveKit's API
  reference lists an `AgentEndpoint` token grant ("non-public HTTP endpoints of an agent")
  that might change this, but we found no docs and the installed SDK has no route API.
- The last assistant message of a run can be cut off (the run closes while the model talks).
- Runs are slow (1 to 3 minutes for two turns) and use LiveKit Inference.

## Decisions made on the service side (answers sent to Tal's agent)

Retest uses the newest config for the same agent (parameter to pick the original), and the
old stale verification is kept as history. Assistant log chunks are joined with no
separator, then whitespace is collapsed. A judge that falls back to the investigator's
model is recorded as such. Sessions without a `config_id` end in verification `error`.
Off-script runs (the model misheard a turn) are re-run and not counted. Unstubbed tool calls
do not fail a run by themselves. See `service-brief-followup.md` and `service-brief-reply.md`.

## Housekeeping

- `lk app env -w` created an API key (`APIS4gWgv6impVC`) on the "Hyper.sc demo" LiveKit
  project, stored in the gitignored `.env.local`. Revoke it in the dashboard when done.
- `uv.lock` is deliberately not committed (the README says the template does not track it).
- The earlier PR #2 merged before its later commits; PR #3 brought them in.

## Next steps, in order

1. Open Tal's PR against `lessons-service` and read it. Confirm the follow-up checklist in
   `service-brief-reply.md` (agent-key `GET /v1/agent-configs`, byte-identical config,
   off-script re-runs, joined chunks, 180 s deadline, background jobs).
2. Put the sandbox somewhere reachable (a small container, or a tunnel for a first test) with
   `LESSONS_URL`, `LESSONS_AGENT_KEY`, `SANDBOX_SECRET`, LiveKit credentials. Bind it to
   localhost or a private network and cap `max_turns` and `deadline_seconds` first.
3. Run one real loop end to end on a hand-made failed session, and watch whether the
   candidate is detected through a real `/v1/check`.
4. Run the baseline 5 to 10 times on a known mistake to measure how often it reproduces;
   that rate tells us how faithful the replay is.
5. Check the Technion agent's delegation behavior in a live call (finding 5).
6. Only then: side-effect checks on unrelated sessions and judge calibration (phase 5).

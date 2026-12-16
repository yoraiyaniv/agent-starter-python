# Follow-up to the earlier brief: corrections and what we learned from running the sandbox

You already have the main brief ("build the investigator + sandbox test loop"). The agent
side is now built and has been run against the real production model (openai/gpt-live-1)
with a stub of your service. This follow-up CORRECTS and REFINES the main brief. Where it
conflicts with the main brief, this follow-up wins. Everything else in the main brief
stands, including the phases and the privacy rules.

## 1. Corrections to the main brief

1. GET /v1/agent-configs/{config_id} must also accept the AGENT key (own tenant only), not
   only the admin key. The sandbox has only the agent key and reads the config back with it.

2. Config JSON shape has one more field. Store it exactly as received:
   {"model": "openai/gpt-live-1", "model_options": {}, "instructions": "...",
    "lessons_template": "...", "tools": [{"name","description","parameters"}],
    "livekit_agents": "1.9.2"}
   - `instructions` is the agent's own prompt.
   - `lessons_template` is what the lessons code appends after it, with the approved-rules
     block replaced by the literal string {{RULES}}. The sandbox rebuilds the exact prompt
     from these two fields. You never need to interpret them.

3. IMPORTANT, config storage: store the config as the JSON document you received and
   return it unchanged. The sandbox re-hashes what you return and REFUSES to run if it does
   not hash to the requested config_id. So do not normalize, reorder-and-drop, trim,
   coerce types, or remove null/empty values. Store the raw JSON text (or a lossless JSON
   column) and return it as is. Test this: PUT a config, GET it, compare equal.

4. Trace details to accept (what the agent actually sends at POST /v1/sessions):
   {"session_id","agent","agent_version","config_id","model","started_at","ended_at",
    "ended_reason","rules_in_force","flags","items"}
   - `ended_reason` is currently an empty string. Accept any string; do not validate it
     against an enum.
   - Item `t` is ISO 8601 with milliseconds and a UTC offset.
   - Tool items carry `call_id`. A call to the `check_before_action` tool appears as an
     ordinary tool_call / tool_result pair with that name (there is no separate `check`
     item type).
   - User message text comes from the model's own speech transcript, so it often starts
     with a space and spells numbers out ("two three four one one one"). Trim for display
     only; keep the original text when you build `turns`.

## 2. Sandbox behavior you must design for (all observed on the real model)

Request and response are as in the main brief. These details are new:

- Response also has "warnings": [strings] and, when status is "error", "error": "text".
  `ended_reason` values: turns_done | max_turns | timeout | agent_error.
- The sandbox ignores `mode`. YOU decide what the lessons endpoints return for the test_id
  (snapshot only for baseline, snapshot plus candidate for with_rule). The sandbox just
  forwards the X-Lessons-Test header on GET /v1/lessons/active (once, at the start of the
  run) and on POST /v1/check (each time the agent calls its check_before_action tool).
- The tools the model sees come from the RECORDED config, not from the `check_tool`
  setting returned by /v1/lessons/active. Ignore that field for tests.
- Runs are SLOW: about 1 to 3 minutes for a two-turn replay, because the sandbox speaks
  each user turn aloud (TTS) to the model and then waits for the model's background tool
  work to finish. A full investigation (3 baseline + 3 with-rule runs per round, up to 3
  rounds) can take 10 to 30 minutes.
  - Run investigations as BACKGROUND JOBS, never inside an HTTP request.
  - Set the sandbox call timeout to deadline_seconds + 30, and send deadline_seconds = 180
    (the sandbox default of 90 is too short for longer sessions).
  - Test expiry (the 15 minutes in the main brief) must cover the whole run. Make it
    deadline_seconds + 5 minutes.
  - The sandbox runs at most 3 requests at once and queues the rest. Do not send more than
    3 at a time.
- Results vary from run to run (it is a live model). This is why we run 3 samples per
  side. Never decide anything from a single run.
- Why turns are spoken: a full-duplex voice model only hands work to its tool-calling
  backend after it HEARS a request. Typed text never triggered tool calls in our tests. So
  the sandbox speaks each recorded user turn. Consequence for you: the sandbox checks the
  model's own transcript of each spoken turn against the original text and adds a warning
  such as "turn 2: the model heard '...' instead of '...'" when they differ. Treat any run
  with such a warning as OFF SCRIPT: do not count it for or against the lesson, and
  re-run it (max 2 extra attempts per sample).

## 3. The log format, as it really looks

Chronological list, each entry has "t" (ISO, ms). Types:
  {"type":"lessons_call","endpoint":"active"|"check","lesson_ids":[...],"ok":true}
  {"type":"user","text":" Hi, please log me in ..."}            (as the model heard it)
  {"type":"assistant","text":"..."}
  {"type":"tool_call","name":"sap_grades","arguments":"{...}"}  (arguments is a JSON string)
  {"type":"tool_result","name":"sap_grades","output":"...","is_error":true}
Things the judge prompt must handle:
  - One spoken reply is often split into SEVERAL consecutive assistant entries (chunks).
    Join consecutive assistant entries before judging.
  - Tool calls can appear BEFORE the assistant's spoken acknowledgement of the request,
    and a tool call can appear after the next user turn started. Judge by order and by
    content, not by turn boundaries.
  - The last assistant entry can end mid-sentence (the run closes while the model is still
    talking). Do not treat a cut-off ending as an error.
  - There is no call_id in the log; pair a tool_call with the next tool_result of the same
    name.
  - The agent's own lessons_call entries are informational only. DETECTION must still be
    read from YOUR request_log for the test_id (the main brief already says so).

## 4. Tool stubs: relax the "on_path" rule

Observed: the agent often calls a tool more times than the recorded session did (for
example it logs in again). The sandbox then answers "This tool is unavailable in the test."
with is_error true and lists the tool in `unstubbed_tool_calls`.
Replace the main brief's rule "on_path is false if unstubbed_tool_calls is non-empty" with:
  - Build tool_stubs from EVERY recorded tool_result, in order, per tool name.
  - An unstubbed call does not fail a run by itself. Give the judge the list and let it
    decide whether the run still reached the point of the original mistake. Only then is
    on_path false. A run that never reaches that point does not count toward either side.
  - If more than half of the runs of one side are off path, finish `unverified` with the
    reason "replay does not reach the mistake", instead of rewriting the rule.

## 5. Small additions to the settings

  - deadline_seconds default 180 (setting: sandbox_deadline_seconds).
  - sandbox_concurrency default 3, never more.
  - max_offscript_retries default 2.

## 6. How to test your side against the real sandbox

The fake sandbox in your tests stays the main tool. When your phases 1 and 3 are done,
Yorai will start the real sandbox and point your service at it:
  - it is `uv run src/sandbox.py` in the agent repo, with env LESSONS_URL (your service),
    LESSONS_AGENT_KEY, SANDBOX_SECRET, and LiveKit credentials (runs on the real model);
  - your tenant settings: sandbox_url = its address, sandbox_secret = the same secret.
Make your service log, per test, the request and the response status and duration (never
the secret), so we can debug the first real run quickly. A request to try by hand:

  curl -X POST $SANDBOX_URL/run -H "Authorization: Bearer $SANDBOX_SECRET" \
       -H "Content-Type: application/json" -d @test.json

where test.json has test_id, config_id (one you registered), turns, tool_stubs,
max_turns, deadline_seconds exactly as in the main brief.

## Deliverable for this follow-up
Apply the corrections in section 1 and the settings in section 5 as part of the phases
you are already building. Add tests for: config returned byte-identical (section 1.3),
the agent-key GET, an off-script run being re-run and not counted, a run with unstubbed
calls that still counts, and joined assistant chunks in the judge input. Then list any
deviation in your final note, as before.

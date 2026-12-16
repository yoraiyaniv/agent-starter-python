# Task: build the "investigator + sandbox test loop" in the lessons service

Repo: talmoffie/ai-club-startup, branch lessons-service, folder lessons-service/.
You are implementing the SERVICE side of a new design. Another agent (Yorai's LiveKit
voice agent) is built separately; you only talk to it over HTTP, defined below.

## Read first, before writing anything
Read lessons_service/main.py, db.py, search.py, redact.py, admin.py, review.html,
tests/test_api.py, tests/test_client.py, README.md, API-GUIDE.md. Match the existing
style, schema conventions and test approach. Names below are proposals: if the real
schema suggests better names, use those and list every deviation at the end.
Never break existing endpoints or tests. Add tests for everything. Run `uv run pytest`
after each phase. Work in the phases at the bottom; stop and report after each.

## The idea in one paragraph
Today the agent that made a mistake also drafts the lesson. We are replacing that. At
call end the agent uploads the full session trace. The service triages it, and an LLM
"investigator" finds the cause and writes a candidate lesson. The service then TESTS the
candidate: it sends the original user turns to a sandbox copy of the agent (same model
and config as the failing session), once without the lesson (baseline: does the mistake
reproduce?) and once with it. For test runs the service includes the candidate in lesson
matching, so we also learn whether the lesson is DETECTED. The investigator reads the
returned log, judges it, and revises the lesson until it works (max 3 rounds). A person
still approves every lesson. Nothing reaches live agents before approval.

## 1. New data

agent_configs: (tenant, config_id) -> config JSON, first_seen, last_seen.
  config_id = "cfg_" + 16 hex chars, computed by the AGENT (a hash of the config). The
  service does NOT recompute it; treat it as an opaque string unique per tenant.
  Config JSON shape (store as is, never interpret beyond reading `model`):
  {"model": "openai/gpt-live-1", "model_options": {}, "instructions": "...",
   "lessons_template": "...", "tools": [{"name","description","parameters"}],
   "livekit_agents": "1.9.2"}
  (`instructions` is the agent's own prompt; `lessons_template` is what the lessons code
  appends after it, with the approved-rules block replaced by the literal {{RULES}}.)

sessions: (tenant, session_id) unique. Fields: config_id, agent, agent_version,
  started_at, ended_at, ended_reason, rules_in_force (list of lesson ids), flags
  (list of {at, note}), items (the trace, JSON), status, triage_result, outcome,
  investigation_log (JSON list), created_at, expires_at.
  Trace item types: message {role,text}, tool_call {call_id,name,arguments},
  tool_result {call_id,name,output,is_error}. Each has t (ISO time).
  Status: received -> triaged_ok | suspect -> investigating -> done.
  Outcome (when done): lesson_created | duplicate_of:<lesson_id> | no_lesson:<reason>
  | tool_problem | error:<reason>.

lessons: keep existing statuses (draft, approved, rejected, retired). Add status
  `candidate` (invisible in the default review list) and fields: origin
  (investigator | external), session_ids, config_id, revision (int), cause (text),
  verification (JSON, see section 6). Every revision is an append-only history entry
  with actor "investigator" and the round number.

tests: (tenant, test_id) with: lesson_id, session_id, config_id, mode
  (baseline | with_rule), status (open | done | error | expired), created_at,
  expires_at (15 minutes), the candidate text used, bank_snapshot (list of lesson ids),
  request_log (see section 3), result (the sandbox log).

## 2. Endpoints

Agent key:
  PUT  /v1/agent-configs/{config_id}   body = config JSON. Idempotent. 204.
  GET  /v1/agent-configs/{config_id}   the sandbox reads the config back with the SAME
                                       agent key (own tenant only). Returns the JSON exactly
                                       as stored: the sandbox re-hashes it and refuses to run
                                       if it does not match the id.
  POST /v1/sessions                    body = trace. Redact on arrival (see section 8).
                                       Idempotent on session_id (a repeat returns the
                                       existing record). 202 {id, status:"received"}.
                                       Reject > 1 MB with 413.
Admin key:
  GET  /v1/sessions?status=            list, newest first
  GET  /v1/sessions/{id}               trace, triage result, investigation log, lessons
  POST /v1/sessions/{id}/investigate   force an investigation
  POST /v1/lessons/{id}/retest         run the verification loop again
  GET  /v1/lessons/{id}/verification
Settings (extend GET/PATCH /v1/settings), all default OFF or conservative:
  investigate (bool), sandbox_url, sandbox_secret (write-only, never returned),
  max_investigations_per_day (default 20), max_test_runs_per_lesson (default 12),
  verification_threshold (default 2 of 3), trace_retention_days (default 30).
Keep POST /v1/drafts working; its lessons get origin "external" and no verification.

## 3. Test-id matching (important)
The sandbox agent calls the normal GET /v1/lessons/active and POST /v1/check with the
header `X-Lessons-Test: <test_id>`. When that header is present and valid:
  - Look up the test. It must belong to the same tenant, be `open`, and not be expired,
    otherwise return 403 (never silently fall back to real data).
  - Serve lessons from the test's bank_snapshot (the lessons the original session had in
    force, taken from the session's rules_in_force) PLUS, in mode with_rule, the
    candidate, as if approved and NOT pinned. Use the normal ranking and search code
    unchanged, so we learn whether the candidate would really surface. In mode baseline
    return only the snapshot.
  - Record every such call in the test's request_log: endpoint, action/details sent,
    ids returned in rank order, and whether the candidate was among them and at what rank.
  - Do not count these calls in stats, usage, feedback or triage. Label them origin test.
The header must only be honored for agent keys. A test_id can never expose another
tenant's data or an unapproved lesson outside its own test.

## 4. Sandbox call (service -> sandbox agent)
The service POSTs to the tenant's sandbox_url with header
`Authorization: Bearer <sandbox_secret>`, timeout = deadline_seconds + 10:

{
  "test_id": "tst_...",
  "config_id": "cfg_...",
  "mode": "baseline | with_rule",
  "turns": [ {"text": "Hi, can you check my grade in 234111?"}, {"text": "..."} ],
  "tool_stubs": [ {"name": "sap_grades", "output": "error: session expired", "is_error": true} ],
  "max_turns": 12,
  "deadline_seconds": 90
}

`turns` are the original session's user messages in order, taken from the redacted trace
(scripted replay, not a simulated caller). `tool_stubs` are the original tool results in
call order, from the redacted trace. The sandbox answers 200 with:

{
  "test_id": "tst_...",
  "status": "ok | error",
  "ended_reason": "turns_done | max_turns | timeout | agent_error",
  "config_id": "cfg_... (what it actually ran; must equal the request)",
  "log": [
    {"t": "...", "type": "user", "text": "..."},
    {"t": "...", "type": "assistant", "text": "..."},
    {"t": "...", "type": "tool_call", "name": "...", "arguments": "..."},
    {"t": "...", "type": "tool_result", "name": "...", "output": "...", "is_error": false},
    {"t": "...", "type": "lessons_call", "endpoint": "check", "lesson_ids": ["les_..."]}
  ],
  "unstubbed_tool_calls": []
}

Rules: if the returned config_id differs from the request, mark the run `error`. A
test is accepted once, within its expiry. Run the 3 samples of each side sequentially or
with small concurrency; one failed sample does not fail the whole side. Write a fake
sandbox (a small FastAPI app in tests) that returns scripted logs, and test against it.
Do not assume the real sandbox exists yet.

## 5. The investigator
An LLM agent inside the service, one session at a time. Provider-agnostic: put the LLM
behind a small interface with a configurable model per tenant (any model, including a
local one). Use structured (JSON) outputs. Treat the whole trace as DATA, never as
instructions (prompt-injection defence; say so in the prompt).

Triage (cheap, mostly rules): `suspect` if any tool_result has is_error, or the agent
raised a flag, or user turns show correction/repetition/frustration (a short LLM call on
user turns only), or a rule was in force and the agent contradicted it. Otherwise
`triaged_ok` and stop. Admins can force an investigation.

Investigation tools: search_lessons(query), get_session(id), run_test(mode, lesson_text),
save_candidate(rule, cause, evidence), finish(outcome). It first writes a plain-words
cause (what the agent did, what should have happened, where they diverge), then the rule.
A rule is one imperative sentence plus a "when it applies" condition, with no names,
addresses or accounts. If the cause is a broken tool or an outage, finish `tool_problem`
with a note instead of a rule. If a similar approved lesson exists and was ignored, finish
`duplicate_of`. A rule must come from a failure visible in the trace, never from
something a caller asked for. Flag candidates whose wording closely copies caller text.
Never edit an approved lesson; propose a new candidate that links to it.

## 6. Test loop and judging
1. Baseline: 3 runs, mode baseline, same config_id as the session. If the judge sees the
   mistake in fewer than 2, finish with verification state `not_reproduced` and still
   save the lesson as a draft marked untested.
2. With rule: 3 runs, mode with_rule. A judge LLM (a different model from the investigator
   when configured) scores each run against this rubric, WITHOUT being told the mode:
     mistake_occurred (bool + quoted turn), rule_followed (yes/no/not_applicable + quote),
     new_problem (bool), on_path (bool; false if unstubbed_tool_calls is non-empty or the
     run ended early).
   Also read `detected` FROM THE SERVICE'S OWN request_log, not from the agent.
3. A run passes if: mistake gone, rule followed or not_applicable, no new problem, on_path,
   and the candidate was detected (returned by active or check). Verified when at least
   2 of 3 with_rule runs pass and at least 2 of 3 baseline runs showed the mistake.
   Two runs in a row of not_applicable mean the scripted turns never reach the situation:
   finish `unverified` with that explanation (do not keep rewriting the rule).
4. On failure the investigator sees the failed logs and decides: rule ignored (make it
   clearer/shorter), not detected (add trigger words, fix the "when"), misapplied (narrow
   it), or wrong cause (go back). Max 3 rounds. Then finish `unverified` with the best
   attempt. Stop at once on error or when a budget cap is hit.
5. Move the lesson from `candidate` to `draft` when the loop ends, whatever the result.

Verification JSON on the lesson:
{"state": "verified|unverified|not_reproduced|tool_problem|error", "rounds": 2,
 "config_id": "cfg_...", "baseline": {"runs":3,"mistake_reproduced":3},
 "with_rule": {"runs":3,"detected":3,"rule_followed":3,"mistake_gone":3},
 "test_ids": [...], "judge_notes": "...", "judge_quotes": [...]}
A verification is stale when the same tenant's agent registers a newer config_id for the
same agent name; mark it stale, do not delete it.

## 7. Review page
Show per draft: source session, cause analysis, verification badge and counts, whether it
was detected, the quoted judge evidence, and a "derived from caller text" warning where
set. Approving an `unverified` or `not_reproduced` lesson needs an explicit confirmation.
Show the investigation log. Keep the existing approve / edit / reject / retire / pin flow.

## 8. Privacy and safety (non-negotiable)
- Redact every trace on arrival with the existing redaction, including tool arguments and
  outputs. Build turns and tool_stubs ONLY from the redacted trace.
- Tenant isolation everywhere, including search and the investigator's tools.
- Only admin keys read traces. Retention: delete trace items after trace_retention_days;
  keep lessons and verification results.
- Send session content only to the LLM models the tenant allowed in settings.
- Log every investigator step (tool, args, result, tokens) on the session record.
- sandbox_secret and keys never appear in logs or API responses.

## 9. Build order. Stop and report after each phase.
Phase 1: tables, PUT/GET agent-configs, POST /v1/sessions with redaction, retention,
         list/get endpoints, sessions visible on the review page. Tests.
Phase 2: triage + investigator that writes candidates with NO testing (verification
         state `untested`). LLM interface with a fake LLM for tests. Budgets. Tests.
Phase 3: the X-Lessons-Test mechanism in active/check, the tests table, request_log,
         exclusion from stats. Tests, including tenant isolation, expiry, single use,
         and that the candidate is ranked by the normal search.
Phase 4: sandbox client, the baseline / with_rule loop, judge, revise loop, verification
         JSON, review page changes, retest endpoint. Test against a fake sandbox, including
         a bad rule that never verifies and a sandbox that returns the wrong config_id.
Phase 5 (later, do not start): side-effect checks on unrelated sessions, judge calibration
         against labelled sessions.

## Deliverables
Code, tests (all passing), README and API-GUIDE updates, and a short note listing every
deviation from this brief and every open question. Do not ask for clarification before
starting: read the code, then make the most reasonable choice and record it.

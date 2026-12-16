"""Async client for the lessons service. Needs only httpx (pip install httpx).

    from lessons_client import LessonsClient
    lessons = LessonsClient("https://lessons.example.com", api_key="lk_agent_...", agent="hyper-voice")

    active = await lessons.active()                    # at call start (cached for 60 s)
    active.prompt, active.check_tool
    result = await lessons.check("refund", "order shipped")   # before a sensitive action
    await lessons.draft("Confirm the date before booking", when="booking a visit", source=room)
    await lessons.feedback(lesson_id, helped=True, check_id=check_id)
    await lessons.aclose()                             # when the worker shuts down

One client per process: it keeps a pooled keep-alive connection, so a check doesn't
pay for a new TLS handshake each time.

A check never blocks a call. The whole call, connection included, is capped at
0.8 s, and on a timeout, a connection reset, a bad answer, or any other error it
returns a safe fallback text that tells the agent to follow its normal procedure
(never "go ahead"). Long inputs are trimmed to what the API accepts instead of failing.

The call-start rules are cached for 60 s and fetched with a 1.5 s cap. If the
service is down, the last rules fetched are used (marked stale), so a short outage
doesn't strip the rules from new calls, and nothing switches on by itself.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace

import httpx

logger = logging.getLogger("lessons_client")

FALLBACK = (
    "Saved rules could not be checked right now. This does not mean the action is safe: "
    "follow your normal procedure and do not skip any confirmation step."
)

# The API's limits. Inputs are cut to these instead of being rejected.
MAX_ACTION, MAX_DETAILS, MAX_TITLE, MAX_TEXT, MAX_NOTE = 200, 500, 300, 1000, 500
MAX_TRIGGERS, MAX_TRIGGER_LEN = 6, 60

# Anything that can go wrong on the wire or in the answer.
_ERRORS = (
    httpx.HTTPError,
    asyncio.TimeoutError,
    OSError,
    KeyError,
    TypeError,
    ValueError,
)


def _test_header(test_id: str) -> dict | None:
    return {"X-Lessons-Test": test_id} if test_id else None


def _cut(text: str | None, n: int) -> str:
    return (text or "").strip()[:n]


@dataclass
class Active:
    prompt: str = ""
    """The "Lessons from past calls" block for the instructions, or ""."""
    total: int = 0
    """Approved rules the company has."""
    all_in_prompt: bool = True
    """False when some rules didn't fit in the prompt (informational)."""
    check_tool: bool = False
    """Whether to give the agent the check_before_action tool. A person sets this per
    company (lessons-admin check-tool / the review page). It never turns on by itself."""
    lessons: list[dict] = field(default_factory=list)
    stale: bool = False
    """True when the service couldn't be reached and these are the last rules fetched."""


@dataclass
class CheckResult:
    result: str
    """Text to hand back to the LLM as the tool output."""
    check_id: str = ""
    lesson_ids: list[str] = field(default_factory=list)
    ok: bool = True
    """False when this is the fallback answer."""


class LessonsClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        agent: str = "",
        check_timeout: float = 0.8,
        active_timeout: float = 1.5,
        active_ttl: float = 60.0,
        other_timeout: float = 5.0,
        upload_timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.agent = agent
        self.check_timeout = check_timeout
        self.active_timeout = active_timeout
        self.active_ttl = active_ttl
        self.other_timeout = other_timeout
        self.upload_timeout = upload_timeout
        self._active: Active | None = None
        self._active_at = 0.0
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(other_timeout),
            limits=httpx.Limits(max_keepalive_connections=10, keepalive_expiry=60),
            transport=transport,  # for tests
        )

    async def _call(
        self,
        method: str,
        path: str,
        timeout: float,
        json: dict | None = None,
        headers: dict | None = None,
    ):
        async def go():
            r = await self._http.request(method, path, json=json, headers=headers)
            r.raise_for_status()
            # PUT /v1/agent-configs answers 204 with no body.
            return r.json() if r.content else {}

        # wait_for caps the whole call (DNS, connect, TLS, send, read), not each step.
        return await asyncio.wait_for(go(), timeout=timeout)

    async def active(self, limit: int = 15) -> Active:
        """Approved rules for the start of a call.

        Served from a 60 s cache. On a miss it fetches with a 1.5 s cap; if that fails
        it returns the last rules it got (stale=True), or no rules if it never got any.
        """
        now = time.monotonic()
        if self._active and now - self._active_at < self.active_ttl:
            return self._active
        try:
            d = await self._call(
                "GET", f"/v1/lessons/active?limit={limit}", self.active_timeout
            )
            self._active = Active(
                prompt=d["prompt"],
                total=d["total"],
                all_in_prompt=d["all_in_prompt"],
                check_tool=d["check_tool"],
                lessons=d["lessons"],
            )
            self._active_at = now
            return self._active
        except _ERRORS as e:
            logger.warning("could not load lessons, using the last ones: %r", e)
            if self._active:
                return replace(self._active, stale=True)
            return Active(stale=True)

    async def check(
        self, action: str, details: str = "", test_id: str = ""
    ) -> CheckResult:
        """Rules for an action, right before it. Never raises, never takes over check_timeout.

        With a test_id (sandbox runs only) the service matches against that test's bank.
        """
        body = {
            "action": _cut(action, MAX_ACTION) or "unspecified action",
            "details": _cut(details, MAX_DETAILS),
            "agent": _cut(self.agent, 100),
        }
        try:
            d = await self._call(
                "POST", "/v1/check", self.check_timeout, body, _test_header(test_id)
            )
            return CheckResult(
                d["result"], d["check_id"], [x["id"] for x in d["lessons"]]
            )
        except _ERRORS as e:
            logger.warning("lesson check failed: %r", e)
            return CheckResult(FALLBACK, ok=False)

    async def draft(
        self,
        title: str,
        when: str = "",
        why: str = "",
        triggers: list[str] | None = None,
        evidence: str = "",
        source: str = "",
    ) -> str | None:
        """Propose a rule. It reaches agents only after a person approves it."""
        clean_triggers = [_cut(t, MAX_TRIGGER_LEN) for t in (triggers or [])]
        body = {
            "title": _cut(title, MAX_TITLE),
            "when": _cut(when, MAX_TITLE),
            "why": _cut(why, MAX_TEXT),
            "triggers": [t for t in clean_triggers if t][:MAX_TRIGGERS],
            "evidence": _cut(evidence, MAX_TEXT),
            "source": _cut(source, 200),
            "agent": _cut(self.agent, 100),
        }
        if len(body["title"]) < 3:
            return None
        try:
            return (await self._call("POST", "/v1/drafts", self.other_timeout, body))[
                "id"
            ]
        except _ERRORS as e:
            logger.warning("could not save draft: %r", e)
            return None

    async def feedback(
        self, lesson_id: str, helped: bool, check_id: str = "", note: str = ""
    ) -> bool:
        """Tell us whether a rule helped on this call."""
        body = {
            "lesson_id": lesson_id,
            "helped": helped,
            "check_id": check_id,
            "note": _cut(note, MAX_NOTE),
        }
        try:
            await self._call("POST", "/v1/feedback", self.other_timeout, body)
            return True
        except _ERRORS as e:
            logger.warning("could not send feedback: %r", e)
            return False

    async def upload_session(self, trace: dict) -> bool:
        """Send the full record of a finished session for the service to investigate."""
        try:
            await self._call("POST", "/v1/sessions", self.upload_timeout, trace)
            return True
        except _ERRORS as e:
            logger.warning("could not upload session: %r", e)
            return False

    async def register_config(self, config_id: str, config: dict) -> bool:
        """Store the full agent config under its id. Idempotent: same id, same config."""
        try:
            await self._call(
                "PUT", f"/v1/agent-configs/{config_id}", self.other_timeout, config
            )
            return True
        except _ERRORS as e:
            logger.warning("could not register agent config: %r", e)
            return False

    async def get_config(self, config_id: str) -> dict:
        """The full agent config registered under this id. Raises on any failure.

        The service wraps it as {config_id, config, first_seen, last_seen}; this
        returns only the config, so config_id(result) gives back the same id."""
        d = await self._call(
            "GET", f"/v1/agent-configs/{config_id}", self.other_timeout
        )
        return d["config"]

    async def active_for_test(self, test_id: str, limit: int = 15) -> Active:
        """Rules as a test sees them. Never cached; raises on failure, so a test can't
        silently run without the bank it is meant to use."""
        if not test_id:
            # No header would mean the live rules, not the test's.
            raise ValueError("active_for_test needs a test_id")
        d = await self._call(
            "GET",
            f"/v1/lessons/active?limit={limit}",
            self.active_timeout,
            headers=_test_header(test_id),
        )
        return Active(
            prompt=d["prompt"],
            total=d["total"],
            all_in_prompt=d["all_in_prompt"],
            check_tool=d["check_tool"],
            lessons=d["lessons"],
        )

    async def aclose(self) -> None:
        await self._http.aclose()

"""Moodle via the logged-in browser session.

Uses Moodle's own AJAX endpoint (the one its web UI calls), which is more stable
than scraping DOM. Announcements are read from the rendered course page.
"""

import re
import time

from .browser import _LOGIN_HINT, NotLoggedInError, ensure_logged_in, new_page
from .config import MOODLE_URL


async def _session():
    page = await new_page()
    await page.goto(f"{MOODLE_URL}/my/", wait_until="domcontentloaded")
    ensure_logged_in(page)
    if "/my/" not in page.url:  # guests are bounced to the site home page
        await page.close()
        raise NotLoggedInError(_LOGIN_HINT)
    sesskey = await page.evaluate("window.M && M.cfg && M.cfg.sesskey")
    if not sesskey:
        await page.close()
        raise LookupError("could not read the Moodle session key")
    return page, sesskey


async def _call(page, sesskey: str, method: str, args: dict):
    resp = await page.request.post(
        f"{MOODLE_URL}/lib/ajax/service.php?sesskey={sesskey}&info={method}",
        data=[{"index": 0, "methodname": method, "args": args}],
    )
    body = (await resp.json())[0]
    if body.get("error"):
        raise LookupError(body["exception"]["message"])
    return body["data"]


async def upcoming(days: int = 14, limit: int = 30) -> list[dict]:
    page, key = await _session()
    try:
        now = int(time.time())
        data = await _call(
            page,
            key,
            "core_calendar_get_action_events_by_timesort",
            {
                "timesortfrom": now,
                "timesortto": now + days * 86400,
                "limitnum": limit,
            },
        )
    finally:
        await page.close()
    return [
        {
            "title": e["name"],
            "course": (e.get("course") or {}).get("fullname"),
            "due": time.strftime("%A %d/%m %H:%M", time.localtime(e["timesort"])),
            "url": e.get("url"),
        }
        for e in data["events"]
    ]


async def courses() -> list[dict]:
    page, key = await _session()
    try:
        data = await _call(
            page,
            key,
            "core_course_get_enrolled_courses_by_timeline_classification",
            {"classification": "inprogress", "limit": 0, "offset": 0},
        )
    finally:
        await page.close()
    return [
        {"id": c["id"], "name": c["fullname"], "url": c["viewurl"]}
        for c in data["courses"]
    ]


async def announcements(course_id: int, max_chars: int = 2500) -> str:
    page, _ = await _session()
    try:
        await page.goto(f"{MOODLE_URL}/course/view.php?id={course_id}")
        # Prefer a forum named like "Announcements", else the first forum.
        forums = await page.eval_on_selector_all(
            "a[href*='/mod/forum/view.php']",
            "els => els.map(e => [e.href, e.textContent.trim()])",
        )
        if not forums:
            raise LookupError("no announcements forum found in that course")
        pattern = re.compile(r"announce|news|הודעות|חדשות", re.I)
        href = next((h for h, t in forums if pattern.search(t)), forums[0][0])
        await page.goto(href)
        text = await page.locator("#region-main").inner_text()
    finally:
        await page.close()
    return text[:max_chars]

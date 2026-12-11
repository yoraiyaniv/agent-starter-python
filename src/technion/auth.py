"""Automated Microsoft SSO login. The MFA code is asked from the user, every time.

Moodle and SAP share one Microsoft session, so logging in through Moodle is enough.
"""

import asyncio
import contextlib
import re
import time

from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from . import creds
from .browser import get_context
from .config import MOODLE_URL

_pending: Page | None = None
_submit_lock = asyncio.Lock()
awaiting_code = False  # True while Microsoft is waiting for the six digit code
logged_in = False  # True once this process finished a login

_DIGIT_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "אפס": "0", "אחד": "1", "אחת": "1", "שתיים": "2", "שניים": "2", "שתים": "2",
    "שתי": "2", "שלוש": "3", "שלושה": "3", "ארבע": "4", "ארבעה": "4",
    "חמש": "5", "חמישה": "5", "שש": "6", "שישה": "6", "שבע": "7", "שבעה": "7",
    "שמונה": "8", "תשע": "9", "תשעה": "9",
}  # fmt: skip


def extract_code(text: str) -> str | None:
    """Pull a six digit code out of a spoken or typed sentence, or None."""
    digits = ""
    for token in re.findall(r"\d+|[^\W\d_]+", text.lower()):
        digits += token if token.isdigit() else _DIGIT_WORDS.get(token, "")
    return digits if len(digits) == 6 else None


def _on_microsoft(page: Page) -> bool:
    return "login.microsoftonline.com" in page.url


async def _visible(page: Page, selector: str) -> bool:
    loc = page.locator(selector).first
    return await loc.count() > 0 and await loc.is_visible()


async def _advance(page: Page, timeout: float = 45) -> dict:
    """Click through Microsoft's pages until we need the user or are done."""
    global _pending, awaiting_code, logged_in
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _on_microsoft(page):
            await page.wait_for_load_state("domcontentloaded")
            _pending = None
            awaiting_code, logged_in = False, True
            await page.close()
            return {"status": "logged_in"}
        if await _visible(page, "#passwordError, #usernameError"):
            err = " ".join(
                (
                    await page.locator(
                        "#passwordError, #usernameError"
                    ).first.inner_text()
                ).split()
            )
            await page.close()
            _pending = None
            awaiting_code = False
            raise PermissionError(f"Microsoft rejected the login: {err}")
        if await _visible(page, "input[name=otc]"):
            _pending = page
            awaiting_code = True
            return {"status": "need_code"}
        if await _visible(page, "#idRichContext_DisplaySign"):
            _pending = page
            awaiting_code = False
            number = (
                await page.locator("#idRichContext_DisplaySign").inner_text()
            ).strip()
            return {"status": "need_approval", "number": number}
        if await _visible(page, "[data-value=PhoneAppOTP]"):
            await page.locator("[data-value=PhoneAppOTP]").click()  # use a code
        elif await _visible(page, "#KmsiCheckboxField, #KmsiDescription"):
            await page.locator("#idSIButton9").click()  # "Stay signed in?" -> Yes
        await page.wait_for_timeout(700)
    raise TimeoutError(f"Login stalled on {page.url[:80]}")


async def start_login(
    name: str, email: str | None = None, password: str | None = None
) -> dict:
    """Log in as `name`. With an email and password, save them under that name first."""
    global _pending, logged_in
    if email and password:
        creds.add(name, email, password)
    else:
        email, password = creds.load(name)
    ctx = await get_context()
    page = await ctx.new_page()
    await page.goto(f"{MOODLE_URL}/my/", wait_until="domcontentloaded")
    if "/my/" in page.url:
        await page.close()
        logged_in = True
        return {"status": "logged_in"}
    await page.goto(
        f"{MOODLE_URL}/auth/oidc/?source=loginpage", wait_until="networkidle"
    )
    await page.fill("input[name=loginfmt]", email)
    await page.click("#idSIButton9")
    await page.wait_for_selector("input[name=passwd]", state="visible", timeout=20000)
    await page.fill("input[name=passwd]", password)
    await page.click("#idSIButton9")
    return await _advance(page)


async def submit_code(code: str) -> dict:
    global awaiting_code
    async with _submit_lock:  # the agent code and the model may both submit a code
        if _pending is None:
            if logged_in:
                return {"status": "logged_in"}  # the code was already submitted
            raise LookupError("No login is waiting for a code. Start one first.")
        page = _pending
        awaiting_code = False
        await page.fill("input[name=otc]", "".join(c for c in code if c.isdigit()))
        await page.click("#idSubmit_SAOTCC_Continue")
        # The code box stays on screen until Microsoft responds, so wait for it to go
        # away (accepted) or for an error (rejected) before looking at the page.
        with contextlib.suppress(PlaywrightTimeoutError):
            await page.wait_for_function(
                "() => !document.querySelector('input[name=otc]')"
                " || document.querySelector('#idSpan_SAOTCC_Error_OTC')?.offsetParent",
                timeout=20000,
            )
        if await _visible(page, "#idSpan_SAOTCC_Error_OTC"):
            awaiting_code = True
            return {"status": "need_code", "error": "That code was not accepted."}
        return await _advance(page)


async def finish_approval() -> dict:
    """After the user approved the number prompt in their Authenticator app."""
    if _pending is None:
        raise LookupError("No login is waiting for approval.")
    return await _advance(_pending, timeout=60)

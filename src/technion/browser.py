import asyncio
import os

from playwright.async_api import Browser, BrowserContext, Page, async_playwright


class NotLoggedInError(Exception):
    """This browser session is not logged in to Technion."""


_LOGIN_HINT = "Not logged in to Technion. Log in first."
_lock = asyncio.Lock()
_pw = None
_browser: Browser | None = None
_context: BrowserContext | None = None


async def get_context() -> BrowserContext:
    """A fresh, in-memory browser context: nothing is saved between sessions."""
    global _pw, _browser, _context
    async with _lock:
        if _context is None:
            _pw = await async_playwright().start()
            # SAP's portal drops connections from headless browsers (even real
            # Chrome), so run the installed Chrome in a normal visible window.
            _browser = await _pw.chromium.launch(
                channel="chrome", headless=os.getenv("TECHNION_HEADLESS") == "1"
            )
            _context = await _browser.new_context(locale="he-IL")
        return _context


async def new_page() -> Page:
    return await (await get_context()).new_page()


def ensure_logged_in(page: Page) -> None:
    """Call after navigating to a protected page."""
    host = page.url.split("/")[2] if "//" in page.url else ""
    if "login.microsoftonline.com" in host or "/login/" in page.url:
        raise NotLoggedInError(_LOGIN_HINT)


async def close() -> None:
    global _pw, _browser, _context
    if _browser:
        await _browser.close()
    if _pw:
        await _pw.stop()
    _pw = _browser = _context = None

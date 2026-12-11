"""SAP student portal (Fiori launchpad) via the logged-in browser session.

The launchpad's apps are found by tile title, so keywords can be in Hebrew or
English. Selectors are standard Fiori ones and have not been verified against the
Technion's live portal.
"""

from .browser import ensure_logged_in, new_page
from .config import SAP_URL

TILE = ".sapUshellTile, .sapMGT"


async def _launchpad():
    page = await new_page()
    await page.goto(SAP_URL, wait_until="networkidle")
    ensure_logged_in(page)
    await page.wait_for_selector(TILE, timeout=20000)
    return page


async def list_apps() -> list[str]:
    page = await _launchpad()
    try:
        titles = await page.locator(TILE).all_inner_texts()
    finally:
        await page.close()
    return [" ".join(t.split()) for t in titles if t.strip()]


async def read_app(keywords: list[str], max_chars: int = 4000) -> str:
    """Open the first launchpad tile matching any keyword and return its text."""
    page = await _launchpad()
    try:
        for kw in keywords:
            tile = page.locator(TILE).filter(has_text=kw).first
            if await tile.count():
                await tile.click()
                await page.wait_for_load_state("networkidle")
                await page.wait_for_timeout(2000)
                return (await page.inner_text("body"))[:max_chars]
        raise LookupError(f"no SAP app matches {keywords}; try list_apps")
    finally:
        await page.close()


async def course_page(course: str, semester: str, max_chars: int = 4000) -> str:
    """SAP course details; URL scheme taken from CheeseFork's own links."""
    year, sem = semester[:4], int(semester[4:])
    url = f"{SAP_URL}?sap-language=HE&sap-ui-language=HE#/details/{year}/{sem - 1 + 200}/SM/{course}"
    page = await new_page()
    try:
        await page.goto(url, wait_until="networkidle")
        ensure_logged_in(page)
        await page.wait_for_timeout(2000)
        return (await page.inner_text("body"))[:max_chars]
    finally:
        await page.close()

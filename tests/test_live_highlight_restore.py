"""Stored highlights survive reload/navigation in real Chromium."""
import asyncio
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright

from services import live_view_service as lv

PAGES = {
    "/a": "<title>A</title><p>pick me first</p><p id=t>then <b>pick</b> me second</p>",
    "/b": "<title>B</title><p>pick me elsewhere</p>",
    "/late": "<title>L</title><div id=r></div><script>setTimeout(() => "
             "{document.getElementById('r').innerHTML = '<p id=t>late words</p>'}, 400)</script>",
}
PAINTED = """() => [...CSS.highlights.get('surf-hl')].filter(r => !r.collapsed)
  .map(r => [r.toString(), r.startContainer.parentElement.closest('p')?.id || ''])"""
SELECT = """([sel, text]) => {
  const w = document.createTreeWalker(document.querySelector(sel), NodeFilter.SHOW_TEXT);
  const nodes = []; let full = '';
  while (w.nextNode()) { nodes.push([w.currentNode, full.length]); full += w.currentNode.data; }
  const at = full.indexOf(text), end = at + text.length, r = document.createRange();
  const a = nodes.findLast(n => n[1] <= at), b = nodes.findLast(n => n[1] < end);
  r.setStart(a[0], at - a[1]); r.setEnd(b[0], end - b[1]);
  getSelection().removeAllRanges(); getSelection().addRange(r);
}"""


@pytest.fixture
async def live():
    session = SimpleNamespace(session_id="sess_r", metadata={}, pages={}, page=None)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context()

        async def serve(route):
            path = "/" + route.request.url.split("/", 3)[3].split("?")[0]
            await route.fulfill(body=PAGES.get(path, ""), content_type="text/html")

        await context.route("**/*", serve)
        await lv.install_highlighter(context, session)
        session.page = await context.new_page()
        yield session, session.page
        await browser.close()


async def highlight(page, selector, text):
    await page.evaluate(SELECT, [selector, text])
    await page.keyboard.press("h")


async def painted(page, expected, timeout=3):
    for _ in range(int(timeout / 0.05)):
        current = await page.evaluate(PAINTED)
        if current == expected:
            break
        await asyncio.sleep(0.05)
    assert current == expected


def texts(session):
    return [(h["url"].rsplit("/", 1)[1], h["text"]) for h in lv.get_highlights(session)]


async def test_repaints_right_occurrence_after_reload_and_navigation(live):
    session, page = live
    await page.goto("http://x.test/a")
    await highlight(page, "#t", "pick me")  # second occurrence, across elements
    await painted(page, [["pick me", "t"]])
    await page.reload()
    await painted(page, [["pick me", "t"]])
    await page.goto("http://x.test/b")
    await page.wait_for_timeout(200)
    await painted(page, [])  # same words, different URL
    await page.goto("http://x.test/a#frag")
    await painted(page, [["pick me", "t"]])
    assert texts(session) == [("a", "pick me")]


async def test_removed_and_cleared_highlights_stay_gone(live):
    session, page = live
    await page.goto("http://x.test/a")
    await highlight(page, "#t", "second")
    await page.reload()
    await painted(page, [["second", "t"]])
    await highlight(page, "#t", "second")  # toggles off
    await painted(page, [])
    await highlight(page, "#t", "then")
    await painted(page, [["then", "t"]])
    assert await lv.clear_highlights(session) == 1
    await page.reload()
    await page.wait_for_timeout(200)
    await painted(page, [])
    assert texts(session) == []


async def test_late_and_rerendered_content_is_painted(live):
    _, page = live
    await page.goto("http://x.test/late")
    await page.wait_for_selector("#t")
    await highlight(page, "#t", "words")
    await page.reload()
    await painted(page, [["words", "t"]])
    await page.evaluate("document.getElementById('r').innerHTML = '<p id=t>late words</p>'")
    await painted(page, [["words", "t"]])


async def test_missing_text_is_kept_and_other_edits_do_not_erase_it(live):
    session, page = live
    await page.goto("http://x.test/a")
    lv._record_report(session, {"url": "http://x.test/a", "title": "A", "highlights": [{"text": "vanished"}]})
    await page.reload()
    await page.wait_for_timeout(200)
    await painted(page, [])
    await highlight(page, "#t", "second")
    await painted(page, [["second", "t"]])
    assert sorted(texts(session)) == [("a", "second"), ("a", "vanished")]


async def test_spa_route_change_swaps_highlights(live):
    session, page = live
    await page.goto("http://x.test/a")
    await highlight(page, "#t", "second")
    await page.evaluate("history.pushState({}, '', '/spa')")
    await painted(page, [])
    await page.evaluate("history.back()")
    await painted(page, [["second", "t"]])
    assert texts(session) == [("a", "second")]


async def test_page_cannot_read_highlights_of_another_url(live):
    _, page = live
    await page.goto("http://x.test/a")
    await highlight(page, "#t", "second")
    await page.goto("http://x.test/b")
    assert await page.evaluate("window.__surfHighlightRestore()") == []

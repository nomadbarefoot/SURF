"""ChallengeResolver.detect against real DOM: phrases and visible widgets, not length."""
import pytest
from playwright.async_api import async_playwright

from services.challenge_resolver import ChallengeResolver

LONG = "Ordinary article text about gardening and weather. " * 60
WIDGET = '<div class="cf-turnstile" style="width:300px;height:65px"></div>'

CASES = [
    ("short confirmation page", "Web form - target page", "Form submitted<br>Received!", False),
    ("empty page", "", "", False),
    ("bare word on short page", "Stats", "3 ads blocked. Served by Cloudflare.", False),
    ("login wall is not a captcha", "Account", "Please log in", False),
    ("rate limit is not a captcha", "Slow down", "Too many requests", False),
    ("long article quoting a gate", "How gates work", LONG + "It says verify you are human.", False),
    ("hidden widget", "Contact", f'Contact us<div style="display:none">{WIDGET}</div>', False),
    ("invisible recaptcha badge", "Contact",
     'Contact us<div class="grecaptcha-badge"><iframe src="about:blank?recaptcha&size=invisible"></iframe></div>',
     False),
    ("cloudflare interstitial", "Just a moment...", "Performing security verification", True),
    ("current turnstile wording", "example.com", "Verifying you are human. This may take a few seconds.", True),
    ("access denied", "Access Denied", "You don't have permission to access this page", True),
    ("widget without words", "example.com", WIDGET, True),
    ("gate title on long page", "Just a moment...", LONG, True),
]


@pytest.mark.asyncio
async def test_detect_uses_phrases_and_visible_widgets():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()
            failures = []
            for name, title, body, expected in CASES:
                await page.set_content(f"<title>{title}</title><body>{body}</body>")
                found, reason = await ChallengeResolver(page).detect()
                if found is not expected:
                    failures.append((name, found, reason))
            assert not failures
        finally:
            await browser.close()

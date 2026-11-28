"""Playwright-based Threads Recent Search reader with auth-wall guardrails."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

_POST_PATH_RE = re.compile(r"/@([A-Za-z0-9._]+)/post/([A-Za-z0-9_-]+)")
_AUTH_URL_MARKERS = (
    "/login",
    "/accounts/login",
    "/challenge",
    "/checkpoint",
    "/suspended",
)
_AUTH_TEXT_MARKERS = (
    "log in to threads",
    "masuk ke threads",
    "log in with instagram",
    "confirm it's you",
    "suspicious login",
    "verify you are human",
    "challenge_required",
)


class SessionMissingError(Exception):
    """Raised when session.json has not been uploaded yet."""


class SessionBlockedError(Exception):
    """Raised when Threads redirects to login, checkpoint, or CAPTCHA."""


class ScrapeError(Exception):
    """Raised on transient scraping/network errors."""


def find_chromium_executable() -> str | None:
    """Resolve Chromium executable path from env or standard Linux locations."""
    env_path = (os.environ.get("CHROMIUM_PATH") or "").strip()
    if env_path and Path(env_path).is_file():
        return env_path

    if sys.platform.startswith("linux"):
        for candidate in (
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
        ):
            if Path(candidate).is_file():
                return candidate
    return None


def detect_auth_wall(
    url: str,
    page_text: str,
    has_captcha_frame: bool = False,
) -> str | None:
    """Detect login walls, checkpoints, or CAPTCHAs without attempting bypass."""
    lower_url = (url or "").lower()
    for marker in _AUTH_URL_MARKERS:
        if marker in lower_url:
            return f"Threads mengarahkan ke halaman autentikasi/keamanan ({marker}). Sesi perlu login ulang secara manual."

    if has_captcha_frame:
        return "Terdeteksi verifikasi CAPTCHA / anti-bot dari Meta. Pemantauan dihentikan sementara."

    lower_text = (page_text or "").lower()
    for marker in _AUTH_TEXT_MARKERS:
        if marker in lower_text:
            return f"Threads meminta login ulang atau verifikasi akun ('{marker}')."

    return None


def _is_valid_external_url(raw_url: str) -> bool:
    try:
        parsed = urlparse(raw_url.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.netloc or "").lower()
    if not host:
        return False
    if host.endswith("threads.net") or host.endswith("threads.com"):
        return False
    return True


def normalize_raw_posts(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate, deduplicate, and normalize extracted DOM post records."""
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for item in raw_items:
        href = str(item.get("href") or "")
        match = _POST_PATH_RE.search(href)
        if not match:
            continue
        author = match.group(1)
        post_id = match.group(2)
        if post_id in seen_ids:
            continue
        seen_ids.add(post_id)

        raw_text = str(item.get("text") or "")
        cleaned_lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        cleaned_text = "\n".join(cleaned_lines)

        raw_links = item.get("external_links") or []
        ext_links: list[str] = []
        seen_links: set[str] = set()
        for link in raw_links:
            if isinstance(link, str):
                candidate = link.strip()
                if candidate not in seen_links and _is_valid_external_url(candidate):
                    seen_links.add(candidate)
                    ext_links.append(candidate)

        post_time = item.get("post_time")
        if isinstance(post_time, str):
            post_time = post_time.strip() or None
        else:
            post_time = None

        results.append(
            {
                "post_id": post_id,
                "author": author,
                "url": f"https://www.threads.com/@{author}/post/{post_id}",
                "text": cleaned_text,
                "post_time": post_time,
                "external_links": ext_links,
            }
        )

    return results


_EXTRACT_SCRIPT = """
() => {
  const anchors = Array.from(document.querySelectorAll('a[href*="/post/"]'));
  const items = [];
  for (const a of anchors) {
    const href = a.getAttribute('href') || '';
    if (!/\\/@[A-Za-z0-9._]+\\/post\\/[A-Za-z0-9_-]+/.test(href)) continue;

    let container = a.closest('article') || a.closest('[data-pressable-container="true"]');
    if (!container) {
      let cur = a.parentElement;
      for (let i = 0; i < 8 && cur; i++) {
        if (cur.querySelector('time') && (cur.innerText || '').trim().length > 0) {
          container = cur;
          break;
        }
        cur = cur.parentElement;
      }
    }
    if (!container) {
      container = a.parentElement ? a.parentElement.parentElement : a;
    }

    const text = container ? (container.innerText || '') : (a.innerText || '');
    const timeEl = container ? container.querySelector('time') : null;
    const postTime = timeEl ? (timeEl.getAttribute('datetime') || '') : '';
    const extLinks = [];
    if (container) {
      for (const linkEl of container.querySelectorAll('a[href^="http"]')) {
        const u = linkEl.getAttribute('href');
        if (u) extLinks.push(u);
      }
    }

    items.push({
      href,
      text,
      post_time: postTime,
      external_links: extLinks,
    });
  }
  return items;
}
"""


async def fetch_recent_posts(
    query: str,
    session_path: Path | str,
    headless: bool = True,
) -> list[dict[str, Any]]:
    """Open Threads Recent Search using stored session and extract visible posts."""
    session_file = Path(session_path)
    if not session_file.is_file():
        raise SessionMissingError("File session.json belum tersedia.")

    search_url = (
        f"https://www.threads.com/search?q={quote_plus(query.strip())}"
        "&serp_type=default&filter=recent"
    )
    executable = find_chromium_executable()

    async with async_playwright() as p:
        launch_kwargs: dict[str, Any] = {
            "headless": headless,
            "args": ["--disable-dev-shm-usage", "--disable-gpu"],
        }
        if executable:
            launch_kwargs["executable_path"] = executable

        browser = await p.chromium.launch(**launch_kwargs)
        try:
            context = await browser.new_context(
                storage_state=str(session_file),
                viewport={"width": 1280, "height": 900},
                locale="en-US",
            )
            page = await context.new_page()
            await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)

            try:
                await page.wait_for_selector('a[href*="/post/"]', timeout=8000)
            except PlaywrightTimeoutError:
                pass
            await page.wait_for_timeout(3500)

            has_captcha = await page.evaluate(
                """() => Boolean(document.querySelector(
                    'iframe[src*="captcha"], iframe[src*="recaptcha"], iframe[src*="turnstile"], iframe[src*="hcaptcha"]'
                ))"""
            )
            body_text = await page.evaluate(
                "() => document.body ? document.body.innerText.slice(0, 4000) : ''"
            )
            block_reason = detect_auth_wall(page.url, body_text, bool(has_captcha))
            if block_reason:
                raise SessionBlockedError(block_reason)

            raw_items = await page.evaluate(_EXTRACT_SCRIPT)
            return normalize_raw_posts(raw_items if isinstance(raw_items, list) else [])
        except SessionBlockedError:
            raise
        except Exception as exc:
            raise ScrapeError(f"Gagal membaca pencarian Threads: {exc}") from exc
        finally:
            await browser.close()

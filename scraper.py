"""Playwright-based Threads Recent Search reader with auth-wall guardrails."""

from __future__ import annotations

import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import parse_qs, quote_plus, urlparse

from playwright.async_api import BrowserContext, TimeoutError as PlaywrightTimeoutError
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
    "log in or sign up for threads",
    "log in with username instead",
    "join threads to share thoughts",
    "masuk ke threads",
    "daftar atau masuk ke threads",
    "log in with instagram",
    "continue with instagram",
    "confirm it's you",
    "suspicious login",
    "verify you are human",
    "challenge_required",
)
_TRANSIENT_ERROR_MARKERS = (
    "something went wrong, please try again later",
    "terjadi kesalahan, silakan coba lagi",
)
_CHROMIUM_ARGS = (
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-translate",
    "--mute-audio",
    "--blink-settings=primaryHoverType=2,availableHoverTypes=2,primaryPointerType=4,availablePointerTypes=4",
)

_STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
"""


def _build_desktop_user_agent(chromium_version: str | None) -> str:
    """Build a standard Linux Chrome User-Agent without the HeadlessChrome token."""
    major = "158"
    if chromium_version:
        head = chromium_version.strip().split(".", 1)[0]
        if head.isdigit():
            major = head
    return (
        f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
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
    expected_search: bool = False,
    has_session_cookie: bool = True,
) -> str | None:
    """Detect login walls, expired sessions, checkpoints, or CAPTCHAs without attempting bypass."""
    if not has_session_cookie:
        return "Sesi Threads (sessionid) sudah berakhir atau dicabut oleh Meta. Silakan login ulang secara manual."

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

    if expected_search:
        if "/search" not in lower_url or "filter=recent" not in lower_url:
            return "Threads mengalihkan pencarian Recent (sesi tidak valid atau butuh login ulang)."

    return None


def _detect_transient_error(page_text: str) -> str | None:
    lower_text = (page_text or "").lower()
    for marker in _TRANSIENT_ERROR_MARKERS:
        if marker in lower_text:
            return f"Threads mengembalikan pesan error sementara ('{marker}')."
    return None


def _extract_external_url(raw_url: str) -> str | None:
    """Validate and unwrap Threads/Instagram outbound redirect links (l.threads.com/?u=...)."""
    cleaned = raw_url.strip()
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.netloc or "").lower()
    if not host:
        return None
    if host in ("l.threads.com", "l.threads.net", "l.instagram.com"):
        target = (parse_qs(parsed.query).get("u") or [None])[0]
        if isinstance(target, str) and target.strip():
            return _extract_external_url(target)
        return None
    if host.endswith("threads.net") or host.endswith("threads.com"):
        return None
    return cleaned


def _is_valid_external_url(raw_url: str) -> bool:
    return _extract_external_url(raw_url) is not None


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
                candidate = _extract_external_url(link)
                if candidate and candidate not in seen_links:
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


@asynccontextmanager
async def threads_browser_session(
    session_path: Path | str,
    headless: bool = True,
) -> AsyncIterator[BrowserContext]:
    """Open one Chromium BrowserContext for a scan cycle and persist refreshed valid cookies."""
    session_file = Path(session_path)
    if not session_file.is_file():
        raise SessionMissingError("File session.json belum tersedia.")

    initial_mtime = session_file.stat().st_mtime
    executable = find_chromium_executable()

    async with async_playwright() as p:
        launch_kwargs: dict[str, Any] = {
            "headless": headless,
            "args": list(_CHROMIUM_ARGS),
        }
        if executable:
            launch_kwargs["executable_path"] = executable

        browser = await p.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            storage_state=str(session_file),
            user_agent=_build_desktop_user_agent(browser.version),
            viewport={"width": 1280, "height": 900},
            locale="en-US",
            timezone_id="Asia/Jakarta",
        )
        await context.add_init_script(_STEALTH_INIT_SCRIPT)
        try:
            yield context
            try:
                cookies = await context.cookies("https://www.threads.com")
                has_sid = any(
                    c.get("name") == "sessionid" and bool(c.get("value"))
                    for c in cookies
                )
                if (
                    has_sid
                    and session_file.is_file()
                    and session_file.stat().st_mtime == initial_mtime
                ):
                    tmp_path = session_file.with_suffix(".json.tmp")
                    await context.storage_state(path=str(tmp_path))
                    if os.name == "posix":
                        os.chmod(tmp_path, 0o600)
                    os.replace(tmp_path, session_file)
                    if os.name == "posix":
                        os.chmod(session_file, 0o600)
            except Exception:
                pass
        finally:
            await browser.close()


async def _scrape_with_context(
    context: BrowserContext,
    search_url: str,
) -> list[dict[str, Any]]:
    existing_pages = [p for p in context.pages if not p.is_closed()]
    page = existing_pages[0] if existing_pages else await context.new_page()
    try:
        await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)

        try:
            await page.wait_for_selector(
                'a[href*="/post/"]', state="attached", timeout=10000
            )
        except PlaywrightTimeoutError:
            pass
        await page.wait_for_timeout(3200)

        cookies = await context.cookies("https://www.threads.com")
        has_session_cookie = any(
            c.get("name") == "sessionid" and bool(c.get("value")) for c in cookies
        )
        has_captcha = await page.evaluate(
            """() => Boolean(document.querySelector(
                'iframe[src*="captcha"], iframe[src*="recaptcha"], iframe[src*="turnstile"], iframe[src*="hcaptcha"]'
            ))"""
        )
        body_text = await page.evaluate(
            "() => document.body ? document.body.innerText.slice(0, 4000) : ''"
        )
        block_reason = detect_auth_wall(
            page.url,
            body_text,
            bool(has_captcha),
            expected_search=True,
            has_session_cookie=has_session_cookie,
        )
        if block_reason:
            raise SessionBlockedError(block_reason)

        transient_err = _detect_transient_error(body_text)
        if transient_err:
            raise ScrapeError(transient_err)

        raw_before = await page.evaluate(_EXTRACT_SCRIPT)
        if not isinstance(raw_before, list):
            raw_before = []
        await page.evaluate("() => window.scrollBy(0, 900)")
        await page.wait_for_timeout(1500)
        raw_after = await page.evaluate(_EXTRACT_SCRIPT)
        if not isinstance(raw_after, list):
            raw_after = []
        return normalize_raw_posts([*raw_before, *raw_after])
    except (SessionBlockedError, ScrapeError):
        raise
    except Exception as exc:
        try:
            await page.close()
        except Exception:
            pass
        raise ScrapeError(f"Gagal membaca pencarian Threads: {exc}") from exc


async def fetch_recent_posts(
    query: str,
    session_path: Path | str,
    headless: bool = True,
    context: BrowserContext | None = None,
) -> list[dict[str, Any]]:
    """Open Threads Recent Search using stored session and extract visible posts."""
    search_url = (
        f"https://www.threads.com/search?q={quote_plus(query.strip())}"
        "&serp_type=default&filter=recent"
    )
    if context is not None:
        return await _scrape_with_context(context, search_url)

    async with threads_browser_session(session_path, headless=headless) as owned_ctx:
        return await _scrape_with_context(owned_ctx, search_url)

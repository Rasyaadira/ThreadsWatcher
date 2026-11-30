"""Telegram Bot API notification sender using Python stdlib."""

from __future__ import annotations

import asyncio
import html
import json
import urllib.error
import urllib.request
from typing import Any


def format_alert_html(
    post: dict[str, Any],
    rule_query: str,
    matched_signals: list[str] | None = None,
) -> str:
    """Format a matched Threads post as safe Telegram HTML."""
    safe_query = html.escape(str(rule_query or ""))
    safe_author = html.escape(str(post.get("author") or "unknown").lstrip("@"))

    raw_text = str(post.get("text") or "").strip()
    if len(raw_text) > 700:
        raw_text = raw_text[:697].rstrip() + "..."
    safe_text = html.escape(raw_text) if raw_text else "(tanpa teks)"

    post_time = post.get("post_time")
    time_line = f" | 🕒 {html.escape(str(post_time))}" if post_time else ""

    lines = [
        f"🔔 <b>Match Keyword:</b> {safe_query}",
        f"👤 @{safe_author}{time_line}",
    ]
    if matched_signals:
        preview = ", ".join(html.escape(str(sig)) for sig in matched_signals[:6])
        lines.append(f"🏷️ <b>Sinyal:</b> {preview}")
    lines.extend(["", safe_text])

    raw_url = str(post.get("url") or "").strip()
    if raw_url.startswith(("https://", "http://")):
        safe_url = html.escape(raw_url, quote=True)
        lines.extend(["", f'<a href="{safe_url}">Buka Postingan di Threads</a>'])

    return "\n".join(lines)


def _redact_token(message: str, bot_token: str) -> str:
    if bot_token and bot_token in message:
        return message.replace(bot_token, "***")
    return message


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    html_text: str,
    timeout: int = 15,
) -> tuple[bool, str]:
    """Send an HTML message via Telegram Bot API. Never leaks bot_token in errors."""
    token = (bot_token or "").strip()
    target_chat = (chat_id or "").strip()
    if not token or not target_chat:
        return False, "Bot Token atau Chat ID Telegram belum diisi."

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": target_chat,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body)
            if data.get("ok"):
                return True, ""
            desc = str(data.get("description") or "Telegram API error")
            return False, _redact_token(desc, token)
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(err_body)
            desc = str(parsed.get("description") or err_body)
        except Exception:
            desc = err_body or f"HTTP {exc.code}"
        return False, _redact_token(f"HTTP {exc.code}: {desc}", token)
    except urllib.error.URLError as exc:
        return False, _redact_token(f"Koneksi Telegram gagal: {exc.reason}", token)
    except Exception as exc:
        return False, _redact_token(f"Gagal kirim Telegram: {exc}", token)


async def send_telegram_async(
    bot_token: str,
    chat_id: str,
    html_text: str,
    timeout: int = 15,
) -> tuple[bool, str]:
    """Async wrapper for sending Telegram messages without blocking the event loop."""
    return await asyncio.to_thread(
        send_telegram_message, bot_token, chat_id, html_text, timeout
    )

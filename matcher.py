"""Pure keyword filtering, link detection, and post age helpers."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

_LINK_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|(?:bit\.ly|t\.co|s\.id|linktr\.ee|tinyurl\.com|rb\.gy|cutt\.ly)/\S+|[a-z0-9-]+\.(?:com|net|org|id|io|app|co|me|xyz|link|gg)/\S+)",
    re.IGNORECASE,
)


def parse_csv_keywords(raw: str | None) -> list[str]:
    """Split comma/newline-separated keywords into normalized lowercase items."""
    if not raw:
        return []
    parts = re.split(r"[,\r\n]+", raw)
    return [p.strip().lower() for p in parts if p.strip()]


def has_link(text: str, external_links: list[str] | None = None) -> bool:
    """Return True if post contains external links or URL-like patterns."""
    if external_links:
        for item in external_links:
            if isinstance(item, str) and item.strip().lower().startswith(("http://", "https://")):
                return True
    return bool(_LINK_RE.search(text or ""))


def post_age_minutes(post_time: str | None, now: datetime | None = None) -> float | None:
    """Parse an ISO-8601 timestamp and return age in minutes, or None if invalid."""
    if not post_time or not isinstance(post_time, str):
        return None
    cleaned = post_time.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    delta = (ref_now - parsed).total_seconds() / 60.0
    return max(0.0, delta)


def matches_rule(
    post: dict[str, Any],
    rule: dict[str, Any],
    max_post_age_min: int = 30,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Check whether a normalized post satisfies the rule filters."""
    text = str(post.get("text") or "")
    text_lower = text.lower()
    external_links = post.get("external_links") or []

    if max_post_age_min and max_post_age_min > 0:
        age = post_age_minutes(post.get("post_time"), now=now)
        if age is not None and age > max_post_age_min:
            return False, "too_old"

    for kw in parse_csv_keywords(rule.get("exclude_keywords")):
        if kw in text_lower:
            return False, f"excluded:{kw}"

    includes = parse_csv_keywords(rule.get("include_keywords"))
    if includes and not any(kw in text_lower for kw in includes):
        return False, "missing_include_keyword"

    if rule.get("require_link") and not has_link(text, external_links):
        return False, "missing_link"

    return True, "matched"

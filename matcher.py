"""Keyword filtering, word-boundary/regex matching, universal pattern tokens, and post age helpers."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

_LINK_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|(?:bit\.ly|t\.co|s\.id|linktr\.ee|tinyurl\.com|rb\.gy|cutt\.ly)/\S+|[a-z0-9-]+\.(?:com|net|org|id|io|app|co|me|xyz|link|gg)/\S+)",
    re.IGNORECASE,
)

_PRICE_SIGNAL_RE = re.compile(
    r"(?:"
    r"rp\.?\s*\d[\d.,]*(?:\s*(?:jt|juta|rb|ribu|k|m))?(?![a-z0-9])"
    r"|(?<![a-z0-9])idr\s*\d[\d.,]*(?:\s*(?:jt|juta|rb|ribu|k|m))?(?![a-z0-9])"
    r"|\$\s*\d[\d.,]*(?:\s*k)?(?![a-z0-9])"
    r"|(?<![a-z0-9])\d{1,4}(?:[.,]\d{1,3})?\s*(?:jt|juta|rb|ribu)(?![a-z0-9])"
    r"|(?<![a-z0-9])\d{2,4}(?:[.,]\d{3})?\s*k(?![a-z0-9])"
    r"|(?<![a-z0-9.,])\d{1,3}(?:[.,]\d{3}){2}(?![a-z0-9.,])"
    r"|(?<![a-z0-9.,])\d{3}[.,]000(?![a-z0-9.,])"
    r")",
    re.IGNORECASE,
)

_UNIT_SIGNAL_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9])\d+(?:[.,]\d+)?\s*(?:\"|inch|inci|inc|hz|khz|mhz|ghz|gb|tb|mb|mah|wh|watt|w|px|fps|ms|ml|liter|l|gr|gram|kg|cm|mm|m2|km|jam|hari|bln|bulan|thn|tahun|pcs|box|pack)(?![a-z0-9])"
    r"|(?<![a-z0-9])\d{3,4}\s*(?:p|x\d{3,4}|×\d{3,4})(?![a-z0-9])"
    r")",
    re.IGNORECASE,
)

_SPEC_SIGNAL_RE = re.compile(
    r"(?:"
    + _UNIT_SIGNAL_RE.pattern
    + r"|(?<![a-z0-9])(?:fhd|qhd|wqhd|uhd|4k|2k|ips|va|tn|oled|amoled|mini-?led|curved|ultrawide|freesync|g-?sync|hdr\d*|srgb|dci-?p3|displayport|hdmi|vesa|usb-?c|type-?c|ssd|nvme|hdd|ddr[45]|ram|vram|rtx\s*\d{3,4}|gtx\s*\d{3,4}|rx\s*\d{3,4})(?![a-z0-9])"
    r")",
    re.IGNORECASE,
)

_PROMO_SIGNAL_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9])\d{1,3}(?:[.,]\d+)?\s*%"
    r"|(?<![a-z0-9])(?:diskon|discount|promo|cashback|voucher|kupon|gratis|free)(?![a-z0-9])"
    r")",
    re.IGNORECASE,
)

_SALE_SIGNAL_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"wts|jual|dijual|jualan|lepas|mahar|nego|nett?|cod|rekber|"
    r"fullset|full\s*set|mulus|nomi|no\s*minus|minus|garansi|"
    r"kelengkapan|dus|box|nota|bekas|second|seken|pemakaian|"
    r"lok(?:asi)?|minat|dm|wa"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)

_MENTION_SIGNAL_RE = re.compile(r"(?<![a-z0-9_])@[a-z0-9._]{2,}", re.IGNORECASE)
_HASHTAG_SIGNAL_RE = re.compile(r"(?<![a-z0-9_])#[a-z0-9_]{2,}", re.IGNORECASE)

_TOKEN_PATTERNS: dict[str, re.Pattern[str]] = {
    "@harga": _PRICE_SIGNAL_RE,
    "@price": _PRICE_SIGNAL_RE,
    "@satuan": _UNIT_SIGNAL_RE,
    "@unit": _UNIT_SIGNAL_RE,
    "@spek": _SPEC_SIGNAL_RE,
    "@spec": _SPEC_SIGNAL_RE,
    "@persen": _PROMO_SIGNAL_RE,
    "@percent": _PROMO_SIGNAL_RE,
    "@diskon": _PROMO_SIGNAL_RE,
    "@mention": _MENTION_SIGNAL_RE,
    "@hashtag": _HASHTAG_SIGNAL_RE,
}


def _split_terms(raw: str | None) -> list[str]:
    """Split comma/newline-separated terms while preserving commas inside /regex/."""
    if not raw:
        return []
    terms: list[str] = []
    buf: list[str] = []
    in_regex = False
    escaped = False

    for ch in raw:
        if in_regex:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == "/":
                in_regex = False
            continue

        if ch == "/" and not "".join(buf).strip():
            in_regex = True
            buf.append(ch)
            continue

        if ch in (",", "\r", "\n"):
            item = "".join(buf).strip()
            if item:
                terms.append(item)
            buf = []
            continue

        buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        terms.append(tail)
    return terms


def _normalize_term(item: str) -> str:
    if (len(item) >= 2 and item.startswith("/") and item.endswith("/")) or item.lower().startswith("re:"):
        return item
    return re.sub(r"\s+", " ", item.lower())


def parse_csv_keywords(raw: str | None) -> list[str]:
    """Split comma/newline-separated keywords into normalized items."""
    return [_normalize_term(item) for item in _split_terms(raw)]


def parse_include_groups(raw: str | None) -> list[list[str]]:
    """Parse newline-separated AND groups, each containing comma-separated OR terms."""
    if not raw:
        return []
    groups: list[list[str]] = []
    for line in raw.splitlines():
        items = [_normalize_term(item) for item in _split_terms(line)]
        if items:
            groups.append(items)
    return groups


@lru_cache(maxsize=512)
def _compile_term_pattern(term: str) -> re.Pattern[str]:
    """Compile a keyword, wildcard (*), or /regex/ term as case-insensitive regex."""
    cleaned = term.strip()
    if len(cleaned) >= 3 and cleaned.startswith("/") and cleaned.endswith("/"):
        body = cleaned[1:-1]
        try:
            return re.compile(body, re.IGNORECASE)
        except re.error:
            pass
    elif cleaned.lower().startswith("re:") and len(cleaned) > 3:
        body = cleaned[3:].strip()
        try:
            return re.compile(body, re.IGNORECASE)
        except re.error:
            pass

    normalized = re.sub(r"\s+", " ", cleaned.lower())
    starts_word = bool(normalized) and not normalized.startswith("*") and normalized[0].isalnum()
    ends_word = bool(normalized) and not normalized.endswith("*") and normalized[-1].isalnum()

    parts = normalized.split("*")
    escaped_parts = [re.sub(r"\\ ", r"\\s+", re.escape(part)) for part in parts]
    pattern_body = "[a-z0-9]*".join(escaped_parts)

    prefix = "(?<![a-z0-9])" if starts_word else ""
    suffix = "(?![a-z0-9])" if ends_word else ""
    return re.compile(f"{prefix}{pattern_body}{suffix}", re.IGNORECASE)


def _find_unique_signals(pattern: re.Pattern[str], text: str) -> list[str]:
    """Collect distinct normalized signal matches in appearance order."""
    seen: set[str] = set()
    hits: list[str] = []
    for m in pattern.finditer(text):
        val = re.sub(r"\s+", " ", m.group(0).strip().lower())
        if val and val not in seen:
            seen.add(val)
            hits.append(val)
    return hits


def _match_term_hits(
    term: str,
    text: str,
    external_links: list[str] | None,
    collect_all: bool = False,
) -> list[str]:
    """Match a keyword, built-in @token, wildcard, or /regex/ against a post."""
    key = term.strip().lower()
    if key in ("@link", "@url"):
        return ["@link"] if has_link(text, external_links) else []

    pattern = _TOKEN_PATTERNS.get(key) or _compile_term_pattern(term)
    if collect_all:
        return _find_unique_signals(pattern, text)

    match = pattern.search(text)
    if not match:
        return []
    val = re.sub(r"\s+", " ", match.group(0).strip().lower())
    return [val or key]


_NON_LATIN_SCRIPT_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u0400-\u04ff\u0600-\u06ff\u0e00-\u0e7f\u0900-\u097f]"
)
_URL_STRIP_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_UI_NOISE_LINE_RE = re.compile(
    r"^(?:\d+[smhdw]|translate|see translation|/|\d+(?:[.,]\d+)?[km]?)$",
    re.IGNORECASE,
)

_MY_MARKER_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9])rm\s*\d[\d.,]*(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:nak|takde|takda|korang|korg|wasap|berbaloi|cheras|selangor|ampang|melawati|johor|penang|melaka|sabah|sarawak|shah\s+alam|petaling|cyberjaya|seremban|wangsa\s+walk|malaysia)(?![a-z0-9])"
    r")",
    re.IGNORECASE,
)

_ID_STRONG_OVERRIDE_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9])rp\.?\s*\d[\d.,]*(?![a-z0-9])"
    r"|(?<![a-z0-9])\d+(?:[.,]\d+)?\s*(?:jt|juta|rb|ribu)(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:jakarta|jaksel|jakbar|jaktim|jakpus|jakut|bandung|bdg|surabaya|sby|jogja|yogyakarta|semarang|malang|medan|bekasi|depok|tangerang|tangsel|bogor|solo|bali|denpasar|palembang|makassar|balikpapan|batam|pekanbaru|lampung|sidoarjo|curug|citra\s*raya|karawaci|bsd|bintaro|cikarang|karawang|indonesia)(?![a-z0-9])"
    r")",
    re.IGNORECASE,
)

_ID_EVIDENCE_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9])rp\.?\s*\d[\d.,]*(?![a-z0-9])"
    r"|(?<![a-z0-9])\d+(?:[.,]\d+)?\s*(?:jt|juta|rb|ribu)(?![a-z0-9])"
    r"|(?<![a-z0-9])[a-z]{5,}nya(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:"
    r"yang|yg|dengan|dgn|untuk|utk|dari|atau|tidak|tdk|gak|gk|ga|nggak|enggak|"
    r"bisa|mau|sudah|udah|belum|blm|masih|baru|bagus|murah|mahal|aman|semua|sedikit|cocok|lebih|"
    r"hanya|cuma|doang|aja|banget|bgt|kali|lagi|punya|kasih|minta|bagi|butuh|cari|dicari|"
    r"rekomen|rekomendasi|mending|soalnya|karena|krn|kalau|kalo|jika|biar|supaya|agar|"
    r"jual|dijual|jualan|beli|dibeli|pembelian|pemakaian|kelengkapan|garansi|harga|mulus|nego|rekber|mahar|lepas|bekas|seken|lok|lokasi|minat|"
    r"diskon|potongan|berlaku|syarat|ketentuan|hingga|khusus|tanggal|lumayan|hemat|dibanding|kerja|buat|fisik|edisi|pakai|tanya|biaya|benerin|habis|berapa|usah|ambil|saja|"
    r"sekitar|daerah|wilayah|kota|kabupaten|segera|cepat|terbatas|buruan|bulan|tahun|minggu|nih|tuh|deh|dong|sih|kok|gan|kak|bang|mbak|bos|"
    r"januari|februari|maret|mei|juni|juli|agustus|oktober|desember|"
    r"jakarta|jaksel|jakbar|jaktim|jakpus|jakut|bandung|bdg|surabaya|sby|jogja|yogyakarta|semarang|malang|medan|bekasi|depok|tangerang|tangsel|bogor|solo|bali|denpasar|palembang|makassar|balikpapan|batam|pekanbaru|lampung|sidoarjo|curug|citra\s*raya|karawaci|bsd|bintaro|cikarang|karawang|indonesia|jkt"
    r")(?![a-z0-9])"
    r")",
    re.IGNORECASE,
)

_FOREIGN_STOP_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"the|is|are|was|were|have|has|had|this|that|these|those|with|from|your|you|my|our|their|"
    r"what|when|where|which|who|why|how|would|could|should|anyone|please|thanks|available|selling|looking\s+for|pickup|shipping|"
    r"el|la|los|las|una|para|con|por|que|como|pero|muy|son|les|des|une|pour|avec|dans|nicht|und|ich|der|die|das|"
    r"ang|mga|yung|naman|kasi|para\s+sa"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)


def is_indonesian_text(text: str) -> bool:
    """Return True when post text appears to be Indonesian (filtering out English, Malay, CJK, etc.)."""
    cleaned_lines = [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not _UI_NOISE_LINE_RE.match(line.strip())
    ]
    cleaned = _URL_STRIP_RE.sub(" ", "\n".join(cleaned_lines)).strip()
    if not cleaned:
        return False

    if len(_NON_LATIN_SCRIPT_RE.findall(cleaned)) >= 2:
        return False

    has_strong_id = bool(_ID_STRONG_OVERRIDE_RE.search(cleaned))
    if _MY_MARKER_RE.search(cleaned) and not has_strong_id:
        return False

    id_hits = len(_ID_EVIDENCE_RE.findall(cleaned))
    if id_hits == 0:
        return False

    foreign_hits = len(_FOREIGN_STOP_RE.findall(cleaned))
    if id_hits == 1 and foreign_hits >= 3 and not has_strong_id:
        return False
    if foreign_hits >= max(4, id_hits * 3):
        return False

    return True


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


def evaluate_rule(
    post: dict[str, Any],
    rule: dict[str, Any],
    max_post_age_min: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate a post against rule filters and return match result, reason, and signals."""
    text = str(post.get("text") or "")
    external_links = post.get("external_links") or []

    if max_post_age_min and max_post_age_min > 0:
        age = post_age_minutes(post.get("post_time"), now=now)
        if age is not None and age > max_post_age_min:
            return {"matched": False, "reason": "too_old", "signals": []}

    if rule.get("indonesian_only") and not is_indonesian_text(text):
        return {"matched": False, "reason": "non_indonesian", "signals": []}

    for term in parse_csv_keywords(rule.get("exclude_keywords")):
        if _match_term_hits(term, text, external_links):
            return {"matched": False, "reason": f"excluded:{term}", "signals": []}

    try:
        min_matches = max(1, int(rule.get("min_matches") or 1))
    except (TypeError, ValueError):
        min_matches = 1

    include_groups = parse_include_groups(rule.get("include_keywords"))
    single_multi_pattern = len(include_groups) == 1 and len(include_groups[0]) == 1 and min_matches > 1

    signals: list[str] = []
    seen_signals: set[str] = set()

    def _add_signals(items: list[str]) -> None:
        for item in items:
            key = item.lower()
            if key not in seen_signals:
                seen_signals.add(key)
                signals.append(item)

    for group in include_groups:
        group_hits: list[str] = []
        for term in group:
            hits = _match_term_hits(
                term,
                text,
                external_links,
                collect_all=single_multi_pattern,
            )
            if hits:
                group_hits.extend(hits)
        if not group_hits:
            return {"matched": False, "reason": "missing_include_keyword", "signals": signals}
        _add_signals(group_hits)

    detect_spec = bool(rule.get("detect_spec"))
    detect_price = bool(rule.get("detect_price"))
    detect_sale = bool(rule.get("detect_sale"))
    if detect_spec:
        _add_signals(_find_unique_signals(_SPEC_SIGNAL_RE, text))
    if detect_price:
        _add_signals(_find_unique_signals(_PRICE_SIGNAL_RE, text))
    if detect_sale:
        _add_signals(_find_unique_signals(_SALE_SIGNAL_RE, text))

    has_signal_filter = bool(include_groups or detect_spec or detect_price or detect_sale)
    if has_signal_filter and len(signals) < min_matches:
        return {
            "matched": False,
            "reason": f"insufficient_matches:{len(signals)}/{min_matches}",
            "signals": signals,
        }

    if rule.get("require_link") and not has_link(text, external_links):
        return {"matched": False, "reason": "missing_link", "signals": signals}

    return {"matched": True, "reason": "matched", "signals": signals}


def matches_rule(
    post: dict[str, Any],
    rule: dict[str, Any],
    max_post_age_min: int = 30,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Check whether a normalized post satisfies the rule filters."""
    result = evaluate_rule(post, rule, max_post_age_min=max_post_age_min, now=now)
    return bool(result["matched"]), str(result["reason"])

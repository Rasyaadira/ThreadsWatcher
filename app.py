"""FastAPI web dashboard, auth, and background Threads keyword monitor."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import random
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from db import Database, utc_now_iso
from matcher import evaluate_rule, post_age_minutes
from notifier import format_alert_html, send_telegram_async
from scraper import (
    ScrapeError,
    SessionBlockedError,
    SessionMissingError,
    fetch_recent_posts,
    find_chromium_executable,
    threads_browser_session,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_INDEX = BASE_DIR / "static" / "index.html"
COOKIE_NAME = "tka_auth"
COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
MAX_SESSION_BYTES = 2 * 1024 * 1024  # 2 MB


def load_dotenv_file(env_path: Path) -> None:
    """Load simple KEY=VALUE pairs from .env without overriding real env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, val)


load_dotenv_file(BASE_DIR / ".env")


def _chmod_600_if_posix(path: Path) -> None:
    if os.name == "posix":
        os.chmod(path, 0o600)


def _load_or_create_secret(path: Path, generator) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    value = generator()
    path.write_text(value, encoding="utf-8")
    _chmod_600_if_posix(path)
    return value


DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SESSION_FILE = DATA_DIR / "session.json"

_env_password = (os.environ.get("ADMIN_PASSWORD") or "").strip()
if _env_password:
    ADMIN_PASSWORD = _env_password
else:
    _pw_file = DATA_DIR / ".admin_password"
    _existed = _pw_file.is_file()
    ADMIN_PASSWORD = _load_or_create_secret(
        _pw_file, lambda: secrets.token_urlsafe(12)[:16]
    )
    if not _existed:
        print(f"[INIT] Password dashboard otomatis dibuat: {ADMIN_PASSWORD}")

_COOKIE_SECRET = _load_or_create_secret(
    DATA_DIR / ".cookie_secret", lambda: secrets.token_hex(32)
)
_SIGNING_KEY = hashlib.sha256(
    f"{ADMIN_PASSWORD}:{_COOKIE_SECRET}".encode("utf-8")
).digest()

db = Database(DATA_DIR / "app.db")
wake_event = asyncio.Event()
_force_check_once = False


def _sign_auth_cookie(ts: int | None = None) -> str:
    issued = int(ts if ts is not None else time.time())
    payload = str(issued)
    sig = hmac.new(_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_auth_cookie(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    payload, sig = token.split(".", 1)
    if not payload.isdigit():
        return False
    issued = int(payload)
    now = int(time.time())
    if issued > now + 60 or (now - issued) > COOKIE_MAX_AGE:
        return False
    expected = hmac.new(
        _SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def require_auth(request: Request) -> None:
    """FastAPI dependency rejecting unauthenticated /api/* requests."""
    if not _verify_auth_cookie(request.cookies.get(COOKIE_NAME)):
        raise HTTPException(status_code=401, detail="Autentikasi diperlukan.")


def _mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 10:
        return "*" * len(token)
    return f"{token[:6]}...{token[-4:]}"


def _telegram_configured(settings: dict[str, Any]) -> bool:
    return bool(settings.get("telegram_bot_token") and settings.get("telegram_chat_id"))


def _settings_view(settings: dict[str, Any]) -> dict[str, Any]:
    token = settings.get("telegram_bot_token", "")
    return {
        "telegram_bot_token_masked": _mask_token(token),
        "telegram_configured": _telegram_configured(settings),
        "telegram_chat_id": settings.get("telegram_chat_id", ""),
        "poll_interval_sec": settings["poll_interval_sec"],
        "jitter_sec": settings["jitter_sec"],
        "max_post_age_min": settings["max_post_age_min"],
        "monitor_enabled": settings["monitor_enabled"],
    }


_INTER_QUERY_SLEEP_RANGE = (0.5, 1.0)


def _next_poll_delay(settings: dict[str, Any], elapsed_sec: float) -> float:
    """Return wait so cycles start about poll_interval_sec apart, plus jitter."""
    base = float(settings["poll_interval_sec"])
    jitter = random.uniform(0.0, float(settings["jitter_sec"]))
    return max(0.0, base - max(0.0, elapsed_sec)) + jitter


def _split_rule_queries(raw_query: str) -> list[str]:
    """Split a rule's query string on commas/newlines while keeping unique order."""
    seen: set[str] = set()
    queries: list[str] = []
    for part in re.split(r"[,\r\n]+", str(raw_query or "")):
        cleaned = part.strip()
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            queries.append(cleaned)
    return queries


async def process_rule_scan(
    database: Database,
    rule: dict[str, Any],
    settings: dict[str, Any],
    session_path: Path,
    fetch_fn=fetch_recent_posts,
    notify_fn=send_telegram_async,
    context: Any = None,
    cycle_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Scan one keyword rule (single or comma-separated queries), dedupe, match, and notify."""
    sub_queries = _split_rule_queries(rule["query"]) or [rule["query"].strip()]
    is_first_seed = not bool(rule.get("seeded"))
    total_fetched = 0
    matched_count = 0
    any_success = False
    network_fetches = 0
    last_scrape_error: ScrapeError | None = None

    for q_idx, sub_query in enumerate(sub_queries):
        cache_key = sub_query.lower()
        used_cache = cycle_cache is not None and cache_key in cycle_cache
        if used_cache:
            posts = cycle_cache[cache_key]
            any_success = True
        else:
            try:
                if context is not None and fetch_fn is fetch_recent_posts:
                    posts = await fetch_recent_posts(sub_query, session_path, context=context)
                else:
                    posts = await fetch_fn(sub_query, session_path)
                any_success = True
                network_fetches += 1
                if cycle_cache is not None:
                    cycle_cache[cache_key] = posts
            except SessionBlockedError as exc:
                reason = str(exc)
                database.update_settings({"monitor_enabled": False})
                database.set_status(
                    state="paused_auth_required",
                    message=reason,
                    last_error=reason,
                    last_check_at=utc_now_iso(),
                )
                if _telegram_configured(settings):
                    warn_html = (
                        "⚠️ <b>Pemantauan Threads Dijeda</b>\n"
                        f"{html.escape(reason)}\n\n"
                        "Silakan ambil cookie/sesi baru dari <code>threads.com</code> (atau <code>login_helper.py</code>) lalu simpan di tab <b>Sesi</b> dashboard."
                    )
                    await notify_fn(
                        settings["telegram_bot_token"],
                        settings["telegram_chat_id"],
                        warn_html,
                    )
                return {
                    "blocked": True,
                    "error": reason,
                    "fetched": total_fetched,
                    "matched": matched_count,
                    "network_fetches": network_fetches,
                }
            except ScrapeError as exc:
                last_scrape_error = exc
                network_fetches += 1
                posts = []

        total_fetched += len(posts)
        for post in posts:
            post_id = str(post.get("post_id") or "").strip()
            if not post_id or database.is_seen(post_id):
                continue
            database.mark_seen(post_id)

            if is_first_seed:
                age = post_age_minutes(post.get("post_time"))
                if age is None or age > 5.0:
                    continue

            eval_res = evaluate_rule(
                post,
                rule,
                max_post_age_min=settings["max_post_age_min"],
            )
            if not eval_res["matched"]:
                continue

            matched_count += 1
            notified = False
            notify_error = ""
            if _telegram_configured(settings):
                msg_html = format_alert_html(
                    post, sub_query, matched_signals=eval_res["signals"]
                )
                notified, notify_error = await notify_fn(
                    settings["telegram_bot_token"],
                    settings["telegram_chat_id"],
                    msg_html,
                )
            else:
                notify_error = "Telegram belum dikonfigurasi."

            database.add_alert(
                post_id=post_id,
                rule_id=rule.get("id"),
                rule_query=sub_query,
                author=str(post.get("author") or "unknown"),
                text=str(post.get("text") or ""),
                url=str(post.get("url") or ""),
                post_time=post.get("post_time"),
                notified=notified,
                notify_error=notify_error,
            )

        if not used_cache and q_idx < len(sub_queries) - 1:
            await asyncio.sleep(random.uniform(*_INTER_QUERY_SLEEP_RANGE))

    if is_first_seed and any_success and rule.get("id") is not None:
        database.mark_rule_seeded(int(rule["id"]))

    if last_scrape_error is not None and not any_success:
        raise last_scrape_error

    return {
        "blocked": False,
        "fetched": total_fetched,
        "matched": matched_count,
        "network_fetches": network_fetches,
        "error": str(last_scrape_error) if last_scrape_error else None,
    }


async def _wait_for_wake(timeout_sec: float) -> None:
    try:
        await asyncio.wait_for(wake_event.wait(), timeout=max(0.1, timeout_sec))
    except asyncio.TimeoutError:
        pass
    finally:
        wake_event.clear()


async def monitor_loop() -> None:
    """Background loop that polls Threads Recent Search for enabled rules."""
    global _force_check_once
    while True:
        try:
            settings = db.get_settings()
            run_once = _force_check_once
            if not settings["monitor_enabled"] and not run_once:
                await _wait_for_wake(60.0)
                continue

            _force_check_once = False

            if not SESSION_FILE.is_file():
                db.set_status(
                    state="needs_session",
                    message="Menunggu upload session.json Threads.",
                )
                await _wait_for_wake(15.0)
                continue

            rules = db.list_rules(enabled_only=True)
            if not rules:
                db.set_status(
                    state="idle",
                    message="Belum ada keyword aktif.",
                )
                await _wait_for_wake(15.0)
                continue

            db.set_status(
                state="checking",
                message=f"Memeriksa {len(rules)} keyword...",
                last_error=None,
            )

            blocked = False
            last_error: str | None = None
            total_matched = 0
            cycle_cache: dict[str, list[dict[str, Any]]] = {}

            cycle_started = time.monotonic()
            try:
                async with threads_browser_session(SESSION_FILE) as browser_ctx:
                    for idx, rule in enumerate(rules):
                        latest_settings = db.get_settings()
                        if not latest_settings["monitor_enabled"] and not run_once:
                            break
                        network_fetches = 0
                        try:
                            result = await process_rule_scan(
                                db,
                                rule,
                                latest_settings,
                                SESSION_FILE,
                                context=browser_ctx,
                                cycle_cache=cycle_cache,
                            )
                            network_fetches = int(result.get("network_fetches", 0))
                            if result.get("blocked"):
                                blocked = True
                                break
                            if result.get("error"):
                                last_error = str(result["error"])
                            total_matched += int(result.get("matched", 0))
                        except ScrapeError as exc:
                            last_error = str(exc)
                        except Exception as exc:
                            last_error = f"Error tak terduga: {exc}"

                        if network_fetches > 0 and idx < len(rules) - 1:
                            await asyncio.sleep(random.uniform(*_INTER_QUERY_SLEEP_RANGE))
            except SessionMissingError as exc:
                last_error = str(exc)
                db.set_status(state="needs_session", message=last_error)
                blocked = True

            if not blocked:
                cur_status = db.get_status()
                checks = int(cur_status.get("checks_count") or 0) + 1
                latest_settings = db.get_settings()
                if last_error:
                    db.set_status(
                        state="error" if latest_settings["monitor_enabled"] else "idle",
                        message=f"Cek selesai dengan catatan: {last_error}",
                        last_error=last_error,
                        last_check_at=utc_now_iso(),
                        checks_count=checks,
                    )
                else:
                    msg = (
                        f"Aktif — cek terakhir menemukan {total_matched} match baru."
                        if latest_settings["monitor_enabled"]
                        else "Cek manual selesai."
                    )
                    db.set_status(
                        state="running" if latest_settings["monitor_enabled"] else "idle",
                        message=msg,
                        last_error=None,
                        last_check_at=utc_now_iso(),
                        checks_count=checks,
                    )

            latest_settings = db.get_settings()
            if not latest_settings["monitor_enabled"]:
                await _wait_for_wake(60.0)
            else:
                elapsed = time.monotonic() - cycle_started
                delay = _next_poll_delay(latest_settings, elapsed)
                await _wait_for_wake(delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            db.set_status(
                state="error",
                message=f"Loop monitor error: {exc}",
                last_error=str(exc),
            )
            await _wait_for_wake(15.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    worker_task: asyncio.Task[None] | None = None
    if os.environ.get("DISABLE_WORKER") != "1":
        worker_task = asyncio.create_task(monitor_loop())
    try:
        yield
    finally:
        if worker_task is not None:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass
        db.close()


app = FastAPI(title="Threads Keyword Alert", lifespan=lifespan)


class LoginBody(BaseModel):
    password: str


class SettingsBody(BaseModel):
    telegram_bot_token: str | None = None
    clear_telegram_token: bool = False
    telegram_chat_id: str | None = None
    poll_interval_sec: int | None = None
    jitter_sec: int | None = None
    max_post_age_min: int | None = None


class RuleCreateBody(BaseModel):
    query: str = Field(..., min_length=1, max_length=200)
    include_keywords: str = ""
    exclude_keywords: str = ""
    require_link: bool = False
    detect_price: bool = False
    detect_spec: bool = False
    detect_sale: bool = False
    min_matches: int = Field(default=1, ge=1, le=10)
    indonesian_only: bool = False


class RulePatchBody(BaseModel):
    enabled: bool


class SessionUploadBody(BaseModel):
    storage_state: dict[str, Any] | list[Any] | str


class SimulateBody(BaseModel):
    author: str = "tester"
    text: str
    url: str = "https://www.threads.com/@tester/post/SIM123"
    rule_id: int | None = None
    send_telegram: bool = True


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    return FileResponse(STATIC_INDEX)


@app.post("/api/login")
def login(body: LoginBody, response: Response) -> dict[str, Any]:
    if not hmac.compare_digest(body.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="Password salah.")
    response.set_cookie(
        key=COOKIE_NAME,
        value=_sign_auth_cookie(),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=COOKIE_NAME)
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, bool]:
    return {"authenticated": _verify_auth_cookie(request.cookies.get(COOKIE_NAME))}


@app.get("/api/status", dependencies=[Depends(require_auth)])
def get_status() -> dict[str, Any]:
    settings = db.get_settings()
    status = db.get_status()
    session_present = SESSION_FILE.is_file()
    session_updated_at = None
    if session_present:
        mtime = SESSION_FILE.stat().st_mtime
        session_updated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime))
    return {
        **status,
        "monitor_enabled": settings["monitor_enabled"],
        "session_present": session_present,
        "session_updated_at": session_updated_at,
        "chromium_path": find_chromium_executable() or "Playwright bundled",
        "rules_count": len(db.list_rules()),
        "enabled_rules_count": len(db.list_rules(enabled_only=True)),
        "alerts_count": db.count_alerts(),
        "telegram_configured": _telegram_configured(settings),
    }


@app.get("/api/settings", dependencies=[Depends(require_auth)])
def get_settings() -> dict[str, Any]:
    return _settings_view(db.get_settings())


@app.put("/api/settings", dependencies=[Depends(require_auth)])
def put_settings(body: SettingsBody) -> dict[str, Any]:
    updates = body.model_dump(exclude_none=True, exclude={"clear_telegram_token"})
    updated = db.update_settings(
        updates, clear_telegram_token=body.clear_telegram_token
    )
    return _settings_view(updated)


@app.post("/api/monitor/start", dependencies=[Depends(require_auth)])
def monitor_start() -> dict[str, Any]:
    db.update_settings({"monitor_enabled": True})
    status = db.set_status(
        state="running",
        message="Menunggu jadwal cek...",
        last_error=None,
    )
    wake_event.set()
    return {"ok": True, "monitor_enabled": True, "status": status}


@app.post("/api/monitor/stop", dependencies=[Depends(require_auth)])
def monitor_stop() -> dict[str, Any]:
    db.update_settings({"monitor_enabled": False})
    status = db.set_status(
        state="idle",
        message="Dihentikan oleh pengguna.",
    )
    wake_event.set()
    return {"ok": True, "monitor_enabled": False, "status": status}


@app.post("/api/monitor/check-now", dependencies=[Depends(require_auth)])
def monitor_check_now() -> dict[str, Any]:
    global _force_check_once
    _force_check_once = True
    wake_event.set()
    return {"ok": True, "message": "Pengecekan segera dijadwalkan."}


@app.get("/api/rules", dependencies=[Depends(require_auth)])
def list_rules() -> dict[str, Any]:
    return {"rules": db.list_rules()}


@app.post("/api/rules", dependencies=[Depends(require_auth)])
def create_rule(body: RuleCreateBody) -> dict[str, Any]:
    try:
        rule = db.create_rule(
            query=body.query,
            include_keywords=body.include_keywords,
            exclude_keywords=body.exclude_keywords,
            require_link=body.require_link,
            detect_price=body.detect_price,
            detect_spec=body.detect_spec,
            detect_sale=body.detect_sale,
            min_matches=body.min_matches,
            indonesian_only=body.indonesian_only,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"rule": rule}


@app.put("/api/rules/{rule_id}", dependencies=[Depends(require_auth)])
def update_rule(rule_id: int, body: RuleCreateBody) -> dict[str, Any]:
    try:
        rule = db.update_rule(
            rule_id=rule_id,
            query=body.query,
            include_keywords=body.include_keywords,
            exclude_keywords=body.exclude_keywords,
            require_link=body.require_link,
            detect_price=body.detect_price,
            detect_spec=body.detect_spec,
            detect_sale=body.detect_sale,
            min_matches=body.min_matches,
            indonesian_only=body.indonesian_only,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not rule:
        raise HTTPException(status_code=404, detail="Rule tidak ditemukan.")
    return {"ok": True, "rule": rule}


@app.patch("/api/rules/{rule_id}", dependencies=[Depends(require_auth)])
def patch_rule(rule_id: int, body: RulePatchBody) -> dict[str, Any]:
    if not db.toggle_rule(rule_id, body.enabled):
        raise HTTPException(status_code=404, detail="Rule tidak ditemukan.")
    return {"ok": True, "rule": db.get_rule(rule_id)}


@app.delete("/api/rules/{rule_id}", dependencies=[Depends(require_auth)])
def delete_rule(rule_id: int) -> dict[str, Any]:
    if not db.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="Rule tidak ditemukan.")
    return {"ok": True}


@app.get("/api/alerts", dependencies=[Depends(require_auth)])
def list_alerts(limit: int = 50) -> dict[str, Any]:
    return {"alerts": db.list_alerts(limit=limit)}


@app.delete("/api/alerts", dependencies=[Depends(require_auth)])
def clear_alerts() -> dict[str, Any]:
    db.clear_alerts()
    return {"ok": True}


_SAMESITE_MAP = {
    "lax": "Lax",
    "strict": "Strict",
    "none": "None",
    "no_restriction": "None",
}


def _normalize_session_state(parsed: Any) -> dict[str, Any]:
    """Accept Playwright storage_state dict or raw Cookie-Editor JSON array."""
    if isinstance(parsed, list):
        raw_cookies = parsed
        origins: list[Any] = []
    elif isinstance(parsed, dict):
        raw_cookies = parsed.get("cookies")
        origins = parsed.get("origins") if isinstance(parsed.get("origins"), list) else []
    else:
        raise HTTPException(
            status_code=400,
            detail="Session harus berupa JSON object Playwright atau array Cookie-Editor.",
        )

    if not isinstance(raw_cookies, list) or not all(isinstance(c, dict) for c in raw_cookies):
        raise HTTPException(
            status_code=400,
            detail="Field 'cookies' harus berupa daftar cookie yang valid.",
        )

    normalized_cookies: list[dict[str, Any]] = []
    for c in raw_cookies:
        name = str(c.get("name") or "").strip()
        value = c.get("value")
        if not name or value is None:
            continue
        ss_raw = str(c.get("sameSite") or "").strip().lower()
        same_site = _SAMESITE_MAP.get(ss_raw, "Lax")
        expires = c.get("expires")
        if expires is None:
            if c.get("session"):
                expires = -1
            elif c.get("expirationDate") is not None:
                try:
                    expires = float(c["expirationDate"])
                except (TypeError, ValueError):
                    expires = -1
            else:
                expires = -1
        normalized_cookies.append(
            {
                "name": name,
                "value": str(value),
                "domain": str(c.get("domain") or ".threads.com"),
                "path": str(c.get("path") or "/"),
                "expires": expires,
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", True)),
                "sameSite": same_site,
            }
        )

    if not normalized_cookies:
        raise HTTPException(status_code=400, detail="Daftar cookie kosong.")
    if not any(c["name"] == "sessionid" and c["value"] for c in normalized_cookies):
        raise HTTPException(
            status_code=400,
            detail="Cookie 'sessionid' tidak ditemukan. Pastikan sudah login ke threads.com sebelum export.",
        )

    return {"cookies": normalized_cookies, "origins": origins}


@app.post("/api/session", dependencies=[Depends(require_auth)])
def upload_session(body: SessionUploadBody) -> dict[str, Any]:
    raw_state = body.storage_state
    if isinstance(raw_state, str):
        if len(raw_state.encode("utf-8")) > MAX_SESSION_BYTES:
            raise HTTPException(status_code=400, detail="Ukuran session JSON melebihi 2 MB.")
        try:
            parsed = json.loads(raw_state)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Format JSON session tidak valid.") from exc
    else:
        parsed = raw_state

    normalized = _normalize_session_state(parsed)
    serialized = json.dumps(normalized)
    if len(serialized.encode("utf-8")) > MAX_SESSION_BYTES:
        raise HTTPException(status_code=400, detail="Ukuran session JSON melebihi 2 MB.")

    tmp_path = DATA_DIR / "session.json.tmp"
    tmp_path.write_text(serialized, encoding="utf-8")
    _chmod_600_if_posix(tmp_path)
    os.replace(tmp_path, SESSION_FILE)
    _chmod_600_if_posix(SESSION_FILE)

    return {"ok": True, "cookies_count": len(normalized["cookies"])}


@app.delete("/api/session", dependencies=[Depends(require_auth)])
def delete_session() -> dict[str, Any]:
    if SESSION_FILE.exists():
        SESSION_FILE.unlink()
    return {"ok": True}


@app.post("/api/test-telegram", dependencies=[Depends(require_auth)])
async def test_telegram() -> dict[str, Any]:
    settings = db.get_settings()
    ok, error = await send_telegram_async(
        settings["telegram_bot_token"],
        settings["telegram_chat_id"],
        "✅ <b>Tes Notifikasi Threads Keyword Alert</b>\nBot Telegram terhubung dan siap mengirim alert.",
    )
    return {"ok": ok, "error": error}


@app.post("/api/simulate", dependencies=[Depends(require_auth)])
async def simulate_post(body: SimulateBody) -> dict[str, Any]:
    settings = db.get_settings()
    target_rules: list[dict[str, Any]]
    if body.rule_id is not None:
        rule = db.get_rule(body.rule_id)
        if not rule:
            raise HTTPException(status_code=404, detail="Rule tidak ditemukan.")
        target_rules = [rule]
    else:
        target_rules = db.list_rules(enabled_only=True) or db.list_rules()
        if not target_rules:
            target_rules = [
                {
                    "id": None,
                    "query": "simulasi",
                    "include_keywords": "",
                    "exclude_keywords": "",
                    "require_link": False,
                }
            ]

    post_match = re.search(r"/post/([A-Za-z0-9_-]+)", body.url)
    post_id = post_match.group(1) if post_match else f"SIM_{int(time.time())}"
    post = {
        "post_id": post_id,
        "author": body.author.lstrip("@") or "tester",
        "text": body.text,
        "url": body.url,
        "post_time": utc_now_iso(),
        "external_links": [],
    }

    matched_rule: dict[str, Any] | None = None
    matched_signals: list[str] = []
    last_reason = "no_match"
    best_signals: list[str] = []
    for r in target_rules:
        eval_res = evaluate_rule(
            post, r, max_post_age_min=settings["max_post_age_min"]
        )
        last_reason = eval_res["reason"]
        if len(eval_res["signals"]) > len(best_signals):
            best_signals = eval_res["signals"]
        if eval_res["matched"]:
            matched_rule = r
            matched_signals = eval_res["signals"]
            break

    if not matched_rule:
        return {
            "matched": False,
            "reason": last_reason,
            "signals": best_signals,
            "alert": None,
            "notified": False,
            "notify_error": "",
        }

    notified = False
    notify_error = ""
    if body.send_telegram:
        if _telegram_configured(settings):
            msg_html = format_alert_html(
                post, matched_rule["query"], matched_signals=matched_signals
            )
            notified, notify_error = await send_telegram_async(
                settings["telegram_bot_token"],
                settings["telegram_chat_id"],
                msg_html,
            )
        else:
            notify_error = "Telegram belum dikonfigurasi."

    alert = db.add_alert(
        post_id=post_id,
        rule_id=matched_rule.get("id"),
        rule_query=matched_rule["query"],
        author=post["author"],
        text=post["text"],
        url=post["url"],
        post_time=post["post_time"],
        notified=notified,
        notify_error=notify_error,
    )

    return {
        "matched": True,
        "reason": "matched",
        "signals": matched_signals,
        "alert": alert,
        "notified": notified,
        "notify_error": notify_error,
    }

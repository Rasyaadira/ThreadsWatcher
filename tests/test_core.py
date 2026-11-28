"""Unit and integration tests for Threads Keyword Alert."""

from __future__ import annotations

import asyncio
import http.cookiejar
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import db as db_mod
import matcher
import notifier
import scraper


class TestMatcher(unittest.TestCase):
    def test_include_exclude_case_insensitive(self) -> None:
        rule = {
            "query": "referal",
            "include_keywords": "SLOT, Cepat",
            "exclude_keywords": "JOKI, judol",
            "require_link": False,
        }
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        fresh = (now - timedelta(minutes=3)).isoformat()

        ok, reason = matcher.matches_rule(
            {"text": "Ada slot referal cepaT nih!", "post_time": fresh},
            rule,
            max_post_age_min=30,
            now=now,
        )
        self.assertTrue(ok, reason)

        ok, reason = matcher.matches_rule(
            {"text": "Jasa joki slot referal", "post_time": fresh},
            rule,
            max_post_age_min=30,
            now=now,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "excluded:joki")

        ok, reason = matcher.matches_rule(
            {"text": "Info referal biasa aja", "post_time": fresh},
            rule,
            max_post_age_min=30,
            now=now,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "missing_include_keyword")

    def test_require_link_text_and_external_links(self) -> None:
        rule = {
            "query": "referal",
            "include_keywords": "",
            "exclude_keywords": "",
            "require_link": True,
        }
        ok, reason = matcher.matches_rule(
            {"text": "Klaim sekarang tanpa url"},
            rule,
            max_post_age_min=0,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "missing_link")

        ok, _ = matcher.matches_rule(
            {"text": "Daftar di https://contoh.id/ref123"},
            rule,
            max_post_age_min=0,
        )
        self.assertTrue(ok)

        ok, _ = matcher.matches_rule(
            {"text": "Cek bio", "external_links": ["https://s.id/bonus"]},
            rule,
            max_post_age_min=0,
        )
        self.assertTrue(ok)

    def test_post_age_limits(self) -> None:
        rule = {"query": "ref", "include_keywords": "", "exclude_keywords": "", "require_link": False}
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        stale = (now - timedelta(minutes=45)).isoformat()
        fresh = (now - timedelta(minutes=10)).isoformat()

        ok, reason = matcher.matches_rule({"text": "ref", "post_time": stale}, rule, max_post_age_min=30, now=now)
        self.assertFalse(ok)
        self.assertEqual(reason, "too_old")

        ok, _ = matcher.matches_rule({"text": "ref", "post_time": fresh}, rule, max_post_age_min=30, now=now)
        self.assertTrue(ok)

        ok, _ = matcher.matches_rule({"text": "ref", "post_time": None}, rule, max_post_age_min=30, now=now)
        self.assertTrue(ok)


class TestDatabase(unittest.TestCase):
    def test_settings_token_preservation_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            database = db_mod.Database(Path(tmp) / "test.db")
            try:
                s = database.update_settings(
                    {
                        "telegram_bot_token": "123456:SECRETTOKEN",
                        "telegram_chat_id": "999888",
                        "poll_interval_sec": 10,
                        "jitter_sec": 999,
                        "max_post_age_min": -5,
                    }
                )
                self.assertEqual(s["telegram_bot_token"], "123456:SECRETTOKEN")
                self.assertEqual(s["poll_interval_sec"], 45)
                self.assertEqual(s["jitter_sec"], 300)
                self.assertEqual(s["max_post_age_min"], 0)

                # Empty token must NOT wipe existing token unless clear_telegram_token=True
                s2 = database.update_settings({"telegram_bot_token": "", "poll_interval_sec": 75})
                self.assertEqual(s2["telegram_bot_token"], "123456:SECRETTOKEN")
                self.assertEqual(s2["poll_interval_sec"], 75)

                s3 = database.update_settings({}, clear_telegram_token=True)
                self.assertEqual(s3["telegram_bot_token"], "")
            finally:
                database.close()

    def test_rules_seen_and_alert_cap(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            database = db_mod.Database(Path(tmp) / "test.db")
            try:
                rule = database.create_rule("referal", "slot", "joki", True)
                self.assertTrue(rule["enabled"])
                self.assertFalse(rule["seeded"])
                self.assertTrue(database.toggle_rule(rule["id"], False))
                self.assertFalse(database.get_rule(rule["id"])["enabled"])
                database.mark_rule_seeded(rule["id"])
                self.assertTrue(database.get_rule(rule["id"])["seeded"])

                self.assertFalse(database.is_seen("POST1"))
                database.mark_seen("POST1")
                self.assertTrue(database.is_seen("POST1"))

                for i in range(215):
                    database.add_alert(
                        post_id=f"P{i}",
                        rule_id=rule["id"],
                        rule_query="referal",
                        author="user",
                        text=f"pesan {i}",
                        url=f"https://www.threads.com/@user/post/P{i}",
                    )
                self.assertEqual(database.count_alerts(), 200)
                self.assertEqual(database.list_alerts(limit=5)[0]["post_id"], "P214")
                self.assertTrue(database.delete_rule(rule["id"]))
            finally:
                database.close()


class TestNotifier(unittest.TestCase):
    def test_format_html_escapes_and_checks_url(self) -> None:
        msg = notifier.format_alert_html(
            {
                "author": "@budi<script>",
                "text": "Claim <a href='x'>link</a> sekarang & cepat",
                "url": "javascript:alert(1)",
                "post_time": "2026-11-28T12:00:00Z",
            },
            "ref<1>",
        )
        self.assertIn("&lt;script&gt;", msg)
        self.assertIn("ref&lt;1&gt;", msg)
        self.assertNotIn("javascript:alert(1)", msg)

        msg_valid = notifier.format_alert_html(
            {
                "author": "ani",
                "text": "Cek ini",
                "url": "https://www.threads.com/@ani/post/XYZ",
            },
            "ref",
        )
        self.assertIn('href="https://www.threads.com/@ani/post/XYZ"', msg_valid)

    def test_send_telegram_success_and_error_redaction(self) -> None:
        class _FakeResp:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch("urllib.request.urlopen", return_value=_FakeResp(b'{"ok": true}')):
            ok, err = notifier.send_telegram_message("111:SECRET", "222", "hello")
            self.assertTrue(ok)
            self.assertEqual(err, "")

        token = "999:SUPERSECRETTOKEN"
        http_err = urllib.error.HTTPError(
            url=f"https://api.telegram.org/bot{token}/sendMessage",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=io.BytesIO(f'{{"ok":false,"description":"bad {token}"}}'.encode()),
        )
        with patch("urllib.request.urlopen", side_effect=http_err):
            ok, err = notifier.send_telegram_message(token, "222", "hello")
            self.assertFalse(ok)
            self.assertNotIn(token, err)
            self.assertIn("***", err)


class TestScraperHelpers(unittest.TestCase):
    def test_detect_auth_wall(self) -> None:
        self.assertIsNotNone(scraper.detect_auth_wall("https://www.threads.com/login", ""))
        self.assertIsNotNone(scraper.detect_auth_wall("https://www.threads.com/challenge/123", ""))
        self.assertIsNotNone(
            scraper.detect_auth_wall("https://www.threads.com/search", "Search", has_captcha_frame=True)
        )
        self.assertIsNotNone(
            scraper.detect_auth_wall("https://www.threads.com/search", "Please Log in to Threads to continue")
        )
        self.assertIsNone(
            scraper.detect_auth_wall("https://www.threads.com/search?q=referal&filter=recent", "Recent posts")
        )

    def test_normalize_raw_posts(self) -> None:
        raw = [
            {
                "href": "/@alice/post/ABC123?x=1",
                "text": "  Bagi link referal  \n\n  https://s.id/abc  ",
                "post_time": "2026-11-28T12:00:00Z",
                "external_links": [
                    "https://www.threads.com/@alice",
                    "https://s.id/abc",
                    "https://s.id/abc",
                ],
            },
            {
                "href": "https://www.threads.com/@alice/post/ABC123",
                "text": "Duplicate",
            },
            {
                "href": "/@bob",
                "text": "Not a post",
            },
        ]
        posts = scraper.normalize_raw_posts(raw)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["post_id"], "ABC123")
        self.assertEqual(posts[0]["author"], "alice")
        self.assertEqual(posts[0]["url"], "https://www.threads.com/@alice/post/ABC123")
        self.assertEqual(posts[0]["external_links"], ["https://s.id/abc"])

    def test_find_chromium_executable_env(self) -> None:
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            fake_bin = tf.name
        try:
            with patch.dict(os.environ, {"CHROMIUM_PATH": fake_bin}):
                self.assertEqual(scraper.find_chromium_executable(), fake_bin)
        finally:
            os.unlink(fake_bin)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestAppIntegration(unittest.TestCase):
    def test_http_end_to_end(self) -> None:
        port = _find_free_port()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            env = os.environ.copy()
            env["ADMIN_PASSWORD"] = "secret-pass-123"
            env["DATA_DIR"] = tmp
            env["DISABLE_WORKER"] = "1"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=str(PROJECT_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                base = f"http://127.0.0.1:{port}"
                jar = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(jar)
                )

                def req(method: str, path: str, body: dict | None = None):
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    headers = {"Content-Type": "application/json"} if body is not None else {}
                    r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                    with opener.open(r, timeout=5) as resp:
                        return resp.status, resp.read().decode("utf-8")

                # Wait for uvicorn startup
                deadline = time.time() + 10
                while time.time() < deadline:
                    try:
                        status, html_body = req("GET", "/")
                        if status == 200:
                            break
                    except Exception:
                        time.sleep(0.2)
                else:
                    self.fail("Server uvicorn gagal menyala tepat waktu.")

                self.assertIn("Threads Keyword Alert", html_body)

                # Unauthenticated access must fail with 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    req("GET", "/api/status")
                self.assertEqual(ctx.exception.code, 401)

                # Wrong password -> 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    req("POST", "/api/login", {"password": "wrong"})
                self.assertEqual(ctx.exception.code, 401)

                # Right password -> 200 + cookie
                status, _ = req("POST", "/api/login", {"password": "secret-pass-123"})
                self.assertEqual(status, 200)

                status, st_raw = req("GET", "/api/status")
                self.assertEqual(status, 200)
                self.assertFalse(json.loads(st_raw)["session_present"])

                # Settings + token masking
                status, set_raw = req(
                    "PUT",
                    "/api/settings",
                    {
                        "telegram_bot_token": "123456789:ABCDEFGHJKLM",
                        "telegram_chat_id": "555666",
                        "poll_interval_sec": 60,
                    },
                )
                self.assertEqual(status, 200)
                set_json = json.loads(set_raw)
                self.assertTrue(set_json["telegram_configured"])
                self.assertNotIn("ABCDEFGHJKLM", set_json["telegram_bot_token_masked"])

                # Rules CRUD
                status, r_raw = req(
                    "POST",
                    "/api/rules",
                    {
                        "query": "referal",
                        "include_keywords": "slot",
                        "exclude_keywords": "joki",
                        "require_link": True,
                    },
                )
                self.assertEqual(status, 200)
                rule_id = json.loads(r_raw)["rule"]["id"]

                status, list_raw = req("GET", "/api/rules")
                self.assertEqual(len(json.loads(list_raw)["rules"]), 1)

                status, patch_raw = req("PATCH", f"/api/rules/{rule_id}", {"enabled": False})
                self.assertFalse(json.loads(patch_raw)["rule"]["enabled"])
                req("PATCH", f"/api/rules/{rule_id}", {"enabled": True})

                # Session validation + upload + delete
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    req("POST", "/api/session", {"storage_state": "{bad json"})
                self.assertEqual(ctx.exception.code, 400)

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    req("POST", "/api/session", {"storage_state": {"origins": []}})
                self.assertEqual(ctx.exception.code, 400)

                status, sess_raw = req(
                    "POST",
                    "/api/session",
                    {"storage_state": {"cookies": [{"name": "sessionid", "value": "x"}]}},
                )
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(sess_raw)["cookies_count"], 1)

                status, st2_raw = req("GET", "/api/status")
                self.assertTrue(json.loads(st2_raw)["session_present"])

                status, _ = req("DELETE", "/api/session")
                self.assertEqual(status, 200)

                # Simulate match + verify stored alert
                status, sim_raw = req(
                    "POST",
                    "/api/simulate",
                    {
                        "author": "pemburu_ref",
                        "text": "Slot referal baru buka! https://s.id/cepat",
                        "url": "https://www.threads.com/@pemburu_ref/post/SIM999",
                        "send_telegram": False,
                    },
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(sim_raw)["matched"])

                status, alerts_raw = req("GET", "/api/alerts")
                alerts = json.loads(alerts_raw)["alerts"]
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0]["post_id"], "SIM999")

                status, _ = req("DELETE", f"/api/rules/{rule_id}")
                self.assertEqual(status, 200)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_process_rule_scan_seeding_dedupe_and_block(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            temp_path = Path(tmp)
            env_patch = {
                "DATA_DIR": tmp,
                "ADMIN_PASSWORD": "test-pass-worker",
                "DISABLE_WORKER": "1",
            }
            with patch.dict(os.environ, env_patch):
                import app as app_mod

                database = db_mod.Database(temp_path / "worker.db")
                try:
                    rule = database.create_rule("referal", "", "", False)
                    settings = database.update_settings(
                        {
                            "telegram_bot_token": "123:TOK",
                            "telegram_chat_id": "456",
                            "max_post_age_min": 30,
                            "monitor_enabled": True,
                        }
                    )
                    now = datetime.now(timezone.utc)
                    old_time = (now - timedelta(minutes=20)).isoformat()
                    fresh_time = (now - timedelta(minutes=1)).isoformat()

                    batch = [
                        {
                            "post_id": "OLD1",
                            "author": "u1",
                            "text": "referal lama",
                            "url": "https://www.threads.com/@u1/post/OLD1",
                            "post_time": old_time,
                            "external_links": [],
                        },
                        {
                            "post_id": "NEW1",
                            "author": "u2",
                            "text": "referal baru banget",
                            "url": "https://www.threads.com/@u2/post/NEW1",
                            "post_time": fresh_time,
                            "external_links": [],
                        },
                    ]
                    sent_messages: list[str] = []

                    async def fake_fetch(_q, _p):
                        return batch

                    async def fake_notify(_tok, _cid, html_text):
                        sent_messages.append(html_text)
                        return True, ""

                    # 1st scan: seeds OLD1 silently (>5m), notifies NEW1 (<=5m)
                    res1 = asyncio.run(
                        app_mod.process_rule_scan(
                            database,
                            rule,
                            settings,
                            temp_path / "session.json",
                            fetch_fn=fake_fetch,
                            notify_fn=fake_notify,
                        )
                    )
                    self.assertEqual(res1["matched"], 1)
                    self.assertEqual(len(sent_messages), 1)
                    self.assertIn("NEW1", sent_messages[0])
                    self.assertTrue(database.get_rule(rule["id"])["seeded"])

                    # 2nd scan with same batch: deduplicated -> 0 new alerts
                    updated_rule = database.get_rule(rule["id"])
                    res2 = asyncio.run(
                        app_mod.process_rule_scan(
                            database,
                            updated_rule,
                            settings,
                            temp_path / "session.json",
                            fetch_fn=fake_fetch,
                            notify_fn=fake_notify,
                        )
                    )
                    self.assertEqual(res2["matched"], 0)
                    self.assertEqual(len(sent_messages), 1)

                    # Auth block: pauses monitor and sends 1 warning to Telegram
                    async def blocked_fetch(_q, _p):
                        raise scraper.SessionBlockedError("Threads meminta login ulang.")

                    res3 = asyncio.run(
                        app_mod.process_rule_scan(
                            database,
                            updated_rule,
                            settings,
                            temp_path / "session.json",
                            fetch_fn=blocked_fetch,
                            notify_fn=fake_notify,
                        )
                    )
                    self.assertTrue(res3["blocked"])
                    self.assertFalse(database.get_settings()["monitor_enabled"])
                    self.assertEqual(database.get_status()["state"], "paused_auth_required")
                    self.assertEqual(len(sent_messages), 2)
                    self.assertIn("Dijeda", sent_messages[1])
                finally:
                    database.close()
                    app_mod.db.close()


if __name__ == "__main__":
    unittest.main()

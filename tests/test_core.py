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

    def test_word_boundary_wildcard_and_regex(self) -> None:
        rule_boundary = {
            "query": "monitor",
            "include_keywords": "ips, lg, 24\"",
            "exclude_keywords": "*rusak*, /\\b(wtb|dicari)\\b/",
            "require_link": False,
        }
        # 'tips' and 'lagi' must NOT match word-boundary tokens 'ips' or 'lg'
        ok, reason = matcher.matches_rule(
            {"text": "Tips lagi cari kerja 124\" nih"},
            rule_boundary,
            max_post_age_min=0,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "missing_include_keyword")

        # '24"' and 'LG' must match case-insensitively
        res = matcher.evaluate_rule(
            {"text": 'Monitor LG 24" mulus'},
            rule_boundary,
            max_post_age_min=0,
        )
        self.assertTrue(res["matched"])
        self.assertEqual(res["signals"], ["lg", '24"'])

        # Wildcard '*rusak*' matches 'kerusakan'
        ok_excl, reason_excl = matcher.matches_rule(
            {"text": "Monitor LG tanpa kerusakan"},
            rule_boundary,
            max_post_age_min=0,
        )
        self.assertFalse(ok_excl)
        self.assertEqual(reason_excl, "excluded:*rusak*")

        # Regex comma inside {1,3} must not split on comma
        rule_regex = {
            "query": "monitor",
            "include_keywords": r"/\b\d{1,3}\s*hz\b/",
            "exclude_keywords": "",
            "require_link": False,
        }
        ok_rx, _ = matcher.matches_rule(
            {"text": "Monitor 165 hz mantap"},
            rule_regex,
            max_post_age_min=0,
        )
        self.assertTrue(ok_rx)

    def test_auto_detect_signals_and_min_matches(self) -> None:
        rule = {
            "query": "monitor",
            "include_keywords": "",
            "exclude_keywords": "wtb, dicari, rekomendasi",
            "require_link": False,
            "detect_spec": True,
            "detect_price": True,
            "detect_sale": True,
            "min_matches": 2,
        }
        # Post with specs + condition WITHOUT 'WTS' or 'Rp'
        res_no_price = matcher.evaluate_rule(
            {"text": "Monitor Xiaomi G24 180Hz IPS FHD mulus pemakaian 2 bulan, minat dm"},
            rule,
            max_post_age_min=0,
        )
        self.assertTrue(res_no_price["matched"])
        self.assertGreaterEqual(len(res_no_price["signals"]), 5)
        self.assertIn("180hz", res_no_price["signals"])
        self.assertIn("ips", res_no_price["signals"])
        self.assertIn("mulus", res_no_price["signals"])

        # Post with spec + casual price (no 'Rp')
        res_casual_price = matcher.evaluate_rule(
            {"text": 'Monitor LG 24" 144Hz 1.4jt'},
            rule,
            max_post_age_min=0,
        )
        self.assertTrue(res_casual_price["matched"])
        self.assertIn("1.4jt", res_casual_price["signals"])

        # General non-sale post must fail with insufficient_matches
        res_general = matcher.evaluate_rule(
            {"text": "Monitor situasi kantor hari ini aman terkendali"},
            rule,
            max_post_age_min=0,
        )
        self.assertFalse(res_general["matched"])
        self.assertEqual(res_general["reason"], "insufficient_matches:0/2")

        # '4K' must NOT be treated as a price signal
        price_only_rule = {
            "query": "monitor",
            "include_keywords": "",
            "exclude_keywords": "",
            "require_link": False,
            "detect_price": True,
            "min_matches": 1,
        }
        res_4k = matcher.evaluate_rule({"text": "Wallpaper 4K gratis"}, price_only_rule, max_post_age_min=0)
        self.assertFalse(res_4k["matched"])
        res_850k = matcher.evaluate_rule({"text": "Monitor 850k nego"}, price_only_rule, max_post_age_min=0)
        self.assertTrue(res_850k["matched"])
        self.assertEqual(res_850k["signals"], ["850k"])

    def test_universal_tokens_and_multiline_and_groups(self) -> None:
        # 1. Universal tokens in include_keywords for general topics (promo/referral, job, goods)
        promo_rule = {
            "query": "claude",
            "include_keywords": "referral, referal, pass\n@link, @persen, claim",
            "exclude_keywords": "wtb",
            "require_link": False,
            "min_matches": 1,
        }
        # Only line 1 matches -> fails
        ok_p1, reason_p1 = matcher.matches_rule(
            {"text": "Ada yang punya claude referral?"},
            promo_rule,
            max_post_age_min=0,
        )
        self.assertFalse(ok_p1)
        self.assertEqual(reason_p1, "missing_include_keyword")

        # Both lines match -> passes with signals
        res_p2 = matcher.evaluate_rule(
            {"text": "Free Claude pass 100% gratis: https://claude.ai/referral/xyz"},
            promo_rule,
            max_post_age_min=0,
        )
        self.assertTrue(res_p2["matched"])
        self.assertIn("pass", res_p2["signals"])
        self.assertIn("@link", res_p2["signals"])

        # 2. General @harga + @satuan with min_matches=2 works for non-monitor items too (e.g. skincare/coffee/laptop)
        general_rule = {
            "query": "kopi",
            "include_keywords": "@harga, @satuan, diskon, promo",
            "exclude_keywords": "",
            "require_link": False,
            "min_matches": 2,
        }
        res_g1 = matcher.evaluate_rule(
            {"text": "Kopi arabika 500gr cuma 85k"},
            general_rule,
            max_post_age_min=0,
        )
        self.assertTrue(res_g1["matched"])
        self.assertIn("500gr", res_g1["signals"])
        self.assertIn("85k", res_g1["signals"])

        # Only 1 token in include_keywords + min_matches=2 counts distinct hits within that pattern
        unit_multi_rule = {
            "query": "monitor",
            "include_keywords": "@satuan",
            "exclude_keywords": "",
            "require_link": False,
            "min_matches": 2,
        }
        res_u = matcher.evaluate_rule(
            {"text": 'Monitor 24" 144Hz'},
            unit_multi_rule,
            max_post_age_min=0,
        )
        self.assertTrue(res_u["matched"])
        self.assertEqual(res_u["signals"], ['24"', "144hz"])

    def test_indonesian_only_filter(self) -> None:
        rule_id = {
            "query": "monitor",
            "include_keywords": "@harga, @satuan, @spek, mulus, bagus, minus",
            "exclude_keywords": "wtb, dicari",
            "require_link": False,
            "indonesian_only": True,
            "min_matches": 2,
        }
        # Indonesian posts (including mixed tech terms + UI boilerplate lines) must pass
        for text in (
            'zidan113\nLapak Second\n2h\nWTS Monitor LG 24" 24GN650-B 144Hz\n1jt\nFisik bagus, semua port aman',
            'edwinfdlh\nSetup Inspiration\n4h\nWTS monitor DELL S2421 24" fHD 1080p 75hz\nMonitor buat kerja\n1jt\nLok curug',
            "syarifyahyaaa\nPC Gaming\n4h\nWTS!!! SSD M2 TRANSCEND 512GB 112S\nPemakaian baru 6 bulan\nHarga 2.100k",
            "lowalt.fpv\n2h\nJual apple iMac M1 8/256gb 8-core GPU\nfull set\nMinus Lcd Ya. JKT BARAT",
        ):
            self.assertTrue(matcher.is_indonesian_text(text), f"Expected Indonesian: {text!r}")
            res = matcher.evaluate_rule({"text": text}, rule_id, max_post_age_min=0)
            self.assertTrue(res["matched"], f"Expected Indonesian post to match: {text!r} ({res})")

        # English, Malaysian (RM / Cheras), Spanish, and Japanese posts must be rejected as non_indonesian
        for foreign in (
            'Selling LG 24" 144Hz IPS gaming monitor $120 pickup only',
            'WTS Monitor PRISM+ x270 144Hz 2k resolution RM500 area cheras whatsapp 0146439393',
            'Vendo monitor gaming 24" 144Hz por 150 euros muy buen estado',
            'モニター 24" 144Hz 売ります',
        ):
            res = matcher.evaluate_rule({"text": foreign}, rule_id, max_post_age_min=0)
            self.assertFalse(res["matched"], f"Expected foreign post rejected: {foreign!r}")
            self.assertEqual(res["reason"], "non_indonesian")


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

    def test_legacy_rules_migration(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    query TEXT NOT NULL,
                    include_keywords TEXT NOT NULL DEFAULT '',
                    exclude_keywords TEXT NOT NULL DEFAULT '',
                    require_link INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    seeded INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                INSERT INTO rules (query, created_at) VALUES ('monitor', '2026-11-28T00:00:00+00:00');
                """
            )
            conn.commit()
            conn.close()

            database = db_mod.Database(db_path)
            try:
                rules = database.list_rules()
                self.assertEqual(len(rules), 1)
                self.assertFalse(rules[0]["detect_price"])
                self.assertFalse(rules[0]["detect_spec"])
                self.assertFalse(rules[0]["detect_sale"])
                self.assertEqual(rules[0]["min_matches"], 1)

                smart = database.create_rule(
                    "monitor",
                    detect_price=True,
                    detect_spec=True,
                    detect_sale=True,
                    min_matches=2,
                )
                self.assertTrue(smart["detect_price"])
                self.assertTrue(smart["detect_spec"])
                self.assertTrue(smart["detect_sale"])
                self.assertEqual(smart["min_matches"], 2)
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
            matched_signals=["144hz", "1.5jt", "<script>"],
        )
        self.assertIn('href="https://www.threads.com/@ani/post/XYZ"', msg_valid)
        self.assertIn("144hz, 1.5jt, &lt;script&gt;", msg_valid)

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
        self.assertIsNotNone(
            scraper.detect_auth_wall("https://www.threads.com/", "Home\nLog in or sign up for Threads")
        )
        self.assertIsNotNone(
            scraper.detect_auth_wall("https://www.threads.com/", "Join Threads to share thoughts")
        )
        self.assertIsNotNone(
            scraper.detect_auth_wall(
                "https://www.threads.com/search?q=monitor&serp_type=default",
                "Recent posts",
                expected_search=True,
            )
        )
        self.assertIsNotNone(
            scraper.detect_auth_wall(
                "https://www.threads.com/search?q=monitor&serp_type=default&filter=recent",
                "Recent posts",
                expected_search=True,
                has_session_cookie=False,
            )
        )
        self.assertIsNotNone(
            scraper._detect_transient_error("Something went wrong, please try again later.")
        )
        self.assertIsNone(
            scraper.detect_auth_wall(
                "https://www.threads.com/search?q=referal&filter=recent",
                "Recent posts",
                expected_search=True,
                has_session_cookie=True,
            )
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
                    "https://l.threads.com/?u=https%3A%2F%2Fclaude.ai%2Freferral%2Fxyz&e=1",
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
        self.assertEqual(
            posts[0]["external_links"],
            ["https://s.id/abc", "https://claude.ai/referral/xyz"],
        )

    def test_find_chromium_executable_env(self) -> None:
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            fake_bin = tf.name
        try:
            with patch.dict(os.environ, {"CHROMIUM_PATH": fake_bin}):
                self.assertEqual(scraper.find_chromium_executable(), fake_bin)
        finally:
            os.unlink(fake_bin)

    def test_desktop_user_agent_and_chromium_args(self) -> None:
        ua = scraper._build_desktop_user_agent("158.0.8127.88")
        self.assertIn("Chrome/158.0.0.0", ua)
        self.assertNotIn("HeadlessChrome", ua)

        ua_fallback = scraper._build_desktop_user_agent(None)
        self.assertIn("Chrome/", ua_fallback)
        self.assertNotIn("HeadlessChrome", ua_fallback)

        self.assertIn("--disable-blink-features=AutomationControlled", scraper._CHROMIUM_ARGS)
        blink_args = [a for a in scraper._CHROMIUM_ARGS if a.startswith("--blink-settings=")]
        self.assertEqual(len(blink_args), 1)
        self.assertNotIn("imagesEnabled=false", blink_args[0])
        self.assertIn("primaryHoverType=2", blink_args[0])
        self.assertIn("primaryPointerType=4", blink_args[0])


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

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    req("POST", "/api/session", {"storage_state": [{"name": "csrftoken", "value": "x"}]})
                self.assertEqual(ctx.exception.code, 400)

                status, ce_raw = req(
                    "POST",
                    "/api/session",
                    {
                        "storage_state": [
                            {
                                "name": "sessionid",
                                "value": "abc",
                                "domain": ".threads.com",
                                "sameSite": "no_restriction",
                                "expirationDate": 1827460950.5,
                            },
                            {
                                "name": "csrftoken",
                                "value": "xyz",
                                "domain": ".threads.com",
                                "sameSite": None,
                                "session": True,
                            },
                        ]
                    },
                )
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(ce_raw)["cookies_count"], 2)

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

                # Smart rule CRUD + simulate signal response
                status, sr_raw = req(
                    "POST",
                    "/api/rules",
                    {
                        "query": "monitor",
                        "exclude_keywords": "wtb",
                        "detect_spec": True,
                        "detect_price": True,
                        "detect_sale": True,
                        "min_matches": 2,
                    },
                )
                self.assertEqual(status, 200)
                smart_rule = json.loads(sr_raw)["rule"]
                self.assertEqual(smart_rule["min_matches"], 2)
                self.assertTrue(smart_rule["detect_spec"])

                status, sim_smart_raw = req(
                    "POST",
                    "/api/simulate",
                    {
                        "author": "seller_mon",
                        "text": "Monitor LG 24 inch IPS 144Hz 1.3jt mulus",
                        "url": "https://www.threads.com/@seller_mon/post/MON1",
                        "rule_id": smart_rule["id"],
                        "send_telegram": False,
                    },
                )
                self.assertEqual(status, 200)
                sim_smart = json.loads(sim_smart_raw)
                self.assertTrue(sim_smart["matched"])
                self.assertIn("144hz", sim_smart["signals"])
                self.assertIn("1.3jt", sim_smart["signals"])

                # Update rule via PUT /api/rules/{id}
                status, upd_raw = req(
                    "PUT",
                    f"/api/rules/{smart_rule['id']}",
                    {
                        "query": "monitor, vga",
                        "include_keywords": "@harga, @satuan",
                        "exclude_keywords": "wtb, *rusak*",
                        "require_link": True,
                        "indonesian_only": True,
                        "min_matches": 2,
                    },
                )
                self.assertEqual(status, 200)
                upd_rule = json.loads(upd_raw)["rule"]
                self.assertEqual(upd_rule["query"], "monitor, vga")
                self.assertEqual(upd_rule["include_keywords"], "@harga, @satuan")
                self.assertTrue(upd_rule["require_link"])
                self.assertTrue(upd_rule["indonesian_only"])
                self.assertEqual(upd_rule["min_matches"], 2)

                status, sim_en_raw = req(
                    "POST",
                    "/api/simulate",
                    {
                        "author": "en_seller",
                        "text": 'Selling monitor 24" 144Hz for $120 https://example.com',
                        "url": "https://www.threads.com/@en_seller/post/EN1",
                        "rule_id": smart_rule["id"],
                        "send_telegram": False,
                    },
                )
                self.assertEqual(status, 200)
                sim_en = json.loads(sim_en_raw)
                self.assertFalse(sim_en["matched"])
                self.assertEqual(sim_en["reason"], "non_indonesian")

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    req("PUT", "/api/rules/99999", {"query": "missing"})
                self.assertEqual(ctx.exception.code, 404)

                status, _ = req("DELETE", f"/api/rules/{smart_rule['id']}")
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

    def test_multi_query_rule_scan_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            temp_path = Path(tmp)
            env_patch = {
                "DATA_DIR": tmp,
                "ADMIN_PASSWORD": "test-pass-multi",
                "DISABLE_WORKER": "1",
            }
            with patch.dict(os.environ, env_patch):
                import app as app_mod

                database = db_mod.Database(temp_path / "multi.db")
                try:
                    rule = database.create_rule(
                        "monitor, vga, monitor",
                        include_keywords="@harga, @satuan",
                        exclude_keywords="wtb",
                        min_matches=2,
                    )
                    settings = database.update_settings(
                        {
                            "telegram_bot_token": "123:TOK",
                            "telegram_chat_id": "456",
                            "max_post_age_min": 30,
                            "monitor_enabled": True,
                        }
                    )
                    now = datetime.now(timezone.utc)
                    fresh_time = (now - timedelta(minutes=1)).isoformat()
                    queried: list[str] = []
                    sent_messages: list[str] = []

                    async def fake_fetch(q, _p):
                        queried.append(q)
                        if q == "monitor":
                            return [
                                {
                                    "post_id": "SHARED1",
                                    "author": "u1",
                                    "text": 'Monitor LG 24" 144Hz 1.4jt',
                                    "url": "https://www.threads.com/@u1/post/SHARED1",
                                    "post_time": fresh_time,
                                    "external_links": [],
                                }
                            ]
                        return [
                            {
                                "post_id": "SHARED1",
                                "author": "u1",
                                "text": 'Monitor LG 24" 144Hz 1.4jt',
                                "url": "https://www.threads.com/@u1/post/SHARED1",
                                "post_time": fresh_time,
                                "external_links": [],
                            },
                            {
                                "post_id": "VGA1",
                                "author": "u2",
                                "text": "RTX 3060 12GB 3.2jt",
                                "url": "https://www.threads.com/@u2/post/VGA1",
                                "post_time": fresh_time,
                                "external_links": [],
                            },
                        ]

                    async def fake_notify(_tok, _cid, html_text):
                        sent_messages.append(html_text)
                        return True, ""

                    async def no_sleep(_sec):
                        return None

                    with patch.object(app_mod.asyncio, "sleep", side_effect=no_sleep):
                        cycle_cache: dict[str, list[dict]] = {}
                        res = asyncio.run(
                            app_mod.process_rule_scan(
                                database,
                                rule,
                                settings,
                                temp_path / "session.json",
                                fetch_fn=fake_fetch,
                                notify_fn=fake_notify,
                                cycle_cache=cycle_cache,
                            )
                        )
                        dup_rule = database.create_rule("Monitor")
                        res_cached = asyncio.run(
                            app_mod.process_rule_scan(
                                database,
                                dup_rule,
                                settings,
                                temp_path / "session.json",
                                fetch_fn=fake_fetch,
                                notify_fn=fake_notify,
                                cycle_cache=cycle_cache,
                            )
                        )

                    self.assertEqual(queried, ["monitor", "vga"])
                    self.assertEqual(res["matched"], 2)
                    self.assertEqual(res["network_fetches"], 2)
                    self.assertEqual(res_cached["network_fetches"], 0)
                    self.assertEqual(len(sent_messages), 2)
                    self.assertIn("Match Keyword:</b> monitor", sent_messages[0])
                    self.assertIn("Match Keyword:</b> vga", sent_messages[1])
                finally:
                    database.close()
                    app_mod.db.close()


if __name__ == "__main__":
    unittest.main()

"""SQLite storage layer for Threads Keyword Alert."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_STATUS: dict[str, Any] = {
    "state": "idle",
    "message": "Siap dijalankan",
    "last_check_at": None,
    "last_error": None,
    "checks_count": 0,
}

DEFAULT_SETTINGS: dict[str, str] = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "poll_interval_sec": "90",
    "jitter_sec": "30",
    "max_post_age_min": "30",
    "monitor_enabled": "0",
    "status_json": json.dumps(DEFAULT_STATUS),
}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _clamp_int(value: Any, default: int, minimum: int, maximum: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


class Database:
    """Thread-safe SQLite wrapper using WAL mode."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=15,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._seen_insert_count = 0
        self._init_schema()

    def close(self) -> None:
        """Close the SQLite connection."""
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    query TEXT NOT NULL,
                    include_keywords TEXT NOT NULL DEFAULT '',
                    exclude_keywords TEXT NOT NULL DEFAULT '',
                    require_link INTEGER NOT NULL DEFAULT 0,
                    detect_price INTEGER NOT NULL DEFAULT 0,
                    detect_spec INTEGER NOT NULL DEFAULT 0,
                    detect_sale INTEGER NOT NULL DEFAULT 0,
                    min_matches INTEGER NOT NULL DEFAULT 1,
                    indonesian_only INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    seeded INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS seen_posts (
                    post_id TEXT PRIMARY KEY,
                    first_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id TEXT NOT NULL,
                    rule_id INTEGER,
                    rule_query TEXT NOT NULL,
                    author TEXT NOT NULL,
                    text TEXT NOT NULL,
                    url TEXT NOT NULL,
                    post_time TEXT,
                    notified INTEGER NOT NULL DEFAULT 0,
                    notify_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )
            for key, value in DEFAULT_SETTINGS.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
            existing_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(rules)").fetchall()
            }
            for col_name, col_def in (
                ("detect_price", "INTEGER NOT NULL DEFAULT 0"),
                ("detect_spec", "INTEGER NOT NULL DEFAULT 0"),
                ("detect_sale", "INTEGER NOT NULL DEFAULT 0"),
                ("min_matches", "INTEGER NOT NULL DEFAULT 1"),
                ("indonesian_only", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in existing_cols:
                    self._conn.execute(
                        f"ALTER TABLE rules ADD COLUMN {col_name} {col_def}"
                    )
            self._conn.commit()

    def get_settings(self) -> dict[str, Any]:
        """Return typed application settings (excluding raw status JSON internals)."""
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        raw = {row["key"]: row["value"] for row in rows}
        return {
            "telegram_bot_token": raw.get("telegram_bot_token", ""),
            "telegram_chat_id": raw.get("telegram_chat_id", ""),
            "poll_interval_sec": _clamp_int(raw.get("poll_interval_sec"), 90, 45),
            "jitter_sec": _clamp_int(raw.get("jitter_sec"), 30, 0, 300),
            "max_post_age_min": _clamp_int(raw.get("max_post_age_min"), 30, 0, 1440),
            "monitor_enabled": raw.get("monitor_enabled", "0") == "1",
        }

    def update_settings(
        self,
        updates: dict[str, Any],
        clear_telegram_token: bool = False,
    ) -> dict[str, Any]:
        """Persist validated settings updates."""
        to_write: dict[str, str] = {}

        if clear_telegram_token:
            to_write["telegram_bot_token"] = ""
        elif "telegram_bot_token" in updates:
            token = str(updates["telegram_bot_token"] or "").strip()
            if token:
                to_write["telegram_bot_token"] = token

        if "telegram_chat_id" in updates:
            to_write["telegram_chat_id"] = str(updates["telegram_chat_id"] or "").strip()

        if "poll_interval_sec" in updates:
            to_write["poll_interval_sec"] = str(
                _clamp_int(updates["poll_interval_sec"], 90, 45)
            )

        if "jitter_sec" in updates:
            to_write["jitter_sec"] = str(
                _clamp_int(updates["jitter_sec"], 30, 0, 300)
            )

        if "max_post_age_min" in updates:
            to_write["max_post_age_min"] = str(
                _clamp_int(updates["max_post_age_min"], 30, 0, 1440)
            )

        if "monitor_enabled" in updates:
            enabled = updates["monitor_enabled"]
            if isinstance(enabled, str):
                flag = enabled.strip().lower() in ("1", "true", "yes", "on")
            else:
                flag = bool(enabled)
            to_write["monitor_enabled"] = "1" if flag else "0"

        if to_write:
            with self._lock:
                for key, value in to_write.items():
                    self._conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, value),
                    )
                self._conn.commit()
        return self.get_settings()

    def get_status(self) -> dict[str, Any]:
        """Return live monitor status dictionary."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'status_json'"
            ).fetchone()
        status = dict(DEFAULT_STATUS)
        if row:
            try:
                parsed = json.loads(row["value"])
                if isinstance(parsed, dict):
                    status.update(parsed)
            except json.JSONDecodeError:
                pass
        return status

    def set_status(self, **fields: Any) -> dict[str, Any]:
        """Merge fields into status_json and persist."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = 'status_json'"
            ).fetchone()
            status = dict(DEFAULT_STATUS)
            if row:
                try:
                    parsed = json.loads(row["value"])
                    if isinstance(parsed, dict):
                        status.update(parsed)
                except json.JSONDecodeError:
                    pass
            status.update(fields)
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES ('status_json', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(status),),
            )
            self._conn.commit()
        return status

    @staticmethod
    def _row_to_rule(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "query": row["query"],
            "include_keywords": row["include_keywords"],
            "exclude_keywords": row["exclude_keywords"],
            "require_link": bool(row["require_link"]),
            "detect_price": bool(row["detect_price"]),
            "detect_spec": bool(row["detect_spec"]),
            "detect_sale": bool(row["detect_sale"]),
            "min_matches": _clamp_int(row["min_matches"], 1, 1, 10),
            "indonesian_only": bool(row["indonesian_only"]),
            "enabled": bool(row["enabled"]),
            "seeded": bool(row["seeded"]),
            "created_at": row["created_at"],
        }

    def list_rules(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        """Return all keyword monitoring rules."""
        sql = "SELECT * FROM rules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id DESC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [self._row_to_rule(r) for r in rows]

    def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        """Fetch a single rule by ID."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rules WHERE id = ?", (rule_id,)
            ).fetchone()
        return self._row_to_rule(row) if row else None

    def create_rule(
        self,
        query: str,
        include_keywords: str = "",
        exclude_keywords: str = "",
        require_link: bool = False,
        detect_price: bool = False,
        detect_spec: bool = False,
        detect_sale: bool = False,
        min_matches: int = 1,
        indonesian_only: bool = False,
    ) -> dict[str, Any]:
        """Insert a new keyword rule."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("Query pencarian tidak boleh kosong.")
        safe_min = _clamp_int(min_matches, 1, 1, 10)
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO rules (
                    query, include_keywords, exclude_keywords, require_link,
                    detect_price, detect_spec, detect_sale, min_matches, indonesian_only,
                    enabled, seeded, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?)
                """,
                (
                    cleaned_query,
                    include_keywords.strip(),
                    exclude_keywords.strip(),
                    1 if require_link else 0,
                    1 if detect_price else 0,
                    1 if detect_spec else 0,
                    1 if detect_sale else 0,
                    safe_min,
                    1 if indonesian_only else 0,
                    now,
                ),
            )
            self._conn.commit()
            rule_id = cur.lastrowid
        rule = self.get_rule(int(rule_id))
        assert rule is not None
        return rule

    def toggle_rule(self, rule_id: int, enabled: bool) -> bool:
        """Enable or disable a rule. Returns True if rule existed."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE rules SET enabled = ? WHERE id = ?",
                (1 if enabled else 0, rule_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def update_rule(
        self,
        rule_id: int,
        query: str,
        include_keywords: str = "",
        exclude_keywords: str = "",
        require_link: bool = False,
        detect_price: bool = False,
        detect_spec: bool = False,
        detect_sale: bool = False,
        min_matches: int = 1,
        indonesian_only: bool = False,
    ) -> dict[str, Any] | None:
        """Update an existing keyword rule. Returns updated rule or None if missing."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("Query pencarian tidak boleh kosong.")
        safe_min = _clamp_int(min_matches, 1, 1, 10)
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE rules
                SET query = ?,
                    include_keywords = ?,
                    exclude_keywords = ?,
                    require_link = ?,
                    detect_price = ?,
                    detect_spec = ?,
                    detect_sale = ?,
                    min_matches = ?,
                    indonesian_only = ?
                WHERE id = ?
                """,
                (
                    cleaned_query,
                    include_keywords.strip(),
                    exclude_keywords.strip(),
                    1 if require_link else 0,
                    1 if detect_price else 0,
                    1 if detect_spec else 0,
                    1 if detect_sale else 0,
                    safe_min,
                    1 if indonesian_only else 0,
                    rule_id,
                ),
            )
            self._conn.commit()
            if cur.rowcount <= 0:
                return None
        return self.get_rule(rule_id)

    def mark_rule_seeded(self, rule_id: int) -> None:
        """Mark initial baseline seeding completed for a rule."""
        with self._lock:
            self._conn.execute(
                "UPDATE rules SET seeded = 1 WHERE id = ?", (rule_id,)
            )
            self._conn.commit()

    def delete_rule(self, rule_id: int) -> bool:
        """Delete a rule. Returns True if rule existed."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def is_seen(self, post_id: str) -> bool:
        """Check whether a post_id has already been processed."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_posts WHERE post_id = ?", (post_id,)
            ).fetchone()
        return row is not None

    def mark_seen(self, post_id: str) -> None:
        """Record a post_id as seen and prune old rows beyond 5000."""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO seen_posts (post_id, first_seen_at) VALUES (?, ?)",
                (post_id, now),
            )
            self._seen_insert_count += 1
            if self._seen_insert_count % 50 == 0:
                self._conn.execute(
                    """
                    DELETE FROM seen_posts
                    WHERE post_id IN (
                        SELECT post_id FROM seen_posts
                        ORDER BY first_seen_at DESC
                        LIMIT -1 OFFSET 5000
                    )
                    """
                )
            self._conn.commit()

    def add_alert(
        self,
        post_id: str,
        rule_id: int | None,
        rule_query: str,
        author: str,
        text: str,
        url: str,
        post_time: str | None = None,
        notified: bool = False,
        notify_error: str = "",
    ) -> dict[str, Any]:
        """Save a matched alert and cap table to the latest 200 entries."""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO alerts (
                    post_id, rule_id, rule_query, author, text, url, post_time, notified, notify_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    rule_id,
                    rule_query,
                    author,
                    text,
                    url,
                    post_time,
                    1 if notified else 0,
                    notify_error,
                    now,
                ),
            )
            alert_id = cur.lastrowid
            self._conn.execute(
                """
                DELETE FROM alerts
                WHERE id NOT IN (
                    SELECT id FROM alerts ORDER BY id DESC LIMIT 200
                )
                """
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM alerts WHERE id = ?", (alert_id,)
            ).fetchone()
        return self._row_to_alert(row)

    @staticmethod
    def _row_to_alert(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "post_id": row["post_id"],
            "rule_id": row["rule_id"],
            "rule_query": row["rule_query"],
            "author": row["author"],
            "text": row["text"],
            "url": row["url"],
            "post_time": row["post_time"],
            "notified": bool(row["notified"]),
            "notify_error": row["notify_error"],
            "created_at": row["created_at"],
        }

    def list_alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return newest alerts first."""
        safe_limit = _clamp_int(limit, 50, 1, 200)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (safe_limit,)
            ).fetchall()
        return [self._row_to_alert(r) for r in rows]

    def count_alerts(self) -> int:
        """Return total stored alert count."""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM alerts").fetchone()
        return int(row["c"]) if row else 0

    def clear_alerts(self) -> None:
        """Delete all saved alert history."""
        with self._lock:
            self._conn.execute("DELETE FROM alerts")
            self._conn.commit()

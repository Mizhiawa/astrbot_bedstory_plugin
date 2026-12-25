"""SQLite 持久化：按 group_id 隔离，WAL + 线程锁保护并发写，所有游标及时关闭。

数据文件由 main.py 通过 StarTools.get_data_dir() 定位到
``data/plugin_data/astrbot_bedstory_plugin/bedtime_story.db``。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator

SERIES_ACTIVE = "active"
SERIES_COMPLETED = "completed"
SERIES_ABORTED = "aborted"

WISH_PENDING = "pending"
WISH_ASSIGNED = "assigned"
WISH_CONSUMED = "consumed"
WISH_DELETED = "deleted"

PLAN_SCHEDULED = "scheduled"
PLAN_SENT = "sent"
PLAN_SKIPPED = "skipped"

SUCCESS_LOG_STATUSES = ("sent", "degraded")


def iso_dt(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def truncate_error(text: Any, max_chars: int = 500) -> str:
    raw = str(text or "").replace("\x00", "")
    max_chars = max(1, int(max_chars))
    if len(raw) <= max_chars:
        return raw
    return raw[: max_chars - 1] + "…"


def _loads_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _row_to_series(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["parts"] = _loads_json(data.get("parts_json"), [])
    data["contributors"] = _loads_json(data.get("contributors_json"), [])
    data["used_wish_ids"] = _loads_json(data.get("used_wish_ids_json"), [])
    data["motifs"] = _loads_json(data.get("motifs_json"), [])
    return data


def _row_to_history(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["motifs"] = _loads_json(data.get("motifs_json"), [])
    return data


class Storage:
    """所有写操作串行化；写事务显式 BEGIN IMMEDIATE / COMMIT / ROLLBACK。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._init_schema()

    def _configure(self) -> None:
        cur = self._conn.cursor()
        try:
            cur.execute("PRAGMA journal_mode=WAL")
            cur.fetchall()
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.execute("PRAGMA foreign_keys=ON")
        finally:
            cur.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute("BEGIN IMMEDIATE")
                yield cur
                cur.execute("COMMIT")
            except BaseException:
                try:
                    cur.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                cur.close()

    def _query_all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute(sql, tuple(params))
                return [dict(row) for row in cur.fetchall()]
            finally:
                cur.close()

    def _query_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.execute(sql, tuple(params))
                row = cur.fetchone()
                return dict(row) if row is not None else None
            finally:
                cur.close()

    def _init_schema(self) -> None:
        ddl = """
        CREATE TABLE IF NOT EXISTS group_configs (
            group_id TEXT PRIMARY KEY,
            unified_msg_origin TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 0,
            send_time TEXT NOT NULL DEFAULT '23:00',
            latest_send_time TEXT NOT NULL DEFAULT '23:50',
            allow_at_contributor INTEGER NOT NULL DEFAULT 1,
            mid_series_weight REAL NOT NULL DEFAULT 0.20,
            defer_enabled INTEGER NOT NULL DEFAULT 1,
            active_msg_threshold INTEGER NOT NULL DEFAULT 6,
            last_story_was_series INTEGER NOT NULL DEFAULT 0,
            last_genre TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS active_series (
            story_id TEXT PRIMARY KEY,
            group_id TEXT NOT NULL,
            title TEXT NOT NULL,
            genre TEXT NOT NULL,
            protagonist TEXT NOT NULL,
            summary TEXT NOT NULL,
            total_parts INTEGER NOT NULL,
            current_part INTEGER NOT NULL DEFAULT 0,
            intro_hook TEXT NOT NULL DEFAULT '',
            parts_json TEXT NOT NULL,
            contributors_json TEXT NOT NULL DEFAULT '[]',
            used_wish_ids_json TEXT NOT NULL DEFAULT '[]',
            motifs_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_active_series_group
            ON active_series(group_id) WHERE status = 'active';
        CREATE INDEX IF NOT EXISTS idx_active_series_group_status
            ON active_series(group_id, status);

        CREATE TABLE IF NOT EXISTS story_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            story_id TEXT NOT NULL,
            title TEXT NOT NULL,
            genre TEXT NOT NULL,
            protagonist TEXT NOT NULL,
            summary TEXT NOT NULL,
            motifs_json TEXT NOT NULL DEFAULT '[]',
            total_parts INTEGER NOT NULL,
            completed_at TEXT NOT NULL,
            UNIQUE(group_id, story_id)
        );
        CREATE INDEX IF NOT EXISTS idx_story_history_group_time
            ON story_history(group_id, completed_at DESC, id DESC);

        CREATE TABLE IF NOT EXISTS wish_pool (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            user_name TEXT NOT NULL,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            story_id TEXT,
            wish_date TEXT NOT NULL,
            created_at TEXT NOT NULL,
            consumed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_wish_pool_group_status
            ON wish_pool(group_id, status, created_at, id);
        CREATE INDEX IF NOT EXISTS idx_wish_pool_user_date
            ON wish_pool(group_id, user_id, wish_date);

        CREATE TABLE IF NOT EXISTS daily_schedule (
            group_id TEXT NOT NULL,
            story_date TEXT NOT NULL,
            base_target_at TEXT NOT NULL,
            target_at TEXT NOT NULL,
            jitter_minutes INTEGER NOT NULL DEFAULT 0,
            pregen_status TEXT NOT NULL DEFAULT 'pending',
            pregen_story_id TEXT,
            pregen_error TEXT NOT NULL DEFAULT '',
            pregen_at TEXT,
            last_attempt_at TEXT,
            defer_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'scheduled',
            sent_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (group_id, story_date)
        );
        CREATE INDEX IF NOT EXISTS idx_daily_schedule_updated
            ON daily_schedule(updated_at);

        CREATE TABLE IF NOT EXISTS send_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            story_date TEXT NOT NULL,
            part_index INTEGER NOT NULL,
            story_id TEXT,
            status TEXT NOT NULL,
            delivery_mode TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_send_logs_success
            ON send_logs(group_id, story_date, part_index)
            WHERE status IN ('sent', 'degraded');
        CREATE INDEX IF NOT EXISTS idx_send_logs_group_date
            ON send_logs(group_id, story_date, status);
        CREATE INDEX IF NOT EXISTS idx_send_logs_created
            ON send_logs(created_at);

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
        with self._lock:
            cur = self._conn.cursor()
            try:
                cur.executescript(ddl)
                self._ensure_column(cur, "active_series", "motifs_json", "TEXT NOT NULL DEFAULT '[]'")
                self._ensure_column(cur, "story_history", "motifs_json", "TEXT NOT NULL DEFAULT '[]'")
            finally:
                cur.close()

    @staticmethod
    def _ensure_column(cur: sqlite3.Cursor, table: str, column: str, definition: str) -> None:
        """为老版本 SQLite 库平滑补列，不破坏已有数据。"""
        cur.execute(f"PRAGMA table_info({table})")
        existing = {row["name"] for row in cur.fetchall()}
        if column not in existing:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    # ------------------------------------------------------------------
    # 连接与元数据
    # ------------------------------------------------------------------
    def checkpoint(self) -> None:
        """轻量回收 WAL；只读检查点，不做全库 VACUUM。"""
        with self._lock:
            if self._closed:
                return
            cur = self._conn.cursor()
            try:
                cur.execute("PRAGMA wal_checkpoint(PASSIVE)")
                cur.fetchall()
            finally:
                cur.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                cur = self._conn.cursor()
                try:
                    cur.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    cur.fetchall()
                finally:
                    cur.close()
            except Exception:
                pass
            self._conn.close()
            self._closed = True

    def get_meta(self, key: str) -> str | None:
        row = self._query_one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._tx() as cur:
            cur.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def get_recent_sparks(self, group_id: str) -> list[str]:
        raw = self.get_meta(f"recent_sparks:{group_id}")
        items = _loads_json(raw, [])
        return [str(x).strip() for x in items if str(x or "").strip()]

    def record_recent_spark(self, group_id: str, spark: str, max_items: int = 24) -> None:
        cleaned = str(spark or "").strip()
        if not cleaned:
            return
        key = f"recent_sparks:{group_id}"
        with self._tx() as cur:
            cur.execute("SELECT value FROM meta WHERE key = ?", (key,))
            row = cur.fetchone()
            items = _loads_json(row["value"], []) if row is not None else []
            updated = [str(x).strip() for x in items if str(x or "").strip() and str(x).strip() != cleaned]
            updated.append(cleaned)
            updated = updated[-max(1, int(max_items)) :]
            cur.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(updated, ensure_ascii=False)),
            )

    def get_style_memo(self, group_id: str) -> dict[str, Any]:
        raw = self.get_meta(f"style_memo:{group_id}")
        data = _loads_json(raw, {})
        memo = str(data.get("memo") or "").strip()
        try:
            last_id = max(0, int(data.get("last_history_id") or 0))
        except (TypeError, ValueError):
            last_id = 0
        return {
            "memo": memo,
            "last_history_id": last_id,
            "updated_at": str(data.get("updated_at") or ""),
        }

    def save_style_memo(
        self,
        group_id: str,
        memo: str,
        last_history_id: int,
        updated_at: str,
    ) -> None:
        payload = {
            "memo": str(memo or "").strip(),
            "last_history_id": max(0, int(last_history_id)),
            "updated_at": str(updated_at or ""),
        }
        self.set_meta(f"style_memo:{group_id}", json.dumps(payload, ensure_ascii=False))

    # ------------------------------------------------------------------
    # group_configs
    # ------------------------------------------------------------------
    def ensure_group(
        self,
        group_id: str,
        umo: str,
        defaults: dict[str, Any],
        now_iso: str,
    ) -> dict[str, Any]:
        group_id = str(group_id)
        umo = str(umo or "")
        with self._tx() as cur:
            cur.execute("SELECT * FROM group_configs WHERE group_id = ?", (group_id,))
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    """
                    INSERT INTO group_configs (
                        group_id, unified_msg_origin, enabled, send_time, latest_send_time,
                        allow_at_contributor, mid_series_weight, defer_enabled,
                        active_msg_threshold, last_story_was_series, last_genre,
                        created_at, updated_at
                    ) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
                    """,
                    (
                        group_id,
                        umo,
                        defaults.get("send_time", "23:00"),
                        defaults.get("latest_send_time", "23:50"),
                        int(defaults.get("allow_at_contributor", 1)),
                        float(defaults.get("mid_series_weight", 0.20)),
                        int(defaults.get("defer_enabled", 1)),
                        int(defaults.get("active_msg_threshold", 6)),
                        now_iso,
                        now_iso,
                    ),
                )
            elif umo and row["unified_msg_origin"] != umo:
                cur.execute(
                    "UPDATE group_configs SET unified_msg_origin = ?, updated_at = ? WHERE group_id = ?",
                    (umo, now_iso, group_id),
                )
            cur.execute("SELECT * FROM group_configs WHERE group_id = ?", (group_id,))
            return dict(cur.fetchone())

    def get_group(self, group_id: str) -> dict[str, Any] | None:
        return self._query_one("SELECT * FROM group_configs WHERE group_id = ?", (str(group_id),))

    def list_enabled_groups(self) -> list[dict[str, Any]]:
        return self._query_all("SELECT * FROM group_configs WHERE enabled = 1 ORDER BY group_id")

    def set_group_enabled(self, group_id: str, enabled: bool, umo: str, now_iso: str) -> None:
        with self._tx() as cur:
            cur.execute(
                "UPDATE group_configs SET enabled = ?, unified_msg_origin = CASE WHEN ? != '' THEN ? ELSE unified_msg_origin END, updated_at = ? WHERE group_id = ?",
                (1 if enabled else 0, str(umo or ""), str(umo or ""), now_iso, str(group_id)),
            )

    def update_group_fields(self, group_id: str, now_iso: str, **fields: Any) -> None:
        allowed = {
            "allow_at_contributor",
            "send_time",
            "latest_send_time",
            "defer_enabled",
            "active_msg_threshold",
            "mid_series_weight",
            "last_story_was_series",
            "last_genre",
        }
        updates: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates.append(f"{key} = ?")
            params.append(value)
        if not updates:
            return
        updates.append("updated_at = ?")
        params.append(now_iso)
        params.append(str(group_id))
        with self._tx() as cur:
            cur.execute(
                f"UPDATE group_configs SET {', '.join(updates)} WHERE group_id = ?",
                tuple(params),
            )

    # ------------------------------------------------------------------
    # daily_schedule
    # ------------------------------------------------------------------
    def create_plan_if_missing(self, plan: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as cur:
            cur.execute(
                """
                INSERT OR IGNORE INTO daily_schedule (
                    group_id, story_date, base_target_at, target_at, jitter_minutes,
                    pregen_status, pregen_story_id, pregen_error, pregen_at,
                    last_attempt_at, defer_count, status, sent_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, '', NULL, NULL, 0, 'scheduled', NULL, ?, ?)
                """,
                (
                    plan["group_id"],
                    plan["story_date"],
                    plan["base_target_at"],
                    plan["target_at"],
                    int(plan.get("jitter_minutes", 0)),
                    plan.get("pregen_status", "pending"),
                    plan["created_at"],
                    plan["updated_at"],
                ),
            )
            cur.execute(
                "SELECT * FROM daily_schedule WHERE group_id = ? AND story_date = ?",
                (plan["group_id"], plan["story_date"]),
            )
            return dict(cur.fetchone())

    def get_plan(self, group_id: str, story_date: str) -> dict[str, Any] | None:
        return self._query_one(
            "SELECT * FROM daily_schedule WHERE group_id = ? AND story_date = ?",
            (str(group_id), story_date),
        )

    def update_plan(self, group_id: str, story_date: str, now_iso: str, **fields: Any) -> None:
        allowed = {
            "base_target_at",
            "target_at",
            "jitter_minutes",
            "pregen_status",
            "pregen_story_id",
            "pregen_error",
            "pregen_at",
            "last_attempt_at",
            "defer_count",
            "status",
            "sent_at",
        }
        updates: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates.append(f"{key} = ?")
            params.append(value)
        if not updates:
            return
        updates.append("updated_at = ?")
        params.append(now_iso)
        params.extend([str(group_id), story_date])
        with self._tx() as cur:
            cur.execute(
                f"UPDATE daily_schedule SET {', '.join(updates)} WHERE group_id = ? AND story_date = ?",
                tuple(params),
            )

    # ------------------------------------------------------------------
    # wish_pool
    # ------------------------------------------------------------------
    def add_wish(
        self,
        group_id: str,
        user_id: str,
        user_name: str,
        content: str,
        wish_date: str,
        daily_limit: int,
        now_iso: str,
    ) -> tuple[bool, str, int | None, int]:
        """原子校验每日上限并入库，返回 (ok, reason, wish_id, pending_count)。"""
        with self._tx() as cur:
            cur.execute(
                "SELECT COUNT(*) AS c FROM wish_pool WHERE group_id = ? AND user_id = ? AND wish_date = ?",
                (str(group_id), str(user_id), wish_date),
            )
            used_today = int(cur.fetchone()["c"])
            if used_today >= max(1, int(daily_limit)):
                cur.execute(
                    "SELECT COUNT(*) AS c FROM wish_pool WHERE group_id = ? AND status = 'pending'",
                    (str(group_id),),
                )
                return False, "daily_limit", None, int(cur.fetchone()["c"])
            cur.execute(
                """
                INSERT INTO wish_pool (
                    group_id, user_id, user_name, content, status, story_id,
                    wish_date, created_at, consumed_at
                ) VALUES (?, ?, ?, ?, 'pending', NULL, ?, ?, NULL)
                """,
                (str(group_id), str(user_id), str(user_name), content, wish_date, now_iso),
            )
            wish_id = int(cur.lastrowid)
            cur.execute(
                "SELECT COUNT(*) AS c FROM wish_pool WHERE group_id = ? AND status = 'pending'",
                (str(group_id),),
            )
            pending = int(cur.fetchone()["c"])
            return True, "ok", wish_id, pending

    def pending_wishes(self, group_id: str, limit: int = 100) -> list[dict[str, Any]]:
        return self._query_all(
            "SELECT * FROM wish_pool WHERE group_id = ? AND status = 'pending' ORDER BY created_at ASC, id ASC LIMIT ?",
            (str(group_id), int(limit)),
        )

    def count_pending_wishes(self, group_id: str) -> int:
        row = self._query_one(
            "SELECT COUNT(*) AS c FROM wish_pool WHERE group_id = ? AND status = 'pending'",
            (str(group_id),),
        )
        return int(row["c"]) if row else 0

    def list_wishes(self, group_id: str, limit: int = 60) -> list[dict[str, Any]]:
        return self._query_all(
            """
            SELECT * FROM wish_pool
            WHERE group_id = ? AND status != 'deleted'
            ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'assigned' THEN 1 ELSE 2 END,
                     created_at DESC, id DESC
            LIMIT ?
            """,
            (str(group_id), int(limit)),
        )

    def delete_wish(self, group_id: str, wish_id: int, now_iso: str) -> dict[str, Any]:
        with self._tx() as cur:
            cur.execute(
                "SELECT * FROM wish_pool WHERE id = ? AND group_id = ?",
                (int(wish_id), str(group_id)),
            )
            row = cur.fetchone()
            if row is None:
                return {"ok": False, "reason": "not_found"}
            data = dict(row)
            if data["status"] != WISH_PENDING:
                title = ""
                if data.get("story_id"):
                    cur.execute(
                        "SELECT title FROM active_series WHERE story_id = ?",
                        (data["story_id"],),
                    )
                    srow = cur.fetchone()
                    if srow is not None:
                        title = srow["title"]
                return {
                    "ok": False,
                    "reason": data["status"],
                    "wish": data,
                    "story_title": title,
                }
            cur.execute(
                "UPDATE wish_pool SET status = 'deleted', consumed_at = ? WHERE id = ?",
                (now_iso, int(wish_id)),
            )
            cur.execute(
                "SELECT COUNT(*) AS c FROM wish_pool WHERE group_id = ? AND status = 'pending'",
                (str(group_id),),
            )
            return {
                "ok": True,
                "wish": data,
                "pending_count": int(cur.fetchone()["c"]),
            }

    # ------------------------------------------------------------------
    # active_series / story_history
    # ------------------------------------------------------------------
    def get_active_series(self, group_id: str) -> dict[str, Any] | None:
        row = self._query_one(
            "SELECT * FROM active_series WHERE group_id = ? AND status = 'active' LIMIT 1",
            (str(group_id),),
        )
        return _row_to_series(row)

    def get_series(self, story_id: str) -> dict[str, Any] | None:
        row = self._query_one("SELECT * FROM active_series WHERE story_id = ?", (str(story_id),))
        return _row_to_series(row)

    def save_new_series(
        self,
        *,
        group_id: str,
        story: dict[str, Any],
        used_wish_ids: Iterable[int],
        story_date: str,
        now_iso: str,
        story_id: str | None = None,
    ) -> dict[str, Any]:
        """落盘新故事，绑定并标记实际使用的 pending 灵感；整体在一个事务内。"""
        import uuid

        group_id = str(group_id)
        sid = story_id or f"{group_id}-{uuid.uuid4().hex[:12]}"
        total_parts = int(story["total_parts"])
        parts = story["parts"]
        seen: set[int] = set()
        clean_wish_ids: list[int] = []
        for raw in used_wish_ids:
            try:
                wid = int(raw)
            except (TypeError, ValueError):
                continue
            if wid not in seen:
                seen.add(wid)
                clean_wish_ids.append(wid)

        with self._tx() as cur:
            cur.execute(
                "SELECT story_id FROM active_series WHERE group_id = ? AND status = 'active'",
                (group_id,),
            )
            if cur.fetchone() is not None:
                raise RuntimeError("该群已有进行中的故事，不能重复创建")

            contributors: list[dict[str, Any]] = []
            actual_ids: list[int] = []
            for wid in clean_wish_ids:
                cur.execute(
                    "SELECT * FROM wish_pool WHERE id = ? AND group_id = ? AND status = 'pending'",
                    (wid, group_id),
                )
                wish = cur.fetchone()
                if wish is None:
                    continue
                cur.execute(
                    "UPDATE wish_pool SET status = 'assigned', story_id = ? WHERE id = ?",
                    (sid, wid),
                )
                actual_ids.append(wid)
                contributors.append(
                    {
                        "wish_id": wid,
                        "user_id": str(wish["user_id"]),
                        "user_name": str(wish["user_name"] or "群友"),
                        "content": str(wish["content"]),
                    }
                )

            motifs = [str(m).strip() for m in (story.get("motifs") or []) if str(m or "").strip()]
            cur.execute(
                """
                INSERT INTO active_series (
                    story_id, group_id, title, genre, protagonist, summary,
                    total_parts, current_part, intro_hook, parts_json,
                    contributors_json, used_wish_ids_json, motifs_json, status,
                    created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, 'active', ?, ?, NULL)
                """,
                (
                    sid,
                    group_id,
                    str(story["title"]),
                    str(story["genre"]),
                    str(story["protagonist"]),
                    str(story["summary"]),
                    total_parts,
                    str(story.get("intro_hook") or ""),
                    json.dumps(parts, ensure_ascii=False),
                    json.dumps(contributors, ensure_ascii=False),
                    json.dumps(actual_ids, ensure_ascii=False),
                    json.dumps(motifs, ensure_ascii=False),
                    now_iso,
                    now_iso,
                ),
            )
            cur.execute(
                """
                UPDATE group_configs
                SET last_genre = ?,
                    last_story_was_series = CASE WHEN ? >= 2 THEN 1 ELSE last_story_was_series END,
                    updated_at = ?
                WHERE group_id = ?
                """,
                (str(story["genre"]), total_parts, now_iso, group_id),
            )
            cur.execute(
                """
                UPDATE daily_schedule
                SET pregen_status = 'ready', pregen_story_id = ?, pregen_error = '',
                    pregen_at = ?, last_attempt_at = ?, updated_at = ?
                WHERE group_id = ? AND story_date = ?
                """,
                (sid, now_iso, now_iso, now_iso, group_id, story_date),
            )
            cur.execute("SELECT * FROM active_series WHERE story_id = ?", (sid,))
            return _row_to_series(cur.fetchone())  # type: ignore[return-value]

    def finalize_delivery(
        self,
        *,
        group_id: str,
        story_date: str,
        part_index: int,
        delivery_mode: str,
        log_status: str,
        error: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """原子记录发送成功、推进进度、末节归档并消费灵感。"""
        group_id = str(group_id)
        error = truncate_error(error, 500)
        with self._tx() as cur:
            cur.execute(
                "SELECT id FROM send_logs WHERE group_id = ? AND story_date = ? AND status IN ('sent', 'degraded') LIMIT 1",
                (group_id, story_date),
            )
            if cur.fetchone() is not None:
                return {"already": True, "completed": False}
            cur.execute(
                "SELECT * FROM active_series WHERE group_id = ? AND status = 'active' LIMIT 1",
                (group_id,),
            )
            series = _row_to_series(cur.fetchone())
            if series is None:
                raise RuntimeError("没有可投递的进行中故事")
            if int(part_index) != int(series["current_part"]) + 1:
                raise RuntimeError(
                    f"投递节数不匹配：期望第 {int(series['current_part']) + 1} 节，收到第 {part_index} 节"
                )
            total_parts = int(series["total_parts"])
            if int(part_index) > total_parts:
                raise RuntimeError("投递节数超过故事总节数")

            cur.execute(
                """
                INSERT INTO send_logs (
                    group_id, story_date, part_index, story_id, status,
                    delivery_mode, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    story_date,
                    int(part_index),
                    series["story_id"],
                    log_status,
                    delivery_mode,
                    error,
                    now_iso,
                ),
            )
            completed = int(part_index) >= total_parts
            if completed:
                cur.execute(
                    """
                    UPDATE active_series
                    SET current_part = ?, status = 'completed', updated_at = ?, completed_at = ?
                    WHERE story_id = ?
                    """,
                    (total_parts, now_iso, now_iso, series["story_id"]),
                )
                cur.execute(
                    """
                    INSERT INTO story_history (
                        group_id, story_id, title, genre, protagonist, summary,
                        motifs_json, total_parts, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, story_id) DO UPDATE SET
                        title = excluded.title,
                        genre = excluded.genre,
                        protagonist = excluded.protagonist,
                        summary = excluded.summary,
                        motifs_json = excluded.motifs_json,
                        total_parts = excluded.total_parts,
                        completed_at = excluded.completed_at
                    """,
                    (
                        group_id,
                        series["story_id"],
                        series["title"],
                        series["genre"],
                        series["protagonist"],
                        series["summary"],
                        json.dumps(series.get("motifs") or [], ensure_ascii=False),
                        total_parts,
                        now_iso,
                    ),
                )
                cur.execute(
                    "UPDATE wish_pool SET status = 'consumed', consumed_at = ? WHERE group_id = ? AND story_id = ? AND status = 'assigned'",
                    (now_iso, group_id, series["story_id"]),
                )
                cur.execute(
                    "UPDATE group_configs SET last_story_was_series = ?, updated_at = ? WHERE group_id = ?",
                    (1 if total_parts >= 2 else 0, now_iso, group_id),
                )
            else:
                cur.execute(
                    "UPDATE active_series SET current_part = ?, updated_at = ? WHERE story_id = ?",
                    (int(part_index), now_iso, series["story_id"]),
                )
                cur.execute(
                    "UPDATE group_configs SET last_story_was_series = 1, updated_at = ? WHERE group_id = ?",
                    (now_iso, group_id),
                )
            cur.execute(
                "UPDATE daily_schedule SET status = 'sent', sent_at = ?, updated_at = ? WHERE group_id = ? AND story_date = ?",
                (now_iso, now_iso, group_id, story_date),
            )
            return {
                "already": False,
                "completed": completed,
                "story_id": series["story_id"],
                "total_parts": total_parts,
            }

    def record_error_log(
        self,
        *,
        group_id: str,
        story_date: str,
        part_index: int,
        story_id: str | None,
        error: str,
        now_iso: str,
        delivery_mode: str = "",
        max_chars: int = 500,
    ) -> None:
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO send_logs (
                    group_id, story_date, part_index, story_id, status,
                    delivery_mode, error, created_at
                ) VALUES (?, ?, ?, ?, 'error', ?, ?, ?)
                """,
                (
                    str(group_id),
                    story_date,
                    int(part_index),
                    story_id,
                    delivery_mode,
                    truncate_error(error, max_chars),
                    now_iso,
                ),
            )

    def has_sent_on_date(self, group_id: str, story_date: str) -> bool:
        row = self._query_one(
            "SELECT 1 AS ok FROM send_logs WHERE group_id = ? AND story_date = ? AND status IN ('sent', 'degraded') LIMIT 1",
            (str(group_id), story_date),
        )
        return row is not None

    def list_send_logs(self, group_id: str, story_date: str | None = None) -> list[dict[str, Any]]:
        if story_date is None:
            return self._query_all(
                "SELECT * FROM send_logs WHERE group_id = ? ORDER BY id ASC",
                (str(group_id),),
            )
        return self._query_all(
            "SELECT * FROM send_logs WHERE group_id = ? AND story_date = ? ORDER BY id ASC",
            (str(group_id), story_date),
        )

    def get_history(self, group_id: str, limit: int = 5) -> list[dict[str, Any]]:
        rows = self._query_all(
            "SELECT * FROM story_history WHERE group_id = ? ORDER BY completed_at DESC, id DESC LIMIT ?",
            (str(group_id), int(limit)),
        )
        return [_row_to_history(row) for row in rows]

    def get_history_for_avoid(
        self,
        group_id: str,
        cutoff_iso: str,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        rows = self._query_all(
            """
            SELECT * FROM story_history
            WHERE group_id = ? AND completed_at >= ?
            ORDER BY completed_at DESC, id DESC
            LIMIT ?
            """,
            (str(group_id), cutoff_iso, int(limit)),
        )
        return [_row_to_history(row) for row in rows]

    def count_history_after_id(self, group_id: str, after_id: int = 0) -> int:
        row = self._query_one(
            "SELECT COUNT(*) AS c FROM story_history WHERE group_id = ? AND id > ?",
            (str(group_id), max(0, int(after_id))),
        )
        return int(row["c"]) if row else 0

    def get_long_term_motifs(
        self,
        group_id: str,
        cutoff_iso: str,
        *,
        min_count: int = 2,
        limit: int = 8,
        scan_limit: int = 120,
    ) -> list[tuple[str, int]]:
        """统计长期窗口内反复出现的高频意象/母题（单篇去重，按频次与近期度排序）。"""
        rows = self._query_all(
            """
            SELECT motifs_json FROM story_history
            WHERE group_id = ? AND completed_at >= ?
            ORDER BY completed_at DESC, id DESC
            LIMIT ?
            """,
            (str(group_id), cutoff_iso, max(1, int(scan_limit))),
        )
        counts: dict[str, int] = {}
        first_seen: dict[str, int] = {}
        for idx, row in enumerate(rows):
            motifs = _loads_json(row.get("motifs_json"), [])
            seen_in_story: set[str] = set()
            for raw in motifs:
                m = str(raw or "").strip()
                if not m or m in seen_in_story:
                    continue
                seen_in_story.add(m)
                counts[m] = counts.get(m, 0) + 1
                if m not in first_seen:
                    first_seen[m] = idx
        threshold = max(2, int(min_count))
        ranked = [
            (motif, cnt)
            for motif, cnt in counts.items()
            if cnt >= threshold
        ]
        ranked.sort(key=lambda pair: (-pair[1], first_seen.get(pair[0], 0)))
        return ranked[: max(1, int(limit))]

    # ------------------------------------------------------------------
    # 跳过 / 重置
    # ------------------------------------------------------------------
    def advance_skipped_part(self, group_id: str, story_id: str, new_current_part: int, now_iso: str) -> None:
        with self._tx() as cur:
            cur.execute(
                "UPDATE active_series SET current_part = ?, updated_at = ? WHERE story_id = ? AND group_id = ? AND status = 'active'",
                (int(new_current_part), now_iso, str(story_id), str(group_id)),
            )

    def complete_series_by_skip(self, group_id: str, story_id: str, now_iso: str) -> dict[str, Any] | None:
        """跳过最后一节：按正常完结转历史、消费灵感并更新冷却标记。"""
        group_id = str(group_id)
        with self._tx() as cur:
            cur.execute(
                "SELECT * FROM active_series WHERE story_id = ? AND group_id = ? AND status = 'active'",
                (str(story_id), group_id),
            )
            series = _row_to_series(cur.fetchone())
            if series is None:
                return None
            total_parts = int(series["total_parts"])
            cur.execute(
                "UPDATE active_series SET current_part = ?, status = 'completed', updated_at = ?, completed_at = ? WHERE story_id = ?",
                (total_parts, now_iso, now_iso, series["story_id"]),
            )
            cur.execute(
                """
                INSERT INTO story_history (
                    group_id, story_id, title, genre, protagonist, summary,
                    motifs_json, total_parts, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, story_id) DO UPDATE SET
                    motifs_json = excluded.motifs_json,
                    completed_at = excluded.completed_at
                """,
                (
                    group_id,
                    series["story_id"],
                    series["title"],
                    series["genre"],
                    series["protagonist"],
                    series["summary"],
                    json.dumps(series.get("motifs") or [], ensure_ascii=False),
                    total_parts,
                    now_iso,
                ),
            )
            cur.execute(
                "UPDATE wish_pool SET status = 'consumed', consumed_at = ? WHERE group_id = ? AND story_id = ? AND status = 'assigned'",
                (now_iso, group_id, series["story_id"]),
            )
            cur.execute(
                "UPDATE group_configs SET last_story_was_series = ?, updated_at = ? WHERE group_id = ?",
                (1 if total_parts >= 2 else 0, now_iso, group_id),
            )
            return series

    def abort_active_series(self, group_id: str, now_iso: str) -> dict[str, Any] | None:
        """中止当前故事：不归档历史，把 assigned 灵感放回 pending。"""
        group_id = str(group_id)
        with self._tx() as cur:
            cur.execute(
                "SELECT * FROM active_series WHERE group_id = ? AND status = 'active' LIMIT 1",
                (group_id,),
            )
            series = _row_to_series(cur.fetchone())
            if series is None:
                return None
            cur.execute(
                "UPDATE active_series SET status = 'aborted', updated_at = ?, completed_at = ? WHERE story_id = ?",
                (now_iso, now_iso, series["story_id"]),
            )
            cur.execute(
                "UPDATE wish_pool SET status = 'pending', story_id = NULL, consumed_at = NULL WHERE group_id = ? AND story_id = ? AND status = 'assigned'",
                (group_id, series["story_id"]),
            )
            if int(series["total_parts"]) >= 2:
                cur.execute(
                    "UPDATE group_configs SET last_story_was_series = 1, updated_at = ? WHERE group_id = ?",
                    (now_iso, group_id),
                )
            return series

    # ------------------------------------------------------------------
    # 过期数据清理
    # ------------------------------------------------------------------
    def cleanup_old_data(
        self,
        *,
        now: datetime,
        retention_series_days: int,
        retention_schedule_days: int,
        retention_wish_days: int,
        retention_history_days: int,
        history_max_per_group: int,
        last_cleanup_at: str | None = None,
    ) -> dict[str, int]:
        """按规则清理过期数据，返回各表删除行数摘要；只执行一次 PASSIVE checkpoint。"""
        series_cutoff = iso_dt(now - timedelta(days=int(retention_series_days)))
        schedule_cutoff = iso_dt(now - timedelta(days=int(retention_schedule_days)))
        wish_cutoff = iso_dt(now - timedelta(days=int(retention_wish_days)))
        history_cutoff = iso_dt(now - timedelta(days=int(retention_history_days)))
        history_max_per_group = max(1, int(history_max_per_group))
        counts = {
            "active_series": 0,
            "daily_schedule": 0,
            "send_logs": 0,
            "wish_pool": 0,
            "story_history": 0,
        }
        with self._tx() as cur:
            cur.execute(
                """
                DELETE FROM active_series
                WHERE status IN ('completed', 'aborted')
                  AND COALESCE(completed_at, updated_at, created_at) < ?
                """,
                (series_cutoff,),
            )
            counts["active_series"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            cur.execute(
                "DELETE FROM daily_schedule WHERE COALESCE(updated_at, created_at) < ?",
                (schedule_cutoff,),
            )
            counts["daily_schedule"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            cur.execute("DELETE FROM send_logs WHERE created_at < ?", (schedule_cutoff,))
            counts["send_logs"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            cur.execute(
                """
                DELETE FROM wish_pool
                WHERE status IN ('consumed', 'deleted')
                  AND COALESCE(consumed_at, created_at) < ?
                """,
                (wish_cutoff,),
            )
            counts["wish_pool"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            cur.execute("DELETE FROM story_history WHERE completed_at < ?", (history_cutoff,))
            history_deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            cur.execute("SELECT DISTINCT group_id FROM story_history")
            groups = [row["group_id"] for row in cur.fetchall()]
            for gid in groups:
                cur.execute(
                    """
                    SELECT id FROM story_history
                    WHERE group_id = ?
                    ORDER BY completed_at DESC, id DESC
                    LIMIT -1 OFFSET ?
                    """,
                    (gid, history_max_per_group),
                )
                extra_ids = [int(row["id"]) for row in cur.fetchall()]
                if extra_ids:
                    placeholders = ",".join("?" for _ in extra_ids)
                    cur.execute(
                        f"DELETE FROM story_history WHERE id IN ({placeholders})",
                        tuple(extra_ids),
                    )
                    history_deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            counts["story_history"] = history_deleted

            if last_cleanup_at:
                cur.execute(
                    "INSERT INTO meta(key, value) VALUES('last_cleanup_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(last_cleanup_at),),
                )

        # 轻量回收 WAL，不做全库 VACUUM
        self.checkpoint()
        return counts

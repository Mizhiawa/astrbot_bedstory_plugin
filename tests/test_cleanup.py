from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pytest

from helpers import dt, make_runtime
from astrbot_bedstory_plugin.scheduler import ActivityWindow
from astrbot_bedstory_plugin.storage import Storage, iso_dt


def _seed_cleanup_fixture(storage: Storage, now: datetime) -> dict[str, object]:
    now_i = iso_dt(now)
    old_series = iso_dt(now - timedelta(days=31))
    old_series2 = iso_dt(now - timedelta(days=45))
    recent_series = iso_dt(now - timedelta(days=5))
    old_plan = iso_dt(now - timedelta(days=61))
    recent_plan = iso_dt(now - timedelta(days=10))
    old_wish = iso_dt(now - timedelta(days=91))
    older_wish = iso_dt(now - timedelta(days=120))
    ancient_wish = iso_dt(now - timedelta(days=300))
    recent_wish = iso_dt(now - timedelta(days=10))

    defaults = {
        "send_time": "23:00",
        "latest_send_time": "23:50",
        "allow_at_contributor": 1,
        "mid_series_weight": 0.25,
        "defer_enabled": 1,
        "active_msg_threshold": 6,
    }
    storage.ensure_group("gA", "aiocqhttp:GroupMessage:gA", defaults, now_i)
    storage.ensure_group("gB", "aiocqhttp:GroupMessage:gB", defaults, now_i)

    with storage._tx() as cur:
        # active_series：2 条超期已结束 + 1 条未过期已结束 + 1 条很久以前但仍 active
        cur.execute(
            """INSERT INTO active_series
            (story_id, group_id, title, genre, protagonist, summary, total_parts, current_part,
             intro_hook, parts_json, contributors_json, used_wish_ids_json, status, created_at, updated_at, completed_at)
            VALUES ('s-expired-completed','gA','旧故事1','g','p','s',1,1,'h','[]','[]','[]','completed',?,?,?)""",
            (old_series, old_series, old_series),
        )
        cur.execute(
            """INSERT INTO active_series
            (story_id, group_id, title, genre, protagonist, summary, total_parts, current_part,
             intro_hook, parts_json, contributors_json, used_wish_ids_json, status, created_at, updated_at, completed_at)
            VALUES ('s-expired-aborted','gA','旧故事2','g','p','s',2,1,'h','[]','[]','[]','aborted',?,?,?)""",
            (old_series2, old_series2, old_series2),
        )
        cur.execute(
            """INSERT INTO active_series
            (story_id, group_id, title, genre, protagonist, summary, total_parts, current_part,
             intro_hook, parts_json, contributors_json, used_wish_ids_json, status, created_at, updated_at, completed_at)
            VALUES ('s-recent-completed','gA','新故事','g','p','s',1,1,'h','[]','[]','[]','completed',?,?,?)""",
            (recent_series, recent_series, recent_series),
        )
        cur.execute(
            """INSERT INTO active_series
            (story_id, group_id, title, genre, protagonist, summary, total_parts, current_part,
             intro_hook, parts_json, contributors_json, used_wish_ids_json, status, created_at, updated_at, completed_at)
            VALUES ('s-active-old','gB','还在连载','g','p','s',3,1,'h','[]','[]','[]','active',?,?,NULL)""",
            (ancient_wish, now_i),
        )

        # daily_schedule / send_logs：各 1 条超 60 天 + 1 条未过期
        cur.execute(
            """INSERT INTO daily_schedule
            (group_id, story_date, base_target_at, target_at, jitter_minutes, pregen_status,
             defer_count, status, created_at, updated_at)
            VALUES ('gA','2026-01-01',?,?,0,'ready',0,'sent',?,?)""",
            (old_plan, old_plan, old_plan, old_plan),
        )
        cur.execute(
            """INSERT INTO daily_schedule
            (group_id, story_date, base_target_at, target_at, jitter_minutes, pregen_status,
             defer_count, status, created_at, updated_at)
            VALUES ('gA','2026-12-10',?,?,0,'ready',0,'sent',?,?)""",
            (recent_plan, recent_plan, recent_plan, recent_plan),
        )
        cur.execute(
            """INSERT INTO send_logs (group_id, story_date, part_index, story_id, status, delivery_mode, error, created_at)
            VALUES ('gA','2026-01-01',1,'s-old','sent','forward','',?)""",
            (old_plan,),
        )
        cur.execute(
            """INSERT INTO send_logs (group_id, story_date, part_index, story_id, status, delivery_mode, error, created_at)
            VALUES ('gA','2026-12-10',1,'s-recent-completed','sent','forward','',?)""",
            (recent_plan,),
        )

        # wish_pool：old consumed / old deleted 应删；pending / assigned 再老也不删；recent consumed 保留
        wish_rows = [
            ("gA", "u1", "甲", "超期已用", "consumed", "s-recent-completed", old_wish, old_wish, old_wish),
            ("gA", "u2", "乙", "超期已删", "deleted", None, old_wish, older_wish, older_wish),
            ("gA", "u3", "丙", "很久的待用", "pending", None, ancient_wish, ancient_wish, None),
            ("gA", "u4", "丁", "很久的使用中", "assigned", "s-active-old", ancient_wish, ancient_wish, None),
            ("gA", "u5", "戊", "最近的已用", "consumed", "s-recent-completed", recent_wish, recent_wish, recent_wish),
        ]
        for group_id, uid, uname, content, status, story_id, wish_date, created_at, consumed_at in wish_rows:
            cur.execute(
                """INSERT INTO wish_pool (group_id, user_id, user_name, content, status, story_id, wish_date, created_at, consumed_at)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                (group_id, uid, uname, content, status, story_id, wish_date[:10], created_at, consumed_at),
            )

        # story_history：gA 305 条未过期 + 3 条超过 365 天；gB 2 条
        base_recent = now - timedelta(days=200)
        for i in range(305):
            completed = iso_dt(base_recent + timedelta(minutes=i))
            cur.execute(
                """INSERT INTO story_history
                (group_id, story_id, title, genre, protagonist, summary, total_parts, completed_at)
                VALUES ('gA', ?, ?, 'g', 'p', 's', 1, ?)""",
                (f"h-a-{i:03d}", f"标题{i:03d}", completed),
            )
        for i in range(3):
            completed = iso_dt(now - timedelta(days=400, minutes=-i))
            cur.execute(
                """INSERT INTO story_history
                (group_id, story_id, title, genre, protagonist, summary, total_parts, completed_at)
                VALUES ('gA', ?, ?, 'g', 'p', 's', 1, ?)""",
                (f"h-old-{i}", f"超旧标题{i}", completed),
            )
        for i in range(2):
            completed = iso_dt(now - timedelta(days=3, minutes=-i))
            cur.execute(
                """INSERT INTO story_history
                (group_id, story_id, title, genre, protagonist, summary, total_parts, completed_at)
                VALUES ('gB', ?, ?, 'g', 'p', 's', 1, ?)""",
                (f"h-b-{i}", f"B标题{i}", completed),
            )

    return {"old_series": old_series, "old_plan": old_plan, "recent_plan": recent_plan}


def test_cleanup_prunes_only_expired_rows_and_respects_retention_rules(tmp_path):
    now = dt(2026, 12, 20, 4, 0)
    storage = Storage(tmp_path / "bedstory.db")
    try:
        _seed_cleanup_fixture(storage, now)
        checkpoint_calls = []
        original_checkpoint = storage.checkpoint

        def wrapped_checkpoint():
            checkpoint_calls.append(1)
            original_checkpoint()

        storage.checkpoint = wrapped_checkpoint  # type: ignore[method-assign]

        counts = storage.cleanup_old_data(
            now=now,
            retention_series_days=30,
            retention_schedule_days=60,
            retention_wish_days=90,
            retention_history_days=365,
            history_max_per_group=300,
        )
        assert counts == {
            "active_series": 2,
            "daily_schedule": 1,
            "send_logs": 1,
            "wish_pool": 2,
            "story_history": 8,  # 3 条超 365 天 + gA 超出 300 条的最旧 5 条
        }
        assert checkpoint_calls == [1]  # 仅一次轻量 PASSIVE checkpoint，不做全库 VACUUM

        # active_series：超期 completed/aborted 被删，active 与未过期 completed 保留
        series_ids = {
            row["story_id"]
            for row in storage._query_all("SELECT story_id FROM active_series")
        }
        assert series_ids == {"s-recent-completed", "s-active-old"}

        # daily_schedule / send_logs：仅保留未过期的
        plans = storage._query_all("SELECT story_date FROM daily_schedule")
        assert [row["story_date"] for row in plans] == ["2026-12-10"]
        logs = storage._query_all("SELECT story_date FROM send_logs")
        assert [row["story_date"] for row in logs] == ["2026-12-10"]

        # wish_pool：pending / assigned 永不自动删；旧 consumed / deleted 已删；近期 consumed 保留
        wishes = {row["content"]: row for row in storage._query_all("SELECT * FROM wish_pool")}
        assert set(wishes) == {"很久的待用", "很久的使用中", "最近的已用"}
        assert wishes["很久的待用"]["status"] == "pending"
        assert wishes["很久的使用中"]["status"] == "assigned"
        assert wishes["最近的已用"]["status"] == "consumed"

        # story_history：gA 恰好保留最新 300 条，超旧记录与最旧 5 条被删；gB 原封不动
        hist_a = storage._query_all(
            "SELECT story_id, title FROM story_history WHERE group_id = 'gA' ORDER BY completed_at ASC, id ASC"
        )
        assert len(hist_a) == 300
        titles = {row["title"] for row in hist_a}
        assert "超旧标题0" not in titles
        for i in range(5):
            assert f"标题{i:03d}" not in titles
        for i in range(5, 305):
            assert f"标题{i:03d}" in titles
        hist_b = storage._query_all("SELECT * FROM story_history WHERE group_id = 'gB'")
        assert len(hist_b) == 2

        # group_configs 永久保留
        assert storage.get_group("gA") is not None
        assert storage.get_group("gB") is not None
        assert len(storage._query_all("SELECT * FROM group_configs")) == 2

        # 清理后数据库仍可正常写入/查询
        storage.set_meta("post_cleanup_probe", "ok")
        assert storage.get_meta("post_cleanup_probe") == "ok"
    finally:
        storage.close()


def test_error_log_fields_are_truncated_to_500_chars(tmp_path):
    now = dt(2026, 12, 20, 4, 0)
    storage = Storage(tmp_path / "bedstory.db")
    try:
        long_error = "错误堆栈" * 400  # 1600 字符
        storage.record_error_log(
            group_id="gA",
            story_date="2026-12-20",
            part_index=1,
            story_id="s1",
            error=long_error,
            now_iso=iso_dt(now),
        )
        rows = storage.list_send_logs("gA", "2026-12-20")
        assert len(rows) == 1
        assert rows[0]["status"] == "error"
        assert len(rows[0]["error"]) == 500
        assert rows[0]["error"].endswith("…")

        # finalize 的 degraded error 也做截断
        storage.ensure_group("gA", "umo", {
            "send_time": "23:00", "latest_send_time": "23:50", "allow_at_contributor": 1,
            "mid_series_weight": 0.25, "defer_enabled": 1, "active_msg_threshold": 6,
        }, iso_dt(now))
        with storage._tx() as cur:
            cur.execute(
                """INSERT INTO active_series
                (story_id, group_id, title, genre, protagonist, summary, total_parts, current_part,
                 intro_hook, parts_json, contributors_json, used_wish_ids_json, status, created_at, updated_at)
                VALUES ('s1','gA','标题','g','p','s',1,0,'h','[]','[]','[]','active',?,?)""",
                (iso_dt(now), iso_dt(now)),
            )
        result = storage.finalize_delivery(
            group_id="gA",
            story_date="2026-12-20",
            part_index=1,
            delivery_mode="plain_fallback",
            log_status="degraded",
            error=long_error,
            now_iso=iso_dt(now),
        )
        assert result["completed"] is True
        success = [r for r in storage.list_send_logs("gA", "2026-12-20") if r["status"] == "degraded"]
        assert len(success) == 1 and len(success[0]["error"]) == 500
    finally:
        storage.close()


def test_activity_window_prunes_stale_timestamps_and_empty_group_keys():
    window = ActivityWindow()
    base = dt(2026, 12, 16, 23, 0).timestamp()
    for _ in range(6):
        window.record("g1", base - 30, 180)
    window.record("g2", base - 10, 180)
    assert window.count("g1", base, 180) == 6
    assert window.count("g2", base, 180) == 1

    # 同一群写入时顺手淘汰过期时间戳
    window.record("g1", base + 200, 180)
    assert window.count("g1", base + 200, 180) == 1

    # 全局清理时删除过期项与已清空的群键
    window.prune(base + 500, 180)
    assert window.tracked_groups() == []
    assert window.count("g1", base + 500, 180) == 0
    assert window.count("g2", base + 500, 180) == 0


@pytest.mark.asyncio
async def test_scheduler_cleanup_runs_at_low_peak_or_after_24h_and_logs_one_summary(tmp_path, caplog):
    rt = make_runtime(tmp_path, parts=1)
    try:
        now_iso = iso_dt(dt(2026, 12, 15, 3, 0))
        rt.storage.set_meta("last_cleanup_at", now_iso)
        with caplog.at_level(logging.INFO, logger="test.scheduler"):
            # 12-16 03:59 距上次 24h59m -> 超过 24 小时，启动 tick 顺手清理
            await rt.scheduler.tick(dt(2026, 12, 16, 3, 59))
        summaries = [r for r in caplog.records if "过期数据清理完成" in r.getMessage()]
        assert len(summaries) == 1
        assert "active_series=" in summaries[0].getMessage()
        assert rt.storage.get_meta("last_cleanup_at") == dt(2026, 12, 16, 3, 59).isoformat()

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="test.scheduler"):
            await rt.scheduler.tick(dt(2026, 12, 16, 10, 0))
        assert not [r for r in caplog.records if "过期数据清理完成" in r.getMessage()]

        # 次日 04:00 低峰定时清理
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="test.scheduler"):
            await rt.scheduler.tick(dt(2026, 12, 17, 4, 0))
        summaries = [r for r in caplog.records if "过期数据清理完成" in r.getMessage()]
        assert len(summaries) == 1
        assert rt.storage.get_meta("last_cleanup_at") == dt(2026, 12, 17, 4, 0).isoformat()
    finally:
        rt.close()

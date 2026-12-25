from __future__ import annotations

from datetime import timedelta

import pytest

from helpers import (
    GROUP_ID,
    UMO,
    AutoStoryResponder,
    SendRecorder,
    dt,
    enable_and_plan,
    make_runtime,
)
from astrbot_bedstory_plugin.storage import (
    PLAN_SENT,
    PLAN_SKIPPED,
    WISH_ASSIGNED,
    WISH_CONSUMED,
    WISH_PENDING,
)


def _intro_and_forward(recorder: SendRecorder, index: int = 0):
    intro = recorder.messages[index][1]
    forward = recorder.messages[index + 1][1]
    assert intro["kind"] == "intro"
    assert forward["kind"] == "forward"
    return intro, forward


@pytest.mark.asyncio
async def test_single_story_deliver_archive_and_next_day_new_story(tmp_path):
    rt = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))

        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        assert len(rt.llm.calls) == 1
        active = rt.storage.get_active_series(GROUP_ID)
        assert active is not None
        assert active["total_parts"] == 1
        assert active["current_part"] == 0
        first_story_id = active["story_id"]
        first_title = active["title"]
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["pregen_status"] == "ready"
        assert plan["pregen_story_id"] == first_story_id
        assert rt.recorder.messages == []

        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        assert len(rt.recorder.messages) == 2
        intro, forward = _intro_and_forward(rt.recorder, 0)
        intro_text = "".join(s.get("text", "") for s in intro["segments"] if s["type"] == "text")
        assert intro_text == f"🌙 《{first_title}》"
        assert forward["nickname"] == "虹夏"
        assert forward["uin"] == "10001"
        assert forward["nodes"][0] == f"《{first_title}》"
        assert 2 <= len(forward["nodes"][1:-1]) <= 4
        assert forward["nodes"][-1].startswith("晚安")
        assert rt.sleep_calls == [1.2]

        assert rt.storage.get_active_series(GROUP_ID) is None
        finished = rt.storage.get_series(first_story_id)
        assert finished["status"] == "completed"
        assert finished["current_part"] == 1
        history = rt.storage.get_history(GROUP_ID, 5)
        assert len(history) == 1
        assert history[0]["title"] == first_title
        assert history[0]["total_parts"] == 1
        logs = rt.storage.list_send_logs(GROUP_ID, "2026-12-16")
        assert [row["status"] for row in logs] == ["sent"]
        assert logs[0]["delivery_mode"] == "forward"
        assert int(rt.storage.get_group(GROUP_ID)["last_story_was_series"]) == 0

        # 同日重启/再次 tick 严格幂等
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 20))
        assert len(rt.recorder.messages) == 2
        assert len(rt.llm.calls) == 1

        # 下一日预生成：避雷库带入上一篇标题与 motifs，且无灵感故事会记录 spark 冷却
        assert len(rt.storage.get_recent_sparks(GROUP_ID)) == 1
        first_spark = rt.storage.get_recent_sparks(GROUP_ID)[0]
        await rt.scheduler.tick(dt(2026, 12, 17, 22, 45))
        assert len(rt.llm.calls) == 2
        second_prompt = rt.llm.calls[1][2]
        assert f"《{first_title}》" in second_prompt
        assert "旧灯、雨夜" in second_prompt
        assert rt.sampler.plans[1].spark != first_spark
        second_active = rt.storage.get_active_series(GROUP_ID)
        assert second_active is not None
        assert second_active["story_id"] != first_story_id
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_mid_series_three_parts_zero_llm_on_later_days_recap_and_wish_consumption(tmp_path):
    rt = make_runtime(tmp_path, parts=3)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        wish1 = await rt.scheduler.handle_wish(
            GROUP_ID, "20001", "小满", "会打瞌睡的邮差", now=dt(2026, 12, 16, 12, 31)
        )
        assert "已收进灵感罐" in wish1
        await rt.scheduler.handle_wish(
            GROUP_ID, "20002", "阿树", "会发光的玻璃弹珠", now=dt(2026, 12, 16, 12, 32)
        )
        pending_before = rt.storage.pending_wishes(GROUP_ID)
        assert len(pending_before) == 2

        # 第 1 天：预生成一次，落盘 3 节
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        assert len(rt.llm.calls) == 1
        active = rt.storage.get_active_series(GROUP_ID)
        assert active is not None
        story_id = active["story_id"]
        title = active["title"]
        assert active["total_parts"] == 3
        assert active["current_part"] == 0
        assert len(active["parts"]) == 3
        contributors = active["contributors"]
        assert contributors and contributors[0]["user_id"] == "20001"
        # 被抽中的灵感已 assigned
        assigned = [
            w for w in rt.storage.pending_wishes(GROUP_ID) if w["status"] == "assigned"
        ]
        all_wishes = [rt.storage.list_wishes(GROUP_ID)[i] for i in range(2)]
        assigned_status = [w for w in all_wishes if w["status"] == WISH_ASSIGNED]
        assert len(assigned_status) == len(contributors)
        assert assigned == []

        # 第 1 天投递
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        assert len(rt.recorder.messages) == 2
        intro1, forward1 = _intro_and_forward(rt.recorder, 0)
        assert intro1["segments"][0]["text"] == f"🌙 《{title}》（1/3）"
        assert "灵感来自 " in "".join(s.get("text", "") for s in intro1["segments"])
        assert any(s["type"] == "at" and s["qq"] == "20001" for s in intro1["segments"])
        assert forward1["nodes"][0] == f"《{title}》（1/3）"
        active = rt.storage.get_active_series(GROUP_ID)
        assert active["current_part"] == 1
        assert rt.storage.get_history(GROUP_ID, 5) == []
        # 尚未讲完：灵感仍是 assigned，不是 consumed
        wish_states = {w["id"]: w["status"] for w in rt.storage.list_wishes(GROUP_ID)}
        for contributor in contributors:
            assert wish_states[contributor["wish_id"]] == WISH_ASSIGNED

        # 连载期投喂：永不拒收，pending 入库并温和说明
        during = await rt.scheduler.handle_wish(
            GROUP_ID, "20003", "晚风", "旧楼梯的晚风", now=dt(2026, 12, 17, 20, 0)
        )
        assert "已收进灵感罐" in during
        assert "连载" in during
        assert f"《{title}》" in during
        newest = [w for w in rt.storage.list_wishes(GROUP_ID) if w["user_name"] == "晚风"]
        assert len(newest) == 1 and newest[0]["status"] == WISH_PENDING

        # 第 2 天：预生成阶段与投递阶段都零 LLM 调用
        await rt.scheduler.tick(dt(2026, 12, 17, 22, 45))
        assert len(rt.llm.calls) == 1
        plan2 = rt.storage.get_plan(GROUP_ID, "2026-12-17")
        assert plan2["pregen_status"] == "ready"
        assert plan2["pregen_story_id"] == story_id
        await rt.scheduler.tick(dt(2026, 12, 17, 23, 0))
        assert len(rt.llm.calls) == 1
        assert len(rt.recorder.messages) == 4
        intro2, forward2 = _intro_and_forward(rt.recorder, 2)
        assert intro2["segments"] == [{"type": "text", "text": f"🌙 《{title}》（2/3）"}]
        assert f"《{title}》（2/3）" in forward2["nodes"][0]
        assert "前情提要：" in forward2["nodes"][0]
        assert "旧书店" in forward2["nodes"][0]
        assert rt.storage.get_active_series(GROUP_ID)["current_part"] == 2
        assert rt.storage.get_history(GROUP_ID, 5) == []

        # 第 3 天：零 LLM，末节发完归档 + 灵感 consumed
        await rt.scheduler.tick(dt(2026, 12, 18, 22, 45))
        assert len(rt.llm.calls) == 1
        await rt.scheduler.tick(dt(2026, 12, 18, 23, 0))
        assert len(rt.llm.calls) == 1
        assert len(rt.recorder.messages) == 6
        _intro3, forward3 = _intro_and_forward(rt.recorder, 4)
        assert f"《{title}》（3/3）" in forward3["nodes"][0]
        assert "前情提要：" in forward3["nodes"][0]

        assert rt.storage.get_active_series(GROUP_ID) is None
        completed = rt.storage.get_series(story_id)
        assert completed["status"] == "completed"
        assert completed["current_part"] == 3
        history = rt.storage.get_history(GROUP_ID, 5)
        assert len(history) == 1
        assert history[0]["story_id"] == story_id
        assert history[0]["total_parts"] == 3
        wish_states = {w["id"]: w for w in rt.storage.list_wishes(GROUP_ID)}
        for contributor in contributors:
            assert wish_states[contributor["wish_id"]]["status"] == WISH_CONSUMED
            assert wish_states[contributor["wish_id"]]["consumed_at"]
        assert wish_states[newest[0]["id"]]["status"] == WISH_PENDING
        assert int(rt.storage.get_group(GROUP_ID)["last_story_was_series"]) == 1
        for day in ("2026-12-16", "2026-12-17", "2026-12-18"):
            success = [
                row
                for row in rt.storage.list_send_logs(GROUP_ID, day)
                if row["status"] in ("sent", "degraded")
            ]
            assert len(success) == 1
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_wish_validation_length_daily_limit_and_sensitive_words(tmp_path):
    rt = make_runtime(
        tmp_path,
        parts=1,
        config_overrides={"wish_sensitive_words": ["坏词"], "wish_daily_limit": 2},
    )
    try:
        enable_and_plan(rt)
        assert "30 字以内" in await rt.scheduler.handle_wish(
            GROUP_ID, "30001", "甲", "很长" * 20, now=dt(2026, 12, 16, 13, 0)
        )
        assert "不太适合" in await rt.scheduler.handle_wish(
            GROUP_ID, "30001", "甲", "一个坏词灵感", now=dt(2026, 12, 16, 13, 1)
        )
        first = await rt.scheduler.handle_wish(
            GROUP_ID, "30001", "甲", "雨夜旧书店", now=dt(2026, 12, 16, 13, 2)
        )
        second = await rt.scheduler.handle_wish(
            GROUP_ID, "30001", "甲", "慢五分钟的钟", now=dt(2026, 12, 16, 13, 3)
        )
        third = await rt.scheduler.handle_wish(
            GROUP_ID, "30001", "甲", "第三条灵感", now=dt(2026, 12, 16, 13, 4)
        )
        assert "已收进" in first and "已收进" in second
        assert "今天已经投喂 2 次" in third
        assert rt.storage.count_pending_wishes(GROUP_ID) == 2
        # 第二天额度重置
        fourth = await rt.scheduler.handle_wish(
            GROUP_ID, "30001", "甲", "新的一天", now=dt(2026, 12, 17, 9, 0)
        )
        assert "已收进" in fourth
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_active_group_deferral_then_sends_when_window_quiet(tmp_path):
    rt = make_runtime(
        tmp_path,
        parts=1,
        config_overrides={"active_msg_threshold": 6},
        rng_seed=11,
    )
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        assert len(rt.llm.calls) == 1
        original_target = rt.storage.get_plan(GROUP_ID, "2026-12-16")["target_at"]

        for i in range(6):
            rt.activity.record(GROUP_ID, dt(2026, 12, 16, 22, 59, 40).timestamp(), 180)
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        assert rt.recorder.messages == []
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["defer_count"] == 1
        assert plan["target_at"] != original_target
        from datetime import datetime

        delta = datetime.fromisoformat(plan["target_at"]) - dt(2026, 12, 16, 23, 0)
        assert timedelta(minutes=10) <= delta <= timedelta(minutes=12)

        # 仍在顺延目标之前，不发
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 5))
        assert rt.recorder.messages == []
        # 到达顺延后的目标时间，活跃窗口已安静，正常发出
        deferred_at = datetime.fromisoformat(plan["target_at"])
        await rt.scheduler.tick(deferred_at)
        assert len(rt.recorder.messages) == 2
        assert len(rt.llm.calls) == 1
        assert rt.storage.get_plan(GROUP_ID, "2026-12-16")["status"] == PLAN_SENT
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_deferral_never_crosses_latest_time_sends_immediately(tmp_path):
    rt = make_runtime(
        tmp_path,
        parts=1,
        config_overrides={
            "default_send_time": "23:45",
            "latest_send_time": "23:50",
            "active_msg_threshold": 6,
        },
    )
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 30))
        assert len(rt.llm.calls) == 1
        for _ in range(6):
            rt.activity.record(GROUP_ID, dt(2026, 12, 16, 23, 44, 50).timestamp(), 180)
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 45, 0))
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["defer_count"] == 0
        assert plan["target_at"] == dt(2026, 12, 16, 23, 45, 0).isoformat()
        assert len(rt.recorder.messages) == 2
        assert plan["status"] == PLAN_SENT
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_at_latest_deadline_no_more_deferral_sends_directly(tmp_path):
    rt = make_runtime(
        tmp_path,
        parts=1,
        config_overrides={
            "default_send_time": "23:50",
            "latest_send_time": "23:50",
            "active_msg_threshold": 6,
        },
    )
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 40))
        assert len(rt.llm.calls) == 1
        for _ in range(8):
            rt.activity.record(GROUP_ID, dt(2026, 12, 16, 23, 49, 50).timestamp(), 180)
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 50, 0))
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["defer_count"] == 0
        assert len(rt.recorder.messages) == 2
        assert plan["status"] == PLAN_SENT
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_restart_same_day_idempotent_no_resend(tmp_path):
    rt1 = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt1, dt(2026, 12, 16, 12, 30))
        await rt1.scheduler.tick(dt(2026, 12, 16, 22, 45))
        await rt1.scheduler.tick(dt(2026, 12, 16, 23, 0))
        assert len(rt1.recorder.messages) == 2
        title = rt1.storage.get_history(GROUP_ID, 1)[0]["title"]
    finally:
        rt1.close()

    rt2 = make_runtime(tmp_path, parts=1)
    try:
        await rt2.scheduler.tick(dt(2026, 12, 16, 23, 25))
        assert rt2.recorder.messages == []
        assert rt2.llm.calls == []
        assert len(rt2.storage.get_history(GROUP_ID, 5)) == 1
        assert rt2.storage.get_history(GROUP_ID, 1)[0]["title"] == title
        assert rt2.storage.get_plan(GROUP_ID, "2026-12-16")["status"] == PLAN_SENT
    finally:
        rt2.close()


@pytest.mark.asyncio
async def test_restart_missed_plan_before_latest_is_caught_up(tmp_path):
    rt1 = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt1, dt(2026, 12, 16, 12, 30))
        await rt1.scheduler.tick(dt(2026, 12, 16, 22, 45))
        assert len(rt1.llm.calls) == 1
        title = rt1.storage.get_active_series(GROUP_ID)["title"]
    finally:
        rt1.close()

    rt2 = make_runtime(tmp_path, parts=1)
    try:
        await rt2.scheduler.tick(dt(2026, 12, 16, 23, 20))
        assert rt2.llm.calls == []  # 库中已有预生成故事，只读库补发
        assert len(rt2.recorder.messages) == 2
        forward = rt2.recorder.messages[1][1]
        assert forward["nodes"][0] == f"《{title}》"
        assert rt2.storage.get_plan(GROUP_ID, "2026-12-16")["status"] == PLAN_SENT
        assert rt2.storage.get_active_series(GROUP_ID) is None
    finally:
        rt2.close()


@pytest.mark.asyncio
async def test_restart_after_latest_skips_today_and_resumes_tomorrow(tmp_path):
    rt1 = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt1, dt(2026, 12, 16, 12, 30))
        await rt1.scheduler.tick(dt(2026, 12, 16, 22, 45))
        assert len(rt1.llm.calls) == 1
    finally:
        rt1.close()

    rt2 = make_runtime(tmp_path, parts=1)
    try:
        await rt2.scheduler.tick(dt(2026, 12, 16, 23, 51))
        assert rt2.recorder.messages == []
        assert rt2.llm.calls == []
        plan = rt2.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["status"] == PLAN_SKIPPED
        # 预生成的故事还在库里，但今晚不会推送；次日继续投递第 1 节
        assert rt2.storage.get_active_series(GROUP_ID) is not None
        await rt2.scheduler.tick(dt(2026, 12, 17, 22, 45))
        assert rt2.llm.calls == []
        await rt2.scheduler.tick(dt(2026, 12, 17, 23, 0))
        assert rt2.llm.calls == []
        assert len(rt2.recorder.messages) == 2
        assert rt2.storage.get_plan(GROUP_ID, "2026-12-17")["status"] == PLAN_SENT
    finally:
        rt2.close()


@pytest.mark.asyncio
async def test_restart_at_latest_minute_still_catches_up(tmp_path):
    rt1 = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt1, dt(2026, 12, 16, 12, 30))
        await rt1.scheduler.tick(dt(2026, 12, 16, 22, 45))
    finally:
        rt1.close()
    rt2 = make_runtime(tmp_path, parts=1)
    try:
        await rt2.scheduler.tick(dt(2026, 12, 16, 23, 50, 30))
        assert len(rt2.recorder.messages) == 2
    finally:
        rt2.close()


@pytest.mark.asyncio
async def test_single_story_focuses_on_at_most_one_wish_for_prominence(tmp_path):
    rt = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.handle_wish(
            GROUP_ID, "80001", "小满", "黑长直", now=dt(2026, 12, 16, 12, 31)
        )
        await rt.scheduler.handle_wish(
            GROUP_ID, "80002", "阿树", "旧楼梯的晚风", now=dt(2026, 12, 16, 12, 32)
        )
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        active = rt.storage.get_active_series(GROUP_ID)
        assert active["total_parts"] == 1
        assert len(active["contributors"]) == 1
        assert active["contributors"][0]["content"] == "黑长直"
        prompt = rt.llm.calls[0][2]
        assert "黑长直" in prompt
        assert "旧楼梯的晚风" not in prompt  # 未取出的灵感不进入本次 prompt，避免注意力被稀释
        wishes = {w["content"]: w["status"] for w in rt.storage.list_wishes(GROUP_ID)}
        assert wishes == {"黑长直": WISH_ASSIGNED, "旧楼梯的晚风": WISH_PENDING}
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_forward_failure_degrades_to_plain_and_still_finalizes(tmp_path):
    rt = make_runtime(tmp_path, parts=1, fail_forward=True)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))

        assert [m[1]["kind"] for m in rt.recorder.messages] == ["intro", "plain"]
        plain_text = rt.recorder.messages[1][1]["text"]
        blocks = plain_text.split("\n\n")
        assert blocks[0] == "《今晚的灯》"
        assert 2 <= len(blocks[1:-1]) <= 4
        assert blocks[-1].startswith("晚安")
        assert rt.storage.get_active_series(GROUP_ID) is None
        assert rt.storage.get_history(GROUP_ID, 5)[0]["title"] == "今晚的灯"
        assert rt.storage.get_plan(GROUP_ID, "2026-12-16")["status"] == PLAN_SENT
        logs = rt.storage.list_send_logs(GROUP_ID, "2026-12-16")
        assert [row["status"] for row in logs] == ["error", "degraded"]
        assert logs[0]["delivery_mode"] == "forward"
        assert "simulated forward failure" in logs[0]["error"]
        assert logs[1]["delivery_mode"] == "plain_fallback"
        assert "simulated forward failure" in logs[1]["error"]
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_allow_at_disabled_mentions_contributor_by_nickname_only(tmp_path):
    rt = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.handle_wish(
            GROUP_ID, "70001", "小满", "失眠的猫", now=dt(2026, 12, 16, 12, 31)
        )
        rt.scheduler.set_allow_at(GROUP_ID, False, now=dt(2026, 12, 16, 12, 32))
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        intro, _forward = _intro_and_forward(rt.recorder, 0)
        assert not any(s["type"] == "at" for s in intro["segments"])
        text = "".join(s.get("text", "") for s in intro["segments"] if s["type"] == "text")
        assert text == "🌙 《今晚的灯》\n灵感来自 小满「失眠的猫」"
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_pregen_failure_keeps_wish_pending_then_fallback_generates_on_delivery(tmp_path):
    rt = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.handle_wish(
            GROUP_ID, "40001", "小满", "会打瞌睡的邮差", now=dt(2026, 12, 16, 12, 31)
        )
        good_responder = rt.responder
        bad_results = [RuntimeError("network down"), "not json"]
        state = {"fail": True}

        def responder(n, system_prompt, user_prompt):
            if state["fail"]:
                idx = min(n - 1, len(bad_results) - 1)
                return bad_results[idx]
            return good_responder(n, system_prompt, user_prompt)

        # FakeLLM 持有的是 AutoStoryResponder；替换为可切换的响应器
        rt.llm.responder = responder

        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        assert len(rt.llm.calls) == 3  # 首次 + 2 次重试
        assert rt.storage.get_active_series(GROUP_ID) is None
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["pregen_status"] == "failed"
        assert "network down" in plan["pregen_error"] or "JSON" in plan["pregen_error"]
        assert rt.storage.pending_wishes(GROUP_ID)[0]["status"] == WISH_PENDING
        error_logs = [
            row
            for row in rt.storage.list_send_logs(GROUP_ID, "2026-12-16")
            if row["status"] == "error"
        ]
        assert len(error_logs) == 1
        assert rt.recorder.messages == []

        # 投递时网络恢复：允许现场兜底补生成一次
        state["fail"] = False
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        assert len(rt.llm.calls) == 4
        assert len(rt.recorder.messages) == 2
        active = rt.storage.get_active_series(GROUP_ID)
        assert active is None  # 单篇发完即归档
        assert rt.storage.get_history(GROUP_ID, 5)[0]["total_parts"] == 1
        wish = rt.storage.list_wishes(GROUP_ID)[0]
        assert wish["status"] == WISH_CONSUMED
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_preview_does_not_advance_and_formal_send_is_idempotent(tmp_path):
    rt = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        active_before = rt.storage.get_active_series(GROUP_ID)
        assert active_before["current_part"] == 0
        llm_calls_before = len(rt.llm.calls)

        preview = await rt.scheduler.preview(
            GROUP_ID, UMO, now=dt(2026, 12, 16, 22, 50)
        )
        assert preview["ok"] and preview["preview"] is True
        assert len(rt.llm.calls) == llm_calls_before
        assert len(rt.recorder.messages) == 2
        intro = rt.recorder.messages[0][1]
        active_title = rt.storage.get_active_series(GROUP_ID)["title"]
        assert intro["segments"] == [{"type": "text", "text": f"【测试预览】🌙 《{active_title}》"}]
        assert not any(s["type"] == "at" for s in intro["segments"])
        assert rt.storage.get_active_series(GROUP_ID)["current_part"] == 0
        assert rt.storage.get_plan(GROUP_ID, "2026-12-16")["status"] == "scheduled"
        assert rt.storage.list_send_logs(GROUP_ID, "2026-12-16") == []

        # 正式立即发出：推进进度并写幂等日志
        formal = await rt.scheduler.formal_deliver_now(
            GROUP_ID, now=dt(2026, 12, 16, 22, 55)
        )
        assert formal["ok"] is True and formal["completed"] is True
        assert len(rt.recorder.messages) == 4
        assert rt.storage.get_active_series(GROUP_ID) is None
        assert rt.storage.get_plan(GROUP_ID, "2026-12-16")["status"] == PLAN_SENT
        logs = rt.storage.list_send_logs(GROUP_ID, "2026-12-16")
        assert [row["status"] for row in logs] == ["sent"]

        # 再次正式发送：幂等拒绝，不再调用 LLM/发送
        again = await rt.scheduler.formal_deliver_now(
            GROUP_ID, now=dt(2026, 12, 16, 23, 30)
        )
        assert again["ok"] is False and again["reason"] == "already_sent"
        assert len(rt.recorder.messages) == 4
        assert len(rt.llm.calls) == llm_calls_before

        # 调度器稍后到点也不会重发
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        assert len(rt.recorder.messages) == 4
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_preview_without_pregen_generates_temp_story_without_side_effects(tmp_path):
    calls = {"n": 0}

    def responder(n, system_prompt, user_prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("pregen down")
        return AutoStoryResponder()(n, system_prompt, user_prompt)

    rt = make_runtime(tmp_path, parts=1, responder=responder)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 21, 0))
        # 直接预览：没有预生成故事，临时生成一篇单篇，不落库不消费灵感
        await rt.scheduler.handle_wish(
            GROUP_ID, "50001", "小满", "旧楼梯的晚风", now=dt(2026, 12, 16, 21, 1)
        )
        result = await rt.scheduler.preview(GROUP_ID, UMO, now=dt(2026, 12, 16, 21, 5))
        assert result["ok"] is True
        assert result["total_parts"] == 1
        assert len(rt.recorder.messages) == 2
        assert rt.storage.get_active_series(GROUP_ID) is None
        assert rt.storage.list_send_logs(GROUP_ID, "2026-12-16") == []
        assert rt.storage.pending_wishes(GROUP_ID)[0]["status"] == WISH_PENDING
        assert rt.storage.get_plan(GROUP_ID, "2026-12-16")["pregen_status"] == "pending"
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_skip_next_part_advances_and_suppresses_today(tmp_path):
    rt = make_runtime(tmp_path, parts=3)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        active = rt.storage.get_active_series(GROUP_ID)
        assert active["current_part"] == 1
        title = active["title"]

        # 第 2 天白天跳过下一节：推进到 2/3，并把今日计划标为 skipped
        message = await rt.scheduler.skip_next_part(GROUP_ID, now=dt(2026, 12, 17, 12, 0))
        assert "已跳过" in message and "第 2/3 节" in message
        active = rt.storage.get_active_series(GROUP_ID)
        assert active["current_part"] == 2
        assert rt.storage.get_plan(GROUP_ID, "2026-12-17")["status"] == PLAN_SKIPPED

        await rt.scheduler.tick(dt(2026, 12, 17, 22, 45))
        await rt.scheduler.tick(dt(2026, 12, 17, 23, 0))
        assert len(rt.recorder.messages) == 2
        assert len(rt.llm.calls) == 1

        # 第 3 天照常发最后一节（库中已有，零 LLM）
        await rt.scheduler.tick(dt(2026, 12, 18, 22, 45))
        await rt.scheduler.tick(dt(2026, 12, 18, 23, 0))
        assert len(rt.llm.calls) == 1
        assert len(rt.recorder.messages) == 4
        assert f"《{title}》（3/3）" in rt.recorder.messages[-1][1]["nodes"][0]
        assert rt.storage.get_active_series(GROUP_ID) is None
        assert rt.storage.get_history(GROUP_ID, 5)[0]["title"] == title
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_reset_series_releases_wishes_and_allows_regeneration(tmp_path):
    rt = make_runtime(tmp_path, parts=3)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        await rt.scheduler.handle_wish(
            GROUP_ID, "60001", "小满", "会打瞌睡的邮差", now=dt(2026, 12, 16, 12, 31)
        )
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 45))
        active = rt.storage.get_active_series(GROUP_ID)
        assert active["total_parts"] == 3
        assigned_ids = [c["wish_id"] for c in active["contributors"]]
        assert assigned_ids
        assert all(
            w["status"] == WISH_ASSIGNED
            for w in rt.storage.list_wishes(GROUP_ID)
            if w["id"] in assigned_ids
        )
        old_title = active["title"]

        message = await rt.scheduler.reset_active_series(GROUP_ID, now=dt(2026, 12, 16, 22, 50))
        assert "已重置" in message and old_title in message
        assert rt.storage.get_active_series(GROUP_ID) is None
        for wid in assigned_ids:
            wish = [w for w in rt.storage.list_wishes(GROUP_ID) if w["id"] == wid][0]
            assert wish["status"] == WISH_PENDING
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["pregen_status"] == "pending"
        assert plan["pregen_story_id"] is None

        # 继续 tick 可以重新准备并发出新故事
        await rt.scheduler.tick(dt(2026, 12, 16, 22, 51))
        assert len(rt.llm.calls) == 2
        new_active = rt.storage.get_active_series(GROUP_ID)
        assert new_active is not None and new_active["story_id"] != active["story_id"]
        await rt.scheduler.tick(dt(2026, 12, 16, 23, 0))
        assert len(rt.recorder.messages) == 2
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_time_commands_update_plan_and_validate_order(tmp_path):
    rt = make_runtime(tmp_path, parts=1)
    try:
        enable_and_plan(rt, dt(2026, 12, 16, 12, 30))
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["target_at"] == dt(2026, 12, 16, 23, 0).isoformat()

        bad = rt.scheduler.update_time_setting(
            GROUP_ID, "send_time", "23:55", now=dt(2026, 12, 16, 13, 0)
        )
        assert "不能晚于最晚截止时间" in bad
        bad2 = rt.scheduler.update_time_setting(
            GROUP_ID, "latest_time", "22:30", now=dt(2026, 12, 16, 13, 0)
        )
        assert "不能早于发送时间" in bad2
        assert "格式" in rt.scheduler.update_time_setting(
            GROUP_ID, "send_time", "25:99", now=dt(2026, 12, 16, 13, 0)
        )

        ok = rt.scheduler.update_time_setting(
            GROUP_ID, "send_time", "22:30", now=dt(2026, 12, 16, 13, 0)
        )
        assert "22:30" in ok
        plan = rt.storage.get_plan(GROUP_ID, "2026-12-16")
        assert plan["target_at"] == dt(2026, 12, 16, 22, 30).isoformat()
        ok2 = rt.scheduler.update_time_setting(
            GROUP_ID, "latest_time", "23:30", now=dt(2026, 12, 16, 13, 1)
        )
        assert "23:30" in ok2
        group = rt.storage.get_group(GROUP_ID)
        assert group["send_time"] == "22:30" and group["latest_send_time"] == "23:30"

        rt.scheduler.set_allow_at(GROUP_ID, False, now=dt(2026, 12, 16, 13, 2))
        assert int(rt.storage.get_group(GROUP_ID)["allow_at_contributor"]) == 0
        status = rt.scheduler.format_status(
            GROUP_ID, now=dt(2026, 12, 16, 13, 3), provider_label="测试模型"
        )
        assert "22:30" in status and "23:30" in status
        assert "测试模型" in status
        assert "致谢 @：关闭" in status
    finally:
        rt.close()


def test_storage_migrates_legacy_db_missing_motifs_column(tmp_path):
    import sqlite3
    from astrbot_bedstory_plugin.storage import Storage

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE active_series (
            story_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, title TEXT NOT NULL,
            genre TEXT NOT NULL, protagonist TEXT NOT NULL, summary TEXT NOT NULL,
            total_parts INTEGER NOT NULL, current_part INTEGER NOT NULL DEFAULT 0,
            intro_hook TEXT NOT NULL DEFAULT '', parts_json TEXT NOT NULL,
            contributors_json TEXT NOT NULL DEFAULT '[]', used_wish_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, completed_at TEXT
        );
        CREATE TABLE story_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, story_id TEXT NOT NULL,
            title TEXT NOT NULL, genre TEXT NOT NULL, protagonist TEXT NOT NULL,
            summary TEXT NOT NULL, total_parts INTEGER NOT NULL, completed_at TEXT NOT NULL,
            UNIQUE(group_id, story_id)
        );
        INSERT INTO story_history (group_id, story_id, title, genre, protagonist, summary, total_parts, completed_at)
        VALUES ('g1', 's0', '老故事', '治愈微童话', '猫', '旧梗概', 1, '2026-12-10T23:00:00+08:00');
        """
    )
    conn.commit()
    conn.close()

    storage = Storage(db_path)
    try:
        rows = storage.get_history("g1", 5)
        assert len(rows) == 1
        assert rows[0]["title"] == "老故事"
        assert rows[0]["motifs"] == []
    finally:
        storage.close()


@pytest.mark.asyncio
async def test_long_term_motifs_and_periodic_style_memo_refresh_flow(tmp_path):
    import json
    from helpers import build_story_dict
    from astrbot_bedstory_plugin.storage import iso_dt

    memo_calls: list[str] = []
    story_prompts: list[str] = []

    def responder(n: int, system_prompt: str, user_prompt: str) -> str:
        if "<recent_stories>" in user_prompt:
            memo_calls.append(user_prompt)
            return "1. 最近多篇都是深夜小店偶遇，接下来多写白天出行或熟人互损。"
        story_prompts.append(user_prompt)
        return json.dumps(
            build_story_dict(total_parts=1, title=f"新篇{n}", motifs=["早班车", "橘子"]),
            ensure_ascii=False,
        )

    rt = make_runtime(
        tmp_path,
        parts=1,
        config_overrides={"long_term_lookback_days": 90, "long_term_memo_interval": 3},
        responder=responder,
    )
    try:
        enable_and_plan(rt, dt(2026, 12, 20, 12, 0))
        now = dt(2026, 12, 20, 22, 45)
        # 写入 3 条 20–40 天前的历史（已滑出 14 天短期窗口，但仍在 90 天长期窗口内）
        # 以及 1 条 120 天前的超期历史（不应计入长期高频）
        rows = [
            ("h1", "旧店一", ["雨夜", "雨夜", "便利店"], now - timedelta(days=40)),
            ("h2", "旧店二", ["雨夜", "猫"], now - timedelta(days=30)),
            ("h3", "旧店三", ["雨夜", "便利店"], now - timedelta(days=20)),
            ("h0", "极旧", ["超期词", "超期词"], now - timedelta(days=120)),
        ]
        with rt.storage._tx() as cur:
            for sid, title, motifs, ts in rows:
                cur.execute(
                    """INSERT INTO story_history
                    (group_id, story_id, title, genre, protagonist, summary, motifs_json, total_parts, completed_at)
                    VALUES (?, ?, ?, '治愈微童话', '老板', '深夜小店里来了一位沉默客人', ?, 1, ?)""",
                    (GROUP_ID, sid, title, json.dumps(motifs, ensure_ascii=False), iso_dt(ts)),
                )

        # 验证长期高频统计：雨夜=3（单篇重复只计1次）、便利店=2；猫=1不入选；超期词滑出90天不入选
        lt = rt.storage.get_long_term_motifs(
            GROUP_ID, iso_dt(now - timedelta(days=90)), min_count=2, limit=8
        )
        assert lt == [("雨夜", 3), ("便利店", 2)]

        # preview 读取长期高频但不触发 DB 写入式 memo 刷新
        await rt.scheduler.preview(GROUP_ID, UMO, now=dt(2026, 12, 20, 20, 0))
        assert memo_calls == []
        assert "雨夜（3次）、便利店（2次）" in story_prompts[0]
        assert "<style_memo>" not in story_prompts[0]

        # 正式预生成：达到 interval=3，自动刷新 style_memo 并同时把元素+结构长期避雷喂给主生成
        await rt.scheduler.tick(now)
        assert len(memo_calls) == 1
        assert len(story_prompts) == 2
        assert "雨夜（3次）、便利店（2次）" in story_prompts[1]
        assert "<style_memo>" in story_prompts[1]
        assert "深夜小店偶遇" in story_prompts[1]
        saved = rt.storage.get_style_memo(GROUP_ID)
        assert saved["memo"].startswith("1. 最近多篇")
        assert saved["last_history_id"] > 0

        # 投递完成仅新增 1 篇（< interval=3），次日预生成直接复用缓存 memo，不再重复调用自检
        await rt.scheduler.tick(dt(2026, 12, 20, 23, 0))
        await rt.scheduler.tick(dt(2026, 12, 21, 22, 45))
        assert len(memo_calls) == 1
        assert "<previous_memo>" not in memo_calls[0]
        assert "<style_memo>" in story_prompts[2]
        assert "深夜小店偶遇" in story_prompts[2]

        # 再累计完结 2 篇（总共新增 3 篇达到 interval），下次刷新会把上一版 memo 传入做增量演化
        await rt.scheduler.tick(dt(2026, 12, 21, 23, 0))
        await rt.scheduler.tick(dt(2026, 12, 22, 22, 45))
        await rt.scheduler.tick(dt(2026, 12, 22, 23, 0))
        await rt.scheduler.tick(dt(2026, 12, 23, 22, 45))
        assert len(memo_calls) == 2
        assert "<previous_memo>" in memo_calls[1]
        assert "深夜小店偶遇" in memo_calls[1]
    finally:
        rt.close()

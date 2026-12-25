"""调度与核心状态机：时区兜底、每日抖动、预生成、活跃顺延、截止线、幂等与清理。"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from .config import PluginConfig, hhmm_to_minutes, normalize_hhmm
from .generator import generate_style_memo
from .renderer import StoryRenderer, make_story_view
from .storage import (
    PLAN_SCHEDULED,
    PLAN_SENT,
    PLAN_SKIPPED,
    Storage,
    iso_dt,
    truncate_error,
)

LOGGER = logging.getLogger(__name__)
SHANGHAI_OFFSET = timedelta(hours=8)


def get_timezone(name: str = "Asia/Shanghai"):
    """显式 Asia/Shanghai；缺少 tzdata 时兜底固定 UTC+8，绝不依赖容器默认 UTC。"""
    candidate = (name or "Asia/Shanghai").strip()
    try:
        return ZoneInfo(candidate)
    except Exception:
        pass
    try:
        return ZoneInfo("Asia/Shanghai")
    except Exception:
        return timezone(SHANGHAI_OFFSET)


def _format_minutes_of_day(hhmm: str) -> str:
    return normalize_hhmm(hhmm, "23:00") or "23:00"


class ActivityWindow:
    """每群消息时间戳滑窗：只保存时间戳，不保存任何聊天原文。"""

    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = {}

    @staticmethod
    def _prune_deque(dq: deque[float], cutoff: float) -> None:
        while dq and dq[0] < cutoff:
            dq.popleft()

    def record(self, group_id: str, ts: float, window_seconds: int = 180) -> None:
        gid = str(group_id)
        cutoff = float(ts) - max(1, int(window_seconds))
        # 每次写入顺手淘汰所有群的过期时间戳，并删掉已清空的群键
        for existing in list(self._events.keys()):
            dq = self._events[existing]
            self._prune_deque(dq, cutoff)
            if not dq:
                del self._events[existing]
        dq = self._events.setdefault(gid, deque())
        dq.append(float(ts))

    def count(self, group_id: str, now_ts: float, window_seconds: int = 180) -> int:
        gid = str(group_id)
        dq = self._events.get(gid)
        if not dq:
            return 0
        cutoff = float(now_ts) - max(1, int(window_seconds))
        self._prune_deque(dq, cutoff)
        if not dq:
            self._events.pop(gid, None)
            return 0
        return len(dq)

    def prune(self, now_ts: float, max_age_seconds: int = 180) -> None:
        cutoff = float(now_ts) - max(1, int(max_age_seconds))
        for gid in list(self._events.keys()):
            dq = self._events[gid]
            self._prune_deque(dq, cutoff)
            if not dq:
                del self._events[gid]

    def tracked_groups(self) -> list[str]:
        return list(self._events.keys())


ModelCaller = Callable[[str, str, str], Awaitable[str]]
PersonaProvider = Callable[[str], Awaitable[str | None]]
BotIdentityProvider = Callable[[str, str], Awaitable[tuple[str, str]]]
SendChain = Callable[[str, Any], Awaitable[Any]]
SearchTool = Callable[[str, int], Awaitable[str | None]]
SearchToolProvider = Callable[[], SearchTool | None]


class BedtimeScheduler:
    def __init__(
        self,
        *,
        config: PluginConfig,
        storage: Storage,
        sampler: Any,
        generator: Any,
        renderer: StoryRenderer,
        call_model: ModelCaller,
        send_chain: SendChain,
        activity: ActivityWindow | None = None,
        persona_provider: PersonaProvider | None = None,
        bot_identity_provider: BotIdentityProvider | None = None,
        search_tool_provider: SearchToolProvider | None = None,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self.sampler = sampler
        self.generator = generator
        self.renderer = renderer
        self.call_model = call_model
        self.send_chain = send_chain
        self.activity = activity or ActivityWindow()
        self.persona_provider = persona_provider
        self.bot_identity_provider = bot_identity_provider
        self.search_tool_provider = search_tool_provider
        self.tz = get_timezone(config.timezone)
        self._clock = clock or (lambda: datetime.now(self.tz))
        self.rng = rng or random.Random()
        self.logger = logger or LOGGER
        self._tick_lock = asyncio.Lock()
        self._group_locks: dict[str, asyncio.Lock] = {}
        self._manual_last_at: dict[str, datetime] = {}
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None

    # ------------------------------------------------------------------
    # 时间与基础工具
    # ------------------------------------------------------------------
    def _localize(self, now: datetime | None) -> datetime:
        if now is None:
            now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=self.tz)
        return now.astimezone(self.tz)

    def now(self) -> datetime:
        return self._localize(self._clock())

    def now_iso(self, now: datetime | None = None) -> str:
        return iso_dt(self._localize(now))

    def _at_time(self, now_local: datetime, hhmm: str) -> datetime:
        normalized = _format_minutes_of_day(hhmm)
        hour, minute = (int(part) for part in normalized.split(":", 1))
        return now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)

    @staticmethod
    def _cutoff_end(latest_at: datetime) -> datetime:
        # 23:50 整分钟仍算作 <= 23:50，23:51 起跳过当天
        return latest_at + timedelta(seconds=59, microseconds=999999)

    @staticmethod
    def _parse_iso(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        return parsed

    def _lock_for(self, group_id: str) -> asyncio.Lock:
        return self._group_locks.setdefault(str(group_id), asyncio.Lock())

    def _defaults(self) -> dict[str, Any]:
        return self.config.group_defaults()

    # ------------------------------------------------------------------
    # 群配置、计划与活跃度
    # ------------------------------------------------------------------
    def record_group_activity(self, group_id: str, now: datetime | None = None) -> None:
        n = self._localize(now)
        self.activity.record(str(group_id), n.timestamp(), self.config.active_window_seconds)

    def activity_count(self, group_id: str, now: datetime | None = None) -> int:
        n = self._localize(now)
        return self.activity.count(str(group_id), n.timestamp(), self.config.active_window_seconds)

    def touch_group(self, group_id: str, umo: str, now: datetime | None = None) -> dict[str, Any]:
        n = self._localize(now)
        return self.storage.ensure_group(str(group_id), str(umo or ""), self._defaults(), iso_dt(n))

    def get_or_create_plan(self, group_cfg: dict[str, Any], now_local: datetime | None = None) -> dict[str, Any]:
        n = self._localize(now_local)
        group_id = str(group_cfg["group_id"])
        story_date = n.date().isoformat()
        existing = self.storage.get_plan(group_id, story_date)
        if existing is not None:
            return existing

        send_time = normalize_hhmm(group_cfg.get("send_time"), self.config.default_send_time) or "23:00"
        latest_time = normalize_hhmm(group_cfg.get("latest_send_time"), self.config.latest_send_time) or "23:50"
        jitter = self.rng.randint(self.config.schedule_jitter_min, self.config.schedule_jitter_max)
        base_target = self._at_time(n, send_time) + timedelta(minutes=jitter)
        latest_at = self._at_time(n, latest_time)
        target_at = min(base_target, latest_at)
        stamp = iso_dt(n)
        plan = {
            "group_id": group_id,
            "story_date": story_date,
            "base_target_at": iso_dt(base_target),
            "target_at": iso_dt(target_at),
            "jitter_minutes": jitter,
            "pregen_status": "pending",
            "created_at": stamp,
            "updated_at": stamp,
        }
        return self.storage.create_plan_if_missing(plan)

    def _recompute_plan_time(self, group_id: str, now_local: datetime) -> None:
        group = self.storage.get_group(group_id)
        if group is None:
            return
        story_date = now_local.date().isoformat()
        plan = self.storage.get_plan(group_id, story_date)
        if plan is None or plan["status"] != PLAN_SCHEDULED:
            return
        if self.storage.has_sent_on_date(group_id, story_date):
            return
        jitter = int(plan.get("jitter_minutes") or 0)
        send_time = normalize_hhmm(group.get("send_time"), self.config.default_send_time) or "23:00"
        latest_time = normalize_hhmm(group.get("latest_send_time"), self.config.latest_send_time) or "23:50"
        base_target = self._at_time(now_local, send_time) + timedelta(minutes=jitter)
        target_at = min(base_target, self._at_time(now_local, latest_time))
        self.storage.update_plan(
            group_id,
            story_date,
            iso_dt(now_local),
            base_target_at=iso_dt(base_target),
            target_at=iso_dt(target_at),
        )

    def enable_group(self, group_id: str, umo: str, now: datetime | None = None) -> dict[str, Any]:
        n = self._localize(now)
        stamp = iso_dt(n)
        group_id = str(group_id)
        self.storage.ensure_group(group_id, umo, self._defaults(), stamp)
        self.storage.set_group_enabled(group_id, True, umo, stamp)
        group = self.storage.get_group(group_id) or {}
        plan = self.get_or_create_plan(group, n) if group else None
        return {"group": group, "plan": plan}

    def disable_group(self, group_id: str, umo: str = "", now: datetime | None = None) -> dict[str, Any]:
        n = self._localize(now)
        stamp = iso_dt(n)
        group_id = str(group_id)
        self.storage.ensure_group(group_id, umo, self._defaults(), stamp)
        self.storage.set_group_enabled(group_id, False, umo, stamp)
        return self.storage.get_group(group_id) or {}

    # ------------------------------------------------------------------
    # 调度循环与单群 tick
    # ------------------------------------------------------------------
    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_forever(), name="bedtime_story_scheduler")

    async def stop(self) -> None:
        event = self._stop_event
        if event is not None:
            event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=8.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        except Exception:
            pass

    async def _run_forever(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("睡前故事调度 tick 异常")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=max(1.0, float(self.config.poll_interval_seconds)),
                )
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

    async def tick(self, now: datetime | None = None) -> None:
        """测试与后台循环共用的入口；传入 now 可注入时间。"""
        now_local = self._localize(now)
        async with self._tick_lock:
            self.activity.prune(now_local.timestamp(), self.config.active_window_seconds)
            groups = self.storage.list_enabled_groups()
            for group_cfg in groups:
                try:
                    await self._tick_group(group_cfg, now_local)
                except Exception:
                    self.logger.exception(
                        "群 %s 的睡前故事调度失败", group_cfg.get("group_id")
                    )
            try:
                await self._maybe_cleanup(now_local)
            except Exception:
                self.logger.exception("睡前故事过期数据清理检查失败")

    async def _tick_group(self, group_cfg: dict[str, Any], now_local: datetime) -> None:
        group_id = str(group_cfg["group_id"])
        if not int(group_cfg.get("enabled") or 0):
            return
        if not str(group_cfg.get("unified_msg_origin") or "").strip():
            self.logger.warning("群 %s 已开启但缺少 unified_msg_origin，跳过", group_id)
            return
        async with self._lock_for(group_id):
            await self._tick_group_locked(group_cfg, now_local)

    def _plan_local(self, group_id: str, now_local: datetime) -> dict[str, Any]:
        group = self.storage.get_group(group_id) or {}
        return self.get_or_create_plan(group, now_local)

    async def _tick_group_locked(self, group_cfg: dict[str, Any], now_local: datetime) -> None:
        group_id = str(group_cfg["group_id"])
        story_date = now_local.date().isoformat()
        stamp = iso_dt(now_local)
        plan = self.get_or_create_plan(group_cfg, now_local)

        if plan["status"] in (PLAN_SENT, PLAN_SKIPPED):
            return
        if self.storage.has_sent_on_date(group_id, story_date):
            self.storage.update_plan(group_id, story_date, stamp, status=PLAN_SENT)
            return

        latest_time = normalize_hhmm(group_cfg.get("latest_send_time"), self.config.latest_send_time) or "23:50"
        latest_at = self._at_time(now_local, latest_time)
        cutoff_end = self._cutoff_end(latest_at)
        target_at = self._parse_iso(plan.get("target_at")) or now_local

        # 重启/停机后已过最晚截止：跳过当天，禁止半夜或白天突然道晚安
        if now_local > cutoff_end:
            self.storage.update_plan(group_id, story_date, stamp, status=PLAN_SKIPPED)
            self.logger.info(
                "群 %s 今日已超过最晚时间 %s，跳过当天推送", group_id, latest_time
            )
            return

        # 预生成阶段（计划时间前 15 分钟）
        if now_local < target_at:
            lead = timedelta(minutes=max(0, int(self.config.pregenerate_advance_minutes)))
            if now_local >= target_at - lead:
                if plan.get("pregen_status") == "ready" and plan.get("pregen_story_id"):
                    active = self.storage.get_active_series(group_id)
                    if active and active["story_id"] == plan.get("pregen_story_id"):
                        return
                    self.storage.update_plan(
                        group_id,
                        story_date,
                        stamp,
                        pregen_status="pending",
                        pregen_story_id=None,
                        pregen_error="",
                    )
                    plan = self.storage.get_plan(group_id, story_date) or plan
                await self._ensure_prepared(group_cfg, plan, now_local)
            return

        # 到达计划时间：先判断活跃度顺延（不得越过最晚时间）
        if self._maybe_defer(group_cfg, plan, now_local, latest_at, story_date):
            return

        series = await self._ensure_prepared(group_cfg, plan, now_local)
        if series is None:
            return
        await self._deliver_with_error_capture(group_cfg, plan, series, now_local)

    def _maybe_defer(
        self,
        group_cfg: dict[str, Any],
        plan: dict[str, Any],
        now_local: datetime,
        latest_at: datetime,
        story_date: str,
    ) -> bool:
        if not self.config.defer_enabled or not int(group_cfg.get("defer_enabled", 1) or 0):
            return False
        threshold = max(1, int(group_cfg.get("active_msg_threshold") or self.config.active_msg_threshold))
        active_count = self.activity_count(str(group_cfg["group_id"]), now_local)
        if active_count < threshold:
            return False
        if now_local >= latest_at:
            # 已抵达/越过最晚截止时间：不再顺延，直接发出
            self.logger.info(
                "群 %s 已到达最晚时间，放弃顺延并直接发送", group_cfg["group_id"]
            )
            return False

        delay_minutes = self.rng.randint(self.config.defer_min_minutes, self.config.defer_max_minutes)
        proposed = now_local + timedelta(minutes=delay_minutes)
        if proposed > latest_at:
            self.logger.info(
                "群 %s 活跃度 %s 条达到阈值，但顺延至 %s 会越过最晚截止时间，改为直接发送",
                group_cfg["group_id"],
                active_count,
                proposed.strftime("%H:%M"),
            )
            return False

        defer_count = int(plan.get("defer_count") or 0) + 1
        self.storage.update_plan(
            str(group_cfg["group_id"]),
            story_date,
            iso_dt(now_local),
            target_at=iso_dt(proposed),
            defer_count=defer_count,
            updated_at=iso_dt(now_local),
        )
        plan["target_at"] = iso_dt(proposed)
        plan["defer_count"] = defer_count
        self.logger.info(
            "群 %s 最近窗口内消息 %s 条 >= %s，顺延 %s 分钟至 %s（第 %s 次）",
            group_cfg["group_id"],
            active_count,
            threshold,
            delay_minutes,
            proposed.strftime("%H:%M"),
            defer_count,
        )
        return True

    # ------------------------------------------------------------------
    # 预生成 / 现场兜底
    # ------------------------------------------------------------------
    def _backoff_active(self, plan: dict[str, Any], now_local: datetime) -> bool:
        if plan.get("pregen_status") != "failed":
            return False
        backoff = int(self.config.generation_retry_backoff_seconds)
        if backoff <= 0:
            return False
        last = self._parse_iso(plan.get("last_attempt_at"))
        if last is None:
            return False
        if last.tzinfo is None:
            last = last.replace(tzinfo=self.tz)
        return (now_local - last.astimezone(self.tz)).total_seconds() < backoff

    def _mark_plan_ready(self, plan: dict[str, Any], series: dict[str, Any], now_local: datetime) -> None:
        group_id = str(series["group_id"])
        story_date = str(plan["story_date"])
        stamp = iso_dt(now_local)
        if (
            plan.get("pregen_status") != "ready"
            or plan.get("pregen_story_id") != series["story_id"]
            or plan.get("pregen_error")
        ):
            pregen_at = plan.get("pregen_at") or stamp
            self.storage.update_plan(
                group_id,
                story_date,
                stamp,
                pregen_status="ready",
                pregen_story_id=series["story_id"],
                pregen_error="",
                pregen_at=pregen_at,
            )
            plan["pregen_status"] = "ready"
            plan["pregen_story_id"] = series["story_id"]
            plan["pregen_error"] = ""
            plan["pregen_at"] = pregen_at

    async def _ensure_prepared(
        self,
        group_cfg: dict[str, Any],
        plan: dict[str, Any],
        now_local: datetime,
    ) -> dict[str, Any] | None:
        """有未发完故事时只读库/标就绪（零 LLM 调用）；否则抽签生成并落盘。"""
        group_id = str(group_cfg["group_id"])
        story_date = str(plan["story_date"])
        stamp = iso_dt(now_local)

        active = self.storage.get_active_series(group_id)
        if active is not None:
            self._mark_plan_ready(plan, active, now_local)
            return active

        if plan.get("pregen_status") == "ready":
            self.storage.update_plan(
                group_id,
                story_date,
                stamp,
                pregen_status="pending",
                pregen_story_id=None,
                pregen_error="",
            )
            plan["pregen_status"] = "pending"
            plan["pregen_story_id"] = None

        if self._backoff_active(plan, now_local):
            return None

        # 记录本次尝试时间，失败后用于退避
        self.storage.update_plan(group_id, story_date, stamp, last_attempt_at=stamp)
        plan["last_attempt_at"] = stamp
        try:
            series = await self._generate_and_persist(group_cfg, plan, now_local)
            plan["pregen_status"] = "ready"
            plan["pregen_story_id"] = series["story_id"]
            plan["pregen_error"] = ""
            plan["pregen_at"] = stamp
            return series
        except Exception as exc:
            error_text = truncate_error(f"{type(exc).__name__}: {exc}", self.config.error_field_max_chars)
            self.storage.update_plan(
                group_id,
                story_date,
                stamp,
                pregen_status="failed",
                pregen_story_id=None,
                pregen_error=error_text,
                pregen_at=stamp,
                last_attempt_at=stamp,
            )
            plan["pregen_status"] = "failed"
            plan["pregen_story_id"] = None
            plan["pregen_error"] = error_text
            plan["last_attempt_at"] = stamp
            try:
                self.storage.record_error_log(
                    group_id=group_id,
                    story_date=story_date,
                    part_index=1,
                    story_id=None,
                    error=error_text,
                    now_iso=stamp,
                    delivery_mode="generate",
                    max_chars=self.config.error_field_max_chars,
                )
            except Exception:
                self.logger.exception("记录生成失败日志时出错")
            self.logger.error("群 %s 睡前故事生成失败：%s", group_id, error_text)
            return None

    def _choose_wishes(
        self,
        pending: list[dict[str, Any]],
        *,
        max_count: int | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(0, min(2, int(self.config.wish_per_story_max)))
        if max_count is not None:
            limit = min(limit, max(0, int(max_count)))
        if not pending or limit <= 0:
            return []
        chosen = [pending[0]]
        if limit >= 2 and len(pending) >= 2:
            if len(pending) >= 4 or self.rng.random() < 0.65:
                chosen.append(pending[1])
        return chosen

    async def _generate_story(
        self,
        *,
        group_id: str,
        umo: str,
        now_local: datetime,
        offered_wishes: list[dict[str, Any]] | None,
        pending_wishes_count: int,
        pending_wish_rows: list[dict[str, Any]] | None = None,
        group_cfg: dict[str, Any] | None = None,
        force_total_parts: int | None = None,
        allow_memo_refresh: bool = False,
    ):
        fresh_group = self.storage.get_group(group_id) or group_cfg or {}
        recent_sparks = self.storage.get_recent_sparks(group_id)
        story_plan = self.sampler.make_plan(
            group_cfg=fresh_group,
            now_local=now_local,
            pending_wishes=pending_wishes_count,
            rng=self.rng,
            force_total_parts=force_total_parts,
            recent_sparks=recent_sparks,
        )
        if offered_wishes is None:
            # 单篇篇幅短，最多聚焦 1 条灵感；中篇可自然承载 2 条，避免灵感被稀释成背景板
            offered_wishes = self._choose_wishes(
                list(pending_wish_rows or []),
                max_count=1 if story_plan.total_parts == 1 else None,
            )
        cutoff = iso_dt(now_local - timedelta(days=max(1, int(self.config.history_lookback_days))))
        history = self.storage.get_history_for_avoid(
            group_id,
            cutoff,
            max(1, int(self.config.history_lookback_count)),
        )
        long_term_cutoff = iso_dt(
            now_local - timedelta(days=max(14, int(self.config.long_term_lookback_days)))
        )
        long_term_motifs = self.storage.get_long_term_motifs(
            group_id,
            long_term_cutoff,
            min_count=2,
            limit=8,
        )
        persona_prompt = ""
        if self.persona_provider is not None:
            try:
                persona_prompt = await self.persona_provider(umo) or ""
            except Exception:
                self.logger.exception("读取默认人格失败，使用内置虹夏兜底")
        story_date = now_local.date().isoformat()

        async def _call(system_prompt: str, user_prompt: str) -> str:
            return await self.call_model(umo, system_prompt, user_prompt)

        style_memo = ""
        memo_interval = max(0, int(self.config.long_term_memo_interval))
        if memo_interval > 0:
            memo_state = self.storage.get_style_memo(group_id)
            style_memo = memo_state["memo"]
            if allow_memo_refresh:
                new_completed = self.storage.count_history_after_id(
                    group_id, memo_state["last_history_id"]
                )
                if new_completed >= memo_interval:
                    memo_history = self.storage.get_history_for_avoid(
                        group_id, long_term_cutoff, limit=20
                    )
                    if memo_history:
                        refreshed = await generate_style_memo(
                            history=memo_history,
                            call_model=_call,
                            previous_memo=memo_state["memo"],
                            logger=self.logger,
                        )
                        if refreshed is not None:
                            latest_id = max(int(item["id"]) for item in memo_history)
                            self.storage.save_style_memo(
                                group_id, refreshed, latest_id, iso_dt(now_local)
                            )
                            style_memo = refreshed

        search_tool: SearchTool | None = None
        if offered_wishes and self.config.wish_search_enabled and self.search_tool_provider is not None:
            try:
                search_tool = self.search_tool_provider()
            except Exception:
                self.logger.debug("获取灵感检索工具失败，跳过背景检索", exc_info=True)
                search_tool = None

        result = await self.generator.generate(
            plan=story_plan,
            story_date=story_date,
            persona_prompt=persona_prompt,
            history=history,
            wishes=offered_wishes,
            call_model=_call,
            search_tool=search_tool,
            long_term_motifs=long_term_motifs,
            style_memo=style_memo,
        )
        return result, story_plan

    async def _generate_and_persist(
        self,
        group_cfg: dict[str, Any],
        plan: dict[str, Any],
        now_local: datetime,
    ) -> dict[str, Any]:
        group_id = str(group_cfg["group_id"])
        umo = str(group_cfg.get("unified_msg_origin") or "")
        pending = self.storage.pending_wishes(group_id)
        result, story_plan = await self._generate_story(
            group_id=group_id,
            umo=umo,
            now_local=now_local,
            offered_wishes=None,
            pending_wishes_count=len(pending),
            pending_wish_rows=pending,
            group_cfg=group_cfg,
            allow_memo_refresh=True,
        )
        stamp = iso_dt(now_local)
        used_wishes = result.story.get("used_wish_ids") or []
        series = self.storage.save_new_series(
            group_id=group_id,
            story=result.story,
            used_wish_ids=used_wishes,
            story_date=str(plan["story_date"]),
            now_iso=stamp,
        )
        # 仅在无灵感、实际使用了起跳词时记录冷却，不浪费/不干扰灵感故事
        if not used_wishes and getattr(story_plan, "spark", ""):
            self.storage.record_recent_spark(group_id, story_plan.spark)
        self.logger.info(
            "群 %s 预生成完成：《%s》%s 节（尝试 %s 次，使用灵感 %s 条）",
            group_id,
            series["title"],
            series["total_parts"],
            result.attempts,
            len(series.get("used_wish_ids") or []),
        )
        return series

    # ------------------------------------------------------------------
    # 投递
    # ------------------------------------------------------------------
    async def _resolve_identity(self, group_id: str, umo: str) -> tuple[str, str]:
        if self.bot_identity_provider is not None:
            try:
                nickname, uin = await self.bot_identity_provider(group_id, umo)
                return str(nickname or self.config.bot_nickname or "虹夏"), str(uin or "0")
            except Exception:
                self.logger.exception("获取 Bot 昵称失败，使用配置/默认昵称")
        return (self.config.bot_nickname.strip() or "虹夏"), "0"

    async def _deliver_with_error_capture(
        self,
        group_cfg: dict[str, Any],
        plan: dict[str, Any],
        series: dict[str, Any],
        now_local: datetime,
    ) -> dict[str, Any]:
        group_id = str(group_cfg["group_id"])
        story_date = str(plan["story_date"])
        next_part = int(series.get("current_part") or 0) + 1
        try:
            return await self._deliver_group_story(group_cfg, plan, series, now_local)
        except Exception as exc:
            error_text = truncate_error(f"{type(exc).__name__}: {exc}", self.config.error_field_max_chars)
            self.logger.exception("群 %s 故事投递失败", group_id)
            try:
                self.storage.record_error_log(
                    group_id=group_id,
                    story_date=story_date,
                    part_index=next_part,
                    story_id=str(series.get("story_id") or ""),
                    error=error_text,
                    now_iso=iso_dt(now_local),
                    delivery_mode="delivery",
                    max_chars=self.config.error_field_max_chars,
                )
            except Exception:
                self.logger.exception("记录投递失败日志时出错")
            return {"ok": False, "error": error_text}

    async def _deliver_group_story(
        self,
        group_cfg: dict[str, Any],
        plan: dict[str, Any],
        series: dict[str, Any],
        now_local: datetime,
    ) -> dict[str, Any]:
        group_id = str(group_cfg["group_id"])
        total_parts = int(series["total_parts"])
        part_index = int(series.get("current_part") or 0) + 1
        if part_index > total_parts:
            raise RuntimeError("故事已没有可投递的下一节")
        umo = str(group_cfg.get("unified_msg_origin") or "").strip()
        if not umo:
            raise RuntimeError("群配置缺少 unified_msg_origin")
        contributors = list(series.get("contributors") or []) if part_index == 1 else []
        allow_at = bool(int(group_cfg.get("allow_at_contributor", 1) or 0)) and part_index == 1
        view = make_story_view(series, part_index, contributors=contributors)
        nickname, uin = await self._resolve_identity(group_id, umo)
        delivery = await self.renderer.deliver(
            umo,
            view,
            nickname=nickname,
            uin=uin,
            send_chain=self.send_chain,
            allow_at=allow_at,
        )
        stamp = iso_dt(now_local)
        if delivery.degraded:
            self.logger.warning(
                "群 %s 《%s》第 %s/%s 节合并转发失败，已自动降级纯文本：%s",
                group_id,
                series["title"],
                part_index,
                total_parts,
                truncate_error(delivery.forward_error, 200),
            )
            self.storage.record_error_log(
                group_id=group_id,
                story_date=str(plan["story_date"]),
                part_index=part_index,
                story_id=str(series["story_id"]),
                error=delivery.forward_error,
                now_iso=stamp,
                delivery_mode="forward",
                max_chars=self.config.error_field_max_chars,
            )
        result = self.storage.finalize_delivery(
            group_id=group_id,
            story_date=str(plan["story_date"]),
            part_index=part_index,
            delivery_mode=delivery.mode,
            log_status="degraded" if delivery.degraded else "sent",
            error=truncate_error(delivery.forward_error, self.config.error_field_max_chars)
            if delivery.degraded
            else "",
            now_iso=stamp,
        )
        if result.get("already"):
            self.logger.info("群 %s 今日已有成功发送记录，幂等跳过", group_id)
            return {"ok": True, "already": True, "mode": delivery.mode}
        self.logger.info(
            "群 %s 已发送《%s》第 %s/%s 节（模式=%s，%s）",
            group_id,
            series["title"],
            part_index,
            total_parts,
            delivery.mode,
            "完结归档" if result.get("completed") else "连载继续",
        )
        return {
            "ok": True,
            "already": False,
            "completed": bool(result.get("completed")),
            "mode": delivery.mode,
            "part_index": part_index,
            "total_parts": total_parts,
            "title": series["title"],
        }

    # ------------------------------------------------------------------
    # 管理员测试：预览 / 正式立即发出
    # ------------------------------------------------------------------
    async def preview(
        self,
        group_id: str,
        target_umo: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """预览下一条要发的故事，不推进进度、不写库、不消费灵感、不 @ 群友。"""
        now_local = self._localize(now)
        group_id = str(group_id)
        async with self._lock_for(group_id):
            active = self.storage.get_active_series(group_id)
            if active is not None and int(active.get("current_part") or 0) < int(active.get("total_parts") or 1):
                series = active
                part_index = int(series.get("current_part") or 0) + 1
                contributors = (series.get("contributors") or []) if part_index == 1 else []
            else:
                group = self.storage.get_group(group_id) or {
                    "group_id": group_id,
                    "last_genre": "",
                    "mid_series_weight": self.config.mid_series_weight,
                    "last_story_was_series": 0,
                }
                pending_count = self.storage.count_pending_wishes(group_id)
                try:
                    result, _plan = await self._generate_story(
                        group_id=group_id,
                        umo=target_umo,
                        now_local=now_local,
                        offered_wishes=[],
                        pending_wishes_count=pending_count,
                        group_cfg=group,
                        force_total_parts=1,
                    )
                except Exception as exc:
                    return {
                        "ok": False,
                        "reason": "generation_failed",
                        "message": truncate_error(f"预览生成失败：{exc}", 300),
                    }
                series = result.story
                series.setdefault("parts", result.story["parts"])
                part_index = 1
                contributors = []
            view = make_story_view(
                series,
                part_index,
                contributors=contributors,
                preview=True,
            )
            nickname, uin = await self._resolve_identity(group_id, target_umo)
            delivery = await self.renderer.deliver(
                target_umo,
                view,
                nickname=nickname,
                uin=uin,
                send_chain=self.send_chain,
                allow_at=False,
            )
            return {
                "ok": True,
                "preview": True,
                "title": view.title,
                "part_index": view.part_index,
                "total_parts": view.total_parts,
                "mode": delivery.mode,
                "completed": False,
                "already": False,
            }

    async def formal_deliver_now(
        self,
        group_id: str,
        *,
        now: datetime | None = None,
        umo_override: str = "",
    ) -> dict[str, Any]:
        """按正式流程立即发出今天这一节：推进进度、写幂等日志，当天已发则拒绝。"""
        now_local = self._localize(now)
        group_id = str(group_id)
        stamp = iso_dt(now_local)
        story_date = now_local.date().isoformat()
        async with self._lock_for(group_id):
            group = self.storage.get_group(group_id)
            if group is None:
                return {"ok": False, "reason": "no_group", "message": "本群还没有配置睡前故事。"}
            if not int(group.get("enabled") or 0):
                return {"ok": False, "reason": "disabled", "message": "睡前故事尚未开启，请先发送「睡前故事 开启」。"}
            if umo_override and not str(group.get("unified_msg_origin") or "").strip():
                self.storage.ensure_group(group_id, umo_override, self._defaults(), stamp)
                group = self.storage.get_group(group_id) or group
            if not str(group.get("unified_msg_origin") or "").strip():
                return {"ok": False, "reason": "no_umo", "message": "本群缺少 unified_msg_origin，请先在群里发一条消息或重新开启。"}
            plan = self.get_or_create_plan(group, now_local)
            if plan.get("status") == PLAN_SENT or self.storage.has_sent_on_date(group_id, story_date):
                self.storage.update_plan(group_id, story_date, stamp, status=PLAN_SENT)
                return {
                    "ok": False,
                    "reason": "already_sent",
                    "message": "今天已经发过啦（同群同自然日幂等保护），不会重复发送。",
                }
            if plan.get("status") == PLAN_SKIPPED:
                return {
                    "ok": False,
                    "reason": "skipped",
                    "message": "今日计划已被跳过；可先重置连载或等明天，预览请用「睡前故事 测试」。",
                }
            series = await self._ensure_prepared(group, plan, now_local)
            if series is None:
                return {
                    "ok": False,
                    "reason": "generation_failed",
                    "message": f"生成失败：{plan.get('pregen_error') or '未知原因'}",
                }
            result = await self._deliver_with_error_capture(group, plan, series, now_local)
            if result.get("ok"):
                return result
            return {
                "ok": False,
                "reason": "delivery_failed",
                "message": f"发送失败：{result.get('error') or '未知错误'}",
            }

    # ------------------------------------------------------------------
    # 临时短篇（不污染每晚队列）
    # ------------------------------------------------------------------
    async def manual_story(
        self,
        group_id: str,
        target_umo: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now_local = self._localize(now)
        group_id = str(group_id)
        if not self.config.manual_story_enabled:
            return {
                "ok": False,
                "reason": "disabled",
                "message": "手动点播暂时关闭中；可以发「许愿 关键词」把灵感放进罐子里～",
            }
        cooldown = max(0, int(self.config.manual_story_cooldown_minutes))
        last = self._manual_last_at.get(group_id)
        if last is not None and cooldown > 0:
            elapsed = (now_local - last).total_seconds()
            if elapsed < cooldown * 60:
                remain = max(1, int((cooldown * 60 - elapsed + 59) // 60))
                return {
                    "ok": False,
                    "reason": "cooldown",
                    "message": f"别急呀，手动故事还在冷却中，大约 {remain} 分钟后再来吧～",
                }
        self._manual_last_at[group_id] = now_local
        group = self.storage.get_group(group_id) or {
            "group_id": group_id,
            "last_genre": "",
            "mid_series_weight": self.config.mid_series_weight,
        }
        try:
            result, _plan = await self._generate_story(
                group_id=group_id,
                umo=target_umo,
                now_local=now_local,
                offered_wishes=[],
                pending_wishes_count=self.storage.count_pending_wishes(group_id),
                group_cfg=group,
                force_total_parts=1,
            )
        except Exception as exc:
            return {
                "ok": False,
                "reason": "generation_failed",
                "message": truncate_error(f"临时故事生成失败：{exc}", 300),
            }
        view = make_story_view(result.story, 1, contributors=[], preview=False)
        nickname, uin = await self._resolve_identity(group_id, target_umo)
        delivery = await self.renderer.deliver(
            target_umo,
            view,
            nickname=nickname,
            uin=uin,
            send_chain=self.send_chain,
            allow_at=False,
        )
        return {
            "ok": True,
            "title": view.title,
            "mode": delivery.mode,
            "part_index": 1,
            "total_parts": 1,
        }

    # ------------------------------------------------------------------
    # 群友指令
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_wish_content(content: str) -> str:
        return re.sub(r"\s+", " ", str(content or "")).strip()

    async def handle_wish(
        self,
        group_id: str,
        user_id: str,
        user_name: str,
        content: str,
        *,
        now: datetime | None = None,
    ) -> str:
        now_local = self._localize(now)
        stamp = iso_dt(now_local)
        group_id = str(group_id)
        self.storage.ensure_group(group_id, "", self._defaults(), stamp)
        cleaned = self._clean_wish_content(content)
        if not cleaned:
            return "在「许愿」后面写上想看的灵感词就好啦，比如：许愿 失眠的猫"
        if len(cleaned) > self.config.wish_max_length:
            return (
                f"这个灵感有点长啦，浓缩到 {self.config.wish_max_length} 字以内再投喂一次吧～"
            )
        lowered = cleaned.lower()
        for word in self.config.wish_sensitive_words:
            if word and word.lower() in lowered:
                return "这个灵感不太适合放进睡前故事罐，换一个温柔一点的吧～"

        ok, reason, _wish_id, pending_count = self.storage.add_wish(
            group_id=group_id,
            user_id=str(user_id),
            user_name=str(user_name or "群友"),
            content=cleaned,
            wish_date=now_local.date().isoformat(),
            daily_limit=self.config.wish_daily_limit,
            now_iso=stamp,
        )
        if not ok:
            return (
                f"今天已经投喂 {self.config.wish_daily_limit} 次啦，剩下的灵感明天再悄悄放进来吧～"
            )

        active = self.storage.get_active_series(group_id)
        if active is not None and int(active["current_part"]) < int(active["total_parts"]):
            current = int(active["current_part"])
            total = int(active["total_parts"])
            progress = (
                f"《{active['title']}》（{current}/{total}）"
                if current > 0
                else f"《{active['title']}》（共 {total} 节，今晚开讲）"
            )
            return (
                f"已收进灵感罐啦～现在正在连载{progress}，"
                "这篇讲完后优先安排进新故事。"
            )
        return (
            f"已收进灵感罐啦～目前罐子里有 {pending_count} 条待讲灵感，"
            "说不定很快就会被翻到。"
        )

    def handle_current_series(self, group_id: str) -> str:
        group_id = str(group_id)
        active = self.storage.get_active_series(group_id)
        pending = self.storage.count_pending_wishes(group_id)
        if active is None:
            return f"目前没有正在进行的连载，今晚会是一个新的故事；灵感罐待用 {pending} 条。"
        current = int(active["current_part"])
        total = int(active["total_parts"])
        next_part = min(total, current + 1)
        kind = "中篇连载" if total > 1 else "单篇故事"
        return (
            f"当前{kind}：《{active['title']}》\n"
            f"进度：已播 {current}/{total} 节，下一节是第 {next_part}/{total} 节\n"
            f"风格：{active['genre']} ｜ 主角：{active['protagonist']}\n"
            f"梗概：{active['summary']}\n"
            f"灵感罐待用 {pending} 条。"
        )

    def history_for_command(self, group_id: str, arg: str) -> tuple[bool, Any]:
        text = str(arg or "").strip()
        count = 5
        if text:
            if not re.fullmatch(r"\d+", text):
                return False, "用法：故事回顾 [数量]，数量范围 1–10，默认 5。"
            count = int(text)
            if count < 1 or count > 10:
                return False, "故事回顾一次最多看 10 篇，请输入 1–10 的数量。"
        items = self.storage.get_history(str(group_id), count)
        if not items:
            return False, "还没有讲完的故事记录呢，等今晚的第一篇吧～"
        return True, items

    # ------------------------------------------------------------------
    # 管理员指令
    # ------------------------------------------------------------------
    def list_wishes_text(self, group_id: str) -> str:
        wishes = self.storage.list_wishes(str(group_id), limit=60)
        pending = sum(1 for w in wishes if w["status"] == "pending")
        assigned = sum(1 for w in wishes if w["status"] == "assigned")
        if not wishes:
            return "灵感罐还是空的～群友发送「许愿 关键词」就能投喂第一条。"
        lines = [f"灵感罐（待用 {pending} 条 / 使用中 {assigned} 条）"]
        for wish in wishes:
            status = wish["status"]
            if status == "pending":
                tag = "待用"
            elif status == "assigned":
                tag = f"使用中·{wish.get('story_id') or ''}"
            else:
                tag = "已用"
            created = str(wish.get("created_at") or "")[5:16].replace("T", " ")
            lines.append(
                f"#{wish['id']} [{tag}] {wish['content']} — {wish['user_name']}（{created}）"
            )
        return "\n".join(lines)

    def delete_wish_text(self, group_id: str, arg: str, *, now: datetime | None = None) -> str:
        text = str(arg or "").strip().lstrip("#")
        if not re.fullmatch(r"\d+", text):
            return "用法：睡前故事 删除灵感 <ID>（ID 可在「睡前故事 灵感列表」里查看）"
        now_local = self._localize(now)
        result = self.storage.delete_wish(str(group_id), int(text), iso_dt(now_local))
        if result.get("ok"):
            wish = result["wish"]
            return (
                f"已删除灵感 #{wish['id']}「{wish['content']}」，"
                f"当前待用 {result.get('pending_count', 0)} 条。"
            )
        reason = result.get("reason")
        if reason == "not_found":
            return "没有找到这条灵感，请核对 ID 是否属于本群。"
        if reason == "assigned":
            title = result.get("story_title") or ""
            extra = f"《{title}》" if title else "当前故事"
            return f"这条灵感正在被{extra}使用中；如确需移除，请先「睡前故事 重置连载」。"
        if reason == "consumed":
            return "这条灵感已经讲完啦，无需删除，之后会按保留期自动清理。"
        return "这条灵感当前不可删除。"

    async def skip_next_part(self, group_id: str, *, now: datetime | None = None) -> str:
        now_local = self._localize(now)
        stamp = iso_dt(now_local)
        group_id = str(group_id)
        story_date = now_local.date().isoformat()
        async with self._lock_for(group_id):
            active = self.storage.get_active_series(group_id)
            if active is None:
                return "当前没有进行中的故事可跳过；今日计划保持不变。"
            total = int(active["total_parts"])
            next_part = int(active["current_part"]) + 1
            title = active["title"]
            already_sent_today = self.storage.has_sent_on_date(group_id, story_date)

            if total <= 1:
                self.storage.abort_active_series(group_id, stamp)
                message = f"已跳过并移除今晚的单篇《{title}》，相关灵感已放回灵感罐。"
            elif next_part >= total:
                self.storage.complete_series_by_skip(group_id, active["story_id"], stamp)
                message = f"已跳过《{title}》第 {next_part}/{total} 节（最后一节），连载已归档。"
            else:
                self.storage.advance_skipped_part(group_id, active["story_id"], next_part, stamp)
                message = (
                    f"已跳过《{title}》第 {next_part}/{total} 节；"
                    f"下一晚将接着讲第 {next_part + 1}/{total} 节。"
                )

            if not already_sent_today:
                group = self.storage.get_group(group_id)
                if group is not None:
                    plan = self.storage.get_plan(group_id, story_date) or self.get_or_create_plan(group, now_local)
                    if plan.get("status") == PLAN_SCHEDULED:
                        self.storage.update_plan(group_id, story_date, stamp, status=PLAN_SKIPPED)
                        message += " 今日计划已跳过，今晚不再投递。"
            return message

    async def reset_active_series(self, group_id: str, *, now: datetime | None = None) -> str:
        now_local = self._localize(now)
        stamp = iso_dt(now_local)
        group_id = str(group_id)
        story_date = now_local.date().isoformat()
        async with self._lock_for(group_id):
            series = self.storage.abort_active_series(group_id, stamp)
            if series is None:
                return "当前没有进行中的故事需要重置。"
            plan = self.storage.get_plan(group_id, story_date)
            if (
                plan is not None
                and plan.get("status") == PLAN_SCHEDULED
                and not self.storage.has_sent_on_date(group_id, story_date)
            ):
                self.storage.update_plan(
                    group_id,
                    story_date,
                    stamp,
                    pregen_status="pending",
                    pregen_story_id=None,
                    pregen_error="",
                    pregen_at=None,
                    last_attempt_at=None,
                )
            return (
                f"已重置《{series['title']}》，未完成的灵感已放回灵感罐。"
                "今晚若还没到最晚时间，会重新准备一篇新故事。"
            )

    def update_time_setting(
        self,
        group_id: str,
        kind: str,
        value: str,
        *,
        now: datetime | None = None,
    ) -> str:
        now_local = self._localize(now)
        stamp = iso_dt(now_local)
        group_id = str(group_id)
        normalized = normalize_hhmm(value, "")
        if normalized is None:
            return "时间格式不对，请使用 24 小时制 HH:MM，例如 23:00。"
        group = self.storage.get_group(group_id)
        if group is None:
            return "本群还没有配置睡前故事。"
        send_time = normalize_hhmm(group.get("send_time"), self.config.default_send_time) or "23:00"
        latest_time = normalize_hhmm(group.get("latest_send_time"), self.config.latest_send_time) or "23:50"
        if kind == "send_time":
            if hhmm_to_minutes(normalized) > hhmm_to_minutes(latest_time):
                return f"发送时间不能晚于最晚截止时间 {latest_time}。"
            self.storage.update_group_fields(group_id, stamp, send_time=normalized)
            self._recompute_plan_time(group_id, now_local)
            return f"本群每晚推送时间已设为 {normalized}（实际会叠加每日 -2~+5 分钟拟人抖动）。"
        if kind == "latest_time":
            if hhmm_to_minutes(normalized) < hhmm_to_minutes(send_time):
                return f"最晚截止时间不能早于发送时间 {send_time}。"
            self.storage.update_group_fields(group_id, stamp, latest_send_time=normalized)
            self._recompute_plan_time(group_id, now_local)
            return f"本群最晚截止时间已设为 {normalized}；顺延不会越过该时间。"
        return "未知的时间设置项。"

    def set_allow_at(self, group_id: str, enabled: bool, *, now: datetime | None = None) -> str:
        self.storage.ensure_group(str(group_id), "", self._defaults(), self.now_iso(now))
        self.storage.update_group_fields(
            str(group_id),
            self.now_iso(now),
            allow_at_contributor=1 if enabled else 0,
        )
        return f"灵感致谢 @ 已{'开启' if enabled else '关闭'}（仅影响之后投递的开场消息）。"

    def format_status(
        self,
        group_id: str,
        *,
        now: datetime | None = None,
        provider_label: str = "未知",
    ) -> str:
        now_local = self._localize(now)
        group_id = str(group_id)
        group = self.storage.get_group(group_id)
        if group is None:
            return "本群还没有配置睡前故事。"
        enabled = bool(int(group.get("enabled") or 0))
        lines = [
            "【睡前故事状态】",
            f"群 {group_id} ｜ {'已开启' if enabled else '已关闭'} ｜ 致谢 @：{'开启' if int(group.get('allow_at_contributor', 1)) else '关闭'}",
            f"中篇基础权重：{float(group.get('mid_series_weight') or 0):.2f} ｜ 顺延：{'开启' if int(group.get('defer_enabled', 1)) else '关闭'}（阈值 {int(group.get('active_msg_threshold') or 0)} 条 / {self.config.active_window_seconds} 秒）",
            f"LLM Provider：{provider_label}",
        ]
        story_date = now_local.date().isoformat()
        if enabled:
            plan = self.storage.get_plan(group_id, story_date) or self.get_or_create_plan(group, now_local)
            target_at = self._parse_iso(plan.get("target_at")) or now_local
            latest = normalize_hhmm(group.get("latest_send_time"), self.config.latest_send_time) or "23:50"
            jitter = int(plan.get("jitter_minutes") or 0)
            pregen_map = {
                "pending": "尚未预生成",
                "ready": "已就绪（只读库/零 LLM 调用）",
                "failed": "失败",
            }
            pregen = pregen_map.get(str(plan.get("pregen_status")), str(plan.get("pregen_status")))
            if plan.get("pregen_status") == "ready":
                sid = str(plan.get("pregen_story_id") or "")
                series = self.storage.get_series(sid) if sid else None
                if series:
                    next_part = int(series["current_part"]) + 1
                    pregen = f"已就绪《{series['title']}》第 {next_part}/{series['total_parts']} 节"
            elif plan.get("pregen_status") == "failed":
                pregen = f"失败：{truncate_error(plan.get('pregen_error') or '', 120)}"
            sent_text = {
                PLAN_SENT: "已发送",
                PLAN_SKIPPED: "已跳过",
                PLAN_SCHEDULED: "未发送",
            }.get(str(plan.get("status")), str(plan.get("status")))
            if self.storage.has_sent_on_date(group_id, story_date):
                sent_text = "已发送"
            lines.append(
                f"今日计划：{target_at.strftime('%H:%M')}（基础时间 {group.get('send_time')}，抖动 {jitter:+d} 分钟），最晚 {latest}，状态：{sent_text}"
            )
            lines.append(f"预生成：{pregen}")
            lines.append(
                f"顺延次数：{int(plan.get('defer_count') or 0)} ｜ 当前活跃度：{self.activity_count(group_id, now_local)} 条"
            )
        else:
            lines.append("今日计划：未开启")
        active = self.storage.get_active_series(group_id)
        if active:
            lines.append(
                f"当前故事：《{active['title']}》已播 {int(active['current_part'])}/{int(active['total_parts'])} 节"
                f"（{active['genre']}）"
            )
        else:
            lines.append("当前故事：无（下一晚将开启新故事）")
        lines.append(f"灵感罐：待用 {self.storage.count_pending_wishes(group_id)} 条")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 过期数据清理（04:00 低峰 / 启动超过 24h 补跑）
    # ------------------------------------------------------------------
    async def run_cleanup(self, now: datetime | None = None) -> dict[str, int]:
        now_local = self._localize(now)
        counts = self.storage.cleanup_old_data(
            now=now_local,
            retention_series_days=self.config.retention_series_days,
            retention_schedule_days=self.config.retention_schedule_days,
            retention_wish_days=self.config.retention_wish_days,
            retention_history_days=self.config.retention_history_days,
            history_max_per_group=self.config.retention_history_max_per_group,
            last_cleanup_at=iso_dt(now_local),
        )
        self.activity.prune(now_local.timestamp(), self.config.active_window_seconds)
        self.logger.info(
            "过期数据清理完成：active_series=%s, daily_schedule=%s, send_logs=%s, wish_pool=%s, story_history=%s",
            counts["active_series"],
            counts["daily_schedule"],
            counts["send_logs"],
            counts["wish_pool"],
            counts["story_history"],
        )
        return counts

    async def _maybe_cleanup(self, now_local: datetime) -> None:
        last_raw = self.storage.get_meta("last_cleanup_at")
        should_run = False
        if not last_raw:
            should_run = True
        else:
            last = self._parse_iso(last_raw)
            if last is None:
                should_run = True
            else:
                if last.tzinfo is None:
                    last = last.replace(tzinfo=self.tz)
                last_local = last.astimezone(self.tz)
                elapsed = (now_local - last_local).total_seconds()
                cleanup_at = self._at_time(now_local, self.config.cleanup_time)
                if elapsed >= 86400:
                    should_run = True
                elif now_local >= cleanup_at and last_local.date() < now_local.date():
                    should_run = True
        if should_run:
            await self.run_cleanup(now_local)

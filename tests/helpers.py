from __future__ import annotations

import json
import logging
import random
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from astrbot_bedstory_plugin.config import PluginConfig
from astrbot_bedstory_plugin.generator import StoryGenerator
from astrbot_bedstory_plugin.renderer import StoryRenderer
from astrbot_bedstory_plugin.sampler import Sampler
from astrbot_bedstory_plugin.scheduler import ActivityWindow, BedtimeScheduler, get_timezone
from astrbot_bedstory_plugin.storage import Storage

TZ = get_timezone("Asia/Shanghai")
GROUP_ID = "123456789"
UMO = "aiocqhttp:GroupMessage:123456789"

BASE_CONFIG: dict[str, Any] = {
    "timezone": "Asia/Shanghai",
    "default_send_time": "23:00",
    "latest_send_time": "23:50",
    "allow_at_contributor": True,
    "mid_series_weight": 0.20,
    "defer_enabled": True,
    "active_msg_threshold": 6,
    "active_window_seconds": 180,
    "defer_min_minutes": 10,
    "defer_max_minutes": 12,
    "schedule_jitter_min": 0,
    "schedule_jitter_max": 0,
    "pregenerate_advance_minutes": 15,
    "send_gap_seconds": 1.2,
    "llm_timeout_seconds": 60,
    "generation_retry_backoff_seconds": 0,
    "wish_max_length": 30,
    "wish_daily_limit": 2,
    "wish_sensitive_words": [],
    "manual_story_enabled": False,
    "manual_story_cooldown_minutes": 10,
    "history_lookback_days": 14,
    "history_lookback_count": 15,
    "cleanup_time": "04:00",
    "retention_series_days": 30,
    "retention_schedule_days": 60,
    "retention_wish_days": 90,
    "retention_history_days": 365,
    "retention_history_max_per_group": 300,
    "poll_interval_seconds": 15,
}


def dt(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=TZ)


def make_config(**overrides: Any) -> PluginConfig:
    data = dict(BASE_CONFIG)
    data.update(overrides)
    return PluginConfig.from_mapping(data)


def filler_paragraphs(total_chars: int, count: int = 3) -> list[str]:
    base = "夜色很轻，风也很慢，远处有一盏灯安静地亮着，故事在这样的夜里慢慢展开。"
    paragraphs: list[str] = []
    each, rem = divmod(int(total_chars), count)
    for i in range(count):
        target = each + (1 if i < rem else 0)
        text = ""
        while len(text) < target:
            text += base
        paragraphs.append(text[:target])
    return paragraphs


def build_story_dict(
    *,
    total_parts: int = 1,
    title: str = "今晚的灯",
    genre: str = "治愈微童话",
    protagonist: str = "失眠的猫",
    summary: str = "一只失眠的猫在雨夜旧书店里，遇见一盏等待被关掉的小灯。",
    used_wish_ids: list[int] | None = None,
    part_chars: int = 420,
    paragraph_count: int = 3,
    recap: str = "上一节里，主角在旧书店遇见了一盏会呼吸的小灯，并答应陪它等到雨停。",
    motifs: list[str] | None = None,
) -> dict[str, Any]:
    parts = []
    for i in range(1, int(total_parts) + 1):
        parts.append(
            {
                "part_index": i,
                "recap": "" if i == 1 else recap,
                "paragraphs": filler_paragraphs(part_chars, paragraph_count),
                "outro": f"晚安，愿你今晚做一个软绵绵的好梦（第{i}晚）。",
            }
        )
    return {
        "title": title,
        "genre": genre,
        "protagonist": protagonist,
        "summary": summary,
        "motifs": list(motifs if motifs is not None else ["旧灯", "雨夜"]),
        "total_parts": int(total_parts),
        "used_wish_ids": list(used_wish_ids or []),
        "parts": parts,
    }


class AutoStoryResponder:
    """按 User Prompt 的 total_parts 与 wishes 自动生成合法 JSON，模拟真实 LLM。"""

    def __init__(self, part_chars: int = 420) -> None:
        self.calls = 0
        self.part_chars = part_chars
        self.titles = ["今晚的灯", "雨停之前", "慢五分钟的钟", "旧楼梯的晚风", "多出来的五分钟"]

    def __call__(self, n: int, system_prompt: str, user_prompt: str) -> str:
        self.calls += 1
        parts_match = re.search(r"total_parts=(\d+)", user_prompt)
        parts = int(parts_match.group(1)) if parts_match else 1
        wish_ids = [int(x) for x in re.findall(r'<wish id="(\d+)"', user_prompt)]
        genre_match = re.search(r"【(?:指定|参考)?风格】([^：\n<]+)", user_prompt)
        genre = genre_match.group(1).strip() if genre_match else "治愈微童话"
        index = (n - 1) % len(self.titles)
        title = self.titles[index] if n <= len(self.titles) else f"{self.titles[index]}·{n}"
        story = build_story_dict(
            total_parts=parts,
            title=title,
            genre=genre,
            used_wish_ids=wish_ids,
            part_chars=self.part_chars,
        )
        return json.dumps(story, ensure_ascii=False)


class FakeKit:
    def text_chain(self, segments: list[dict[str, Any]]) -> dict[str, Any]:
        return {"kind": "intro", "segments": [dict(s) for s in segments]}

    def forward_chain(self, node_texts: list[str], nickname: str, uin: str) -> dict[str, Any]:
        return {
            "kind": "forward",
            "nodes": list(node_texts),
            "nickname": nickname,
            "uin": uin,
        }

    def plain_chain(self, text: str) -> dict[str, Any]:
        return {"kind": "plain", "text": text}


class SendRecorder:
    """记录成功发送的消息；可模拟指定类型的合并转发失败。"""

    def __init__(self, fail_forward: bool = False, fail_plain: bool = False) -> None:
        self.messages: list[tuple[str, Any]] = []
        self.attempts: list[tuple[str, Any]] = []
        self.fail_forward = fail_forward
        self.fail_plain = fail_plain
        self.return_false_on: set[str] = set()

    async def __call__(self, umo: str, chain: Any) -> bool:
        kind = chain.get("kind") if isinstance(chain, dict) else ""
        self.attempts.append((umo, chain))
        if kind in self.return_false_on:
            return False
        if kind == "forward" and self.fail_forward:
            raise RuntimeError("simulated forward failure")
        if kind == "plain" and self.fail_plain:
            raise RuntimeError("simulated plain failure")
        self.messages.append((umo, chain))
        return True


class FixedPartSampler(Sampler):
    """真实抽签器基础上强制指定本次生成节数，便于稳定覆盖状态机。"""

    def __init__(self, parts: int) -> None:
        super().__init__()
        self.parts = int(parts)
        self.plans: list[Any] = []

    def make_plan(
        self,
        *,
        group_cfg,
        now_local,
        pending_wishes,
        rng,
        force_total_parts=None,
        recent_sparks=(),
    ):
        target = force_total_parts if force_total_parts is not None else self.parts
        plan = super().make_plan(
            group_cfg=group_cfg,
            now_local=now_local,
            pending_wishes=pending_wishes,
            rng=rng,
            force_total_parts=target,
            recent_sparks=recent_sparks,
        )
        self.plans.append(plan)
        return plan


class FakeLLM:
    def __init__(self, responder: Callable[[int, str, str], Any]) -> None:
        self.responder = responder
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, umo: str, system_prompt: str, user_prompt: str) -> str:
        self.calls.append((umo, system_prompt, user_prompt))
        result = self.responder(len(self.calls), system_prompt, user_prompt)
        if isinstance(result, BaseException):
            raise result
        return result


@dataclass
class Runtime:
    cfg: PluginConfig
    storage: Storage
    sampler: Any
    generator: StoryGenerator
    renderer: StoryRenderer
    scheduler: BedtimeScheduler
    activity: ActivityWindow
    recorder: SendRecorder
    llm: FakeLLM
    responder: Any
    sleep_calls: list[float] = field(default_factory=list)

    def close(self) -> None:
        self.storage.close()


def make_runtime(
    tmp_path: Path,
    *,
    parts: int | None = 1,
    config_overrides: dict[str, Any] | None = None,
    responder: Any | None = None,
    fail_forward: bool = False,
    fail_plain: bool = False,
    rng_seed: int = 7,
    full_sampler: bool = False,
    persona_prompt: str = "你是虹夏，温柔细心，夜里说话软软的。",
) -> Runtime:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = make_config(**(config_overrides or {}))
    storage = Storage(tmp_path / "bedtime_story.db")
    sampler = Sampler() if full_sampler or parts is None else FixedPartSampler(parts)
    generator = StoryGenerator(cfg)
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    renderer = StoryRenderer(
        cfg,
        kit=FakeKit(),
        sleep=fake_sleep,
        logger=logging.getLogger("test.renderer"),
    )
    activity = ActivityWindow()
    recorder = SendRecorder(fail_forward=fail_forward, fail_plain=fail_plain)
    resp = responder if responder is not None else AutoStoryResponder()
    llm = FakeLLM(resp)

    async def call_model(umo: str, system_prompt: str, user_prompt: str) -> str:
        return await llm(umo, system_prompt, user_prompt)

    async def persona_provider(umo: str) -> str:
        return persona_prompt

    async def bot_identity(group_id: str, umo: str) -> tuple[str, str]:
        return "虹夏", "10001"

    scheduler = BedtimeScheduler(
        config=cfg,
        storage=storage,
        sampler=sampler,
        generator=generator,
        renderer=renderer,
        call_model=call_model,
        send_chain=recorder,
        activity=activity,
        persona_provider=persona_provider,
        bot_identity_provider=bot_identity,
        clock=lambda: dt(2026, 12, 16, 12, 0),
        rng=random.Random(rng_seed),
        logger=logging.getLogger("test.scheduler"),
    )
    return Runtime(
        cfg=cfg,
        storage=storage,
        sampler=sampler,
        generator=generator,
        renderer=renderer,
        scheduler=scheduler,
        activity=activity,
        recorder=recorder,
        llm=llm,
        responder=resp,
        sleep_calls=sleep_calls,
    )


def enable_and_plan(rt: Runtime, now: datetime | None = None, group_id: str = GROUP_ID, umo: str = UMO) -> None:
    rt.scheduler.enable_group(group_id, umo, now=now or dt(2026, 12, 16, 12, 30))

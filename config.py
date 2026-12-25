"""插件配置：把 AstrBotConfig / dict 转成带默认值与边界保护的数据类。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from typing import Any, Mapping

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def normalize_hhmm(value: Any, default: str) -> str | None:
    """把各种 HH:MM 写法规范成零填充格式；非法返回 None。"""
    if value is None:
        return None
    text = str(value).strip().replace("：", ":")
    match = _HHMM_RE.match(text)
    if not match:
        return None
    return f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"


def hhmm_to_minutes(value: str) -> int:
    hour, minute = value.split(":", 1)
    return int(hour) * 60 + int(minute)


def _to_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in {"1", "true", "yes", "on", "开启", "是"}:
            return True
        if lower in {"0", "false", "no", "off", "关闭", "否"}:
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _to_int(value: Any, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None and parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def _to_float(
    value: Any,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None and parsed < minimum:
        parsed = minimum
    if maximum is not None and parsed > maximum:
        parsed = maximum
    return parsed


def _to_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = re.split(r"[,，\n]+", value)
        raw = parts
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _as_dict(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if hasattr(value, "items"):
        try:
            return dict(value.items())
        except Exception:
            return {}
    return {}


@dataclass
class PluginConfig:
    """相对稳定的全局配置；群级覆盖保存在 SQLite 的 group_configs。"""

    chat_provider_id: str = ""
    timezone: str = "Asia/Shanghai"
    default_send_time: str = "23:00"
    latest_send_time: str = "23:50"
    allow_at_contributor: bool = True
    mid_series_weight: float = 0.20
    defer_enabled: bool = True
    active_msg_threshold: int = 6
    active_window_seconds: int = 180
    defer_min_minutes: int = 10
    defer_max_minutes: int = 12
    schedule_jitter_min: int = -2
    schedule_jitter_max: int = 5
    pregenerate_advance_minutes: int = 15
    send_gap_seconds: float = 1.2
    llm_timeout_seconds: int = 180
    generation_retry_backoff_seconds: int = 60
    chapter_min_chars: int = 300
    chapter_max_chars: int = 800
    wish_max_length: int = 30
    wish_daily_limit: int = 2
    wish_sensitive_words: list[str] = field(default_factory=list)
    wish_search_enabled: bool = True
    wish_search_tool: str = "anysearch_search"
    manual_story_enabled: bool = False
    manual_story_cooldown_minutes: int = 10
    extra_cliche_names: list[str] = field(default_factory=list)
    extra_cliche_tropes: list[str] = field(default_factory=list)
    history_lookback_days: int = 14
    history_lookback_count: int = 15
    long_term_lookback_days: int = 90
    long_term_memo_interval: int = 12
    bot_nickname: str = ""
    cleanup_time: str = "04:00"
    retention_series_days: int = 30
    retention_schedule_days: int = 60
    retention_wish_days: int = 90
    retention_history_days: int = 365
    retention_history_max_per_group: int = 300
    error_field_max_chars: int = 500
    poll_interval_seconds: int = 15
    max_retries: int = 2
    wish_per_story_max: int = 2

    @classmethod
    def from_mapping(cls, raw: Any) -> "PluginConfig":
        data = _as_dict(raw)
        cfg = cls()

        cfg.chat_provider_id = _to_str(data.get("chat_provider_id"), "")
        cfg.timezone = _to_str(data.get("timezone"), cfg.timezone) or "Asia/Shanghai"

        send_time = normalize_hhmm(data.get("default_send_time"), cfg.default_send_time) or cfg.default_send_time
        latest_time = normalize_hhmm(data.get("latest_send_time"), cfg.latest_send_time) or cfg.latest_send_time
        if hhmm_to_minutes(send_time) > hhmm_to_minutes(latest_time):
            send_time = latest_time
        cfg.default_send_time = send_time
        cfg.latest_send_time = latest_time

        cfg.allow_at_contributor = _to_bool(data.get("allow_at_contributor"), cfg.allow_at_contributor)
        cfg.mid_series_weight = _to_float(data.get("mid_series_weight"), cfg.mid_series_weight, 0.0, 1.0)
        cfg.defer_enabled = _to_bool(data.get("defer_enabled"), cfg.defer_enabled)
        cfg.active_msg_threshold = _to_int(data.get("active_msg_threshold"), cfg.active_msg_threshold, 1, 10000)
        cfg.active_window_seconds = _to_int(data.get("active_window_seconds"), cfg.active_window_seconds, 10, 3600)

        cfg.defer_min_minutes = _to_int(data.get("defer_min_minutes"), cfg.defer_min_minutes, 1, 720)
        cfg.defer_max_minutes = _to_int(data.get("defer_max_minutes"), cfg.defer_max_minutes, 1, 720)
        if cfg.defer_min_minutes > cfg.defer_max_minutes:
            cfg.defer_min_minutes, cfg.defer_max_minutes = cfg.defer_max_minutes, cfg.defer_min_minutes

        cfg.schedule_jitter_min = _to_int(data.get("schedule_jitter_min"), cfg.schedule_jitter_min, -60, 60)
        cfg.schedule_jitter_max = _to_int(data.get("schedule_jitter_max"), cfg.schedule_jitter_max, -60, 60)
        if cfg.schedule_jitter_min > cfg.schedule_jitter_max:
            cfg.schedule_jitter_min, cfg.schedule_jitter_max = cfg.schedule_jitter_max, cfg.schedule_jitter_min

        cfg.pregenerate_advance_minutes = _to_int(
            data.get("pregenerate_advance_minutes"), cfg.pregenerate_advance_minutes, 0, 180
        )
        cfg.send_gap_seconds = _to_float(data.get("send_gap_seconds"), cfg.send_gap_seconds, 1.0, 1.5)
        cfg.llm_timeout_seconds = _to_int(data.get("llm_timeout_seconds"), cfg.llm_timeout_seconds, 10, 1800)
        cfg.generation_retry_backoff_seconds = _to_int(
            data.get("generation_retry_backoff_seconds"),
            cfg.generation_retry_backoff_seconds,
            0,
            3600,
        )

        cfg.chapter_min_chars = _to_int(data.get("chapter_min_chars"), cfg.chapter_min_chars, 50, 5000)
        cfg.chapter_max_chars = _to_int(data.get("chapter_max_chars"), cfg.chapter_max_chars, 100, 10000)
        if cfg.chapter_min_chars >= cfg.chapter_max_chars:
            cfg.chapter_min_chars, cfg.chapter_max_chars = 300, 800

        cfg.wish_max_length = _to_int(data.get("wish_max_length"), cfg.wish_max_length, 1, 200)
        cfg.wish_daily_limit = _to_int(data.get("wish_daily_limit"), cfg.wish_daily_limit, 1, 100)
        cfg.wish_sensitive_words = _to_str_list(data.get("wish_sensitive_words"))
        cfg.wish_search_enabled = _to_bool(data.get("wish_search_enabled"), cfg.wish_search_enabled)
        cfg.wish_search_tool = _to_str(data.get("wish_search_tool"), cfg.wish_search_tool) or "anysearch_search"
        cfg.manual_story_enabled = _to_bool(data.get("manual_story_enabled"), cfg.manual_story_enabled)
        cfg.manual_story_cooldown_minutes = _to_int(
            data.get("manual_story_cooldown_minutes"), cfg.manual_story_cooldown_minutes, 0, 1440
        )
        cfg.extra_cliche_names = _to_str_list(data.get("extra_cliche_names"))
        cfg.extra_cliche_tropes = _to_str_list(data.get("extra_cliche_tropes"))

        cfg.history_lookback_days = _to_int(data.get("history_lookback_days"), cfg.history_lookback_days, 1, 365)
        cfg.history_lookback_count = _to_int(data.get("history_lookback_count"), cfg.history_lookback_count, 1, 100)
        cfg.long_term_lookback_days = _to_int(
            data.get("long_term_lookback_days"), cfg.long_term_lookback_days, 14, 365
        )
        cfg.long_term_memo_interval = _to_int(
            data.get("long_term_memo_interval"), cfg.long_term_memo_interval, 0, 100
        )
        cfg.bot_nickname = _to_str(data.get("bot_nickname"), "")

        cfg.cleanup_time = normalize_hhmm(data.get("cleanup_time"), cfg.cleanup_time) or cfg.cleanup_time
        cfg.retention_series_days = _to_int(data.get("retention_series_days"), cfg.retention_series_days, 1, 3650)
        cfg.retention_schedule_days = _to_int(
            data.get("retention_schedule_days"), cfg.retention_schedule_days, 1, 3650
        )
        cfg.retention_wish_days = _to_int(data.get("retention_wish_days"), cfg.retention_wish_days, 1, 3650)
        cfg.retention_history_days = _to_int(data.get("retention_history_days"), cfg.retention_history_days, 1, 3650)
        cfg.retention_history_max_per_group = _to_int(
            data.get("retention_history_max_per_group"),
            cfg.retention_history_max_per_group,
            1,
            10000,
        )
        cfg.error_field_max_chars = _to_int(
            data.get("error_field_max_chars"), cfg.error_field_max_chars, 50, 5000
        )
        cfg.poll_interval_seconds = _to_int(data.get("poll_interval_seconds"), cfg.poll_interval_seconds, 2, 300)
        cfg.max_retries = _to_int(data.get("max_retries"), cfg.max_retries, 0, 5)
        cfg.wish_per_story_max = _to_int(data.get("wish_per_story_max"), cfg.wish_per_story_max, 0, 2)
        return cfg

    def group_defaults(self) -> dict[str, Any]:
        """新群写入 group_configs 时的默认值。"""
        return {
            "send_time": self.default_send_time,
            "latest_send_time": self.latest_send_time,
            "allow_at_contributor": int(self.allow_at_contributor),
            "mid_series_weight": float(self.mid_series_weight),
            "defer_enabled": int(self.defer_enabled),
            "active_msg_threshold": int(self.active_msg_threshold),
        }

    def __getitem__(self, key: str) -> Any:
        # 兼容部分旧代码把 config 当字典读取的习惯
        if key in {f.name for f in fields(self)}:
            return getattr(self, key)
        raise KeyError(key)

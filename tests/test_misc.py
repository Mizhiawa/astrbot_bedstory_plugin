from __future__ import annotations

from datetime import datetime, timedelta

from astrbot_bedstory_plugin import scheduler as scheduler_mod
from astrbot_bedstory_plugin.config import PluginConfig, normalize_hhmm
from astrbot_bedstory_plugin.scheduler import get_timezone


def test_timezone_uses_shanghai_offset_and_falls_back_without_tzdata(monkeypatch):
    tz = get_timezone("Asia/Shanghai")
    assert datetime(2026, 12, 16, 23, 0, tzinfo=tz).utcoffset() == timedelta(hours=8)

    class BrokenZoneInfo:
        def __init__(self, *_args, **_kwargs):
            raise RuntimeError("tzdata missing in slim image")

    monkeypatch.setattr(scheduler_mod, "ZoneInfo", BrokenZoneInfo)
    fallback = get_timezone("Asia/Shanghai")
    assert fallback.utcoffset(None) == timedelta(hours=8)
    # 非法时区名也同样兜底为固定 UTC+8，不依赖容器默认时区
    assert get_timezone("Not/AZone").utcoffset(None) == timedelta(hours=8)


def test_config_defaults_bounds_and_hhmm_normalization():
    cfg = PluginConfig.from_mapping({})
    assert cfg.timezone == "Asia/Shanghai"
    assert cfg.default_send_time == "23:00" and cfg.latest_send_time == "23:50"
    assert cfg.send_gap_seconds == 1.2
    assert cfg.wish_per_story_max == 2 and cfg.max_retries == 2
    assert cfg.mid_series_weight == 0.20

    clamped_low = PluginConfig.from_mapping({"send_gap_seconds": 0.1, "mid_series_weight": -3})
    assert clamped_low.send_gap_seconds == 1.0
    assert clamped_low.mid_series_weight == 0.0
    clamped_high = PluginConfig.from_mapping({"send_gap_seconds": 9, "mid_series_weight": 5})
    assert clamped_high.send_gap_seconds == 1.5
    assert clamped_high.mid_series_weight == 1.0

    bad = PluginConfig.from_mapping(
        {
            "timezone": " ",
            "defer_min_minutes": 20,
            "defer_max_minutes": 5,
            "schedule_jitter_min": 8,
            "schedule_jitter_max": -4,
            "default_send_time": "23:55",
            "latest_send_time": "23:30",
        }
    )
    invalid_times = PluginConfig.from_mapping(
        {"default_send_time": "25:99", "latest_send_time": "bad"}
    )
    assert invalid_times.default_send_time == "23:00"
    assert invalid_times.latest_send_time == "23:50"
    assert bad.timezone == "Asia/Shanghai"
    assert bad.default_send_time == "23:30" and bad.latest_send_time == "23:30"
    assert bad.defer_min_minutes <= bad.defer_max_minutes
    assert bad.schedule_jitter_min <= bad.schedule_jitter_max

    assert normalize_hhmm("7:05", "00:00") == "07:05"
    assert normalize_hhmm("23：45", "00:00") == "23:45"
    assert normalize_hhmm("24:00", "00:00") is None
    assert normalize_hhmm(None, "00:00") is None

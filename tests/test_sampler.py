from __future__ import annotations

import json
import random

import pytest

from helpers import dt
from astrbot_bedstory_plugin.sampler import Sampler


class SeqRng:
    def __init__(self, numbers, choice_index: int = 0):
        self.numbers = list(numbers)
        self.choice_index = choice_index

    def random(self) -> float:
        if len(self.numbers) > 1:
            return self.numbers.pop(0)
        return self.numbers[0]

    def choice(self, seq):
        return seq[self.choice_index % len(seq)]

    def randint(self, a: int, b: int) -> int:
        return a


def group_cfg(**overrides):
    cfg = {"mid_series_weight": 0.20, "last_story_was_series": 0, "last_genre": ""}
    cfg.update(overrides)
    return cfg


def test_seed_pool_dimensions_and_forbidden_words():
    sampler = Sampler()
    seeds = sampler.seeds
    for key in ("protagonists", "scenes", "objects", "perspectives"):
        assert len(seeds[key]) >= 25, key
        assert len(set(seeds[key])) == len(seeds[key]), key
    assert len(seeds["genres"]) >= 5
    assert all(g["name"] and g["weight"] > 0 and g["description"] for g in seeds["genres"])

    blob = json.dumps(seeds, ensure_ascii=False)
    for forbidden in ("考试", "挂科", "加班", "裁员", "DDL", "内卷", "绩效", "排名", "求职"):
        assert forbidden not in blob

    for subset_key, source_key in (
        ("expandable_protagonists", "protagonists"),
        ("expandable_scenes", "scenes"),
        ("expandable_objects", "objects"),
    ):
        assert set(seeds[subset_key]).issubset(set(seeds[source_key]))


def test_cooldown_forces_short_even_when_base_weight_is_one():
    sampler = Sampler()
    plan = sampler.make_plan(
        group_cfg=group_cfg(mid_series_weight=1.0, last_story_was_series=1),
        now_local=dt(2026, 12, 18, 23, 0),  # 周五
        pending_wishes=5,
        rng=SeqRng([0.0, 0.0, 0.0]),
    )
    assert plan.total_parts == 1
    assert plan.forced_short is True
    assert plan.mid_triggered is False


def test_base_weight_controls_mid_and_part_count():
    sampler = Sampler()
    now = dt(2026, 12, 16, 23, 0)  # 周三
    short_plan = sampler.make_plan(
        group_cfg=group_cfg(mid_series_weight=0.0),
        now_local=now,
        pending_wishes=0,
        rng=SeqRng([0.0, 0.999]),
    )
    assert short_plan.total_parts == 1 and not short_plan.mid_triggered

    mid_two = sampler.make_plan(
        group_cfg=group_cfg(mid_series_weight=1.0),
        now_local=now,
        pending_wishes=0,
        rng=SeqRng([0.0, 0.5, 0.2]),
    )
    assert mid_two.total_parts == 2 and mid_two.mid_triggered

    mid_three = sampler.make_plan(
        group_cfg=group_cfg(mid_series_weight=1.0),
        now_local=now,
        pending_wishes=0,
        rng=SeqRng([0.0, 0.5, 0.9]),
    )
    assert mid_three.total_parts == 3 and mid_three.mid_triggered


def test_mid_probability_accumulates_configured_bonuses():
    sampler = Sampler()
    genre_zero = {"name": "测试风格", "expand_bonus": 0.0}
    genre_rich = {"name": "轻脑洞", "expand_bonus": 0.06}
    wed = dt(2026, 12, 16, 23, 0)
    fri = dt(2026, 12, 18, 23, 0)
    sat = dt(2026, 12, 19, 23, 0)
    sun = dt(2026, 12, 20, 23, 0)

    base = sampler.calculate_mid_probability(
        group_cfg=group_cfg(mid_series_weight=0.25),
        genre=genre_zero,
        protagonist_seed="普通主角",
        scene="普通场景",
        obj="普通物件",
        now_local=wed,
        pending_wishes=0,
    )
    assert base == pytest.approx(0.25)

    with_backlog = sampler.calculate_mid_probability(
        group_cfg=group_cfg(mid_series_weight=0.25),
        genre=genre_zero,
        protagonist_seed="普通主角",
        scene="普通场景",
        obj="普通物件",
        now_local=wed,
        pending_wishes=2,
    )
    assert with_backlog == pytest.approx(0.28)

    for weekend in (fri, sat):
        p = sampler.calculate_mid_probability(
            group_cfg=group_cfg(mid_series_weight=0.25),
            genre=genre_zero,
            protagonist_seed="普通主角",
            scene="普通场景",
            obj="普通物件",
            now_local=weekend,
            pending_wishes=0,
        )
        assert p == pytest.approx(0.30)
    assert sampler.calculate_mid_probability(
        group_cfg=group_cfg(mid_series_weight=0.25),
        genre=genre_zero,
        protagonist_seed="普通主角",
        scene="普通场景",
        obj="普通物件",
        now_local=sun,
        pending_wishes=0,
    ) == pytest.approx(0.25)

    rich = sampler.calculate_mid_probability(
        group_cfg=group_cfg(mid_series_weight=0.25),
        genre=genre_rich,
        protagonist_seed="失眠的猫",
        scene="雨夜的旧书店",
        obj="一台总慢五分钟的旧闹钟",
        now_local=fri,
        pending_wishes=2,
    )
    # 0.25 + genre .06 + backlog .03 + weekend .05 + protagonist .02 + obj .02
    assert rich == pytest.approx(0.43)


def test_genre_rotation_avoids_last_genre_when_possible():
    sampler = Sampler()
    rng = random.Random(42)
    last = "治愈微童话"
    for i in range(80):
        plan = sampler.make_plan(
            group_cfg=group_cfg(last_genre=last, mid_series_weight=0.0),
            now_local=dt(2026, 12, 16, 23, 0),
            pending_wishes=0,
            rng=rng,
        )
        assert plan.genre != last
        last = plan.genre


def test_mid_ratio_stays_near_target_band_with_schema_default_weight():
    sampler = Sampler()
    rng = random.Random(20261220)
    total = 4000
    mids = 0
    part_counts = {1: 0, 2: 0, 3: 0}
    for _ in range(total):
        plan = sampler.make_plan(
            group_cfg=group_cfg(mid_series_weight=0.20),
            now_local=dt(2026, 12, 16, 23, 0),  # 周三，无周末加成
            pending_wishes=0,
            rng=rng,
        )
        part_counts[plan.total_parts] += 1
        if plan.total_parts >= 2:
            mids += 1
    mid_ratio = mids / total
    # 基础 0.20 叠加可展开题材/要素小额加成，整体仍落在 20%–40% 区间
    assert 0.20 <= mid_ratio <= 0.40
    assert 0.60 <= 1 - mid_ratio <= 0.80
    assert part_counts[2] > 0 and part_counts[3] > 0
    assert part_counts[2] > part_counts[3]

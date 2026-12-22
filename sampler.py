"""风格轮换、起跳词与视角抽签、长短篇触发决策与冷却。"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

SEEDS_PATH = Path(__file__).resolve().parent / "pools" / "seeds.json"

DEFAULT_TWO_PART_PROBABILITY = 0.65
BACKLOG_BONUS = 0.03
WEEKEND_MID_BONUS = 0.05
BACKLOG_THRESHOLD = 2


@dataclass
class StoryPlan:
    total_parts: int
    genre: str
    genre_desc: str
    spark: str = ""
    perspective: str = ""
    mid_probability: float = 0.0
    mid_triggered: bool = False
    forced_short: bool = False
    two_part_probability: float = DEFAULT_TWO_PART_PROBABILITY

    @property
    def kind_text(self) -> str:
        return "单篇" if self.total_parts <= 1 else f"中篇（{self.total_parts} 节）"


class Sampler:
    """可注入 RNG，方便复现与单元测试。"""

    def __init__(self, seeds_path: str | Path | None = None) -> None:
        self.seeds_path = Path(seeds_path) if seeds_path else SEEDS_PATH
        with self.seeds_path.open("r", encoding="utf-8") as fh:
            self.seeds: dict[str, Any] = json.load(fh)
        self.genres: list[dict[str, Any]] = list(self.seeds.get("genres") or [])
        if not self.genres:
            raise RuntimeError("pools/seeds.json 缺少 genres 风格池")
        for key in ("sparks", "perspectives"):
            if not self.seeds.get(key):
                raise RuntimeError(f"pools/seeds.json 缺少 {key} 词库")

    # ------------------------------------------------------------------
    # 抽签
    # ------------------------------------------------------------------
    def _is_weekend_slot(self, now_local: datetime) -> bool:
        # 周五、周六晚开新坑视为周末档期
        return now_local.weekday() in (4, 5)

    def pick_genre(
        self,
        *,
        now_local: datetime,
        last_genre: str,
        rng: random.Random,
    ) -> dict[str, Any]:
        weekend = self._is_weekend_slot(now_local)
        candidates = [g for g in self.genres if str(g.get("name", "")) != (last_genre or "")]
        if not candidates:
            candidates = list(self.genres)
        weights: list[float] = []
        for genre in candidates:
            weight = max(0.01, float(genre.get("weight", 1.0)))
            if weekend:
                weight += max(0.0, float(genre.get("weekend_bonus", 0.0)))
            weights.append(weight)
        total = sum(weights)
        roll = rng.random() * total
        upto = 0.0
        for genre, weight in zip(candidates, weights):
            upto += weight
            if roll < upto:
                return genre
        return candidates[-1]

    def pick_spark(
        self,
        *,
        recent_sparks: Iterable[str] = (),
        rng: random.Random,
    ) -> str:
        """从中性日常起跳词中随机选 1 个，优先避开最近用过的词。"""
        all_sparks = list(self.seeds["sparks"])
        recent = {str(item).strip() for item in recent_sparks if str(item or "").strip()}
        candidates = [s for s in all_sparks if s not in recent]
        if not candidates:
            candidates = all_sparks
        return str(rng.choice(candidates))

    def calculate_mid_probability(
        self,
        *,
        group_cfg: dict[str, Any],
        genre: dict[str, Any],
        now_local: datetime,
        pending_wishes: int,
    ) -> float:
        """基础权重 + 题材可展开度 + 灵感积压 >= 2 + 周五/周六加成。"""
        base = float(group_cfg.get("mid_series_weight", 0.20) or 0.0)
        p = base
        p += max(0.0, float(genre.get("expand_bonus", 0.0)))
        if int(pending_wishes) >= BACKLOG_THRESHOLD:
            p += BACKLOG_BONUS
        if self._is_weekend_slot(now_local):
            p += WEEKEND_MID_BONUS
        return max(0.0, min(1.0, p))

    def make_plan(
        self,
        *,
        group_cfg: dict[str, Any],
        now_local: datetime,
        pending_wishes: int,
        rng: random.Random,
        force_total_parts: int | None = None,
        recent_sparks: Iterable[str] = (),
    ) -> StoryPlan:
        genre = self.pick_genre(
            now_local=now_local,
            last_genre=str(group_cfg.get("last_genre") or ""),
            rng=rng,
        )
        spark = self.pick_spark(recent_sparks=recent_sparks, rng=rng)
        perspective = str(rng.choice(list(self.seeds["perspectives"])))
        probability = self.calculate_mid_probability(
            group_cfg=group_cfg,
            genre=genre,
            now_local=now_local,
            pending_wishes=pending_wishes,
        )

        last_was_series = bool(int(group_cfg.get("last_story_was_series", 0) or 0))
        forced_short = False
        mid_triggered = False

        if force_total_parts is not None:
            total_parts = int(force_total_parts)
            if total_parts not in (1, 2, 3):
                raise ValueError("force_total_parts 必须是 1–3")
            mid_triggered = total_parts >= 2
        elif last_was_series:
            # 防疲劳冷却：中篇结束后至少间隔 1 篇真正发完的短篇
            forced_short = True
            total_parts = 1
        else:
            mid_triggered = rng.random() < probability
            if mid_triggered:
                total_parts = 2 if rng.random() < DEFAULT_TWO_PART_PROBABILITY else 3
            else:
                total_parts = 1

        return StoryPlan(
            total_parts=total_parts,
            genre=str(genre.get("name", "")),
            genre_desc=str(genre.get("description", "")),
            spark=spark,
            perspective=perspective,
            mid_probability=probability,
            mid_triggered=mid_triggered,
            forced_short=forced_short,
        )

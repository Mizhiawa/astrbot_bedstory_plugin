"""LLM 故事生成：JSON 容错解析、严格校验、带错误原因的有限重试。"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping

from .config import PluginConfig
from .pools.prompts import (
    build_retry_feedback,
    build_style_memo_prompts,
    build_system_prompt,
    build_user_prompt,
    build_wish_distill_prompts,
    build_wish_query_prompts,
)

LOGGER = logging.getLogger(__name__)


class StoryValidationError(ValueError):
    """LLM 输出结构/字数/节数不符合契约。"""


class StoryGenerationError(RuntimeError):
    def __init__(self, message: str, *, attempts: int, errors: list[str]) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.errors = errors


@dataclass
class GenerationResult:
    story: dict[str, Any]
    attempts: int
    errors: list[str] = field(default_factory=list)


def _extract_fenced(text: str) -> str | None:
    match = re.search(r"```(?:json|JSON)?\s*\n?(.*?)```", text, flags=re.DOTALL)
    if match:
        return match.group(1).strip()
    return None


def parse_story_json(raw: Any) -> dict[str, Any]:
    """解析 LLM 返回，兼容 ```json 围栏与前后少量说明文字。"""
    if not isinstance(raw, str):
        raise StoryValidationError("模型返回不是文本")
    text = raw.replace("\ufeff", "").strip()
    if not text:
        raise StoryValidationError("模型返回为空")
    candidates: list[str] = [text]
    fenced = _extract_fenced(text)
    if fenced and fenced != text:
        candidates.append(fenced)
    first = text.find("{")
    last = text.rfind("}")
    if first != -1 and last > first:
        brace = text[first : last + 1]
        if brace not in candidates:
            candidates.append(brace)

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
            continue
        if isinstance(value, dict):
            return value
        last_error = StoryValidationError("JSON 顶层必须是对象")
    detail = f"：{last_error}" if last_error else ""
    raise StoryValidationError(f"无法解析为合法 JSON{detail}")


def _as_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise StoryValidationError(f"{field_name} 不能是布尔值")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    raise StoryValidationError(f"{field_name} 必须是整数")


def _need_nonempty_str(data: Mapping[str, Any], key: str) -> str:
    if key not in data:
        raise StoryValidationError(f"缺少字段 {key}")
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise StoryValidationError(f"字段 {key} 必须是非空字符串")
    return value.strip()


def _count_chars(paragraphs: Iterable[str]) -> int:
    joined = "".join(paragraphs)
    return len(re.sub(r"\s+", "", joined))


def _normalize_title(value: str) -> str:
    title = value.strip()
    match = re.fullmatch(r"《(.*)》", title, flags=re.DOTALL)
    if match:
        title = match.group(1).strip()
    if not title:
        raise StoryValidationError("title 不能为空")
    if "《" in title or "》" in title:
        raise StoryValidationError("title 不能包含书名号")
    return title


def _normalize_motifs(raw: Any, max_items: int = 5) -> list[str]:
    """容错解析可选的 motifs 意象/母题标签，缺失或异常时不阻断生成。"""
    if isinstance(raw, str):
        items: list[Any] = [p for p in re.split(r"[,，、\n]+", raw) if p.strip()]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    motifs: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = re.sub(r"\s+", " ", str(item or "")).strip()
        if not text or len(text) > 20 or text in seen:
            continue
        seen.add(text)
        motifs.append(text)
        if len(motifs) >= max_items:
            break
    return motifs


def validate_story(
    data: Any,
    *,
    expected_parts: int,
    offered_wish_ids: Iterable[int] = (),
    chapter_min_chars: int = 300,
    chapter_max_chars: int = 800,
) -> dict[str, Any]:
    """按第 5 节契约校验并返回规范化后的故事 dict。"""
    if not isinstance(data, dict):
        raise StoryValidationError("故事必须是 JSON 对象")

    required = ("title", "genre", "protagonist", "summary", "total_parts", "used_wish_ids", "parts")
    missing = [key for key in required if key not in data]
    if missing:
        raise StoryValidationError("缺少字段: " + ", ".join(missing))

    title = _normalize_title(_need_nonempty_str(data, "title"))
    genre = _need_nonempty_str(data, "genre")
    protagonist = _need_nonempty_str(data, "protagonist")
    summary = _need_nonempty_str(data, "summary")
    if len(summary) > 120:
        raise StoryValidationError(f"summary 过长（{len(summary)} 字），请控制在约 30 字")

    total_parts = _as_int(data.get("total_parts"), "total_parts")
    if total_parts < 1 or total_parts > 3:
        raise StoryValidationError(f"total_parts 必须在 1–3 之间，当前为 {total_parts}")
    if total_parts != int(expected_parts):
        raise StoryValidationError(
            f"total_parts 与期望节数不一致：期望 {expected_parts}，实际 {total_parts}"
        )

    raw_parts = data.get("parts")
    if not isinstance(raw_parts, list):
        raise StoryValidationError("parts 必须是数组")
    if len(raw_parts) != total_parts:
        raise StoryValidationError(
            f"len(parts) 必须等于 total_parts={total_parts}，实际为 {len(raw_parts)}"
        )

    offered_set: set[int] = set()
    offered_order: list[int] = []
    for raw_id in offered_wish_ids:
        try:
            wid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if wid not in offered_set:
            offered_set.add(wid)
            offered_order.append(wid)

    raw_used = data.get("used_wish_ids")
    if not isinstance(raw_used, list):
        raise StoryValidationError("used_wish_ids 必须是数组")
    used_ids: list[int] = []
    if offered_set:
        for raw_id in raw_used:
            try:
                wid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if wid in offered_set and wid not in used_ids:
                used_ids.append(wid)
        # 给了灵感但模型漏填/填错时，仍将本次取出的灵感绑定到故事，避免重复使用
        if not used_ids:
            used_ids = list(offered_order)
    # 未提供任何灵感时一律忽略模型自填的 id，防止凭空绑定未取出的愿望

    normalized_parts: list[dict[str, Any]] = []
    for index, raw_part in enumerate(raw_parts, start=1):
        if not isinstance(raw_part, dict):
            raise StoryValidationError(f"parts[{index}] 必须是对象")
        if "part_index" not in raw_part:
            raise StoryValidationError(f"parts[{index}] 缺少 part_index")
        part_index = _as_int(raw_part.get("part_index"), f"parts[{index}].part_index")
        if part_index != index:
            raise StoryValidationError(
                f"part_index 必须从 1 连续递增：第 {index} 个元素应为 {index}，实际为 {part_index}"
            )

        recap_raw = raw_part.get("recap", "")
        if recap_raw is None:
            recap_raw = ""
        if not isinstance(recap_raw, str):
            raise StoryValidationError(f"第 {part_index} 节 recap 必须是字符串")
        recap = recap_raw.strip()
        if part_index >= 2 and not recap:
            raise StoryValidationError(f"第 {part_index} 节 recap 不能为空")
        if part_index == 1:
            recap = ""

        raw_paragraphs = raw_part.get("paragraphs")
        if not isinstance(raw_paragraphs, list):
            raise StoryValidationError(f"第 {part_index} 节 paragraphs 必须是数组")
        paragraphs: list[str] = []
        for p_index, para in enumerate(raw_paragraphs, start=1):
            if not isinstance(para, str) or not para.strip():
                raise StoryValidationError(
                    f"第 {part_index} 节 paragraphs[{p_index}] 必须是非空字符串"
                )
            paragraphs.append(para.strip())
        if len(paragraphs) < 2:
            raise StoryValidationError(f"第 {part_index} 节至少需要 2 个自然段")

        char_count = _count_chars(paragraphs)
        if char_count < int(chapter_min_chars) or char_count > int(chapter_max_chars):
            raise StoryValidationError(
                f"第 {part_index} 节总字数（去空白）为 {char_count}，必须在 "
                f"{chapter_min_chars}–{chapter_max_chars} 字之间"
            )

        outro = _need_nonempty_str(raw_part, "outro")
        normalized_parts.append(
            {
                "part_index": part_index,
                "recap": recap,
                "paragraphs": paragraphs,
                "outro": outro,
            }
        )

    motifs = _normalize_motifs(data.get("motifs"))

    return {
        "title": title,
        "genre": genre,
        "protagonist": protagonist,
        "summary": summary,
        "motifs": motifs,
        "total_parts": total_parts,
        "used_wish_ids": used_ids,
        "parts": normalized_parts,
    }


ModelCall = Callable[[str, str], Awaitable[str]]
SearchTool = Callable[[str, int], Awaitable[str | None]]


async def research_wishes(
    *,
    wishes: list[dict[str, Any]],
    call_model: ModelCall,
    search_tool: SearchTool | None,
    max_queries: int = 2,
    max_results_per_query: int = 3,
    max_snippet_chars: int = 1600,
    max_notes_chars: int = 400,
    logger: logging.Logger | None = None,
) -> str:
    """仅在有群友点名且搜索工具可用时，按需检索角色/设定并提炼成简短防 OOC 速记。

    任何环节失败都静默降级返回空字符串，绝不阻断主故事生成。
    """
    if not wishes or search_tool is None:
        return ""
    log = logger or LOGGER
    try:
        q_sys, q_user = build_wish_query_prompts(wishes)
        raw_plan = await call_model(q_sys, q_user)
        plan_data = parse_story_json(raw_plan)
    except Exception as exc:
        log.debug("[bedstory] 灵感背景检索判定跳过: %s", exc)
        return ""

    raw_queries = plan_data.get("queries")
    if not isinstance(raw_queries, list):
        return ""
    queries: list[str] = []
    seen: set[str] = set()
    for item in raw_queries:
        q = re.sub(r"\s+", " ", str(item or "")).strip()
        if not q or len(q) > 80 or q in seen:
            continue
        seen.add(q)
        queries.append(q)
        if len(queries) >= max(1, int(max_queries)):
            break
    if not queries:
        return ""

    search_blocks: list[tuple[str, str]] = []
    for query in queries:
        try:
            raw_res = await search_tool(query, max_results_per_query)
        except Exception as exc:
            log.warning("[bedstory] 灵感检索调用失败（query=%s）: %s", query, exc)
            continue
        text = str(raw_res or "").strip()
        if not text or text.startswith("错误："):
            continue
        if len(text) > max_snippet_chars:
            text = text[:max_snippet_chars].rstrip() + "…"
        search_blocks.append((query, text))

    if not search_blocks:
        return ""

    try:
        d_sys, d_user = build_wish_distill_prompts(wishes, search_blocks)
        notes = str(await call_model(d_sys, d_user) or "").strip()
    except Exception as exc:
        log.warning("[bedstory] 灵感检索结果提炼失败，降级跳过: %s", exc)
        return ""

    if not notes or notes in {'""', "''", "无", "暂无", "空"}:
        return ""
    if len(notes) > max_notes_chars:
        notes = notes[:max_notes_chars].rstrip() + "…"
    log.info(
        "[bedstory] 灵感背景检索完成：查询 %d 条，提炼速记 %d 字",
        len(search_blocks),
        len(notes),
    )
    return notes


async def generate_style_memo(
    *,
    history: Iterable[Mapping[str, Any]],
    call_model: ModelCall,
    previous_memo: str = "",
    max_memo_chars: int = 240,
    logger: logging.Logger | None = None,
) -> str | None:
    """周期性自检近期故事的结构与套路惯性（支持结合旧备忘增量演化）；失败返回 None（保留旧缓存）。"""
    items = [dict(item) for item in history]
    if not items:
        return ""
    log = logger or LOGGER
    try:
        sys_prompt, user_prompt = build_style_memo_prompts(items, previous_memo=previous_memo)
        raw = str(await call_model(sys_prompt, user_prompt) or "").strip()
    except Exception as exc:
        log.warning("[bedstory] 长期叙事惯性自检失败，保留旧缓存: %s", exc)
        return None
    if not raw or raw in {'""', "''", "无", "暂无", "空", "没有明显惯性"}:
        return ""
    if len(raw) > max_memo_chars:
        raw = raw[:max_memo_chars].rstrip() + "…"
    log.info("[bedstory] 长期叙事惯性自检已刷新（基于 %d 篇，%d 字）", len(items), len(raw))
    return raw


class StoryGenerator:
    """负责拼 Prompt、可选按需查背景、调用模型、解析校验与最多 max_retries 次重试。"""

    def __init__(self, config: PluginConfig) -> None:
        self.config = config

    async def generate(
        self,
        *,
        plan: Any,
        story_date: str,
        persona_prompt: str | None,
        history: Iterable[Mapping[str, Any]],
        wishes: Iterable[Mapping[str, Any]],
        call_model: ModelCall,
        search_tool: SearchTool | None = None,
        long_term_motifs: Iterable[tuple[str, int]] = (),
        style_memo: str = "",
    ) -> GenerationResult:
        expected_parts = int(plan.total_parts)
        wish_list = [dict(w) for w in wishes]
        offered_ids = [int(w["id"]) for w in wish_list if w.get("id") is not None]
        wish_notes = ""
        if wish_list and search_tool is not None and self.config.wish_search_enabled:
            wish_notes = await research_wishes(
                wishes=wish_list,
                call_model=call_model,
                search_tool=search_tool,
            )
        system_prompt = build_system_prompt(
            persona_prompt,
            extra_cliche_names=self.config.extra_cliche_names,
            extra_cliche_tropes=self.config.extra_cliche_tropes,
            chapter_min_chars=self.config.chapter_min_chars,
            chapter_max_chars=self.config.chapter_max_chars,
            total_parts=expected_parts,
            has_wishes=bool(wish_list),
        )
        base_user_prompt = build_user_prompt(
            plan,
            story_date=story_date,
            history=list(history),
            wishes=wish_list,
            wish_notes=wish_notes,
            long_term_motifs=list(long_term_motifs),
            style_memo=style_memo,
        )
        errors: list[str] = []
        last_validation_error = ""
        max_attempts = max(1, int(self.config.max_retries) + 1)

        for attempt in range(1, max_attempts + 1):
            user_prompt = base_user_prompt
            if attempt > 1 and last_validation_error:
                user_prompt += build_retry_feedback(
                    last_validation_error,
                    expected_parts,
                    self.config.chapter_min_chars,
                    self.config.chapter_max_chars,
                )
            try:
                raw = await call_model(system_prompt, user_prompt)
            except Exception as exc:  # 网络/Provider 异常同样按次数重试，但不把报错塞给模型当校验反馈
                last_validation_error = ""
                errors.append(f"模型调用失败：{type(exc).__name__}: {exc}")
                continue
            try:
                data = parse_story_json(raw)
                story = validate_story(
                    data,
                    expected_parts=expected_parts,
                    offered_wish_ids=offered_ids,
                    chapter_min_chars=self.config.chapter_min_chars,
                    chapter_max_chars=self.config.chapter_max_chars,
                )
            except StoryValidationError as exc:
                last_validation_error = str(exc)
                errors.append(last_validation_error)
                continue
            return GenerationResult(story=story, attempts=attempt, errors=errors)

        summary = errors[-1] if errors else "未知错误"
        raise StoryGenerationError(
            f"故事生成失败（已尝试 {max_attempts} 次）：{summary}",
            attempts=max_attempts,
            errors=errors,
        )

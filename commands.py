"""指令解析：支持 @Bot + 指令、无前缀直接发送，以及 AstrBot 默认 / 前缀。

解析直接基于原始消息段，普通闲聊不会命中任何指令；命令词后必须是空白或消息结尾，
因此「许愿池真好玩」「当前连载进度」之类不会被误判。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

WISH_WORDS = {"许愿", "睡前许愿", "投喂"}
MEMBER_WORDS = {"故事回顾", "当前连载", "来个故事"}
ADMIN_WORD = "睡前故事"

ADMIN_HELP_TEXT = """【睡前故事管理指令】（仅 Bot 管理员）
睡前故事 开启 / 关闭
睡前故事 时间 <HH:MM>
睡前故事 最晚时间 <HH:MM>
睡前故事 致谢at 开启|关闭
睡前故事 状态
睡前故事 测试 [预览|发送]   （预览不推进进度；发送=正式立即发出今日一节）
睡前故事 跳过本节
睡前故事 重置连载
睡前故事 灵感列表
睡前故事 删除灵感 <ID>"""

MEMBER_HELP_TEXT = """【睡前故事】
许愿 <关键词>（别名：投喂 / 睡前许愿）—— 把灵感放进罐子
故事回顾 [1-10] —— 查看最近讲过的故事
当前连载 —— 查看连载进度与灵感罐
来个故事 —— 手动点播一篇临时短篇（需管理员开启）"""


@dataclass
class ParsedCommand:
    kind: str  # wish | history | current | manual_story | admin
    action: str
    arg: str = ""
    raw_word: str = ""

    @property
    def is_admin(self) -> bool:
        return self.kind == "admin"


def _segment_kind(seg: Any) -> str:
    return type(seg).__name__.lower()


def _parse_admin(rest: str) -> ParsedCommand:
    text = re.sub(r"\s+", " ", str(rest or "")).strip()
    if not text:
        return ParsedCommand("admin", "help")
    pieces = text.split(" ")
    head = pieces[0]
    tail = pieces[1:]
    tail_text = " ".join(tail).strip()

    if head == "开启":
        return ParsedCommand("admin", "enable")
    if head == "关闭":
        return ParsedCommand("admin", "disable")
    if head == "时间":
        return ParsedCommand("admin", "set_time", tail_text)
    if head == "最晚时间":
        return ParsedCommand("admin", "set_latest_time", tail_text)
    if head.lower() == "致谢at":
        return ParsedCommand("admin", "set_allow_at", tail_text)
    if head == "致谢" and tail and tail[0].lower() == "at":
        return ParsedCommand("admin", "set_allow_at", " ".join(tail[1:]).strip())
    if head == "状态":
        return ParsedCommand("admin", "status")
    if head == "测试":
        mode = (tail_text or "preview").lower()
        if mode in {"预览", "preview", ""}:
            mode = "preview"
        elif mode in {"发送", "正式", "send", "formal"}:
            mode = "send"
        return ParsedCommand("admin", "test", mode)
    if head == "跳过本节":
        return ParsedCommand("admin", "skip_part")
    if head == "重置连载":
        return ParsedCommand("admin", "reset_series")
    if head == "灵感列表":
        return ParsedCommand("admin", "list_wishes")
    if head == "删除灵感":
        return ParsedCommand("admin", "delete_wish", tail_text.lstrip("#").strip())
    if head.lower() in {"帮助", "help"}:
        return ParsedCommand("admin", "help")
    return ParsedCommand("admin", "unknown", text)


def _strip_leading_wake_prefix(body: str, wake_prefixes: Iterable[str] | None) -> str:
    prefixes: list[str] = ["/", "／"]
    for prefix in wake_prefixes or []:
        value = str(prefix or "")
        if value and value not in prefixes:
            prefixes.append(value)
    for prefix in sorted(prefixes, key=len, reverse=True):
        if body.startswith(prefix):
            return body[len(prefix) :].lstrip()
    return body


def parse_incoming(
    segments: Iterable[Any] | None,
    *,
    self_id: str = "",
    wake_prefixes: Iterable[str] | None = ("/",),
    fallback_text: str = "",
) -> ParsedCommand | None:
    """解析群消息指令；不匹配任何指令时返回 None（不干扰日常聊天）。"""
    segs = list(segments or [])
    if not segs and str(fallback_text or "").strip():
        text = str(fallback_text).strip()
        return _parse_text(text, wake_prefixes=wake_prefixes)

    first_text_idx: int | None = None
    for idx, seg in enumerate(segs):
        kind = _segment_kind(seg)
        if kind == "reply":
            continue
        if kind in ("at", "atall"):
            qq = str(getattr(seg, "qq", "") or "")
            if first_text_idx is None and qq and qq == str(self_id):
                continue
            # 命令前 @ 的是其他人：这条消息不是对 Bot 说的，避免误触发
            return None
        if kind == "plain":
            text = getattr(seg, "text", "")
            if isinstance(text, str) and text.strip():
                first_text_idx = idx
                break
            continue
        # 首段是图片 / 表情 / 引用以外的非文本组件
        return None

    if first_text_idx is None:
        return None

    text_parts: list[str] = []
    for seg in segs[first_text_idx:]:
        kind = _segment_kind(seg)
        if kind == "plain":
            text = str(getattr(seg, "text", "") or "")
            if text.strip():
                text_parts.append(text.strip())
        elif kind == "reply":
            continue
        elif kind in ("at", "atall"):
            # 指令后的 @ 不并入文本参数（例如「许愿 @某人 猫」只取文字部分）
            continue
        else:
            continue
    body = " ".join(text_parts).strip().lstrip("\ufeff")
    if not body:
        return None
    return _parse_text(body, wake_prefixes=wake_prefixes)


def is_admin_command(
    segments: Iterable[Any] | None,
    *,
    self_id: str = "",
    wake_prefixes: Iterable[str] | None = ("/",),
    fallback_text: str = "",
) -> bool:
    """供权限过滤器前置使用：仅当消息确实是一条「睡前故事 ...」管理指令时才进入权限判定。"""
    parsed = parse_incoming(
        segments,
        self_id=self_id,
        wake_prefixes=wake_prefixes,
        fallback_text=fallback_text,
    )
    return bool(parsed is not None and parsed.is_admin)


def _parse_text(text: str, *, wake_prefixes: Iterable[str] | None) -> ParsedCommand | None:
    body = str(text or "").lstrip("\ufeff").strip()
    if not body:
        return None
    body = _strip_leading_wake_prefix(body, wake_prefixes)
    body = body.strip()
    if not body:
        return None
    match = re.match(r"^(\S+)(?:\s+(.*))?$", body, flags=re.DOTALL)
    if not match:
        return None
    word = match.group(1)
    rest = re.sub(r"\s+", " ", match.group(2) or "").strip()

    if word in WISH_WORDS:
        return ParsedCommand("wish", "wish", rest, word)
    if word == "故事回顾":
        return ParsedCommand("history", "history", rest, word)
    if word == "当前连载":
        return ParsedCommand("current", "current", rest, word)
    if word == "来个故事":
        return ParsedCommand("manual_story", "manual_story", rest, word)
    if word == ADMIN_WORD:
        parsed = _parse_admin(rest)
        parsed.raw_word = word
        return parsed
    return None

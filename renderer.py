"""呈现层：引子 + @致谢、合并转发多节点组装、纯文本自动降级。

renderer 与 AstrBot 具体适配器解耦：通过 ComponentKit 生成消息链，
任何合并转发调用失败都会记录完整错误并降级为带空行分段的纯文本。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping


class DeliveryError(RuntimeError):
    """发送链返回 False 或无法完成投递。"""


@dataclass
class StoryView:
    title: str
    genre: str
    protagonist: str
    summary: str
    total_parts: int
    part_index: int
    recap: str
    paragraphs: list[str]
    outro: str
    intro_hook: str = ""
    contributors: list[dict[str, Any]] = field(default_factory=list)
    preview: bool = False


@dataclass
class DeliveryResult:
    mode: str  # forward | plain_fallback | plain
    forward_error: str = ""
    degraded: bool = False


def story_label(title: str, total_parts: int, part_index: int) -> str:
    if int(total_parts) > 1:
        return f"《{title}》（{part_index}/{total_parts}）"
    return f"《{title}》"


def make_story_view(
    story: Mapping[str, Any],
    part_index: int,
    *,
    contributors: Iterable[Mapping[str, Any]] | None = None,
    preview: bool = False,
) -> StoryView:
    parts = story.get("parts") or []
    total_parts = int(story.get("total_parts") or len(parts) or 1)
    idx = int(part_index)
    if idx < 1 or idx > len(parts):
        raise ValueError(f"part_index {idx} 超出故事节数范围 1–{len(parts)}")
    part = parts[idx - 1]
    paras = [str(p).strip() for p in (part.get("paragraphs") or []) if str(p).strip()]
    return StoryView(
        title=str(story.get("title") or "未命名故事"),
        genre=str(story.get("genre") or ""),
        protagonist=str(story.get("protagonist") or ""),
        summary=str(story.get("summary") or ""),
        total_parts=total_parts,
        part_index=idx,
        recap=str(part.get("recap") or "").strip(),
        paragraphs=paras,
        outro=str(part.get("outro") or "").strip(),
        intro_hook=str(story.get("intro_hook") or "").strip(),
        contributors=[dict(c) for c in (contributors or [])],
        preview=preview,
    )


def _group_contributors(contributors: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: list[dict[str, Any]] = []
    index_by_key: dict[str, int] = {}
    for item in contributors:
        uid = str(item.get("user_id") or "")
        name = str(item.get("user_name") or "群友").strip() or "群友"
        content = str(item.get("content") or "").strip()
        key = uid or f"name:{name}"
        if key not in index_by_key:
            index_by_key[key] = len(grouped)
            grouped.append({"user_id": uid, "user_name": name, "contents": []})
        if content:
            grouped[index_by_key[key]]["contents"].append(content)
    return grouped


def build_intro_segments(view: StoryView, allow_at: bool = True) -> list[dict[str, Any]]:
    """构造第一条普通消息的段列表：text / at 两类，不依赖首尾空白。"""
    label = story_label(view.title, view.total_parts, view.part_index)
    prefix = "【测试预览】" if view.preview else ""
    segments: list[dict[str, Any]] = []

    if view.part_index <= 1:
        hook = view.intro_hook.strip()
        lead = f"{prefix}{hook} " if hook else prefix
        segments.append({"type": "text", "text": f"{lead}今晚要讲的故事是{label}。"})
        groups = _group_contributors(view.contributors)
        for idx, group in enumerate(groups):
            lead_word = "也谢谢" if idx > 0 else "谢谢"
            quoted = "".join(f"「{c}」" for c in group["contents"])
            if not quoted:
                quoted = "「一个小小的念头」"
            if allow_at and group["user_id"]:
                segments.append({"type": "text", "text": f" {lead_word}"})
                segments.append(
                    {
                        "type": "at",
                        "qq": group["user_id"],
                        "name": group["user_name"],
                    }
                )
                segments.append({"type": "text", "text": f" 投喂的{quoted}灵感"})
            else:
                segments.append(
                    {
                        "type": "text",
                        "text": f" {lead_word} {group['user_name']} 投喂的{quoted}灵感",
                    }
                )
        if groups:
            segments.append({"type": "text", "text": "，这些小心思已经悄悄织进今晚的故事里啦。"})
        segments.append({"type": "text", "text": " 找个舒服的姿势，我们慢慢开始吧。"})
    else:
        segments.append(
            {
                "type": "text",
                "text": (
                    f"{prefix}晚上好呀，今晚继续讲{label}。"
                    "先把昨晚的前情轻轻接上，再慢慢往下听吧。"
                ),
            }
        )
    return segments


def split_paragraphs_into_nodes(
    paragraphs: Iterable[str], *, min_nodes: int = 2, max_nodes: int = 4
) -> list[str]:
    """把自然段整理成 2–4 个合并转发正文节点（尽量均衡字数）。"""
    paras = [str(p).strip() for p in paragraphs if str(p).strip()]
    if not paras:
        return []
    if len(paras) <= max_nodes:
        return paras

    n = len(paras)
    k = max(min_nodes, min(max_nodes, n))
    lengths = [len("".join(p.split())) for p in paras]
    prefix = [0]
    for length in lengths:
        prefix.append(prefix[-1] + length)

    inf = 10**18
    dp = [[inf] * (n + 1) for _ in range(k + 1)]
    prev = [[-1] * (n + 1) for _ in range(k + 1)]
    dp[0][0] = 0
    for groups in range(1, k + 1):
        for end in range(groups, n + 1):
            for split in range(groups - 1, end):
                if dp[groups - 1][split] >= inf:
                    continue
                cost = max(dp[groups - 1][split], prefix[end] - prefix[split])
                if cost < dp[groups][end]:
                    dp[groups][end] = cost
                    prev[groups][end] = split

    cuts: list[int] = []
    end = n
    for groups in range(k, 0, -1):
        split = prev[groups][end]
        cuts.append(split)
        end = split
    cuts.reverse()
    bounds = cuts + [n]
    nodes: list[str] = []
    for i in range(k):
        chunk = paras[bounds[i] : bounds[i + 1]]
        if chunk:
            nodes.append("\n\n".join(chunk))
    return nodes


def build_forward_node_texts(view: StoryView) -> list[str]:
    """节点 1：标题 +（第 2 节起）前情提要；中间 2–4 个正文节点；末节点：晚安结语。"""
    title_block = story_label(view.title, view.total_parts, view.part_index)
    if view.part_index >= 2 and view.recap:
        title_block += f"\n\n前情提要：{view.recap}"
    body_nodes = split_paragraphs_into_nodes(view.paragraphs, min_nodes=2, max_nodes=4)
    nodes = [title_block, *body_nodes]
    if view.outro:
        nodes.append(view.outro)
    return nodes


def build_plain_fallback_text(view: StoryView) -> str:
    """纯文本降级：标题 + 可选前情 + 段落空行分隔 + 晚安结语（内部空行，首尾无空白）。"""
    blocks: list[str] = [story_label(view.title, view.total_parts, view.part_index)]
    if view.part_index >= 2 and view.recap:
        blocks.append(f"前情提要：{view.recap}")
    blocks.extend(p.strip() for p in view.paragraphs if p.strip())
    if view.outro:
        blocks.append(view.outro.strip())
    return "\n\n".join(block for block in blocks if block)


def format_history_item(item: Mapping[str, Any]) -> str:
    title = str(item.get("title") or "未命名故事")
    total_parts = int(item.get("total_parts") or 1)
    suffix = f"（{total_parts} 节）" if total_parts > 1 else ""
    genre = str(item.get("genre") or "").strip() or "未分类"
    completed = str(item.get("completed_at") or "")[:10]
    summary = str(item.get("summary") or "").strip()
    header = f"《{title}》{suffix}"
    meta = " · ".join(part for part in (genre, completed) if part)
    return f"{header}\n{meta}\n{summary}".strip()


def build_history_forward_nodes(items: Iterable[Mapping[str, Any]]) -> list[str]:
    item_list = [dict(i) for i in items]
    nodes = [f"最近讲过的睡前故事（{len(item_list)} 篇）"]
    nodes.extend(format_history_item(item) for item in item_list)
    return nodes


def build_history_fallback_text(items: Iterable[Mapping[str, Any]]) -> str:
    item_list = [dict(i) for i in items]
    lines = [f"最近讲过的睡前故事（{len(item_list)} 篇）"]
    for index, item in enumerate(item_list, start=1):
        text = format_history_item(item)
        first, *rest = text.split("\n")
        block = f"{index}. {first}"
        if rest:
            block += "\n" + "\n".join(f"   {line}" for line in rest)
        lines.append(block)
    return "\n\n".join(lines)


class AstrBotComponentKit:
    """真实运行环境的消息组件工厂；延迟导入，避免测试环境必须安装 AstrBot。"""

    def __init__(self, *, Plain: Any, At: Any, Node: Any, Nodes: Any, MessageChain: Any) -> None:
        self.Plain = Plain
        self.At = At
        self.Node = Node
        self.Nodes = Nodes
        self.MessageChain = MessageChain

    @classmethod
    def create(cls) -> "AstrBotComponentKit":
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import At, Node, Nodes, Plain

        return cls(Plain=Plain, At=At, Node=Node, Nodes=Nodes, MessageChain=MessageChain)

    def text_chain(self, segments: list[dict[str, Any]]) -> Any:
        comps: list[Any] = []
        for seg in segments:
            if seg.get("type") == "at":
                comps.append(self.At(qq=str(seg.get("qq") or ""), name=str(seg.get("name") or "")))
            else:
                text = str(seg.get("text") or "")
                if text:
                    comps.append(self.Plain(text))
        return self.MessageChain(comps)

    def forward_chain(self, node_texts: list[str], nickname: str, uin: str) -> Any:
        nodes = [
            self.Node(
                content=[self.Plain(text)],
                name=str(nickname or "虹夏"),
                uin=str(uin or "0"),
            )
            for text in node_texts
        ]
        return self.MessageChain([self.Nodes(nodes)])

    def plain_chain(self, text: str) -> Any:
        return self.MessageChain([self.Plain(text)])


SendChain = Callable[[str, Any], Awaitable[Any]]


class StoryRenderer:
    def __init__(
        self,
        config: Any,
        *,
        kit: Any | None = None,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self._kit = kit
        self._sleep = sleep or asyncio.sleep
        self.logger = logger or logging.getLogger(__name__)

    @property
    def kit(self) -> Any:
        if self._kit is None:
            self._kit = AstrBotComponentKit.create()
        return self._kit

    @property
    def send_gap_seconds(self) -> float:
        return float(getattr(self.config, "send_gap_seconds", 1.2))

    async def _send(self, send_chain: SendChain, umo: str, chain: Any) -> None:
        result = await send_chain(umo, chain)
        if result is False:
            raise DeliveryError("发送接口返回 False（未找到可用平台会话）")

    async def deliver(
        self,
        umo: str,
        view: StoryView,
        *,
        nickname: str,
        uin: str,
        send_chain: SendChain,
        allow_at: bool = True,
    ) -> DeliveryResult:
        """先发人设引子，sleep 后发合并转发；合并转发失败时自动降级纯文本。"""
        intro_chain = self.kit.text_chain(build_intro_segments(view, allow_at=allow_at))
        await self._send(send_chain, umo, intro_chain)
        await self._sleep(self.send_gap_seconds)

        try:
            forward_chain = self.kit.forward_chain(
                build_forward_node_texts(view), nickname=nickname, uin=uin
            )
        except Exception:
            self.logger.exception("合并转发消息链组装失败，将降级为纯文本")
            forward_error = "合并转发消息链组装失败"
            forward_chain = None
        else:
            forward_error = ""
            try:
                await self._send(send_chain, umo, forward_chain)
                return DeliveryResult(mode="forward")
            except Exception as exc:
                forward_error = f"{type(exc).__name__}: {exc}"
                self.logger.exception("合并转发发送失败，自动降级为纯文本")

        fallback_chain = self.kit.plain_chain(build_plain_fallback_text(view))
        await self._send(send_chain, umo, fallback_chain)
        return DeliveryResult(
            mode="plain_fallback",
            forward_error=forward_error or "合并转发失败",
            degraded=True,
        )

    async def deliver_history(
        self,
        umo: str,
        items: Iterable[Mapping[str, Any]],
        *,
        nickname: str,
        uin: str,
        send_chain: SendChain,
    ) -> DeliveryResult:
        item_list = [dict(i) for i in items]
        forward_error = ""
        try:
            forward_chain = self.kit.forward_chain(
                build_history_forward_nodes(item_list), nickname=nickname, uin=uin
            )
            await self._send(send_chain, umo, forward_chain)
            return DeliveryResult(mode="forward")
        except Exception as exc:
            forward_error = f"{type(exc).__name__}: {exc}"
            self.logger.exception("故事回顾合并转发失败，降级为纯文本")
        fallback_chain = self.kit.plain_chain(build_history_fallback_text(item_list))
        await self._send(send_chain, umo, fallback_chain)
        return DeliveryResult(
            mode="plain_fallback",
            forward_error=forward_error or "合并转发失败",
            degraded=True,
        )

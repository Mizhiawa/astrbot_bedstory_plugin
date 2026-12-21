from __future__ import annotations

import logging

import pytest

from helpers import FakeKit, SendRecorder, build_story_dict, make_config
from astrbot_bedstory_plugin.renderer import (
    DeliveryError,
    StoryRenderer,
    build_forward_node_texts,
    build_history_fallback_text,
    build_history_forward_nodes,
    build_intro_segments,
    build_plain_fallback_text,
    format_history_item,
    make_story_view,
    split_paragraphs_into_nodes,
    story_label,
)


def make_renderer(fail_forward: bool = False, fail_plain: bool = False, gap: float = 1.2):
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    cfg = make_config(send_gap_seconds=gap)
    renderer = StoryRenderer(
        cfg,
        kit=FakeKit(),
        sleep=fake_sleep,
        logger=logging.getLogger("test.renderer"),
    )
    recorder = SendRecorder(fail_forward=fail_forward, fail_plain=fail_plain)
    return renderer, recorder, sleeps


def test_story_label_single_and_series():
    assert story_label("今晚的灯", 1, 1) == "《今晚的灯》"
    assert story_label("今晚的灯", 3, 2) == "《今晚的灯》（2/3）"


def test_split_paragraphs_into_2_to_4_nodes_preserves_order_and_text():
    assert split_paragraphs_into_nodes(["甲", "乙"]) == ["甲", "乙"]
    four = ["一", "二", "三", "四"]
    assert split_paragraphs_into_nodes(four) == four

    long_paras = [f"段落{i}" + "文" * (i * 10) for i in range(1, 9)]
    nodes = split_paragraphs_into_nodes(long_paras, min_nodes=2, max_nodes=4)
    assert 2 <= len(nodes) <= 4
    assert len(nodes) == 4
    assert "\n\n".join(nodes) == "\n\n".join(long_paras)
    flat = "\n\n".join(nodes)
    positions = [flat.index(p) for p in long_paras]
    assert positions == sorted(positions)


def test_forward_nodes_have_title_recap_body_and_outro():
    story = build_story_dict(total_parts=3, part_chars=420, paragraph_count=6)
    view = make_story_view(story, 2)
    nodes = build_forward_node_texts(view)
    assert nodes[0].startswith("《今晚的灯》（2/3）")
    assert "前情提要：" in nodes[0]
    assert "旧书店" in nodes[0]
    body_nodes = nodes[1:-1]
    assert 2 <= len(body_nodes) <= 4
    assert nodes[-1] == story["parts"][1]["outro"]
    assert nodes[0] != story_label(view.title, view.total_parts, view.part_index)  # 第2节带 recap

    single_view = make_story_view(story, 1)
    single_nodes = build_forward_node_texts(single_view)
    assert single_nodes[0] == "《今晚的灯》（1/3）"
    assert "前情提要" not in single_nodes[0]


def test_plain_fallback_text_keeps_blank_line_paragraph_separation():
    story = build_story_dict(total_parts=3)
    story["parts"][1]["paragraphs"] = ["第一段。", "第二段。", "第三段。"]
    view = make_story_view(story, 2)
    text = build_plain_fallback_text(view)
    assert text == text.strip()
    blocks = text.split("\n\n")
    assert blocks[0] == "《今晚的灯》（2/3）"
    assert blocks[1].startswith("前情提要：")
    assert blocks[2:5] == ["第一段。", "第二段。", "第三段。"]
    assert blocks[5] == story["parts"][1]["outro"]
    # 单篇无 recap，标题后直接是正文与结语
    single_text = build_plain_fallback_text(make_story_view(build_story_dict(total_parts=1), 1))
    single_blocks = single_text.split("\n\n")
    assert single_blocks[0] == "《今晚的灯》"
    assert "前情提要" not in single_text
    assert single_blocks[-1].startswith("晚安")


def test_intro_is_compact_emoji_title_and_contributors_without_greetings():
    story = build_story_dict(total_parts=3)
    contributors = [
        {"wish_id": 1, "user_id": "20001", "user_name": "小满", "content": "会打瞌睡的邮差"},
        {"wish_id": 2, "user_id": "20001", "user_name": "小满", "content": "雨夜旧书店"},
        {"wish_id": 3, "user_id": "20002", "user_name": "阿树", "content": "旧楼梯的晚风"},
    ]
    view = make_story_view(story, 1, contributors=contributors)
    segs = build_intro_segments(view, allow_at=True)
    assert segs[0] == {"type": "text", "text": "🌙 《今晚的灯》（1/3）"}
    ats = [s for s in segs if s["type"] == "at"]
    assert [a["qq"] for a in ats] == ["20001", "20002"]  # 同一投喂者合并一次 @
    joined = "".join(s.get("text", "") for s in segs)
    assert joined.startswith("🌙 《今晚的灯》（1/3）\n灵感来自 ")
    assert "「会打瞌睡的邮差」「雨夜旧书店」" in joined
    assert "「旧楼梯的晚风」" in joined
    for removed in ("晚上好", "谢谢", "今晚要讲的故事", "找个舒服", "悄悄织进", "放轻松"):
        assert removed not in joined

    no_at_segs = build_intro_segments(view, allow_at=False)
    assert not any(s["type"] == "at" for s in no_at_segs)
    no_at_text = "".join(s.get("text", "") for s in no_at_segs)
    assert no_at_text == (
        "🌙 《今晚的灯》（1/3）\n灵感来自 "
        "小满「会打瞌睡的邮差」「雨夜旧书店」、阿树「旧楼梯的晚风」"
    )

    later = make_story_view(story, 2, contributors=contributors)
    later_segs = build_intro_segments(later, allow_at=True)
    assert later_segs == [{"type": "text", "text": "🌙 《今晚的灯》（2/3）"}]

    single_segs = build_intro_segments(make_story_view(build_story_dict(total_parts=1), 1))
    assert single_segs == [{"type": "text", "text": "🌙 《今晚的灯》"}]

    preview_view = make_story_view(story, 1, preview=True)
    preview_segs = build_intro_segments(preview_view)
    assert preview_segs == [{"type": "text", "text": "【测试预览】🌙 《今晚的灯》（1/3）"}]


@pytest.mark.asyncio
async def test_deliver_sends_intro_sleeps_then_forward_with_bot_nickname():
    renderer, recorder, sleeps = make_renderer()
    story = build_story_dict(total_parts=1)
    view = make_story_view(story, 1)
    result = await renderer.deliver(
        "aiocqhttp:GroupMessage:123",
        view,
        nickname="虹夏",
        uin="10001",
        send_chain=recorder,
        allow_at=True,
    )
    assert result.mode == "forward" and not result.degraded
    assert [m[1]["kind"] for m in recorder.messages] == ["intro", "forward"]
    forward = recorder.messages[1][1]
    assert forward["nickname"] == "虹夏" and forward["uin"] == "10001"
    assert forward["nodes"][0] == "《今晚的灯》"
    assert 2 <= len(forward["nodes"][1:-1]) <= 4
    assert forward["nodes"][-1] == story["parts"][0]["outro"]
    assert sleeps == [1.2]


@pytest.mark.asyncio
async def test_forward_failure_auto_degrades_to_plain_text_with_paragraphs():
    renderer, recorder, sleeps = make_renderer(fail_forward=True)
    story = build_story_dict(total_parts=2)
    story["parts"][1]["paragraphs"] = ["第一段。", "第二段。", "第三段。"]
    view = make_story_view(story, 2)
    result = await renderer.deliver(
        "aiocqhttp:GroupMessage:123",
        view,
        nickname="虹夏",
        uin="10001",
        send_chain=recorder,
    )
    assert result.mode == "plain_fallback"
    assert result.degraded is True
    assert "simulated forward failure" in result.forward_error
    assert [m[1]["kind"] for m in recorder.messages] == ["intro", "plain"]
    # 尝试过合并转发，且只 sleep 了一次（引子与第二条消息之间）
    assert [c[1]["kind"] for c in recorder.attempts] == ["intro", "forward", "plain"]
    assert sleeps == [1.2]
    plain_text = recorder.messages[1][1]["text"]
    blocks = plain_text.split("\n\n")
    assert blocks[0] == "《今晚的灯》（2/2）"
    assert blocks[1].startswith("前情提要：")
    assert blocks[2:5] == ["第一段。", "第二段。", "第三段。"]
    assert blocks[5] == story["parts"][1]["outro"]
    assert plain_text == plain_text.strip()


@pytest.mark.asyncio
async def test_forward_send_chain_returning_false_also_degrades():
    renderer, recorder, _sleeps = make_renderer()
    recorder.return_false_on.add("forward")
    result = await renderer.deliver(
        "aiocqhttp:GroupMessage:123",
        make_story_view(build_story_dict(total_parts=1), 1),
        nickname="虹夏",
        uin="10001",
        send_chain=recorder,
    )
    assert result.mode == "plain_fallback"
    assert [m[1]["kind"] for m in recorder.messages] == ["intro", "plain"]


@pytest.mark.asyncio
async def test_intro_failure_or_plain_fallback_failure_raises_delivery_error():
    renderer, recorder, _sleeps = make_renderer()
    recorder.return_false_on.add("intro")
    with pytest.raises(DeliveryError):
        await renderer.deliver(
            "umo",
            make_story_view(build_story_dict(), 1),
            nickname="虹夏",
            uin="10001",
            send_chain=recorder,
        )
    assert recorder.messages == []

    renderer2, recorder2, _sleeps2 = make_renderer(fail_forward=True, fail_plain=True)
    with pytest.raises(RuntimeError, match="simulated plain failure"):
        await renderer2.deliver(
            "umo",
            make_story_view(build_story_dict(), 1),
            nickname="虹夏",
            uin="10001",
            send_chain=recorder2,
        )


@pytest.mark.asyncio
async def test_history_forward_and_fallback():
    items = [
        {
            "title": "今晚的灯",
            "genre": "治愈微童话",
            "total_parts": 1,
            "summary": "一只失眠的猫在雨夜旧书店里遇见小灯。",
            "completed_at": "2026-12-16T23:00:00+08:00",
        },
        {
            "title": "慢五分钟的钟",
            "genre": "轻脑洞 / 软科幻",
            "total_parts": 3,
            "summary": "旧钟表里住着总慢五分钟的精灵。",
            "completed_at": "2026-12-18T23:00:00+08:00",
        },
    ]
    nodes = build_history_forward_nodes(items)
    assert nodes[0].startswith("最近讲过的睡前故事（2 篇）")
    assert "《今晚的灯》" in nodes[1]
    assert "《慢五分钟的钟》（3 节）" in nodes[2]
    assert "2026-12-18" in nodes[2]
    assert "轻脑洞 / 软科幻" in nodes[2]
    fallback = build_history_fallback_text(items)
    assert "1. 《今晚的灯》" in fallback and "2. 《慢五分钟的钟》（3 节）" in fallback
    assert format_history_item(items[0]).startswith("《今晚的灯》")

    renderer, recorder, _sleeps = make_renderer()
    result = await renderer.deliver_history(
        "umo", items, nickname="虹夏", uin="10001", send_chain=recorder
    )
    assert result.mode == "forward"
    assert [m[1]["kind"] for m in recorder.messages] == ["forward"]
    assert len(recorder.messages[0][1]["nodes"]) == 3

    renderer2, recorder2, _sleeps2 = make_renderer(fail_forward=True)
    result2 = await renderer2.deliver_history(
        "umo", items, nickname="虹夏", uin="10001", send_chain=recorder2
    )
    assert result2.mode == "plain_fallback" and result2.degraded
    assert [m[1]["kind"] for m in recorder2.messages] == ["plain"]
    assert "《慢五分钟的钟》（3 节）" in recorder2.messages[0][1]["text"]

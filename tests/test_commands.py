from __future__ import annotations

from dataclasses import dataclass

import pytest

from astrbot_bedstory_plugin.commands import is_admin_command, parse_incoming


@dataclass
class Plain:
    text: str


@dataclass
class At:
    qq: str
    name: str = ""


@dataclass
class Reply:
    id: str = "1"


@dataclass
class Image:
    file: str = "x"


SELF_ID = "999000"


def parse(segments=None, **kwargs):
    return parse_incoming(segments, self_id=SELF_ID, **kwargs)


@pytest.mark.parametrize(
    "text, expected_kind, expected_arg",
    [
        ("许愿 失眠的猫", "wish", "失眠的猫"),
        ("许愿    失眠的猫", "wish", "失眠的猫"),
        ("许愿\n失眠的猫", "wish", "失眠的猫"),
        ("睡前许愿 失眠的猫", "wish", "失眠的猫"),
        ("投喂 旧楼梯的晚风", "wish", "旧楼梯的晚风"),
        ("许愿", "wish", ""),
        ("故事回顾", "history", ""),
        ("故事回顾 3", "history", "3"),
        ("当前连载", "current", ""),
        ("来个故事", "manual_story", ""),
    ],
)
def test_member_commands_unprefixed(text, expected_kind, expected_arg):
    parsed = parse([Plain(text)])
    assert parsed is not None
    assert parsed.kind == expected_kind
    assert parsed.arg == expected_arg


@pytest.mark.parametrize(
    "text",
    [
        "/许愿 失眠的猫",
        "／许愿 失眠的猫",
        "  /许愿 失眠的猫  ",
    ],
)
def test_member_commands_with_default_slash_prefix(text):
    parsed = parse([Plain(text)], wake_prefixes=["/"])
    assert parsed is not None and parsed.kind == "wish" and parsed.arg == "失眠的猫"


def test_custom_wake_prefix_and_at_bot_variants():
    parsed = parse([Plain("!许愿 失眠的猫")], wake_prefixes=["/", "!"])
    assert parsed is not None and parsed.arg == "失眠的猫"

    parsed = parse([At(qq=SELF_ID, name="虹夏"), Plain("许愿 失眠的猫")])
    assert parsed is not None and parsed.kind == "wish" and parsed.arg == "失眠的猫"

    parsed = parse([At(qq=SELF_ID), Plain(" /睡前故事 状态")])
    assert parsed is not None and parsed.kind == "admin" and parsed.action == "status"

    parsed = parse([Reply(id="5"), At(qq=SELF_ID), Plain("许愿 失眠的猫")])
    assert parsed is not None and parsed.kind == "wish"

    # 明确 @ 其他人时不抢话
    assert parse([At(qq="888888"), Plain("许愿 失眠的猫")]) is None
    assert parse([Reply(id="5"), At(qq="888888"), Plain("许愿 失眠的猫")]) is None
    assert parse([Image(), Plain("许愿 失眠的猫")]) is None


@pytest.mark.parametrize(
    "text",
    [
        "许愿池真好玩",
        "许愿，失眠的猫",
        "当前连载进度",
        "故事回顾一下吧",
        "来个故事吧",
        "睡前故事状态",
        "今天讲个故事",
    ],
)
def test_ordinary_chat_is_not_misdetected(text):
    assert parse([Plain(text)]) is None


@pytest.mark.parametrize(
    "text, action, arg",
    [
        ("睡前故事 开启", "enable", ""),
        ("睡前故事 关闭", "disable", ""),
        ("睡前故事 时间 23:10", "set_time", "23:10"),
        ("睡前故事 最晚时间 23:55", "set_latest_time", "23:55"),
        ("睡前故事 致谢at 开启", "set_allow_at", "开启"),
        ("睡前故事 致谢at 关闭", "set_allow_at", "关闭"),
        ("睡前故事 致谢AT 关闭", "set_allow_at", "关闭"),
        ("睡前故事 致谢 at 开启", "set_allow_at", "开启"),
        ("睡前故事 状态", "status", ""),
        ("睡前故事 测试", "test", "preview"),
        ("睡前故事 测试 预览", "test", "preview"),
        ("睡前故事 测试 发送", "test", "send"),
        ("睡前故事 测试 正式", "test", "send"),
        ("睡前故事 跳过本节", "skip_part", ""),
        ("睡前故事 重置连载", "reset_series", ""),
        ("睡前故事 灵感列表", "list_wishes", ""),
        ("睡前故事 删除灵感 12", "delete_wish", "12"),
        ("睡前故事 删除灵感 #12", "delete_wish", "12"),
        ("睡前故事", "help", ""),
        ("/睡前故事 帮助", "help", ""),
        ("睡前故事 乱写", "unknown", "乱写"),
    ],
)
def test_admin_commands(text, action, arg):
    parsed = parse([Plain(text)])
    assert parsed is not None
    assert parsed.is_admin
    assert parsed.action == action
    assert parsed.arg == arg


def test_segments_with_trailing_at_or_empty_plain_are_joined_safely():
    parsed = parse([Plain("   "), Plain("许愿 "), At(qq="777"), Plain("失眠的猫")])
    assert parsed is not None and parsed.kind == "wish"
    assert parsed.arg == "失眠的猫"

    parsed2 = parse([Plain("睡前故事"), Plain("状态")])
    assert parsed2 is not None and parsed2.action == "status"


def test_is_admin_command_prefilter_only_matches_admin_commands():
    # 权限过滤器前置：普通聊天与群友指令都必须返回 False，避免触发权限不足提示
    assert is_admin_command([Plain("睡前故事 状态")], self_id=SELF_ID) is True
    assert is_admin_command([At(qq=SELF_ID), Plain("/睡前故事 开启")], self_id=SELF_ID) is True
    assert is_admin_command([Plain("你好呀")], self_id=SELF_ID) is False
    assert is_admin_command([Plain("许愿 失眠的猫")], self_id=SELF_ID) is False
    assert is_admin_command([Plain("睡前故事状态")], self_id=SELF_ID) is False
    assert is_admin_command([At(qq="888888"), Plain("睡前故事 状态")], self_id=SELF_ID) is False
    assert is_admin_command([Plain("睡前故事 状态")], self_id=SELF_ID, wake_prefixes=["!"]) is True
    assert is_admin_command([Plain("!睡前故事 状态")], self_id=SELF_ID, wake_prefixes=["!"]) is True


def test_empty_segments_can_use_fallback_text():
    parsed = parse([], fallback_text="睡前许愿 慢五分钟的钟")
    assert parsed is not None and parsed.kind == "wish" and parsed.arg == "慢五分钟的钟"
    assert parse([], fallback_text="普通聊天") is None
    assert parse([]) is None

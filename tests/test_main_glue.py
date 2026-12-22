from __future__ import annotations

import importlib
import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import build_story_dict

GROUP_ID = "123456789"
UMO = "aiocqhttp:GroupMessage:123456789"
SELF_ID = "999000"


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


class MessageChain:
    def __init__(self, chain=None):
        self.chain = list(chain or [])


class Node:
    def __init__(self, content, name="", uin="0", **_):
        self.content = list(content)
        self.name = name
        self.uin = str(uin)


class Nodes:
    def __init__(self, nodes, **_):
        self.nodes = list(nodes)


class FakeLLMResponse:
    def __init__(self, text: str):
        self.completion_text = text


class FakeBot:
    def __init__(self, login_info):
        self.login_info = login_info
        self.actions: list[str] = []

    async def call_action(self, action: str):
        self.actions.append(action)
        if action == "get_login_info":
            return self.login_info
        return None


class FakePlatform:
    def __init__(self, login_info):
        self.bot = FakeBot(login_info)
        self.client_self_id = "10001"

    def meta(self):
        return SimpleNamespace(id="aiocqhttp", name="aiocqhttp")


class FakePersonaManager:
    def __init__(self, result=None, exc: Exception | None = None):
        self.result = result
        self.exc = exc
        self.calls: list[tuple] = []

    async def get_default_persona_v3(self, umo=None):
        self.calls.append((umo,))
        if self.exc is not None:
            raise self.exc
        return self.result


class FakeContext:
    def __init__(self, persona_result, login_info, llm_text: str):
        self.config = {"wake_prefix": ["/"]}
        self.persona_manager = FakePersonaManager(persona_result)
        self.platform_manager = SimpleNamespace(platform_insts=[FakePlatform(login_info)])
        self.provider_calls: list[str] = []
        self.llm_calls: list[dict] = []
        self.sent: list[tuple[str, MessageChain]] = []
        self.llm_text = llm_text
        self.provider_error: Exception | None = None

    def get_config(self, umo=None):
        return self.config

    async def get_current_chat_provider_id(self, umo: str):
        self.provider_calls.append(umo)
        if self.provider_error is not None:
            raise self.provider_error
        return "prov-default"

    async def llm_generate(self, **kwargs):
        self.llm_calls.append(kwargs)
        return FakeLLMResponse(self.llm_text)

    async def send_message(self, session, message_chain):
        self.sent.append((session, message_chain))
        return True


class FakeEvent:
    def __init__(
        self,
        segments,
        *,
        group_id: str = GROUP_ID,
        sender_id: str = "20001",
        sender_name: str = "小满",
        role: str = "member",
    ):
        self._segments = list(segments)
        self._group_id = group_id
        self._sender_id = sender_id
        self._sender_name = sender_name
        self.role = role
        self.sent: list[MessageChain] = []
        self.stopped = False
        self.llm_flag = None
        self.unified_msg_origin = (
            f"aiocqhttp:GroupMessage:{GROUP_ID}" if group_id else "aiocqhttp:FriendMessage:30001"
        )

    def get_group_id(self):
        return self._group_id

    def get_self_id(self):
        return SELF_ID

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return self._sender_name

    def get_messages(self):
        return self._segments

    def get_message_str(self):
        return " ".join(s.text for s in self._segments if isinstance(s, Plain))

    def is_admin(self):
        return self.role == "admin"

    async def send(self, chain: MessageChain):
        self.sent.append(chain)

    def should_call_llm(self, value: bool):
        self.llm_flag = value

    def stop_event(self):
        self.stopped = True

    def texts(self) -> list[str]:
        out: list[str] = []
        for chain in self.sent:
            for comp in chain.chain:
                if isinstance(comp, Plain):
                    out.append(comp.text)
        return out


def install_fake_astrbot(monkeypatch, tmp_path: Path, *, llm_text: str | None = None):
    """注入最小 AstrBot 模块垫片，导入真实 main.py 验证插件胶水层。"""
    if llm_text is None:
        llm_text = json.dumps(build_story_dict(total_parts=1), ensure_ascii=False)

    astrbot_mod = types.ModuleType("astrbot")
    astrbot_mod.__path__ = []
    api_mod = types.ModuleType("astrbot.api")
    api_mod.__path__ = []
    comp_mod = types.ModuleType("astrbot.api.message_components")
    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.__path__ = []
    filter_mod = types.ModuleType("astrbot.api.event.filter")
    star_mod = types.ModuleType("astrbot.api.star")

    class AstrBotConfig(dict):
        pass

    class CustomFilter:
        def __init__(self, raise_error=True, **kwargs):
            self.raise_error = raise_error

    class _EventMessageType:
        ALL = "ALL"
        GROUP_MESSAGE = "GROUP_MESSAGE"
        PRIVATE_MESSAGE = "PRIVATE_MESSAGE"

    class _PermissionType:
        ADMIN = "ADMIN"
        MEMBER = "MEMBER"

    def _add_filter(fn, item):
        filters = list(getattr(fn, "__test_filters__", []))
        filters.append(item)
        fn.__test_filters__ = filters
        return fn

    def event_message_type(event_type, **kwargs):
        def deco(fn):
            return _add_filter(fn, ("event_message_type", event_type))

        return deco

    def custom_filter(filter_cls, *args, **kwargs):
        def deco(fn):
            return _add_filter(fn, ("custom_filter", filter_cls))

        return deco

    def permission_type(permission, **kwargs):
        def deco(fn):
            return _add_filter(fn, ("permission_type", permission))

        return deco

    class AstrMessageEvent:
        pass

    filter_mod.CustomFilter = CustomFilter
    filter_mod.EventMessageType = _EventMessageType
    filter_mod.PermissionType = _PermissionType
    filter_mod.event_message_type = event_message_type
    filter_mod.custom_filter = custom_filter
    filter_mod.permission_type = permission_type

    comp_mod.Plain = Plain
    comp_mod.At = At
    comp_mod.Node = Node
    comp_mod.Nodes = Nodes

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = filter_mod

    class Star:
        def __init__(self, context):
            self.context = context
            self.logger = SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                debug=lambda *a, **k: None,
                error=lambda *a, **k: None,
                exception=lambda *a, **k: None,
            )

    class StarTools:
        data_root: Path | None = None

        @classmethod
        def get_data_dir(cls, plugin_name=None):
            assert plugin_name == "astrbot_bedstory_plugin"
            root = cls.data_root or tmp_path
            path = root / plugin_name
            path.mkdir(parents=True, exist_ok=True)
            return path

    class Context:
        pass

    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.StarTools = StarTools

    api_mod.AstrBotConfig = AstrBotConfig
    api_mod.message_components = comp_mod
    astrbot_mod.api = api_mod

    for name, mod in {
        "astrbot": astrbot_mod,
        "astrbot.api": api_mod,
        "astrbot.api.message_components": comp_mod,
        "astrbot.api.event": event_mod,
        "astrbot.api.event.filter": filter_mod,
        "astrbot.api.star": star_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    sys.modules.pop("astrbot_bedstory_plugin.main", None)
    main = importlib.import_module("astrbot_bedstory_plugin.main")

    # 避免后台循环在胶水测试里按真实时钟并发跑调度；调度器自身已由 test_flow 覆盖
    from astrbot_bedstory_plugin import scheduler as scheduler_mod

    async def _noop_start(self):
        return None

    monkeypatch.setattr(scheduler_mod.BedtimeScheduler, "start", _noop_start)

    ctx = FakeContext(
        persona_result={"prompt": "你是虹夏，温柔细心，夜里声音软软的。"},
        login_info={"user_id": 10001, "nickname": "虹夏Bot"},
        llm_text=llm_text,
    )
    config = {
        "timezone": "Asia/Shanghai",
        "default_send_time": "23:00",
        "latest_send_time": "23:50",
        "schedule_jitter_min": 0,
        "schedule_jitter_max": 0,
        "send_gap_seconds": 1.2,
        "generation_retry_backoff_seconds": 0,
        "wish_max_length": 30,
        "wish_daily_limit": 2,
    }
    plugin = main.BedstoryPlugin(ctx, AstrBotConfig(config))
    return main, plugin, ctx


@pytest.mark.asyncio
async def test_main_glue_commands_persona_provider_and_permissions(tmp_path, monkeypatch):
    main, plugin, ctx = install_fake_astrbot(monkeypatch, tmp_path)
    try:
        # 管理员监听的过滤器注册顺序：普通消息在 AdminCommandFilter 就被排除，不会触发权限提示
        filters = getattr(main.BedstoryPlugin.on_admin_message, "__test_filters__")
        assert [name for name, _ in filters] == [
            "event_message_type",
            "custom_filter",
            "permission_type",
        ]
        custom_cls = filters[1][1]
        admin_filter = custom_cls()
        assert admin_filter.filter(
            FakeEvent([Plain("睡前故事 状态")], role="member"), {"wake_prefix": ["/"]}
        ) is True
        assert admin_filter.filter(
            FakeEvent([Plain("大家好")], role="member"), {"wake_prefix": ["/"]}
        ) is False
        assert admin_filter.filter(
            FakeEvent([Plain("许愿 失眠的猫")], role="member"), {"wake_prefix": ["/"]}
        ) is False

        await plugin.initialize()
        assert Path(tmp_path / "astrbot_bedstory_plugin" / "bedtime_story.db").exists()

        # 人格读取：dict -> prompt；异常回退内置虹夏；对象属性也兼容
        prompt = await plugin._get_persona_prompt("umo")
        assert "虹夏" in prompt and "温柔细心" in prompt
        ctx.persona_manager.result = SimpleNamespace(prompt="对象人格")
        assert await plugin._get_persona_prompt("umo") == "对象人格"
        ctx.persona_manager.exc = RuntimeError("persona broken")
        fallback = await plugin._get_persona_prompt("umo")
        assert "温柔、细心体贴" in fallback

        # Bot 昵称：get_login_info 缓存 + 配置覆盖
        nick, uin = await plugin._resolve_bot_identity(GROUP_ID, UMO)
        assert (nick, uin) == ("虹夏Bot", "10001")
        bot = ctx.platform_manager.platform_insts[0].bot
        assert bot.actions == ["get_login_info"]
        await plugin._resolve_bot_identity(GROUP_ID, UMO)
        assert bot.actions == ["get_login_info"]  # 命中缓存
        plugin.config.bot_nickname = "小虹"
        assert await plugin._resolve_bot_identity(GROUP_ID, UMO) == ("小虹", "10001")

        # LLM 调用：留空复用当前会话 Provider；配置后优先指定 Provider
        story_json = json.dumps(build_story_dict(total_parts=1), ensure_ascii=False)
        ctx.llm_text = story_json
        text = await plugin._call_model(UMO, "SYS", "USER")
        assert text == story_json
        assert ctx.provider_calls == [UMO]
        assert ctx.llm_calls[-1]["chat_provider_id"] == "prov-default"
        assert ctx.llm_calls[-1]["system_prompt"] == "SYS"
        assert ctx.llm_calls[-1]["prompt"] == "USER"
        assert "tools" not in ctx.llm_calls[-1] and "contexts" not in ctx.llm_calls[-1]
        plugin.config.chat_provider_id = "prov-custom"
        await plugin._call_model(UMO, "SYS2", "USER2")
        assert ctx.provider_calls == [UMO]  # 未再查询默认 Provider
        assert ctx.llm_calls[-1]["chat_provider_id"] == "prov-custom"
        plugin.config.chat_provider_id = ""

        # 普通群聊：只记录时间戳/UMO，不回复、不停止事件，交给 AstrBot 默认链路
        plain_event = FakeEvent([Plain("大家晚上好")])
        await plugin.on_group_message(plain_event)
        assert plain_event.sent == [] and not plain_event.stopped
        assert plain_event.llm_flag is None
        assert plugin.storage.get_group(GROUP_ID)["enabled"] == 0

        # 群友指令：无前缀 / @Bot / 斜杠 均可命中，回复后阻断默认 LLM
        wish_event = FakeEvent([Plain("许愿 失眠的猫")])
        await plugin.on_group_message(wish_event)
        assert wish_event.stopped and wish_event.llm_flag is True
        assert any("已收进灵感罐" in t for t in wish_event.texts())
        assert plugin.storage.count_pending_wishes(GROUP_ID) == 1

        at_event = FakeEvent([At(qq=SELF_ID), Plain(" /当前连载")])
        await plugin.on_group_message(at_event)
        assert any("目前没有正在进行的连载" in t for t in at_event.texts())
        assert plugin.storage.count_pending_wishes(GROUP_ID) == 1

        # 非管理员发管理指令：被温和拒绝
        denied = FakeEvent([Plain("睡前故事 关闭")], role="member")
        await plugin.on_group_message(denied)
        assert denied.stopped and denied.llm_flag is True
        assert any("仅 Bot 管理员" in t for t in denied.texts())
        assert plugin.storage.get_group(GROUP_ID)["enabled"] == 0

        # 管理员：群消息监听只做活跃度/UMO 记录；管理监听负责回复
        enable_event = FakeEvent([Plain("睡前故事 开启")], role="admin")
        await plugin.on_group_message(enable_event)
        assert enable_event.sent == [] and not enable_event.stopped
        await plugin.on_admin_message(enable_event)
        assert enable_event.stopped and enable_event.llm_flag is True
        assert any("已开启本群睡前故事" in t for t in enable_event.texts())
        group = plugin.storage.get_group(GROUP_ID)
        assert group["enabled"] == 1
        assert group["unified_msg_origin"] == UMO
        plan = plugin.storage.get_plan(GROUP_ID, plugin.scheduler.now().date().isoformat())
        assert plan is not None

        status_event = FakeEvent([Plain("睡前故事 状态")], role="admin")
        await plugin.on_admin_message(status_event)
        status_text = "\n".join(status_event.texts())
        assert "【睡前故事状态】" in status_text
        assert "已开启" in status_text
        assert "跟随当前会话（prov-default）" in status_text
        assert "今日计划" in status_text

        time_event = FakeEvent([Plain("睡前故事 时间 22:30")], role="admin")
        await plugin.on_admin_message(time_event)
        assert any("22:30" in t for t in time_event.texts())
        assert plugin.storage.get_group(GROUP_ID)["send_time"] == "22:30"

        at_setting = FakeEvent([Plain("睡前故事 致谢at 关闭")], role="admin")
        await plugin.on_admin_message(at_setting)
        assert int(plugin.storage.get_group(GROUP_ID)["allow_at_contributor"]) == 0
        at_setting_on = FakeEvent([Plain("睡前故事 致谢 at 开启")], role="admin")
        await plugin.on_admin_message(at_setting_on)
        assert int(plugin.storage.get_group(GROUP_ID)["allow_at_contributor"]) == 1

        # 私聊管理员指令：提示到群里使用，并阻断默认 LLM
        private_event = FakeEvent([Plain("睡前故事 状态")], group_id="", role="admin")
        await plugin.on_admin_message(private_event)
        assert private_event.stopped
        assert any("请在要管理的 QQ 群" in t for t in private_event.texts())

        # 帮助与未知子指令
        help_event = FakeEvent([Plain("睡前故事")], role="admin")
        await plugin.on_admin_message(help_event)
        assert any("睡前故事 开启" in t for t in help_event.texts())
        unknown_event = FakeEvent([Plain("睡前故事 乱写")], role="admin")
        await plugin.on_admin_message(unknown_event)
        assert any("没有识别到子指令" in t for t in unknown_event.texts())
    finally:
        await plugin.terminate()
        sys.modules.pop("astrbot_bedstory_plugin.main", None)


@pytest.mark.asyncio
async def test_main_glue_preview_and_formal_send_use_astrbot_components(tmp_path, monkeypatch):
    main, plugin, ctx = install_fake_astrbot(monkeypatch, tmp_path)
    try:
        await plugin.initialize()
        # 胶水测试固定生成单篇，避免随机抽到中篇与固定单篇 LLM 响应冲突
        plugin.scheduler.sampler.calculate_mid_probability = lambda **kwargs: 0.0
        enable = FakeEvent([Plain("睡前故事 开启")], role="admin")
        await plugin.on_admin_message(enable)
        assert plugin.storage.get_group(GROUP_ID)["enabled"] == 1
        wish_event = FakeEvent([Plain("许愿 失眠的猫")])
        await plugin.on_group_message(wish_event)
        assert plugin.storage.count_pending_wishes(GROUP_ID) == 1

        # 测试预览：走真实 AstrBotComponentKit + fake OneBot 组件，不推进进度
        preview_event = FakeEvent([Plain("睡前故事 测试")], role="admin")
        await plugin.on_admin_message(preview_event)
        # context.send_message 收到引子 + 合并转发两条 chain；event.send 收到管理回复
        assert len(ctx.sent) == 2
        intro_chain = ctx.sent[0][1]
        forward_chain = ctx.sent[1][1]
        assert all(isinstance(c, Plain) or isinstance(c, At) for c in intro_chain.chain)
        assert [c.text for c in intro_chain.chain if isinstance(c, Plain)] == [
            "【测试预览】🌙 《今晚的灯》"
        ]
        nodes_comp = forward_chain.chain[0]
        assert isinstance(nodes_comp, Nodes)
        assert 4 <= len(nodes_comp.nodes) <= 6
        assert all(isinstance(node, Node) and node.name == "虹夏Bot" and node.uin == "10001" for node in nodes_comp.nodes)
        assert nodes_comp.nodes[0].content[0].text.startswith("《")
        assert any("测试预览已发送" in t for t in preview_event.texts())
        assert plugin.storage.get_active_series(GROUP_ID) is None
        assert plugin.storage.list_send_logs(GROUP_ID) == []
        assert plugin.storage.count_pending_wishes(GROUP_ID) == 1

        # 正式立即发出：落盘、发引子+合并转发、归档并写幂等日志
        sent_before = len(ctx.sent)
        formal_event = FakeEvent([Plain("睡前故事 测试 发送")], role="admin")
        await plugin.on_admin_message(formal_event)
        assert len(ctx.sent) == sent_before + 2, formal_event.texts()
        assert any("已按正式流程发出" in t for t in formal_event.texts())
        assert len(plugin.storage.get_history(GROUP_ID, 5)) == 1
        logs = plugin.storage.list_send_logs(GROUP_ID)
        assert len(logs) == 1 and logs[0]["status"] == "sent" and logs[0]["delivery_mode"] == "forward"
        # 预览未消费灵感；正式发送生成了新故事后才绑定并消费
        assert plugin.storage.pending_wishes(GROUP_ID) == []
        assert plugin.storage.list_wishes(GROUP_ID)[0]["status"] == "consumed"
        assert len(ctx.llm_calls) == 2  # 预览临时生成 1 次 + 正式生成 1 次

        # 再次正式发送被幂等拒绝
        again_event = FakeEvent([Plain("睡前故事 测试 发送")], role="admin")
        await plugin.on_admin_message(again_event)
        assert len(ctx.sent) == sent_before + 2
        assert any("已经发过" in t or "幂等" in t for t in again_event.texts())
    finally:
        await plugin.terminate()
        sys.modules.pop("astrbot_bedstory_plugin.main", None)


@pytest.mark.asyncio
async def test_main_glue_resolves_and_invokes_anysearch_tool_safely(tmp_path, monkeypatch):
    main, plugin, ctx = install_fake_astrbot(monkeypatch, tmp_path)
    try:
        await plugin.initialize()
        # 未安装搜索工具时返回 None，不触发多余调用
        assert plugin._get_search_tool() is None

        recorded: list[tuple[object, str, int]] = []

        class FakeAnySearchTool:
            name = "anysearch_search"
            active = True
            handler = None

            async def run(self, event, query: str, max_results: int = 5, freshness: str = "") -> str:
                recorded.append((event, query, max_results))
                if query == "bad":
                    return "错误：AnySearch request timed out."
                return f"搜索结果：{query}"

        tool = FakeAnySearchTool()

        class FakeToolManager:
            def get_func(self, name: str):
                return tool if name == "anysearch_search" else None

        ctx.get_llm_tool_manager = lambda: FakeToolManager()

        search_fn = plugin._get_search_tool()
        assert search_fn is not None
        ok_text = await search_fn("丰川祥子 设定", 3)
        assert ok_text == "搜索结果：丰川祥子 设定"
        assert recorded == [(None, "丰川祥子 设定", 3)]

        # AnySearch 返回错误文案时静默转为空字符串
        assert await search_fn("bad", 3) == ""

        # 工具被停用时返回 None
        tool.active = False
        assert plugin._get_search_tool() is None
    finally:
        await plugin.terminate()
        sys.modules.pop("astrbot_bedstory_plugin.main", None)

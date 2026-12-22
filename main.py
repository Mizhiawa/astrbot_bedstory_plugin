"""AstrBot v4.29.4 + SnowLuma 2.4.2（OneBot v11 / aiocqhttp）QQ 群睡前故事插件入口。"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

from .commands import (
    ADMIN_HELP_TEXT,
    ParsedCommand,
    is_admin_command,
    parse_incoming,
)
from .config import PluginConfig
from .generator import StoryGenerator
from .pools.prompts import FALLBACK_PERSONA_PROMPT, extract_persona_prompt
from .renderer import StoryRenderer
from .sampler import Sampler
from .scheduler import BedtimeScheduler
from .storage import Storage, truncate_error

PLUGIN_NAME = "astrbot_bedstory_plugin"
DB_FILENAME = "bedtime_story.db"


def _wake_prefixes_from_conf(conf: Any) -> list[str]:
    raw = conf.get("wake_prefix", ["/"]) if hasattr(conf, "get") else ["/"]
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple)):
        return [str(p) for p in raw]
    return ["/"]


class AdminCommandFilter(filter.CustomFilter):
    """只有文本确实命中「睡前故事 ...」管理指令时才交给 PermissionType.ADMIN 判定。

    否则带有 ADMIN 权限过滤器的监听器会让普通群聊/私聊也触发权限不足提示。
    """

    def filter(self, event: AstrMessageEvent, cfg: Any) -> bool:
        try:
            return is_admin_command(
                event.get_messages(),
                self_id=str(event.get_self_id() or ""),
                wake_prefixes=_wake_prefixes_from_conf(cfg),
                fallback_text="",
            )
        except Exception:
            return False


class BedstoryPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None) -> None:
        super().__init__(context)
        self.context = context
        self.raw_config = config if config is not None else {}
        self.config = PluginConfig.from_mapping(self.raw_config)
        self.storage: Storage | None = None
        self.renderer: StoryRenderer | None = None
        self.scheduler: BedtimeScheduler | None = None
        self._bot_identity_cache: dict[str, tuple[str, str]] = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def initialize(self) -> None:
        # StarTools.get_data_dir() 位于 <AstrBot>/data/plugin_data/<插件名>/；
        # Docker 部署时必须持久化挂载整个 data 目录，否则 SQLite 会随容器重建丢失。
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        data_dir.mkdir(parents=True, exist_ok=True)
        self.storage = Storage(data_dir / DB_FILENAME)
        self.renderer = StoryRenderer(self.config, logger=self.logger)
        self.sampler = Sampler()
        self.generator = StoryGenerator(self.config)
        self.scheduler = BedtimeScheduler(
            config=self.config,
            storage=self.storage,
            sampler=self.sampler,
            generator=self.generator,
            renderer=self.renderer,
            call_model=self._call_model,
            send_chain=self._send_chain_via_context,
            persona_provider=self._get_persona_prompt,
            bot_identity_provider=self._resolve_bot_identity,
            search_tool_provider=self._get_search_tool,
            logger=self.logger,
        )
        await self.scheduler.start()
        self.logger.info(
            "[bedstory] 睡前故事插件已启动；数据目录=%s；默认推送=%s；最晚=%s；指定 Provider=%s",
            data_dir,
            self.config.default_send_time,
            self.config.latest_send_time,
            self.config.chat_provider_id or "（跟随当前会话）",
        )

    async def terminate(self) -> None:
        if self.scheduler is not None:
            try:
                await self.scheduler.stop()
            except Exception:
                self.logger.exception("[bedstory] 停止调度器失败")
        if self.storage is not None:
            try:
                self.storage.close()
            except Exception:
                self.logger.exception("[bedstory] 关闭 SQLite 失败")

    # ------------------------------------------------------------------
    # AstrBot 能力适配
    # ------------------------------------------------------------------
    async def _call_model(self, umo: str, system_prompt: str, user_prompt: str) -> str:
        provider_id = self.config.chat_provider_id.strip()
        if not provider_id:
            if not umo:
                raise RuntimeError("未配置 chat_provider_id 且缺少会话 unified_msg_origin")
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
        if not provider_id:
            raise RuntimeError("未找到可用的对话模型 Provider")
        coro = self.context.llm_generate(
            chat_provider_id=provider_id,
            prompt=user_prompt,
            system_prompt=system_prompt,
        )
        resp = await asyncio.wait_for(
            coro,
            timeout=max(10, int(self.config.llm_timeout_seconds)),
        )
        text = getattr(resp, "completion_text", None)
        if not text:
            result_chain = getattr(resp, "result_chain", None)
            if result_chain is not None and hasattr(result_chain, "get_plain_text"):
                text = result_chain.get_plain_text()
        if not text:
            text = getattr(resp, "completion", None)
        text = str(text or "").strip()
        if not text:
            raise RuntimeError("LLM 返回为空")
        return text

    def _resolve_search_tool(self) -> Any | None:
        """从 AstrBot 全局工具管理器动态查找只读搜索工具（默认 anysearch_search）。"""
        if not self.config.wish_search_enabled:
            return None
        tool_name = self.config.wish_search_tool.strip()
        if not tool_name:
            return None
        manager: Any = None
        getter = getattr(self.context, "get_llm_tool_manager", None)
        if callable(getter):
            try:
                manager = getter()
            except Exception:
                manager = None
        if manager is None:
            pm = getattr(self.context, "provider_manager", None)
            manager = getattr(pm, "llm_tools", None) if pm else None
        if manager is None:
            return None
        get_func = getattr(manager, "get_func", None)
        if not callable(get_func):
            return None
        try:
            tool = get_func(tool_name)
        except Exception:
            return None
        if tool is None or not getattr(tool, "active", True):
            return None
        return tool

    def _get_search_tool(self):
        return self._invoke_search_tool if self._resolve_search_tool() is not None else None

    async def _invoke_search_tool(self, query: str, max_results: int = 3) -> str:
        """安全调用只读搜索工具；兼容 AnySearchSearchTool.run / @filter.llm_tool.handler / FunctionTool.call。"""
        tool = self._resolve_search_tool()
        if tool is None:
            return ""
        fn = getattr(tool, "handler", None)
        if not callable(fn):
            fn = getattr(tool, "run", None)
        if not callable(fn):
            fn = getattr(tool, "call", None)
        if not callable(fn):
            return ""

        args: list[Any] = []
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(fn)
            params = list(sig.parameters.values())
            accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            positional = [
                p
                for p in params
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            if positional and positional[0].name in ("event", "context", "run_context"):
                args.append(None)
            if "query" in sig.parameters or accepts_varkw:
                kwargs["query"] = query
            elif len(positional) > len(args):
                args.append(query)
            if "max_results" in sig.parameters or accepts_varkw:
                kwargs["max_results"] = max_results
        except (TypeError, ValueError):
            args = [None]
            kwargs = {"query": query, "max_results": max_results}

        res = fn(*args, **kwargs)
        if inspect.isawaitable(res):
            res = await asyncio.wait_for(res, timeout=25)
        text = str(res or "").strip()
        if not text or text.startswith("错误："):
            return ""
        return text

    async def _describe_provider(self, umo: str) -> str:
        configured = self.config.chat_provider_id.strip()
        if configured:
            return f"指定模型 {configured}"
        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
            return f"跟随当前会话（{provider_id}）"
        except Exception as exc:
            return f"不可用（{type(exc).__name__}）"

    async def _send_chain_via_context(self, umo: str, chain: Any) -> Any:
        return await self.context.send_message(session=umo, message_chain=chain)

    async def _get_persona_prompt(self, umo: str) -> str:
        """读取 AstrBot 默认人格；兼容 dict / 对象属性与 sync / async，失败回退内置虹夏。"""
        try:
            manager = getattr(self.context, "persona_manager", None)
            getter = getattr(manager, "get_default_persona_v3", None) if manager else None
            if not callable(getter):
                return FALLBACK_PERSONA_PROMPT
            persona: Any = None
            last_type_error: Exception | None = None
            for args in ((umo,), ()):
                try:
                    persona = getter(*args)
                    if inspect.isawaitable(persona):
                        persona = await persona
                    last_type_error = None
                    break
                except TypeError as exc:
                    last_type_error = exc
                    continue
            if last_type_error is not None:
                raise last_type_error
            prompt = extract_persona_prompt(persona)
            return prompt or FALLBACK_PERSONA_PROMPT
        except Exception as exc:
            self.logger.warning("[bedstory] 读取默认人格失败，使用内置虹夏兜底: %s", exc)
            return FALLBACK_PERSONA_PROMPT

    async def _resolve_bot_identity(self, group_id: str, umo: str) -> tuple[str, str]:
        """通过 OneBot get_login_info 获取并缓存 Bot 昵称；配置 bot_nickname 可覆盖。"""
        platform_id = str(umo or "").split(":", 1)[0] if umo else ""
        cache_key = platform_id or "_default"
        cached = self._bot_identity_cache.get(cache_key)
        nickname = ""
        uin = ""
        if cached:
            nickname, uin = cached
        else:
            inst = None
            for platform in getattr(self.context.platform_manager, "platform_insts", []) or []:
                try:
                    meta = platform.meta()
                    pid = str(meta.id or "")
                    pname = str(meta.name or "")
                except Exception:
                    continue
                if platform_id and pid == platform_id:
                    inst = platform
                    break
                if inst is None and pname == "aiocqhttp":
                    inst = platform
            if inst is not None:
                bot = getattr(inst, "bot", None)
                info: Any = None
                try:
                    call_action = getattr(bot, "call_action", None)
                    if callable(call_action):
                        info = call_action("get_login_info")
                        if inspect.isawaitable(info):
                            info = await info
                except Exception as exc:
                    self.logger.debug("[bedstory] get_login_info 失败: %s", exc)
                if isinstance(info, dict):
                    nickname = str(info.get("nickname") or info.get("nick") or "").strip()
                    uin = str(info.get("user_id") or info.get("uin") or "").strip()
                if not uin:
                    try:
                        client_self_id = str(getattr(inst, "client_self_id", "") or "").strip()
                        if client_self_id and client_self_id != "0":
                            uin = client_self_id
                    except Exception:
                        pass
                if nickname or uin:
                    self._bot_identity_cache[cache_key] = (nickname, uin)
        final_nickname = self.config.bot_nickname.strip() or nickname or "虹夏"
        final_uin = uin or "0"
        return final_nickname, final_uin

    # ------------------------------------------------------------------
    # 事件辅助
    # ------------------------------------------------------------------
    def _wake_prefixes(self, event: AstrMessageEvent) -> list[str]:
        try:
            conf = self.context.get_config(umo=event.unified_msg_origin)
        except Exception:
            try:
                conf = self.context.get_config()
            except Exception:
                conf = {}
        return _wake_prefixes_from_conf(conf)

    def _parse_event(self, event: AstrMessageEvent) -> ParsedCommand | None:
        return parse_incoming(
            event.get_messages(),
            self_id=str(event.get_self_id() or ""),
            wake_prefixes=self._wake_prefixes(event),
            fallback_text=event.get_message_str(),
        )

    @staticmethod
    def _finish_command(event: AstrMessageEvent) -> None:
        # AstrBot 的 event.call_llm 为 True 时跳过默认 LLM 链路，避免指令正文再被闲聊模型回复
        try:
            event.should_call_llm(True)
        except Exception:
            pass
        try:
            event.stop_event()
        except Exception:
            pass

    async def _send_plain(self, event: AstrMessageEvent, text: str) -> None:
        await event.send(MessageChain([Comp.Plain(str(text))]))

    def _event_send_chain(self, event: AstrMessageEvent):
        async def _send(_umo: str, chain: Any) -> bool:
            await event.send(chain)
            return True

        return _send

    async def _event_identity(self, event: AstrMessageEvent, group_id: str) -> tuple[str, str]:
        nickname, uin = await self._resolve_bot_identity(group_id, event.unified_msg_origin)
        if (not uin or uin == "0") and event.get_self_id():
            uin = str(event.get_self_id())
        return nickname, uin

    # ------------------------------------------------------------------
    # 群消息：活跃度滑窗 + UMO 持久化 + 群友指令
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=20)
    async def on_group_message(self, event: AstrMessageEvent):
        if self.scheduler is None:
            return
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return
        sender_id = str(event.get_sender_id() or "")
        if sender_id and sender_id == str(event.get_self_id() or ""):
            return  # 不让 Bot 自己发出的消息计入活跃度或触发指令
        now = self.scheduler.now()
        # 只记录时间戳（不保存任何聊天原文），并持久化最近一次有效 UMO 供主动推送
        self.scheduler.record_group_activity(group_id, now)
        try:
            self.scheduler.touch_group(group_id, event.unified_msg_origin, now)
        except Exception:
            self.logger.exception("[bedstory] 记录群会话信息失败")

        parsed = self._parse_event(event)
        if parsed is None:
            return
        if parsed.is_admin:
            if not event.is_admin():
                try:
                    await self._send_plain(event, "仅 Bot 管理员可以执行「睡前故事」管理指令。")
                except Exception:
                    self.logger.exception("[bedstory] 发送权限提示失败")
                finally:
                    self._finish_command(event)
            # 管理员的管理指令交给 on_admin_message 处理，这里不重复回复也不阻断
            return

        try:
            await self._dispatch_member(event, parsed, group_id)
        except Exception as exc:
            self.logger.exception("[bedstory] 处理群友指令失败: %s", exc)
            try:
                await self._send_plain(event, "处理指令时出了点小问题，请稍后再试。")
            except Exception:
                pass
        finally:
            self._finish_command(event)

    async def _dispatch_member(
        self, event: AstrMessageEvent, parsed: ParsedCommand, group_id: str
    ) -> None:
        assert self.scheduler is not None and self.renderer is not None
        now = self.scheduler.now()
        if parsed.kind == "wish":
            reply = await self.scheduler.handle_wish(
                group_id,
                str(event.get_sender_id() or ""),
                str(event.get_sender_name() or "群友"),
                parsed.arg,
                now=now,
            )
            await self._send_plain(event, reply)
            return
        if parsed.kind == "current":
            await self._send_plain(event, self.scheduler.handle_current_series(group_id))
            return
        if parsed.kind == "history":
            ok, data = self.scheduler.history_for_command(group_id, parsed.arg)
            if not ok:
                await self._send_plain(event, str(data))
                return
            nickname, uin = await self._event_identity(event, group_id)
            await self.renderer.deliver_history(
                event.unified_msg_origin,
                data,
                nickname=nickname,
                uin=uin,
                send_chain=self._event_send_chain(event),
            )
            return
        if parsed.kind == "manual_story":
            result = await self.scheduler.manual_story(
                group_id, event.unified_msg_origin, now=now
            )
            if not result.get("ok"):
                await self._send_plain(event, str(result.get("message") or "暂时无法生成故事。"))
            return

    # ------------------------------------------------------------------
    # 管理员指令（PermissionType.ADMIN）
    # ------------------------------------------------------------------
    # 过滤器顺序（自下而上注册）：EventMessageType -> AdminCommandFilter -> PermissionType
    # 普通聊天在 AdminCommandFilter 就被排除，不会触发权限不足提示。
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.custom_filter(AdminCommandFilter)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=20)
    async def on_admin_message(self, event: AstrMessageEvent):
        if self.scheduler is None:
            return
        parsed = self._parse_event(event)
        if parsed is None or not parsed.is_admin:
            return
        group_id = str(event.get_group_id() or "")
        if not group_id:
            try:
                await self._send_plain(event, "请在要管理的 QQ 群里发送「睡前故事」管理指令。")
            except Exception:
                self.logger.exception("[bedstory] 发送群聊提示失败")
            finally:
                self._finish_command(event)
            return
        try:
            now = self.scheduler.now()
            try:
                self.scheduler.touch_group(group_id, event.unified_msg_origin, now)
            except Exception:
                self.logger.exception("[bedstory] 记录群会话信息失败")
            reply = await self._dispatch_admin(event, parsed, group_id, now)
            if reply:
                await self._send_plain(event, reply)
        except Exception as exc:
            self.logger.exception("[bedstory] 处理管理指令失败: %s", exc)
            try:
                await self._send_plain(
                    event, f"管理指令执行失败：{truncate_error(str(exc), 200)}"
                )
            except Exception:
                pass
        finally:
            self._finish_command(event)

    async def _dispatch_admin(
        self,
        event: AstrMessageEvent,
        parsed: ParsedCommand,
        group_id: str,
        now,
    ) -> str:
        assert self.scheduler is not None
        action = parsed.action
        arg = parsed.arg
        umo = event.unified_msg_origin

        if action == "help":
            return ADMIN_HELP_TEXT
        if action == "unknown":
            return f"没有识别到子指令「{arg}」。\n\n{ADMIN_HELP_TEXT}"
        if action == "enable":
            result = self.scheduler.enable_group(group_id, umo, now=now)
            plan = result.get("plan") or {}
            target = str(plan.get("target_at") or "")
            target_hm = target[11:16] if len(target) >= 16 else self.config.default_send_time
            latest_hm = str((result.get("group") or {}).get("latest_send_time") or self.config.latest_send_time)
            return (
                f"已开启本群睡前故事～今晚计划约 {target_hm} 送达（最晚不越过 {latest_hm}；"
                "若开启时已超过最晚时间，则从明晚开始）。\n"
                "群友可用「许愿 关键词」投喂灵感，用「当前连载」查看进度。"
            )
        if action == "disable":
            self.scheduler.disable_group(group_id, umo, now=now)
            return "已关闭本群睡前故事，之后不再自动推送；已有连载、历史与灵感罐数据都会保留。"
        if action == "set_time":
            return self.scheduler.update_time_setting(group_id, "send_time", arg, now=now)
        if action == "set_latest_time":
            return self.scheduler.update_time_setting(group_id, "latest_time", arg, now=now)
        if action == "set_allow_at":
            value = arg.strip().lower()
            if value in {"开启", "开", "打开", "on", "true", "1"}:
                return self.scheduler.set_allow_at(group_id, True, now=now)
            if value in {"关闭", "关", "关掉", "off", "false", "0"}:
                return self.scheduler.set_allow_at(group_id, False, now=now)
            return "用法：睡前故事 致谢at 开启|关闭"
        if action == "status":
            group = self.storage.get_group(group_id) if self.storage else None
            provider_umo = str((group or {}).get("unified_msg_origin") or umo)
            provider_label = await self._describe_provider(provider_umo)
            return self.scheduler.format_status(
                group_id, now=now, provider_label=provider_label
            )
        if action == "test":
            if arg == "preview":
                result = await self.scheduler.preview(group_id, umo, now=now)
                if result.get("ok"):
                    title = result.get("title") or ""
                    part = result.get("part_index") or 1
                    total = result.get("total_parts") or 1
                    suffix = f"（第 {part}/{total} 节）" if int(total) > 1 else ""
                    return f"测试预览已发送：《{title}》{suffix}。未推进进度、未写发送日志、未消费灵感。"
                return str(result.get("message") or "预览发送失败。")
            if arg == "send":
                result = await self.scheduler.formal_deliver_now(
                    group_id, now=now, umo_override=umo
                )
                if result.get("ok"):
                    title = result.get("title") or ""
                    part = result.get("part_index") or 1
                    total = result.get("total_parts") or 1
                    if result.get("already"):
                        return "今天已经发过啦（幂等保护），没有重复发送。"
                    return (
                        f"已按正式流程发出《{title}》第 {part}/{total} 节，进度与幂等日志已更新。"
                    )
                return str(result.get("message") or "正式发送失败。")
            return "用法：睡前故事 测试 [预览|发送]"
        if action == "skip_part":
            return await self.scheduler.skip_next_part(group_id, now=now)
        if action == "reset_series":
            return await self.scheduler.reset_active_series(group_id, now=now)
        if action == "list_wishes":
            return self.scheduler.list_wishes_text(group_id)
        if action == "delete_wish":
            return self.scheduler.delete_wish_text(group_id, arg, now=now)
        return ADMIN_HELP_TEXT

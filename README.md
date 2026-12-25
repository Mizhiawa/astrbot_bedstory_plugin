# 睡前故事（astrbot_bedstory_plugin）

适配 **AstrBot v4.29.4** + **SnowLuma 2.4.2**（OneBot v11 / `aiocqhttp`）的 QQ 群每晚睡前故事插件。群友投喂灵感，Bot 先发一条极简开场（🌙 + 标题 + 灵感标注），再用合并转发分节点讲故事，晚安结语贴合当前默认人格；支持短篇 / 中篇混排、分天投递、活跃度顺延、重启幂等与过期数据清理。

## 1. 开工前勘察结论（对照 AstrBot v4.29.4 源码）

以下接口均已对照 AstrBot `v4.29.4` 源码核对，而非凭旧版记忆编写：

| 项目 | v4.29.4 实际行为 | 本插件处理 |
| --- | --- | --- |
| 数据目录 | `StarTools.get_data_dir(plugin_name)` 返回 `<AstrBot>/data/plugin_data/<plugin_name>/` 并自动建目录 | 显式传 `astrbot_bedstory_plugin`；SQLite 位于 `data/plugin_data/astrbot_bedstory_plugin/bedtime_story.db`（WAL 模式） |
| 配置加载 | 插件目录存在 `_conf_schema.json` 时，AstrBot 以 `AstrBotConfig` 加载 `data/config/<插件目录名>_config.json`，缺项自动补默认值 | 全部默认值与 `config.py` 边界保护一致；`chat_provider_id` 留空则动态取当前会话 Provider |
| 会话隔离 | `unique_session` 开启后，`aiocqhttp` 的 UMO 变为 `platform_id:GroupMessage:<sender>_<group>`；`event.get_group_id()` 仍是真实群号 | 数据库只用 `group_id` 做群主键；每条群消息持久化最近一次 `event.unified_msg_origin`；主动推送只传完整 UMO，绝不传裸群号 |
| LLM 调用 | `await context.get_current_chat_provider_id(umo=...) -> str`；`await context.llm_generate(chat_provider_id=..., prompt=..., system_prompt=...) -> LLMResponse`，正文取 `.completion_text` | 生成器只依赖注入的 `call_model` 回调；`chat_provider_id` 配置优先，否则复用当前会话模型；`wait_for` 超时保护；单次纯文本生成，不传 `tools` / `contexts` |
| 默认人格 | `await context.persona_manager.get_default_persona_v3(umo)` 返回 `Personality`（v4.29.4 为 TypedDict，取 `["prompt"]`） | `extract_persona_prompt()` 同时兼容 dict 与对象属性、sync/async、`TypeError` 换参重试；失败回退内置虹夏描述 |
| 权限与触发 | 普通 `@filter.command` 依赖 `wake_prefix` 与 `is_at_or_wake_command`；带有 `PermissionType.ADMIN` 的宽泛监听会让普通消息也触发权限不足 | 群消息统一用一个 `EventMessageType.GROUP_MESSAGE` 监听记录时间戳、UMO 并解析原始消息段；管理监听使用 `EventMessageType -> AdminCommandFilter -> PermissionType.ADMIN` 的过滤顺序，仅真正的「睡前故事 ...」指令才进入权限判定 |
| 防止误触发 LLM | 插件监听使事件继续流转，但默认对话只检查 `is_at_or_wake_command && !event.call_llm` | 命中指令后 `event.stop_event()` 且 `event.should_call_llm(True)`（v4.29.4 中置 True 即跳过默认 LLM 链路）；普通闲聊直接返回，不影响 `@Bot` 或 `/` 聊天 |
| 合并转发 | `Node(content=[Plain], name=昵称, uin=QQ)` + `Nodes([...])` 放入 `MessageChain`；aiocqhttp 适配器序列化为 `send_group_forward_msg(messages=[{"type":"node","data":{"user_id","nickname","content"}}])` | 使用官方组件链路，经 `context.send_message(session=umo, message_chain=...)` 或 `event.send(...)` 发送；节点发送者昵称取 `get_login_info` 缓存，可由 `bot_nickname` 覆盖 |
| 纯文本换行 | aiocqhttp 适配器发送 `Plain` 时会跳过纯空白段；部分协议端会去除消息首尾空白 | 开场消息不依赖首尾空白；纯文本降级用内部 `\n\n` 分段，首尾无空白，段落结构不丢 |
| 时区 | 容器默认可能是 UTC，精简镜像可能无 tzdata | `ZoneInfo("Asia/Shanghai")` 失败时兜底 `timezone(timedelta(hours=8))`；日期、抖动、截止线全部按该时区计算 |

## 2. 目录结构

```text
astrbot_bedstory_plugin/
├── metadata.yaml
├── _conf_schema.json      # WebUI 可视化配置
├── main.py                # 插件入口、触发路由、管理/群友指令与生命周期
├── config.py              # 配置映射、默认值与边界保护
├── commands.py            # 无前缀/@Bot/斜杠指令解析（纯函数，可单测）
├── storage.py             # SQLite 表结构、事务、幂等与过期清理
├── sampler.py             # 风格轮换、要素抽签、长短篇决策与冷却
├── pools/
│   ├── seeds.json         # 风格轮换、叙事视角与 180 个中性日常起跳词（防命题拼贴）
│   └── prompts.py         # 人格拼接、防注入、题材边界、黑名单、JSON 契约
├── generator.py           # LLM 调用封装、JSON 容错解析、校验与重试
├── renderer.py            # 极简开场（emoji + 标题 + 灵感标注）、合并转发多节点、纯文本降级
├── scheduler.py           # 时区调度、抖动、预生成、活跃顺延、截止线、清理
└── tests/                 # 119 个单元测试（含 main 胶水层与清理规则）
```

## 3. 核心行为说明

### 3.1 一次性生成 + 分天存库

- 单篇与中篇统一建模为 `active_series` 中的一条记录：单篇 `total_parts=1`，中篇 `total_parts=2/3`。
- 开新坑时 LLM 一次性输出完整 1–3 节 JSON，整篇 `parts` 存入 `parts_json`；中篇第 2、3 天**只读库发送，零 LLM 调用**。
- 预生成发生在当日计划时间前 15 分钟（默认计划 23:00 经 -2~+5 分钟抖动后为 22:58–23:05，即约 22:43–22:50 开始预生成）。预生成失败最多重试 2 次（共 3 次调用），仍失败则保留灵感为 `pending`，到点投递时允许兜底再生成。
- 中篇第 2 节起必须带 `recap`（提示词要求 30–50 字，校验强制非空），会放在合并转发第 1 个节点。末节发完归档 `story_history`，绑定灵感从 `assigned` 变为 `consumed`。

### 3.2 长短篇比例与冷却

- 基础中篇权重默认 `0.20`（叠加下述加成后实际约 25%–30%，目标短篇 70%–80%、中篇 20%–30%）。
- 加成：风格可展开度（`seeds.json` 中 `expand_bonus`，0.02–0.06）、灵感罐积压 ≥2 条（+0.03）、周五/周六晚（+0.05）。实际概率上限 1.0。
- 中篇结束后 `group_configs.last_story_was_series=1`，下一篇强制短篇；短篇真正发完后才清零。被重置/跳过的短篇不算“间隔的一篇”。

### 3.3 题材与避雷

- 写死进 System Prompt：禁止纯恐怖/惊吓、重度烧脑悬疑、BE/虐心、学业与工作焦虑（挂科、考试、加班、裁员、DDL、内卷等）；允许轻度“小刀”与轻柔“微恐”，但必须无害、释然、温暖收尾。
- 故事优先于氛围：每节围绕一个小事件展开（想要/发现 → 行动/相遇 → 小变化/小转折 → 情绪落地），用动作、对白和选择推动；环境与白描点到为止，不连续堆叠静态景物。
- **灵感优先 vs 自由发散双模式**（告别“主角/场景/物件”三连抽的命题拼贴感）：
  - **有群友点名时**：`<wishes>` 是绝对核心（XML 转义，不带投喂者昵称 `from`），不塞随机起跳词或额外视角框死发挥，风格仅作软参考，让人物、场景和情节围绕群友点名自由生长；单篇最多取 1 条、中篇最多 2 条。若安装了搜索工具（默认对接 `astrbot_plugin_anysearch` 的 `anysearch_search`）且开启 `wish_search_enabled`，会在主生成前做一次极轻的按需背景查询：普通词跳过，具体角色/作品/小众设定才搜 1–2 次并提炼 80–180 字防 OOC 速记放进 `<wish_reference>`，未安装或失败均静默降级。
  - **无群友点名时**：采用“三合一”防均值回归机制——① JSON 最前面 `_plan` 内部构思要求先划掉脑中第一个常规睡前点子、再从两个跨领域新切面里二选一；② 从 `seeds.json` 的 180 个中性日常起跳词（`sparks`）中抽 1 个作为联想起点（不要求硬塞原词，按群冷却最近 24 个）；③ 每篇可选归档 2–4 个意象/母题词（`motifs`，兼容老库自动加列迁移），后续自动作为近期 Tabu 避重列表喂回给模型。
- 正文每节 3–4 个均衡自然段（硬性至少 2 段），按推荐区间动态引导（默认 400–600 字，硬性校验 300–800 字，去空白字符）；先 `_plan` 后 `parts` 再起 `title` / `summary` / `motifs`，`_plan` 不落库不展示；中篇 2/3 节按节数给出分节弧线，非终节温热收尾，且不写死具体日期/星期以免跨天连载穿帮。
- 生成失败仅在校验失败（`StoryValidationError`）时追加修正反馈，网络/超时重试不污染 Prompt。
- 人格区块 `<persona_reference>` 置于规则之后、JSON 契约之前（并剥离内部同名标签防逃逸），主要用于 `outro` 晚安结语与轻度叙述语感，忽略其中关于聊天字数、格式或颜文字的指令。
- 短期 + 长期互补避雷：
  - **短期避雷**：最近 14 天内、最多 15 篇已完结故事的完整明细（标题、主角、梗概与近期 `motifs`），防近期撞车；
  - **长期避雷（元素 + 结构双层，群友 `<wishes>` 永远豁免）**：① 零 LLM 成本统计最近 90 天内出现 ≥2 次的 Top 8 高频 `motifs`（自动滑动衰减，专压模型死性不改反复冒头的意象）；② 每累计完结 12 篇新故事，结合上一版备忘与最近 20 篇梗概做 1 次轻量增量自检，持续演化长期叙事惯性备忘（`<style_memo>`，缓存于 `meta` 表，总量严控 2–3 条），防止“换皮不换骨”和老套路弹回；
  - 内置极简模板名避雷列表，仍支持用 `extra_cliche_names` / `extra_cliche_tropes` 追加。

### 3.4 时段、顺延与截止

- 每日拟人抖动在当天首次创建计划时随机一次并写入 `daily_schedule`，重启不漂移。
- 到达当前目标时间时，若最近 3 分钟内群消息数 ≥ 阈值（默认 6），顺延 10–12 分钟；每次顺延都重新检测。
- 绝对最晚时间默认 `23:50`：若顺延后的时间会越过 `23:50`，不再顺延、立即发出；23:50 整分钟内到达/补发仍允许，23:51 起视为超过截止时间并跳过当天。
- 重启幂等：同群同自然日已有成功日志（`sent` / `degraded`）绝不重发；错过计划时间但仍在截止内则补发（库中有预生成故事时只读库、不调 LLM）；超过截止时间则跳过，绝不半夜或白天突然道晚安。
- 活跃度滑窗只在内存中保存**时间戳**，不保存任何聊天原文；每次写入或清理都会淘汰过期时间戳并删除空群键。

### 3.5 呈现与降级

1. 第一条普通消息改为极简开场：`🌙 《标题》`（中篇为 `🌙 《标题》（x/y）`）；若第 1 节使用了群友灵感，另起一行 `灵感来自 @投喂者「关键词」`（同一投喂者多条灵感合并一次 @；关闭致谢 `@` 时只写群昵称）。不再发送问候语、引子或“找个舒服的姿势”等文案，中篇后续节只有 emoji + 标题/集数。
2. `sleep(send_gap_seconds)`，默认 1.2 秒（配置范围 1.0–1.5）。
3. 第二条合并转发：节点 1 为 `《标题》（x/y）` + 可选前情提要；中间 2–4 个正文节点（超过 4 个自然段时均衡合并）；末节点为晚安结语。节点昵称使用 Bot 自身昵称。
4. 合并转发失败（异常或发送接口返回 `False`）时记录完整错误日志，自动降级为一条纯文本：`《标题》（x/y）`、可选 `前情提要：...`、正文自然段、晚安结语，块与块之间用空行分隔，不崩不漏。

### 3.6 数据表与过期清理

数据库：`data/plugin_data/astrbot_bedstory_plugin/bedtime_story.db`，`PRAGMA journal_mode=WAL`、`busy_timeout=5000`，写事务 `BEGIN IMMEDIATE` 串行化；所有游标在 `finally` 中关闭，避免未结束读事务卡住 `-wal`。

| 表 | 用途 | 清理规则 |
| --- | --- | --- |
| `group_configs` | 每群 UMO、开关、时间、@ 开关、权重、顺延、冷却标记 | 永久保留 |
| `active_series` | 当前/历史故事及 `parts_json` 正文 | 仅 `completed`/`aborted` 且结束超过 30 天 |
| `story_history` | 完结故事避雷/回顾库 | 超过 365 天或每群超过 300 条（从最旧删） |
| `wish_pool` | 灵感罐；`pending -> assigned -> consumed`，删除为 `deleted` | 仅 `consumed`/`deleted` 且结束超过 90 天；`pending`/`assigned` 永不自动删 |
| `daily_schedule` | 当日抖动目标、顺延次数、预生成状态、发送状态 | 超过 60 天 |
| `send_logs` | `(group_id, story_date, part_index)` 成功幂等记录（`sent`/`degraded` 唯一部分索引）与 `error` 日志 | 超过 60 天；错误字段 ≤500 字符 |
| `meta` | 最近清理时间等 | 保留 |

- 清理时机：每天 `cleanup_time`（默认 04:00 Asia/Shanghai）一次；插件启动/运行 tick 时若距上次清理已超过 24 小时也会补跑。
- 清理只输出一条摘要日志（各表删除行数）；每次清理后执行一次 `PRAGMA wal_checkpoint(PASSIVE)`，不自动全库 `VACUUM`。

## 4. 指令清单与触发规则

### 4.1 触发规则

- 支持 `@Bot + 指令`、**无前缀直接发送**（如 `许愿 失眠的猫`）、以及 AstrBot 默认 `/` 前缀（如 `/许愿 失眠的猫`）；也兼容全局 `wake_prefix` 中配置的其他前缀（如 `!`）。
- 命令词后必须是空白或消息结尾；`许愿池真好玩`、`当前连载进度`、`故事回顾一下吧`、`睡前故事状态` 都不会命中。
- 命令前如果 `@` 的是其他群友，直接忽略，不抢话、不触发 LLM。回复消息自带的 `Reply` 段和 `@Bot` 段会被跳过。
- 命中任何指令后停止事件传播并阻止默认 LLM 回复；未命中指令的普通消息完全按 AstrBot 原逻辑处理。

### 4.2 群友指令

| 指令 | 说明 |
| --- | --- |
| `许愿 <关键词>` | 投喂灵感进罐；别名 `投喂`、`睡前许愿`。≤30 字，每人每日默认 2 次；连载期间照常入库 `pending` 并回复“已收进灵感罐啦～现在正在连载《xxx》（x/y）…”。命中自定义敏感词会温和拒绝 |
| `故事回顾 [数量]` | 最近 N 条（默认 5，范围 1–10）完结故事；合并转发防刷屏，失败降级纯文本 |
| `当前连载` | 查看当前故事进度、风格、主角、梗概与灵感罐待用数量 |
| `来个故事` | 手动生成一篇临时短篇；默认**关闭**，开启后按群冷却限频（默认 10 分钟），不写库、不消费灵感、不污染每晚队列 |

### 4.3 管理员指令（`PermissionType.ADMIN`，仅 QQ 群内使用）

| 指令 | 说明 |
| --- | --- |
| `睡前故事 开启` / `睡前故事 关闭` | 开启/关闭本群每晚推送；关闭不删除数据 |
| `睡前故事 时间 <HH:MM>` | 设置每晚基础推送时间，并重算当日未发送计划（保留当日抖动） |
| `睡前故事 最晚时间 <HH:MM>` | 设置绝对最晚时间；不能早于发送时间 |
| `睡前故事 致谢at 开启\|关闭` | 按群覆盖灵感致谢是否 `@` 投喂者（也兼容 `致谢 at 开启`） |
| `睡前故事 状态` | 显示今日抖动时间、最晚截止、预生成状态、连载进度、顺延次数与当前活跃度、灵感罐数量、当前生效 LLM Provider 等 |
| `睡前故事 测试 [预览\|发送]` | 无参数或 `预览`：把下一条以 `【测试预览】` 形式发到当前会话，不推进进度/不写日志/不消费灵感；`发送` 或 `正式`：按正式流程立即发出今天这一节，推进进度并写幂等日志（当天已发则拒绝） |
| `睡前故事 跳过本节` | 跳过当前连载的下一节（推进进度）；跳过最后一节会归档，跳过单篇会移除并把灵感放回罐子；若今日尚未发送，同时把今日计划标为 `skipped`，今晚不再投递 |
| `睡前故事 重置连载` | 中止当前故事，`assigned` 灵感放回 `pending`；若今日尚未发送，重新准备新故事 |
| `睡前故事 灵感列表` | 列出本群待用/使用中/已用灵感及 ID |
| `睡前故事 删除灵感 <ID>` | 仅允许删除 `pending` 灵感；使用中需先重置连载 |

`睡前故事` 或 `睡前故事 帮助` 会返回管理指令速查。

## 5. `_conf_schema.json` 默认值

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `chat_provider_id` | `""` | 留空复用当前会话默认模型；填入则优先使用指定 Provider |
| `timezone` | `"Asia/Shanghai"` | 调度时区，缺 tzdata 自动兜底 UTC+8 |
| `default_send_time` | `"23:00"` | 新启用群的默认推送时间 |
| `latest_send_time` | `"23:50"` | 绝对最晚截止时间 |
| `allow_at_contributor` | `true` | 致谢是否 @ 投喂者（按群可覆盖） |
| `mid_series_weight` | `0.20` | 中篇基础权重，叠加加成后约 25%–30% |
| `defer_enabled` | `true` | 活跃度防打扰顺延开关 |
| `active_msg_threshold` | `6` | 最近窗口内触发顺延的消息条数 |
| `active_window_seconds` | `180` | 活跃度统计窗口（秒） |
| `defer_min_minutes` / `defer_max_minutes` | `10` / `12` | 单次顺延分钟区间 |
| `schedule_jitter_min` / `schedule_jitter_max` | `-2` / `5` | 每日拟人抖动分钟区间 |
| `pregenerate_advance_minutes` | `15` | 提前预生成分钟数 |
| `send_gap_seconds` | `1.2` | 开场消息与合并转发间隔，范围 1.0–1.5 秒 |
| `llm_timeout_seconds` | `180` | 单次 LLM 调用超时 |
| `wish_max_length` | `30` | 单条灵感最大字数 |
| `wish_daily_limit` | `2` | 每人每日许愿次数上限 |
| `wish_sensitive_words` | `[]` | 自定义敏感词黑名单 |
| `wish_search_enabled` | `true` | 有群友点名具体角色/专有名词时，是否按需联网查背景防 OOC（普通词不搜，失败静默跳过） |
| `wish_search_tool` | `"anysearch_search"` | 灵感背景检索使用的 AstrBot LLM 工具名（默认对接 `astrbot_plugin_anysearch`） |
| `manual_story_enabled` | `false` | 「来个故事」总开关 |
| `manual_story_cooldown_minutes` | `10` | 手动点播按群冷却 |
| `extra_cliche_names` / `extra_cliche_tropes` | `[]` | 追加 AI 味名字/套路黑名单 |
| `history_lookback_days` / `history_lookback_count` | `14` / `15` | 短期历史避雷窗口 |
| `long_term_lookback_days` | `90` | 长期高频意象（≥2 次 Top 8）与叙事惯性自检的回看天数 |
| `long_term_memo_interval` | `12` | 每累计完结多少篇刷新一次叙事惯性自检备忘（设为 0 可关闭结构自检） |
| `bot_nickname` | `""` | 覆盖合并转发节点昵称；留空用 `get_login_info` |
| `cleanup_time` | `"04:00"` | 每日低峰清理时间 |
| `retention_series_days` | `30` | 已结束 `active_series` 保留天数 |
| `retention_schedule_days` | `60` | `daily_schedule` / `send_logs` 保留天数 |
| `retention_wish_days` | `90` | 已结束灵感保留天数 |
| `retention_history_days` / `retention_history_max_per_group` | `365` / `300` | 故事历史保留天数与每群上限 |
| `poll_interval_seconds` | `15` | 调度轮询间隔 |

修改 WebUI 配置后请重载插件；群级设置（时间、@ 开关等）直接存于 SQLite，可随时用管理指令调整。

## 6. Docker 部署与配置

1. 将本目录放到 AstrBot 的 `data/plugins/` 下，目录名保持 `astrbot_bedstory_plugin`（与 `metadata.yaml` 的 `name` 一致）：

   ```text
   <AstrBot>/data/plugins/astrbot_bedstory_plugin/
   ├── main.py
   ├── metadata.yaml
   └── ...
   ```

2. 确保 `data` 目录挂载到宿主机（否则容器重建后 SQLite、WAL 与配置都会丢失）：

   ```yaml
   services:
     astrbot:
       image: <你的 AstrBot 4.29.4 镜像>
       volumes:
         - ./data:/AstrBot/data    # 容器内 AstrBot 数据目录以实际镜像 WORKDIR 为准
       ports:
         - "6185:6185"             # WebUI 端口按实际配置
   ```

   启动后在宿主机确认数据文件存在：

   ```bash
   ls -la ./data/plugin_data/astrbot_bedstory_plugin/
   # 应出现 bedtime_story.db、bedtime_story.db-wal、bedtime_story.db-shm（WAL 文件在运行期存在）
   ```

3. 在 AstrBot WebUI 插件管理重载/启用「睡前故事」，到插件配置页按需调整 `chat_provider_id`、推送时间等。
4. 在目标 QQ 群内由 **Bot 管理员**（`admins_id` 中的账号）发送：

   ```text
   睡前故事 开启
   ```

   默认不会自动给任何群推送，必须先执行开启；`开启` 会记录最近一次有效的 `unified_msg_origin`，`unique_session` 开启与否均可正常主动推送。
5. 可选自检：

   ```text
   睡前故事 状态
   睡前故事 测试           # 仅预览，不推进进度
   许愿 失眠的猫
   当前连载
   ```

6. 依赖：仅使用 Python 标准库与 AstrBot 自带接口，无需额外 `pip install`。

## 7. SnowLuma 2.4.2 合并转发自检项

上线前建议在测试群逐项确认：

1. **昵称展示**：`睡前故事 测试` 发出的合并转发卡片内，每个节点的发送者昵称应显示 Bot 自身昵称（来自 `get_login_info` 或 `bot_nickname` 配置），而不是群友昵称或空白。若 SnowLuma 未返回昵称，配置 `bot_nickname` 即可覆盖。
2. **节点数量与呼吸感**：合并转发应拆为 1 个标题节点 + 2–4 个正文节点 + 1 个晚安结语节点，而不是整篇塞进单个气泡。
3. **顺序与开场**：先收到极简开场 `🌙 《标题》`（有灵感时带一行 `灵感来自 ...`），约 1.2 秒后再收到合并转发；若偶发乱序，可将 `send_gap_seconds` 调至 1.5。
4. **前情提要**：中篇第 2 天预览/发送时，开场消息应为 `🌙 《标题》（2/3）` 且不出现 `@`；合并转发第一个节点应为 `《标题》（2/3）` 且带「前情提要：…」。
5. **降级链路**：若日志出现 `合并转发发送失败，自动降级为纯文本`，群内应收到一条含标题、前情提要、正文空行分段与晚安结语的普通文本消息，不应崩溃或漏发；`send_logs` 中会有一条 `degraded` 成功记录和一条 `forward` 错误记录。
6. **SnowLuma 兼容**：确认其 OneBot v11 实现支持 `send_group_forward_msg` 的 `messages` 节点数组格式（`{"type":"node","data":{"user_id","nickname","content":[{"type":"text","data":{"text"}}]}}`）。若协议端不支持合并转发，插件会自动走纯文本降级，不影响正常讲故事。
7. **数据持久化**：重启容器后执行 `睡前故事 状态`，今日计划时间（抖动分钟数）、连载进度、灵感罐数量应保持不变。

## 8. 测试

```bash
python -m pytest -q
# 119 passed
```

测试不依赖 AstrBot 运行环境（`tests/conftest.py` 提供标准库 `asyncio.run` 的协程测试垫片），覆盖：

- 单篇投递 → 归档避雷库 → 次日抽新篇并带入历史避雷；
- 中篇 3 节一次性生成落盘，第 2、3 天零 LLM 调用、带 `recap`、末节归档且灵感 `consumed`；
- 连载期投喂灵感不拒收、长度/每日上限/敏感词；
- 活跃群顺延 10–12 分钟、抵达或临近 23:50 不再顺延直接发送；
- 重启同日幂等、截止前补发、超过 23:50 跳过当天、23:50 整分钟仍允许补发；
- 代码围栏 JSON、缺字段、节数不符、空 `recap`、字数越界、网络异常时的解析/重试与反馈；
- 合并转发异常或返回 `False` 时自动降级纯文本并保留空行分段；
- 提示词覆盖：灵感优先模式（屏蔽起跳词/视角、风格降级为参考）与无灵感发散模式（`_plan` 划掉惯性念头 + 中性起跳词 + 近期 `motifs` Tabu 避重）、动态人格后置与防闭合逃逸、动态推荐字数、网络异常重试不污染反馈、老库自动补 `motifs_json` 列、不传 `tools`；
- 预览不推进进度、正式立即发送幂等、跳过本节、重置连载、时间指令校验；
- `main.py` 胶水层：无前缀 / `@Bot` / 斜杠触发、管理员过滤顺序与私聊提示、人格 dict/对象/异常兜底、Provider 动态/指定切换、`get_login_info` 缓存、`AstrBotComponentKit` 组装极简开场与多节点转发；
- 时区 `ZoneInfo` 缺失时兜底 UTC+8、配置边界与错误值回退；
- 过期清理：超期 `active_series`、旧 `daily_schedule`/`send_logs`、旧 `consumed`/`deleted` 灵感、每群 300 条与 365 天历史裁剪，`pending`/`assigned` 灵感、未过期数据与 `group_configs` 原样保留；错误字段截断与活跃滑窗清理。

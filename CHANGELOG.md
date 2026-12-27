# Changelog

LivingArchive（AstrBot 插件 `astrbot_plugin_livingarchive`）的版本变更记录。

版本号遵循语义化版本；AstrBot Dashboard 与插件市场会读取本文件作为「更新日志」。

## 0.5.9 (2026-12-27)

合并转发服务宿主迁移兼容：`forward_reader` 功能已并入 `astrbot_plugin_better_qq_chat` v0.5.0。归档时的 `forward-reader` 服务查询改为先查新宿主 `acceleratoryue/astrbot_plugin_better_qq_chat`、未命中再回退旧独立插件 `forward_reader`（均 `timeout=0`），切换无空窗，老版本独立插件依然可用。

## 0.5.8 (2026-12-27)

- 新增合并转发内容摘要归档：档案记录包含 `Forward` 组件的消息时，可选对接官方插件 `astrbot_plugin_forward_reader` 的 `forward-reader` 服务（通过 `context.service.require` 零等待 `timeout=0` 获取句柄），将真实的合并转发摘要 `[合并转发·共N条] ...` 写入原文档案，使 BM25 检索和 `read_chat_archive` 能搜到并看懂历史转发内容。
- 完全向后兼容：未安装或未启用 `forward_reader`、宿主低于 AstrBot 4.30.4 或无 `context.service`、转发过期不可读取时，自动回退原有 `[转发: 消息ID]` 记录格式，不产生异常或额外延迟；只在官方服务可用时生效，插件自身不发起任何模型调用。
- `extract_message_content` 新增可选参数 `context`（默认 `None`），外部调用签名完全兼容。

## 0.5.7 (2026-12-26)

### 修复
- **Bot 发的表情包（QQ 贴纸/动图表情）记录不到**：
  1. `meme_manager` 的 `send_meme` 工具与 `after_message_sent` 表情补发直接调用 `event.send`（在普通 `on_llm_response` 记录口径与 `platform.send_by_session` 主动发送钩子之外），普通回复附加的表情包图片也走 `event.send` 而非 `send_by_session`；
  2. `meme_manager` 在发往 aiocqhttp 前会把表情图片替换为自定义组件 `_OneBotSticker`（继承 `BaseMessageComponent` 而非 `Image`，`type=Image`、`sub_type=1`、`file=base64://...`），原组件判断只认 `isinstance(component, Image)`，导致文字抽取完全漏掉该组件、媒体落盘也无法识别。
  现在同时补齐两层：
  - 在事件实例上包装 `event.send`（只记 `await original` 成功发出的链；跳过 `AgentWakeupEvent` 与 `tool_call`/`agent_stats` 等控制消息），默认口径 `capture.assistant_source=sent` 直接以实际发出链为准（文本已剥离标签、含表情包，且被门控拦截未发出的回复不再误记）；保留 `llm` 兼容旧口径（旧口径下额外补捕获工具/装饰层发出的图片与表情）。与 `send_by_session` 钩子通过跳过 `agent_wakeup` 保证互不重复。
  - `extract_message_content` / `component_type` / `MediaService` 增加基于 `ComponentType.Image` 的组件识别，并把 QQ 贴纸标注为 `[表情: …]`；支持 `base64://` 组件解码落盘（按 GIF/PNG/JPG/WEBP 魔数识别扩展名并复用 sha 去重），落盘后清理临时文件。

## 0.5.6 (2026-12-26)

### 修复
- **窗口向量超过 32,766 后混合检索报错 `too many SQL variables`**：SQLite 单条语句 `?` 参数上限为 32,766，当已 embedding 窗口数超过该上限（本机于 2026-12-24 18:32 跨过）后，向量缓存刷新 `_ensure_vectors()` 调 `get_windows(ids)` 一次传入全部窗口 ID 直接抛 `OperationalError: too many SQL variables`，并连带让整轮混合检索失败（含关键词检索；工具审计中 `12-24 18:34` 起已出现真实报错）。现在 `get_windows` / `get_messages` 按 500 一批分块查询并合并排序；`ArchiveSearch` 向量分支额外加 try/except 兜底，向量侧异常时降级保留 BM25/精确检索结果。

## 0.5.5 (2026-12-26)

### 修复
- **定时任务与模型主动发送未入库**：cron 唤醒（`AgentWakeupEvent`）与模型调用的 `send_message_to_user` 工具最终走 `Context.send_message` → `platform.send_by_session` 直发平台，不经过普通回复的 `on_llm_response` / `RespondStage`，且原 `_skip_event` 会跳过 `agent_wakeup` 事件，导致这类 Bot 消息完全缺失（包括跨会话工具消息）。
  现在在各平台**实例**上包装 `send_by_session`（`core/proactive.py`）：只捕获实际发送成功的主动通道消息，按**目标会话**写入 `role=assistant` 记录（跨会话消息正确归属接收会话），复用媒体落盘与文本提取并自动进入窗口/索引；与普通回复的 `event.send` 路径零重复，也不介入 `Context.send_message` 的多插件包装链（兼容 AstrNa / smart_segment / voice_reply）。黑名单会话遵循既有策略跳过。
- 新增配置 `capture.include_proactive_sends`（默认 `true`）。

### 改进
- 原文档案页与工具审计区分页栏支持「跳至指定页」（输入页码后点击按钮或按 Enter；越界自动收敛到末页）。

## 0.5.4 (2026-12-17)

- 适配 AstrBot 4.30.5 官方插件间服务（`context.service`）：新增 `initialize()` 钩子发布 `archive-read` 只读服务（`search` / `recent` / `stats`）及 `contract/archive-read/__init__.pyi` 存根，遵循既有会话作用域与黑名单策略；
- `_conf_schema.json` 为 `embedding.provider_id` 和 `search.rerank_provider_id` 增加 `select_provider_embedding` / `select_provider_rerank` 模型选择器。

## 0.5.3 (2026-12-15)

消除唤醒消息重复捕获、媒体跨天复用、清理移入线程、embedding 日志降频。

### 修复
- **唤醒消息重复捕获**：`ArchiveCaptureFilter`（全量消息）与 `on_llm_request`（唤醒消息）会对同一事件各调度一次 `role=user` 捕获，导致 `_build_row` 里的媒体下载/落盘执行两遍（随后 `INSERT OR IGNORE` 丢重复行）。现在以事件 extra `_archive_user_capture_scheduled` + `(umo, message_id)` 120 秒键双重去重，媒体只下载一次；
- **媒体跨天去重**：旧版按 `YYYY/MM/DD/<sha24>.<ext>` 落盘，同一内容隔天再发会再存一份。现在惰性扫描 `media/` 建立 `sha24 → 文件` 索引，优先复用已有文件并刷新其 mtime（保留期从最近引用重新计时），索引/记录仍按每次来源追加；
- **清理不阻塞事件循环**：`MediaService.prune` 的目录遍历与删除移到 `asyncio.to_thread`（`_prune_sync`），清理后作废内容索引下次重建。

### 改进
- `EmbeddingService.resolve` 仅在 provider/模型/维度变化时打印「Embedding Provider 已就绪」，每 5 分钟复核降为 DEBUG；Provider 丢失时重置记录，恢复后会重新打印；
- 文档补充跨天复用、重复捕获去重与清理线程化说明；本地保留期配置调整为 7 天（`capture.media_keep_days=7`）。

### 测试
`tests/run_all.py` 8/8 通过；新增 `tests/dedupe_test.py` 覆盖：同事件/同 message_id 去重、跨天复用旧文件并刷新 mtime、复用后按保留期不被误删。

## 0.5.2 (2026-12-05)

发送者身份修正：以 QQ 号（平台账号 ID）为唯一身份，群昵称只作为显示名与历史别名，解决"重名账号无法区分、中途改昵称无法归并"的问题。

### 新增

- **发送者身份表**（schema v4）：新增 `archive_senders`（账号级身份：最新昵称、消息数、首末时间、是否 bot）与 `archive_sender_names`（昵称历史：每个昵称的使用时间跨度与消息数），启动时自动从历史消息回填，无需手工迁移。
- **发送者解析**：`sender` 参数现在支持 QQ 号、`platform:账号`、当前昵称、**历史昵称**；昵称会解析到账号再过滤，因此按旧昵称查询能取回该账号改名前后的全部消息；同名账号会分别匹配并标记歧义（搜索结果的说明行会列出匹配到的账号）。
- **Dashboard**：消息列表、详情、上下文、导出与核对结果统一显示为「昵称（QQ:账号）」；CSV 导出新增 `sender_id` 列；发送者输入框支持按昵称/QQ 号自动补全账号列表。
- **命令**：
  - `/archive sender <QQ号或昵称>`：查看账号身份与昵称历史（同名时列出所有匹配账号）；
  - `/archive rebuild-senders`：从消息表重建发送者身份表。
- **页面 API**：新增 `page/senders`（发送者目录）与 `page/sender`（身份详情/昵称时间线）。
- LLM 工具输出与统计结果中的发送者改为「昵称（QQ:账号）」，`archive_chat_stats` 的 `top_senders` 按账号归并并返回 `sender_id`、`label`、`names`。

### 变更

- 发送者筛选（搜索、时段读取、统计、Dashboard）统一走账号解析，不再依赖"消息当时的昵称"做字符串匹配。
- 用户模式下的跨会话私有内容过滤同时按 `sender_id` 与 `sender_identity` 比对，避免同名账号误判。
- 删除/保留期清理后自动重建发送者身份表，统计不漂移。
- 版本号 0.5.1 → 0.5.2。

### 修复

- 同一昵称被多个账号使用时，筛选/统计会把它们混在一起。
- 账号改昵称后，按新昵称搜索查不到旧消息、统计把一个人拆成两个人。
- 核对 LivingMemory 记忆时只显示昵称，无法确认原文发送者到底是谁。

### 升级注意

1. 覆盖插件目录后重载插件即可；schema v3 → v4 迁移会自动建表并回填（实测 6.6 万条消息约 1 秒内完成，无需手工操作）。
2. 回填依据是历史消息里已经记录的 `sender_id`（本次实测 66,266 条全部为非空账号 ID），因此改名历史可以完整还原；如果某些历史导入数据本身没有账号 ID，会保留"仅昵称"的显示，不参与账号归并。
3. 发送者身份表可通过 `/archive rebuild-senders` 随时重建；清理旧消息后建议重建一次（插件也会在清理后自动重建）。

## 0.5.1 (2026-12-05)

项目规范化版本：对齐 AstrBot 4.30 插件开发标准，补齐发版所需文档，功能行为不变。

### 新增

- `CHANGELOG.md`：补齐插件标准更新日志，消除 AstrBot 启动时 `has no changelog file` 告警，Dashboard 插件详情页的「更新日志」可正常展示。
- `logo.png`（256×256）：按 AstrBot 约定补充插件图标，Dashboard 插件列表与插件市场可正常显示。
- `tests/run_all.py`：一键顺序执行全部离线回归测试，输出逐项结果与汇总，便于发版前验证。
- `.gitattributes`：统一文本换行与二进制文件标记。
- README 补充安装/更新、兼容性矩阵、页面入口、目录结构、隐私与数据保留、卸载说明与更新日志链接。

### 变更

- **插件页面迁移到标准位置**：`pages/原文档案/` → `views/archive/`，并在 `metadata.yaml` 用 `views:` 声明（AstrBot 4.30 的 View 规范；View 名称限定为 `[a-zA-Z0-9_-]`，中文名不再作为目录与 View ID，仅作为标题展示）。
- `.astrbot-plugin/i18n/*.json` 同步改为 `views.archive` 键，保留中英双语标题与描述。
- `metadata.yaml` 新增 `category: ai_context`，版本号更新至 `0.5.1`。
- `core/tools.py` 改用 AstrBot 4.30 公共导入（`astrbot.api` / `astrbot.api.agents`），不再依赖内部模块路径。
- `requirements.txt` 补依赖上界（`numpy<3`、`aiosqlite<1`）。
- 测试与运维脚本去掉本机绝对路径：`tests/page_api_test.py` 改为自建临时库，`scripts/import_journal.py`、`scripts/restore_backup.py` 改用 `LIVINGARCHIVE_DB` / `LIVINGMEMORY_CONFIG` 环境变量。
- 统一源码文件权限位（去掉多余的可执行位），补充 `.gitignore` 的缓存/编辑器目录项。
- 版本号 0.5.0 → 0.5.1。

### 升级注意

1. 覆盖插件目录后重载插件即可生效，无需数据库迁移。
2. Dashboard 左侧插件页面中，该页面的入口名称仍是「原文档案」，但内部 View ID 变为 `archive`；如收藏了旧页面链接请重新从插件页面列表进入。
3. 页面静态资源、插件 Web API 路径与配置项均未改动，已保存的配置继续有效。

## 0.5.0 (2026-12-04)

媒体本地化版本：图片/语音/视频/文件首次出现时落盘保存，聊天原文中的临时 CDN 链接替换为本地路径；同时优化窗口 embedding 的批处理吞吐。

> 本版未单独发版，内容随 `0.5.1` 一同发布。

### 新增

- **媒体本地保存**（`capture.save_media`，默认开启）：媒体组件首次出现时下载到插件数据目录，聊天记录内容写入本地绝对路径；历史消息中的外链**不做补抓**，仍保持原样。
- 媒体存储采用内容 SHA256 去重，路径为 `media/YYYY/MM/DD/<sha256前24位><扩展名>`，同一文件多次转发只存一份。
- 新增配置项：`capture.media_dir`（默认 `media`）、`capture.media_keep_days`（默认 30 天，0 为不清理）、`capture.media_max_file_mb`（默认 50 MB，超限只保留原引用）、`capture.media_download_timeout_seconds`（默认 30 秒）。
- 消息表新增 `media_json` 字段（schema v3，启动时自动幂等迁移），记录每个媒体文件的原引用、本地相对路径、SHA256、大小与过期时间。
- 每日维护任务按 `capture.media_keep_days` 清理过期媒体文件，并支持首启补跑；新增 `/archive prune-media [days]` 手动清理命令。
- Dashboard 消息接口返回 `media` 列表，页面可展示消息附带的本地媒体。

### 优化

- 窗口 embedding worker 改为按窗口文本长度排序后再成批提交：ONNX INT8 模型会按 batch 内最长文本补齐，长度排序可显著减少 padding 浪费，长窗口不再拖慢同批短窗口。

### 升级注意

1. 更新后重载插件即可，`media_json` 列与 schema v3 迁移自动完成，无需手工迁移。
2. 仅对升级之后新收到的媒体执行落盘；旧消息保持原链接不变。
3. 媒体文件不在 `archive.db` 内，备份数据库不会包含 `media/` 目录，如需长期保留请单独备份插件数据目录下的 `media/`。

## 0.4.5 (2026-11-30)

- 新增 `archive_chat_stats` 的 `bucket` 参数，可一次返回按小时/按天的消息条数分布。
- 新增按工具类型统计的单轮调用预算：`search.max_tool_calls_per_turn`、`search.max_stats_calls_per_turn`、`search.max_range_calls_per_turn`（默认 3 / 20 / 8），避免模型在单轮内反复检索。
- 其他稳定性修正。

## 0.4.4 (2026-11-29)

- 新增工具 `read_chat_archive_range`（按时段读取原文）与 `archive_chat_stats`（精确统计）。
- 修复插件页面 Bridge 通信问题。
- 新增 Dashboard 页面「工具调用审计」「时段统计」相关接口。

## 0.4.3 (2026-11-29)

首个公开版本。

- 全量捕获所有会话的文本消息（群聊中 bot 未被 @ 也记录）。
- 跟随 LivingMemory 的群聊黑名单、隔离会话、人格过滤与 `memory_scope_mode`（session / user / global）。
- 中文 FTS5 二字组 + 窗口级 embedding，BM25 + 向量 RRF 融合检索。
- LLM 工具：`search_chat_archive`、`read_chat_archive`、`read_chat_archive_range`、`archive_chat_stats`、`verify_archive_memory`，按需调用、不自动注入。
- 管理员命令 `/archive` 系列：统计、检索、核对记忆来源、备份、压缩、清理、窗口重建、embedding 重建。
- Dashboard 插件页面「原文档案」：会话/发送者/关键词/时间检索、上下文展开、JSON/CSV 导出、维护与备份设置。
- 工具调用审计（作用域、结果条数、耗时），默认不记录查询原文。

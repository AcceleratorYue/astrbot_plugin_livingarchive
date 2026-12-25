# LivingArchive

LivingArchive 是 [LivingMemory](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory) 的**配套原文证据层**：持久化全量聊天记录，按需返回原始消息，而不是摘要记忆。

- 当前版本：`0.5.2`，更新日志见 [CHANGELOG.md](./CHANGELOG.md)
- 兼容 AstrBot `>=4.24.2,<5`（在 AstrBot 4.30.2 上验证）

## 安装与更新

**从仓库安装**：Dashboard → 插件管理 → 从 URL 安装，填 `https://github.com/AcceleratorYue/astrbot_plugin_livingarchive`；或从 [Releases](https://github.com/AcceleratorYue/astrbot_plugin_livingarchive/releases) 下载 `astrbot_plugin_livingarchive-<版本>.zip`，解压到 AstrBot 的 `data/plugins/`（目录名保持 `astrbot_plugin_livingarchive`）。

**更新**：用新版本覆盖插件目录后，在 Dashboard 插件管理里点「重载」即可。插件代码目录（`data/plugins/astrbot_plugin_livingarchive`）与运行数据（`data/plugin_data/astrbot_plugin_livingarchive`）是分开的，覆盖代码不会动到数据库与媒体文件。

首次启动会自动建库并执行 schema 迁移（当前 schema v3），无需手动初始化；重载后在日志中确认 `Plugin astrbot_plugin_livingarchive (x.y.z)`。

## 兼容性

| 组件 | 要求 |
|---|---|
| AstrBot | `>=4.24.2,<5`（4.30.x 已验证） |
| LivingMemory | 可选；2.15.x / 2.16.x 均可，未安装时独立工作 |
| Embedding Provider | 任意 OpenAI 兼容 embedding；推荐本地 BGE-M3（1024 维） |
| 数据库 | SQLite（WAL）+ FTS5；当前 schema v3 |

## 与 LivingMemory 的关系

- **不是 fork，也不是 LivingMemory 的替代品**。LivingMemory 负责记忆抽取、摘要、检索与注入；LivingArchive 只负责保存原始聊天记录，并在需要时提供原文证据。
- **配套关系**：安装 LivingMemory 后，Archive 会跟随其 `memory_scope_mode`、群聊黑名单、隔离会话和人格过滤配置；也可单独安装，此时按自身默认作用域工作。
- **只读 LivingMemory 数据**：`/archive verify` 和 Dashboard「记忆核对」只读取 LivingMemory 的 `documents` / `conversations.db`，用于核对记忆来源；Archive 不会写回、修改或删除 LivingMemory 的记忆。
- **原文与摘要分离**：Archive 不生成摘要、不做记忆衰减/合并；LLM 默认只拿 LivingMemory 的记忆，只有显式调用 `search_chat_archive` / `read_chat_archive` / `verify_archive_memory` 时才读取 Archive 原文。
- 两个项目可以独立升级；Archive 对 LivingMemory 的依赖仅限于公开配置和只读数据库结构，详见 `core/access.py`、`core/lm_bridge.py`。

## 它做什么

- 捕获所有会话的文本消息（群聊中 bot 未被 @ 也记录），并记录 Bot 的最终回复与主动发送（`send_message_to_user`、定时任务 cron、`context.send_message` 等，按实际目标会话入库；可用 `capture.include_proactive_sends` 关闭）；
- 图片、语音、视频、文件在第一次出现时下载到插件数据目录下的 `media/`，消息内容写入本地路径；默认保留 30 天，过期文件由维护任务清理（旧记录里的历史外链不做补抓）；
- 相同内容跨天/跨会话复用已有媒体文件并刷新 mtime（保留期按最近一次引用重新计时），不会在多个日期目录重复落盘；
- 唤醒消息的用户回合只捕获一次（采集过滤器与 `on_llm_request` 去重），避免媒体重复下载；
- 跟随 LivingMemory 的群聊黑名单：命中的会话不写入、不建窗口、不 embedding；历史数据保留但所有检索都排除；
- 跟随 LivingMemory 的 `memory_scope_mode`：
  - `session`：只查当前会话；
  - `user`：跨会话时只返回当前用户本人与 bot 的消息；
  - `global`：所有非黑名单会话；
- 中文 FTS5（二字组）+ 窗口级 embedding，BM25 + 向量 RRF 融合；
- 提供五个 LLM 工具：`search_chat_archive`、`read_chat_archive`、`read_chat_archive_range`、`archive_chat_stats`、`verify_archive_memory`，按需调用，不自动注入；
- 审计每次工具调用的作用域、结果条数与耗时（默认不记录查询原文）。

## 不做什么

- 不生成摘要、不做记忆衰减/归档/合并（这些仍由 LivingMemory 负责）；
- 不替代现有 `record_group_chat*.py` 记录器；Archive 从安装后实时捕获，旧历史仍在原记录器中；
- 不自动把原文塞进每轮上下文。

## 发送者身份（QQ 号与昵称）

- **身份主键是平台账号 ID（QQ 号）**：每条消息同时保存 `sender_id`（QQ 号）、`sender_name`（当时的群昵称）和 `sender_identity`；展示与检索以账号为准，昵称只是显示名。
- **改昵称自动归并**：插件维护 `archive_senders`（账号 → 最新昵称、消息数、首末时间）与 `archive_sender_names`（每个历史昵称的使用时间跨度）。按新昵称、旧昵称或 QQ 号筛选，都会先解析到账号，再取该账号的全部消息，不会因为改名把一个人拆成两个人。
- **同名账号分开**：昵称重名时按账号分别匹配；搜索结果会注明「该昵称匹配 N 个账号」并列出各自的「昵称（QQ:账号）」，不会混淆。
- **显示格式**：Dashboard、导出、LLM 工具结果统一为 `昵称（QQ:123456）`；CSV 导出包含 `sender_id` 列。
- **相关命令**：
  - `/archive sender <QQ号或昵称>`：查看账号身份、消息量与昵称历史（同名时列出所有匹配账号）；
  - `/archive rebuild-senders`：从消息表重建发送者身份表（清理旧消息后也可手动重建）。
- **迁移**：schema v4 启动时自动建立身份表并从历史消息回填；只需要消息里存在 `sender_id`（安装后捕获的消息都有），早期导入且没有账号 ID 的数据会保留"仅昵称"显示，不参与归并。

## 配置

使用 AstrBot 插件配置页，主要项：

- `capture.follow_livingmemory_blacklist`：默认 `true`
- `capture.save_media`：媒体本地落盘，默认 `true`
- `capture.media_dir`：媒体目录，默认插件数据目录下 `media/`
- `capture.media_keep_days`：媒体保留天数，默认 `30`；`0` 表示不自动清理
- `capture.media_max_file_mb`：单个媒体文件上限，默认 `50` MB
- `capture.media_download_timeout_seconds`：媒体下载超时，默认 `30` 秒
- `capture.window_size` / `window_overlap`：窗口切分，默认 8 / 2
- `embedding.provider_id`：当前使用 `local_bge_m3`（本地 BGE-M3，1024 维）；留空则使用 AstrBot 第一个 Embedding Provider
- `search.top_k`：默认 5
- `search.vector_candidates`：候选数
- `search.rrf_k` / `bm25_weight` / `exact_weight` / `vector_weight`：RRF 融合参数
- `search.time_decay_days`：时间衰减半衰期，0 关闭
- `search.sender_boost`：查询中出现发送者昵称/ID 时的加成
- `search.mmr_lambda`：MMR 多样性，1.0 关闭
- `search.aggregate_enabled` / `aggregate_similarity` / `aggregate_window_hours`：多人重复内容的聚合
- `search.max_tool_calls_per_turn` / `max_stats_calls_per_turn` / `max_range_calls_per_turn`：搜索 / 统计 / 时段读取的单轮预算（默认 3 / 20 / 8）
- `search.context_before` / `context_after`：命中后附带的原文条数，默认 2 / 2
- `access.follow_livingmemory_scope`：默认 `true`
- `access.log_query_text`：默认 `false`（只记录 query hash）
- `livingmemory.data_dir`：留空自动使用同级 `plugin_data/astrbot_plugin_livingmemory`
- `storage.retention_days` / `max_messages` / `max_db_mb`：按天数、消息数、数据库大小限制，0 为不限制
- `storage.audit_keep_days`：工具审计保留天数，默认 30，0 永久
- `storage.auto_compact`：低峰自动 VACUUM，默认开启

数据库默认位置：`data/plugin_data/astrbot_plugin_livingarchive/archive.db`。

## 命令（管理员）

- `/archive stats`：消息/窗口/embedding/DB/备份/保留状态
- `/archive count [after] [before] [sender]`：当前会话精确条数统计
- `/archive check-blacklist`：逐项检查黑名单会话是否 0 行
- `/archive search <关键词> [k]`：按当前作用域检索原文
- `/archive verify <memory_id>`：核对 LivingMemory 记忆的源窗口与 Archive 原文
- `/archive get <message_id> [before] [after]`：展开某条消息的前后文
- `/archive backup`：立即备份数据库
- `/archive compact`：VACUUM 压缩数据库
- `/archive prune`：按 `storage.retention_days` 清理旧原文并重建窗口
- `/archive prune-media [days]`：按媒体保留天数清理本地媒体文件，默认读取 `capture.media_keep_days`
- `/archive import <journal.jsonl> <group_id> [limit] [apply]`：导入旧记录器 journal（默认预检）
- `/archive rebuild-windows [session_id]`：重建窗口（导入后需要语义检索时用）
- `/archive rebuild-embeddings`：重置窗口 embedding，后台重建
- `/archive sender <QQ号或昵称>`：查看发送者账号、消息量与昵称历史（同名账号分别列出）
- `/archive rebuild-senders`：从消息表重建发送者身份表

## Dashboard

插件通过 AstrBot 4.30 的 View 规范注册插件页面：入口在 Dashboard 的插件页面列表，显示名为 **原文档案**（View ID 为 `archive`，声明在 `metadata.yaml` 的 `views` 中，页面资源位于 `views/archive/`）。页面支持：

- 按会话、发送者、关键词、时间范围筛选；
- 点击任意消息展开前后 5 条原文上下文；
- 发送者列与详情显示「昵称（QQ:账号）」，发送者筛选项支持昵称/QQ 号自动补全，改过昵称的账号会合并展示；
- 导出 JSON / CSV（CSV 含 `sender_id` 列）；
- 查看消息、会话、窗口、embedding、DB、黑名单、保留状态；
- 查看工具调用审计（调用者、会话、作用域、结果数、耗时、错误），支持筛选、翻页和 CSV 导出；
- 直接编辑保留期、备份保留天数、维护小时、审计保留期、消息/DB 上限与自动备份；
- 可启用外部 Rerank 精排（`search.rerank_enabled`，需 AstrBot Rerank Provider）；
- 手动触发备份、恢复所选备份、按保留期清理；
- 一键 VACUUM 压缩数据库。

## 备份与保留

- 默认每天自动备份到 `data/plugin_data/astrbot_plugin_livingarchive/backups/`；
- 备份保留 `storage.backup_keep_days` 天（默认 7）；
- `embedding.mode`：`window`（默认，8 条/窗口）或 `message`（每条消息单独 embedding，成本高；切换后执行 `/archive rebuild-windows`）；
- `search.ann_enabled`：窗口数达到 `search.ann_min_vectors` 时使用 FAISS HNSW；失败自动回退 numpy；
- `search.rerank_enabled`：可选外部 Rerank；
- `storage.retention_days=0` 表示永久保留（默认）；大于 0 时每日自动清理，并在清理前确保有当天的备份；
- 自动备份/清理默认在 `storage.maintenance_hour`（默认 4 点）执行；`-1` 表示任意小时；
- 首次启动仍会立即补一次备份，避免新装后没有备份；
- 支持按消息数/DB 大小兜底清理，并可在低峰自动 VACUUM；
- 工具审计默认保留 30 天。
- 手动清理：`/archive prune` 或 Dashboard 的「按保留期清理」按钮。

### 恢复备份

Dashboard「恢复备份」会先自动备份当前库，再覆盖并执行完整性/FTS 回归校验。

离线恢复（先停止 AstrBot）：

```bash
python scripts/restore_backup.py <backup.db>          # 默认只校验
python scripts/restore_backup.py <backup.db> --apply  # 覆盖当前 archive.db
```

恢复前会自动把当前数据库复制为 `archive.db.pre_restore_<时间>`。

## 与 AstrBot 内置消息记录工具的关系

AstrBot 内置 `get_group_message_history` 与 Archive 有部分重叠：

| | 内置 `get_group_message_history` | LivingArchive |
|---|---|---|
| 范围 | 仅当前群 | 当前群 + 按作用域跨会话 |
| 深度 | 默认最多 500/700 条（可配） | 受 Archive 保留策略限制，可到全量 |
| 时间范围 | 只能向前翻页/关键词 | `after` / `before` 精确时段 |
| 统计 | 无精确计数接口 | `archive_chat_stats`、`/archive count` |
| 时段列表 | 无 | `read_chat_archive_range`、Dashboard 时段查询 |

两者工具名不冲突，可以共存。优化建议：

- 如果只用 Archive，建议在 AstrBot 配置里关闭 `provider_ltm_settings.group_message_history_enable`，避免模型在两个相似工具之间犹豫；
- 如果保留内置工具，让模型把「最近 500 条上下文」交给内置工具，把「统计/时段/跨会话/更早历史」交给 Archive；
- Archive 启动时如果检测到内置工具开启，会打日志提示；Dashboard 也会显示提示。

## 工具

- `search_chat_archive(query, limit=5, sender="", after="", before="", context_messages=2)`
- `read_chat_archive(message_id, before=2, after=2)`
- `read_chat_archive_range(session_id="", after="", before="", sender="", limit=50, offset=0)`：按时段读原文
- `archive_chat_stats(session_id="", after="", before="", sender="", bucket="hour|day")`：精确统计；分桶时一次返回每小时/每天条数
- `verify_archive_memory(memory_id)`：核对 LivingMemory 记忆与原文依据（默认仅管理员）

> 统计与时段查询只覆盖 Archive 安装后的捕获数据（以及你主动导入的历史）；不会凭空恢复安装前的聊天。

工具只在模型需要原话/时间/细节时调用，不自动注入。

## 开发测试

```bash
python tests/run_all.py    # 一键跑全部离线回归测试
```

也可以单独运行某个测试，例如：

```bash
python tests/smoke_test.py
```

测试覆盖：中文 FTS、去重、窗口切分、session/user/global 作用域、黑名单、上下文读取、媒体落盘与去重、媒体保留期清理、数据库迁移、Dashboard 接口。

## 目录结构

```
astrbot_plugin_livingarchive/
├── main.py                 # 插件入口：事件捕获、命令、工具注册、维护调度
├── metadata.yaml           # 插件元数据与 View 声明
├── _conf_schema.json       # 配置 schema（Dashboard 配置页渲染）
├── requirements.txt        # 运行依赖
├── CHANGELOG.md            # 版本变更（Dashboard / 插件市场读取）
├── core/
│   ├── access.py           # 作用域与黑名单策略（跟随 LivingMemory）
│   ├── config.py           # 配置读取工具
│   ├── embedding.py        # 窗口 embedding worker
│   ├── importer.py         # 旧 journal 导入
│   ├── lm_bridge.py        # 只读访问 LivingMemory 数据库
│   ├── maintenance.py      # 备份、保留期清理、媒体清理、维护调度
│   ├── media.py            # 媒体下载、去重、清理
│   ├── page_api.py         # Dashboard 页面 Web API
│   ├── persona.py          # 人格解析
│   ├── search.py           # FTS/向量混合检索
│   ├── store.py            # SQLite 存储与 schema 迁移
│   ├── text.py             # 消息内容抽取与工具函数
│   └── tools.py            # LLM 工具实现
├── views/archive/          # Dashboard 插件页面（View ID: archive）
├── .astrbot-plugin/i18n/   # 插件元数据与页面标题的中英文案
├── scripts/                # 离线脚本：黑名单检查、journal 导入、备份恢复
└── tests/                  # 离线回归测试
```

运行数据（数据库、媒体、备份）位于 AstrBot 的 `data/plugin_data/astrbot_plugin_livingarchive/`，不随插件代码提交。

## 隐私与数据保留

- 所有数据只保存在本机 SQLite 数据库与插件数据目录，不发送到任何第三方服务；
- 检索默认按当前作用域过滤，跨会话/跨用户需要显式配置（跟随 LivingMemory 的 `memory_scope_mode`）；
- 工具调用审计默认只记录 query 的哈希与结果数，不记录查询原文（`access.log_query_text=false`）；
- 媒体文件按 `capture.media_keep_days` 自动清理，消息表中的本地路径不会随文件删除而改写（属预期行为）；清理扫描/删除在后台线程执行，不阻塞事件循环；
- 卸载插件不会自动删除 `data/plugin_data/astrbot_plugin_livingarchive/`，需要彻底清理时手动删除该目录。

## 许可证

[MIT](./LICENSE)


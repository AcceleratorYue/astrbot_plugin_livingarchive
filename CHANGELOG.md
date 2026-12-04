# Changelog

LivingArchive（AstrBot 插件 `astrbot_plugin_livingarchive`）的版本变更记录。

版本号遵循语义化版本；AstrBot Dashboard 与插件市场会读取本文件作为「更新日志」。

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

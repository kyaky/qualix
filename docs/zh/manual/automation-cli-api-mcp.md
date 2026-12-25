[English](../../manual/automation-cli-api-mcp.md) | **中文**

# 自动化：CLI、HTTP API、MCP

UI 能做的所有事情都可以通过脚本完成：Typer **CLI**、带 OpenAPI 的本地 **HTTP API**，以及面向 AI 助手的内置 **MCP** 服务器。

## CLI

入口：

```bash
python -m qualix.cli [GLOBAL OPTIONS] COMMAND ...   # from a checkout, with PYTHONPATH=src
qualix [GLOBAL OPTIONS] COMMAND ...                 # after pip install
```

全局选项（位于子命令之前）：`--project/-p PATH`（环境变量 `QUALIX_PROJECT`，默认 `./project.qlx`）、`--json`。条目引用（`--source`、`--code`、案例 id 等）接受 id 或层级路径。

### 命令族

| 命令族 | 用途 |
|---|---|
| 项目 | `init`, `info`, `serve`, `doctor`, `check`, `backup`, `restore`, `rescue`, `undo`, `redo`, `audit-verify`, `audit-log`, `audit-stats`, `audit-export` |
| 资料来源 | `import`, `import-defaults`, `import-survey`, `dataset`, `add-text`, `mkdir`, `ls`, `search`, `wordfreq`, `report` |
| 编码与代码本 | `add-code`, `code`, `codes`, `coding-query`, `qql`, `codebook` (export/import/move/merge/split/…), `coding` (span/in-vivo/recents/favourites/references), `autocode-paragraphs`, `autocode-speakers` |
| 案例与分类 | `case` (create/update/delete/link/unlink/from-sources/backfill/code/merge/split/set/…), `classification` (attributes/options/sheet-export/sheet-import), `crosstab`, `compare`, `framework-create` |
| 交换 | `import-qdpx`, `export-qdpx`, `import-nvivo`, `import-legacy`, `codebook import/export` (QDC/CSV/JSON/XLSX/DOCX), `export`, `share` |
| 隐私与审计 | `privacy` (consents, withdrawal, scan, mapping, retention, tombstones, vacuum) |
| AI 与自动化 | `ai-autonomy`, `ai-coder`, `ai-statement`, `ai-eval`, `prompts`, `chat`, `mcp`, `users`, `logbook`, `saved-query` |

每一章都会为其领域展示贴近实际的示例。机器可读输出：全局 `--json`（或某个命令族自带的 `--json`）在失败时会打印包含 `error`、`error_type`、`error_code` 的 JSON，并返回退出码 1。

## HTTP API

启动服务器，然后：

- React 工作台：`http://127.0.0.1:8765/app/`
- 经典工作区：`http://127.0.0.1:8765/`
- **OpenAPI schema（OpenAPI 规范）**：`http://127.0.0.1:8765/api/v1/openapi.json`
- 版本/健康检查：`http://127.0.0.1:8765/api/v1/version`

约定：

- 仅接受 JSON 对象；未知字段 → 400。`KeyError` → 404，`ConflictError`/`PermissionError` → 409，`ValueError` → 400；响应体为 `{"error": "..."}`（JSON 模式下额外包含 `error_type`/`error_code`）。
- 写入操作在单个事务中执行，可撤销的写入会记入日志。
- **隐私围栏**：知情同意撤回后，受保护的写入需要提供 `expected_privacy_revision`（可选 `draft_started_at`，UTC）；过期值会收到 409 `privacy revision changed; reload and retry`。
- 服务器默认绑定 `127.0.0.1`，且**没有身份认证**，请仅将其保留在回环地址上。

代表性端点（完整列表见 OpenAPI）：

| 领域 | 端点 |
|---|---|
| 项目 | `GET /api/v1/project`、`/api/v1/version`、撤销/重做 |
| 资料来源 | `GET/POST /api/v1/sources`、资料详情/文本、区域 |
| 编码 | 引用 CRUD、覆盖度、代码本树 |
| 查询 | `POST /api/v1/queries/matrix`、`/queries/crosstab`、`/queries/coding-comparison`、`/queries/human-ai-comparison`、QQL 帮助/运行 |
| 案例 | `GET/POST /api/v1/cases`、关联、删除预览、分类、工作表、调查导入/检查、数据集 |
| 框架 | `GET/POST /api/v1/frameworks`、单元格、摘录、关联 |
| 隐私 | 知情同意 CRUD、撤回、扫描、映射、墓碑记录 |
| AI | 设置、提供方预览/运行、建议、自主策略、提示词、对话 |
| QDPX | 导入/导出、损失报告 |
| 审计 | 筛选后的日志、统计、导出 |
| MCP | `POST /api/v1/mcp`（HTTP 传输） |

## MCP 服务器（AI 助手）

内置 MCP 服务器向 MCP 客户端（桌面 AI 助手和编辑器）提供一组安全且受策略门控的工具：

- **读取工具**：`project_info`、`list_sources`、`get_source`、`search_text`、`list_codes`、`coding_summary`、`list_codebook_tree`、`list_memos`、`get_memo`、`consent_state`、`audit_verify`。
- **需显式启用的写入工具**：`create_code`、`rename_code`、`move_code`、`merge_codes`、`create_memo`、`code_span`。

```bash
python -m qualix.cli --project study.qlx mcp status
python -m qualix.cli --project study.qlx mcp enable --mode sandboxed --write-tool create_code
python -m qualix.cli --project study.qlx mcp token create --name "assistant" --scope read --scope write
python -m qualix.cli --project study.qlx mcp config          # print mcpServers snippet
python -m qualix.cli --project study.qlx mcp serve            # stdio transport
# HTTP transport: POST http://127.0.0.1:8765/api/v1/mcp with a bearer token
```

MCP 读取会遵守隐私规则（知情同意状态可见；已撤回的内容已不存在）。写入工具需要项目启用选择性加入（opt-in）策略，并会像 UI 编辑一样接受审计。令牌通过 `mcp token` 子命令管理；`mcp disable` 会关闭服务器，同时保留策略和令牌。

## 桌面外壳自动化

- `QUALIX_PROJECT=path\to\study.qlx Qualix.exe`（或将该路径作为第一个参数传入）可打开指定项目；`.nvp` 路径会自动转换。
- `QUALIX_PORT`、`QUALIX_SIDECAR`、`QUALIX_PYTHON`、`QUALIX_SRC` 可覆盖后端解析逻辑（参见[快速开始](getting-started.md#7-环境变量)）。
- 窗口菜单对应 CLI 生命周期（Open/New/Recent）；关闭窗口会终止引擎进程树。

## 手动性能验证流程

修改导入、journal、快照或编码簿热路径前，请在隔离的临时目录运行规模检查：

```bash
# 原生数据集导入、撤销与重做（1 万行、10 万引用）
PYTHONPATH=src python scripts/bench_nvivo_datasets.py \
  --rows 10000 --columns 25 --codable 6 --refs 100000 --json

# 编码簿树、摘要、合并与拆分热路径
PYTHONPATH=src python scripts/bench_codebook.py \
  --codes 2000 --refs 100000 --json
```

`bench_nvivo_datasets.py` 只有在导入、自检、审计链、导入撤销/重做、显式数据集锚点删除/撤销/重做、撤回 journal 清理和指纹比对全部通过时才返回 0；输出包含各阶段耗时、JSON/journal/数据库大小、SQLite 变量上限与 tracemalloc 峰值内存。可传入 `--no-trace` 获取未开启追踪的耗时，并使用手动触发的 **Performance benchmark** GitHub workflow 生成三次运行中位数报告。请在 PR 或发布验证记录中附上命令、机器、commit 与 JSON 结果。阈值应以固定样本为准：仅在实测回退或超过临时预算时再优化。

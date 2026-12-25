[English](../../manual/privacy-ai.md) | **中文**

# 隐私、知情同意、AI 与审计

Qualix 将知情同意、AI 处理规则和审计历史**保存在项目数据库内部**，因此它们会随 `.qlx` 文件一起迁移。

## 知情同意登记（Privacy 标签页）

- **+ New consent（+ 新建知情同意）**：参与者代码/化名（必填）、可选的姓名和联系方式（撤回时擦除）、参考编号/表单 ID、到期日期、**用途**（`analysis`、`quotation`、`sharing`、`ai_processing`，默认：前三项；必须显式勾选 `ai_processing` 才允许调用提供方）以及关联的资料。
- 知情同意卡片支持 **+ Link sources（+ 关联资料）**、解除资料/案例关联、**Pause (pending)（暂停，待定）** / **Grant（授予）**，并显示状态（`granted`、`pending`、`declined`、`expired`）、用途和日期。
- **Sharing & retention（共享与保留）**：复选框“在向 AI 提供方发送任何资料之前，要求存在已记录的知情同意（包含 `ai_processing`）”；**仅标记（flag-only）**的保留期（天数）会标记较早的资料以供审查，绝不会自动删除。
- **PII scan（PII 扫描）**：**Scan sources, memos & annotations（扫描资料、备忘录与批注）**（`scope=content`）或 **Scan all project text（扫描所有项目文本）**（`scope=all`，额外包含元数据、日志簿、对话、AI 使用声明、提示词、报告、框架、查询、矩阵、选项、知情同意字段）。扫描发现仅在本地显示（从不存储），并列出类别（email、phone、url、ip、name）、文本、位置和置信度。
- **Pseudonym mapping（化名映射）**：确定性映射，可下载为 CSV/JSON。其中包含真实姓名/联系方式，请务必保密，绝不要将其纳入分享包。
- **Static share package（静态分享包）**：下载脱敏后的 HTML/zip 文件（参见[资料来源、导入与导出](sources-import-export.md#分享包)）。

### 撤回（不可逆）

知情同意卡片上的 **Withdraw…（撤回…）** 会打开确认窗口，列出关联的资料/案例以及所有将被清除的内容（资料、区域、编码、批注、备忘录、AI 运行、查询快照、矩阵、报告、嵌套资料、其他知情同意关联）。可选选项：

- *同时对仍保留的备忘录、批注、日志簿、对话和分析文本中已撤回的标识符/PII 按句脱敏*
- *同时清除包含已撤回标识符或 PII 模式的未关联备忘录*

确认后，关联数据会被永久删除，一条**墓碑记录（tombstone）**会记录此次撤回的信息（参与者代码、时间戳、范围、计数、原因；切勿在原因中写入标识符），缓存会失效，并执行安全磁盘清理（WAL 检查点 + `VACUUM`）。如果清理仍处于待处理状态，会出现 **Retry secure cleanup（重试安全清理）**。撤回会使撤销栈失效：已清除的数据无法恢复。**外部备份和导出文件不会被改动，请另行销毁它们。**

发生任何撤回后（`privacy_revision > 0`），受保护的写入需要当前的 `expected_privacy_revision`；React UI 会自动发送该值，而 CLI 工具可能需要通过 HTTP API 操作。

### 隐私 CLI

```bash
python -m qualix.cli --project study.qlx privacy list
python -m qualix.cli --project study.qlx privacy create --code P01 --name "Helen Carter" \
  --purposes analysis,quotation,sharing,ai_processing --source "Files/Interviews/Helen"
python -m qualix.cli --project study.qlx privacy link <consent-id> "Files/Interviews/Ken"
python -m qualix.cli --project study.qlx privacy scan --scope all --limit 500
python -m qualix.cli --project study.qlx privacy mapping --out private/pseudonyms.csv --format csv
python -m qualix.cli --project study.qlx privacy withdraw <consent-id> --reason "participant request"
python -m qualix.cli --project study.qlx privacy withdraw <consent-id> --source "Files/Interviews/Helen" \
  --redact-residual --purge-unlinked-memos
python -m qualix.cli --project study.qlx privacy withdraw-source "Files/Interviews/Wanda" --reason "erasure request"
python -m qualix.cli --project study.qlx privacy tombstones
python -m qualix.cli --project study.qlx privacy vacuum
python -m qualix.cli --project study.qlx privacy retention --days 365
```

相关：`import-defaults set --set '{"consent_policy":"link_existing","consent_id":"<id>"}'` 会将每次新导入关联到现有的知情同意；要恢复早于某次撤回的备份，必须使用 `restore --allow-privacy-rollback`。

## AI（可选）

AI 在每个项目中**默认关闭**；在启用并配置提供方之前，不会有任何数据离开你的机器。仅支持语言模型（不支持嵌入、重排序或 ASR）。

### 提供方运行与有依据的建议（AI & autonomy 标签页）

1. 确保资料具有包含 `ai_processing` 的有效知情同意（在需要时），并勾选 **Project AI enabled（启用项目 AI）**。
2. 展开 **Provider run（提供方运行）** 并选择：资料、提供方（`OpenAI-compatible`、`Ollama (local)`、`n1s.ai preset`）、基础 URL、模型、可选的 API 密钥环境变量名（密钥值绝不会存储在项目中）、提示词名称（默认 `coding`）以及可选模板。
3. **Preview data to send（预览待发送数据）**：不会发生任何网络调用。请检查确切的目标 URL、模型、资料文本、代码本/指令、载荷和凭据来源。预览在 600 秒后过期，并绑定到一次性运行令牌。
4. **Generate suggestions（生成建议）** 会创建建议；**Cancel run（取消运行）** 会停止正在进行的运行。
5. 逐条审查建议：其中会显示引用文本、置信度、理由以及 **Verbatim grounded（逐字有据）** 状态。**Confirm（确认）** 仅对有依据的 `suggested` 项启用；**Dispute（提出异议）** 和 **Reject（拒绝）** 用于处理分歧。确认一条建议会创建一条 AI 编码者引用（在界面上以 `AI` 标记）；如需撤回，先 **Dispute（提出异议）** 再 **Reject（拒绝）**。所有决定都会被审计，并在适用时可撤销。

只会调用你配置的端点；没有遥测，也没有默认云服务。建议使用 HTTPS 端点；本地模型允许使用明文 HTTP。

### 自主策略

默认模式为 **review**（每条建议都等待人工处理）。可选模式：

- **cruise**：策略会自动确认（或拒绝）符合条件的有依据建议；其余所有内容都会进入**例外队列**等待人工处理。需要输入 `ENABLE CRUISE` 才能启用。
- **full_auto**：仅项目所有者可用；需要输入 `ENABLE FULL AUTO`，且到期时间必须在 30 天内。
- **Administrator lock（管理员锁定）** 会冻结策略评估和例外处理，直到项目所有者使用 `UNLOCK AUTONOMY` 解锁。

策略字段：`min_confidence`（0-1，默认 0.9）、`max_auto_confirms_per_run`（10）、`max_auto_confirms_per_source`（5）、`allowed_code_ids` / `denied_code_ids`（仅限可编码的主题代码；同一个代码不能同时出现在两者中；删除/合并可能使列表耗尽，此时按失败关闭处理）、`require_consent`（默认 true）。拒绝优先于允许。**Evaluate pending suggestions（评估待处理建议）** 会应用该策略。例外队列支持 **Confirm（确认）** / **Reject（拒绝）** / **Dismiss（忽略）** 操作，并可填写备注。除非启用 **Send code descriptions（发送代码描述）**（默认关闭），否则代码描述不会发送给提供方。

```bash
python -m qualix.cli --project study.qlx ai-autonomy status
python -m qualix.cli --project study.qlx ai-autonomy set --mode cruise --confirm "ENABLE CRUISE" \
  --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-autonomy evaluate --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-autonomy exceptions --status open
python -m qualix.cli --project study.qlx ai-autonomy resolve <exception-id> --action confirm --note "reviewed quote" \
  --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-autonomy lock --lock --reason "mid-study freeze" \
  --user 00000000-0000-0000-0000-000000000001
python -m qualix.cli --project study.qlx ai-coder status
python -m qualix.cli --project study.qlx ai-coder compare --json
```

`ai-coder visibility --hide/--show` 控制 AI 引用是否出现在编码列表中；`ai-coder compare` 报告人工与 AI 的一致性和 κ。

### 提示词、对话与 AI 使用声明

- **Prompts & chat（提示词与对话）**：编辑带版本的提示词（可覆盖内置提示词；项目提示词叠加在全局提示词之上；变量 `{{input}}`、`{{source_text}}`、`{{codebook}}`、`{{extracts}}`）、创建/删除自定义提示词，并进行对话：
  - **Offline (deterministic)（离线、确定性）**：不调用提供方，返回带引用的有依据回复；助手消息可以保存为备忘录，并关联到所引用的资料。
  - **External provider (consent-gated)（外部提供方、受知情同意门控）**：先预览确切的请求，再发送；预览会过期，并与请求身份绑定。
- **AI-use statement（AI 使用声明）**：自动生成的事实信息（运行次数、人工确认数与策略确认数）以及可编辑草稿，可下载为 Markdown、HTML、Word、Excel、PDF 或 JSON。它还可以作为报告内容块包含在报告中。
- CLI：`prompts`（list/show/create/save/delete）、`chat`（离线发送、列出会话）、`ai-statement`（show/save/export）、`ai-eval`（离线基准测试）。

## 审计与撤销

**Audit（审计）** 标签页显示哈希链有效性、AI 运行次数、MCP 工具调用次数、隐私计数以及撤销/重做状态，并提供筛选条件（事件类型、操作者、检索、起止时间、排序），可将筛选后的日志导出为 JSON、CSV、HTML 或 Markdown。事件包含操作者、条目、命令和详情 JSON。

- `event_log` 通过数据库触发器保持仅追加。知情同意撤回会有意擦除并重新封存受影响的记录，因此链验证会把该边界视为预期情况。
- 大多数编辑会记入日志以支持撤销/重做（`qualix undo` / `qualix redo`、工具栏按钮）。撤回清除、自主策略清理以及某些管理性裁剪有意设为不可撤销。

```bash
python -m qualix.cli --project study.qlx audit-verify
python -m qualix.cli --project study.qlx audit-stats
python -m qualix.cli --project study.qlx audit-log --limit 20 --order desc
python -m qualix.cli --project study.qlx audit-export --out audit.csv --format csv \
  --type ai.suggestion_confirmed
```

[English](../../manual/workbench-tour.md) | **中文**

# 工作台导览

Qualix 从同一个引擎提供两个本地界面：

- **React 工作台** - `http://127.0.0.1:8765/app/`（这是桌面应用默认打开的界面）。
- **经典工作区** - `http://127.0.0.1:8765/`（桌面风格功能区；见本章末尾）。

## 侧边栏导航

| 标签页 | 功能 |
|---|---|
| **Overview（概览）** | 项目统计、引导式后续步骤（添加资料 → 构建代码本 → 编码）、最近资料、导出入口、最近一条审计事件。 |
| **Cases（案例）** | 案例、分类、类型化属性、分类工作表。见[案例与分类](cases-classifications.md)。 |
| **Frameworks（框架）** | 框架矩阵（行 × 代码列，带摘要）。 |
| **Sources（资料）** | 添加/导入资料、阅读文本、快速编码、批注、编码者筛选。 |
| **Coding（编码）** | 主编码工作区：资料列表、带高亮的阅读器、代码面板、就地编码、引用检查器。 |
| **Codes（代码）** | 代码本工作区：树/表格、属性、合并/拆分/移动、导入/导出。 |
| **Memos（备忘录）** | 项目备忘录和笔记。 |
| **Compare（比较）** | 人工与 AI 的比较以及信度（κ）。 |
| **Reports（报告）** | 项目摘要、可配置的已保存报告、下载。 |
| **Explore（探索）** | 共现/关系/层级图，支持 SVG + JSON 导出。 |
| **QDPX** | REFI-QDA 项目导入/导出，附带损失报告。 |
| **Search（检索）** | 跨资料全文搜索；运行已保存的文本/编码/QQL 查询。 |
| **Logbook（日志簿）** | 研究日记条目。 |
| **Prompts & chat（提示词与对话）** | 带版本的提示词库，以及带引用的离线对话。 |
| **AI & autonomy（AI 与自主策略）** | AI 提供方设置、有依据的建议、自主策略。 |
| **Privacy（隐私）** | 知情同意登记、PII 扫描、撤回、化名、分享包。 |
| **Audit（审计）** | 哈希链事件日志，支持筛选和导出（JSON/CSV/HTML/MD）。 |

顶部栏（所有标签页）：**Refresh（刷新）**、**Undo（撤销）**、**Redo（重做）**、**Export（导出）**。侧边栏页脚显示本地/私有说明、**Export project（导出项目）** 以及经典工作区的链接。

## 资料工作区

- **+ Add source（添加资料）**（或概览页的引导卡片）会打开 **Add a source（添加资料）** 模态框：
  - **Paste text（粘贴文本）** - 输入文本，或选择一个本地 `.txt`/`.md`/`.csv` 文件；浏览器会将其读入表单。
  - **Import local file（导入本地文件）** - 提供 TXT、Markdown、DOCX、PDF、HTML、RTF、ODT、CSV/TSV 或 XLSX 文件的绝对路径；由**引擎**从磁盘读取该文件（不会上传到任何地方）。
- 阅读器显示**覆盖率（Coverage）** 指示条、字数以及已编码段落数。
- 快速编码：选择文本，选取一个代码（或输入新的代码名称以进行就地编码），然后按 **Code selection（编码所选内容）** 或 `Ctrl/⌘+Enter`。
- 右侧检查器：编码者筛选（包括隐藏的 AI 编码者）、带移除 `×` 按钮的引用列表，以及批注。
- **Import survey（导入问卷）** 打开问卷导入向导（CSV/TSV/XLSX → 案例、属性、回答资料）。

## 编码工作区

![编码视图](../../screenshots/coding.png)

1. 从左侧列表中选择一份资料（列表可筛选）。
2. 用鼠标高亮一段文本，或在文档中按 `Enter` 进入**键盘光标模式**（方向键移动，`Shift`+方向键扩展选区，`Ctrl/⌘`+方向键按词移动，`Home`/`End` 到行边界，`PageUp`/`PageDown` 按段落跳转，`Esc` 退出）。
3. 在代码面板中勾选一个或多个代码（分类不可选），然后按 **Code selection（编码所选内容）**，或按收藏槽位 `Alt+1…9`。
4. **Code whole source（编码整份资料）** 将勾选的代码应用到全文。
5. **就地编码（In-vivo coding）**：输入名称（或点击 **Use selection（使用所选内容）**），选择父节点，然后点击 **Create & code selection（创建并编码所选内容）**。如果该父节点下已存在同名主题，则会复用现有主题。
6. **References（引用）** 检查器列出每个引用及其偏移量和引文；手动引用可以 **Uncode（取消编码）**、**Resize（调整大小）**（以 Unicode 码点表示的数值型起点/长度）或 **Recode（重新编码）**。与 AI 关联的引用在此处为只读，请在 AI 面板中管理。

高亮使用每个代码存储的颜色；工具提示会列出覆盖某一片段的所有代码。

## 代码（代码本）工作区

![代码本](../../screenshots/codebook.png)

- 提供**树（Tree）** 和**表格（Table）** 视图，可按名称/路径/昵称/描述筛选，按路径/名称/使用次数排序，并可全部折叠/展开。树采用虚拟化渲染，因此大型代码本也能保持流畅。
- 每行显示颜色圆点、昵称标签、`Σ` 聚合标签、描述 `✎`、收藏 `★`、快捷键槽位以及 `own` / `Σ incl. subcodes` 计数。
- 选中节点可打开**属性抽屉**：名称、昵称、描述/代码备忘录（≤ 20,000 字符）、颜色（16 种柔和色或十六进制色值）、角色（**Theme - codable** / **Category - organises subcodes**，即“主题 - 可编码”/“分类 - 组织子代码”）、聚合子代码、父节点、覆盖率条，以及带分页和 **Open source（打开资料）** 的引用列表。
- 行操作：`F2` 重命名、**Split…（拆分…）**、**Move（移动）**（`Ctrl/⌘+M`，可选择置于兄弟节点之前/之后）、**Delete…（删除…）**（仅代码可用，并带预览：子代码、引用、矩阵、框架、已保存查询、集合、链接、批注，以及“保留子代码 / 提升子节点”的选择）。文件夹需通过经典 API 删除，不能在此工作区中删除。
- **Merge…（合并…）** 可多选代码并将其合并到目标代码中，带预览（按资料显示就绪/受阻状态）；引用会移动，子节点会被提升，依赖项（已保存查询、集合、框架摘要、矩阵）会被重写，一次撤销即可逆转整个合并。
- 可将代码本**导出/导入**为 CSV、JSON（无损）、QDC（REFI-QDA）、Excel 或 Word；导入会在应用任何更改之前预览创建/复用/重命名/跳过计划及校验错误。
- 按 **?** 查看代码本键盘快捷键。

## 框架工作区

![框架矩阵](../../screenshots/framework.png)

- 行是案例或资料；列是代码。每个单元格显示已编码的引用，以及可编辑的**综合摘要（synthesis summary）**，带逐单元格基调（`Plain`/正面/负面/…）和 **Save（保存）**。
- **Add row…（添加行…）**（案例/资料）、**Add code column…（添加代码列…）**、**New framework（新建框架）**、**Save all（全部保存）**、**Discard drafts（放弃草稿）**。单元格保存会记入日志并可撤销。

## 比较

人工与 AI 的比较以及编码者间信度：

- 选择两个编码者（例如 *Default User* 与 AI 编码者身份）和一组代码；Qualix 计算一致性（Cohen's κ）并显示逐片段差异。
- 矩阵和交叉表也位于此处（见[分析](analysis-queries-reports.md)）。

## 报告工作区

![报告](../../screenshots/reports.png)

- **实时项目摘要（Live project summary）** 始终可用。
- **Create report（创建报告）**：名称、格式（默认为 Markdown；通过导出对话框还可导出 XLSX/DOCX/PDF/HTML/JSON/GraphML）、**Redaction（脱敏）** 模式（`none`、**Masked - pseudonyms + PII patterns**（遮蔽：化名 + PII 模式）、`consented`（已同意）），以及内容块（摘要、摘录、代码本、代码 × 文档、备忘录、案例、矩阵、框架、AI 使用声明、关系）。
- **Save report（保存报告）** 将其保存为具名报告；选择一个报告进行预览，然后下载。

## 探索工作区

![探索](../../screenshots/explore.png)

- **Relationships（关系）** - 条目之间的显式链接（节点大小随度数缩放）。
- **Code co-occurrence（代码共现）** - 出现在同一份资料中的代码。
- **Code hierarchy（代码层级）** - 以图的形式展示代码本。
- **Download SVG / Download JSON（下载 SVG / 下载 JSON）**，便于在论文或其他工具中复用。

## QDPX、检索、日志簿、提示词与对话、AI 与自主策略、隐私、审计

这些标签页在各自的章节中介绍：

- QDPX 与原生格式 → [资料来源、导入与导出](sources-import-export.md) 和[原生格式](formats-and-compatibility.md)
- 检索 + 已保存查询 → [分析](analysis-queries-reports.md)
- 隐私/知情同意/PII → [隐私与治理](privacy-ai.md)
- AI 设置、建议、自主策略、提示词与对话 → [隐私与治理](privacy-ai.md)
- 审计 → [隐私与治理](privacy-ai.md) 和[自动化](automation-cli-api-mcp.md)

## 经典工作区

![经典工作区](../../screenshots/classic-workspace.png)

经典桌面风格界面（紫色标题栏 + 功能区）由 `/` 提供。视图标签页：**Sources（资料）、Codes（代码）、Queries（查询）、Framework Matrices（框架矩阵）、Cases & Classifications（案例与分类）、Graph（图）、AI Review（AI 审查）、Report（报告）**。功能区组包括 File/Home/Create/Import/Explore/Analyze/Share/View（文件/开始/创建/导入/探索/分析/分享/视图），其中包含 **New Folder（新建文件夹）**、**New Code（新建代码）**、**New Case（新建案例）**、**Import File（导入文件）**、**Code Selection…（编码所选内容…）**、**Annotate…（批注…）**、**Undo/Redo（撤销/重做）**、**Verify Audit（验证审计）**、**Coding Query（编码查询）** 和 **Matrix Coding（矩阵编码）**。**Queries（查询）** 视图以交互方式构建 AND/OR/AND NOT/NEAR 编码查询和代码 × 代码矩阵；**Home → Start Page（开始 → 起始页）** 提供 New Source（新建资料）、New Code（新建代码）、New Case（新建案例）和 Import File（导入文件）磁贴。标题栏提供返回现代工作台的链接（**New workbench ↗**）。

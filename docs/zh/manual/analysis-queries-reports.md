[English](../../manual/analysis-queries-reports.md) | **中文**

# 分析、检索、报告与导出

## 文本检索

使用 React 工作台中的 **Search（检索）** 标签页（或经典工作区的 **Search（检索）** / CLI 的 `search`）。

| 模式 | 行为 |
|---|---|
| `phrase` | 整个查询作为一个字面短语；空格和引号均按字面处理。 |
| `all`（默认） | 每个以空白分隔的词项都必须出现在某份资料中；命中项为所有词项的出现位置。 |
| `any` | 至少出现一个词项；命中项为任一词项的出现位置。 |
| `boolean` | 文档级表达式，支持 `AND`、`OR`、`NOT`（大写）、括号和带引号的短语；相邻词项之间为隐式 AND；优先级为 `NOT` > `AND` > `OR`。 |

选项：`match_case`（默认关闭）、`whole_words`（默认开启；对 CJK/假名/谚文跳过，使用通配符时实际也会跳过）、`wildcards`（`*` 匹配任意长度的单词字符，`?` 匹配单个字符）、范围（`scope_ids` 用于文件夹/集合；代码或案例 id 在文本检索中不会展开）、`max_hits`（默认 5,000）和 `context_chars`（默认 60；MCP 为 80）。

检索是**词法的**（不做词干提取或同义词匹配）。FTS5 可加速整词 ASCII 查询；其他所有查询都会回退到能识别 Unicode 的扫描。命中结果先按资料路径排序，再按偏移量排序。

```bash
python -m qualix.cli --project study.qlx search "fishing water" --mode boolean
python -m qualix.cli --project study.qlx search "fish*" --wildcards
python -m qualix.cli --project study.qlx --json wordfreq --limit 30
```

> 文本检索没有邻近运算符。`NEAR` / `PRECEDING` / `SURROUNDING` 存在于**编码查询和 QQL** 中，那里涉及的跨度已经过编码。

可以在 Search（检索）标签页中保存检索（**Save current search（保存当前检索）**），也可以通过 `saved-query` 保存。已保存的查询会出现在 **Saved searches（已保存的检索）** 列表中，并提供 **Run（运行）** / **Delete（删除）** 操作。在 CLI/API/经典工作区中创建的编码/QQL 已保存查询也可以在这里运行；React 标签页没有为这两种类型提供创建表单。

## 编码查询与 QQL

编码查询将代码跨度与集合逻辑和邻近关系结合起来。有两种输入方式：

1. **QQL**：基于代码的可读布尔表达式：

```
code("Theme")                  # Theme + all descendant codes
code("Theme", false)           # exact code only; code_exact("Theme") is equivalent
code("Theme/Trust")            # slash path or full "Codes\\Theme\\Trust" path
code("Alpha") OR code("Beta") AND NOT code("Gamma")
(code("Alpha") OR code("Beta")) AND code_exact("Gamma")
near(code("Trust"), code("Risk"), 30)        # spans within 30 characters (default 100)
preceding(code("Trust"), code("Risk"), 5)    # first ends before second starts
surrounding(code("Outer"), code("Risk"))     # first contains second
```

- 优先级：括号、`NOT`、`AND`、`OR`。允许 `NOT NOT`。
- 标识符按 UUID、精确名称/路径、再按不区分大小写的方式解析；存在歧义时会建议使用完整路径或 UUID。
- 限制：5,000 个字符、500 个词元（token）、嵌套深度 50、距离 ≤ 1,000,000。
- `case(...)` 和 `attr(...)` 在产品内帮助中作为计划中的叶节点出现，但**尚未实现**；它们会以语法错误失败。
- 范围（`--scope`，可重复；API 为 `scope_ids`）：文件夹（资料子树，加上其中案例所关联的资料）、代码（代码子树中存在引用的资料）、集合（静态/动态，可嵌套）、案例（关联资料，考虑跨度）、资料。对于临时查询，空或缺失的范围表示整个项目（如果已保存查询的范围成员已被撤回，则返回空结果）。

```bash
python -m qualix.cli --project study.qlx qql 'code("Trust") OR code("Isolation") AND NOT code("Risk")' --scope Codes
python -m qualix.cli --project study.qlx qql --parse-only 'near(code("Trust"), code("Risk"), 30)'
```

2. **JSON 条件树**（`coding-query`、已保存查询、HTTP API）：

```json
{"op": "ANDNOT",
 "children": [
   {"code_id": "<code-uuid>", "include_children": true},
   {"codes": ["<uuid-1>", "<uuid-2>"], "include_children": true}
 ]}
```

运算符：`AND`（跨度交集）、`OR`（并集）、`NOT`（补集）、`ANDNOT`（差集）、`NEAR`（间隔 ≤ `distance`，默认 100；添加 `"within": true` 可返回合并后的跨度）、`PRECEDING`、`SURROUNDING`。叶节点：`code_id` 或 `codes`，可选的 `include_children`（默认 true）。编码查询中的类别会展开；对类别设置 `include_children:false` 会报错。

```bash
python -m qualix.cli --project study.qlx --json coding-query \
  '{"op":"OR","children":[{"code_id":"<uuid>"}]}'

# Saved queries (text_search | coding | qql)
python -m qualix.cli --project study.qlx --json saved-query list
python -m qualix.cli --project study.qlx saved-query add --name "Trust near risk" \
  --type qql --criteria '{"expression":"near(code(\"Trust\"), code(\"Risk\"), 30)"}'
python -m qualix.cli --project study.qlx --json saved-query run "Trust near risk"
```

结果按 `(source, region)` 分组：每个片段包含 `start`、`length` 和 `text`（Unicode 码点）。已保存查询引用的代码受到保护，不会被静默删除；如果已保存查询引用了已删除的条目，则会以 409 失败并要求你编辑该查询。

经典工作区的 **Queries（查询）** 标签页仍提供简单的交互式 AND / OR / AND NOT / NEAR 构建器，以及代码 × 代码矩阵构建器。

## 矩阵、交叉表与信度

参见[案例、分类与比较](cases-classifications.md)以及 `compare` / `crosstab` CLI 命令。简而言之：

- 矩阵 API `POST /api/v1/queries/matrix` 接受行/列描述符（`code`、`attribute_value`、`items`、`case`、`source`、…）、指标（`references`、`sources`、`characters`、`cases`、`items`）、变换（`row_percent`、`column_percent`、`table_percent`、`binarize`、`normalize_row`、`normalize_column`）、可选的单元格系数以及 `save`。
- 信度：`POST /api/v1/queries/coding-comparison` 用于两个代码或两名编码者；`POST /api/v1/queries/human-ai-comparison`（或 `ai-coder compare`）用于人工与 AI 对比；两者都会返回一致性、Cohen's κ 和字符数。

## 探索可视化

**Explore（探索）** 标签页渲染三种图模式，并可导出为 **SVG** 或 **JSON**：

- **Relationships（关系）**：显式的条目链接；节点大小随度数缩放。
- **Code co-occurrence（代码共现）**：边连接出现在同一份资料中的代码；边宽随共享资料数缩放（文档级，而非段落重叠）。
- **Code hierarchy（代码层级）**：代码本树。

## 报告

**Reports（报告）** 标签页始终显示实时项目摘要。要生成报告：

1. 设置 **Report name（报告名称）**、**Format（格式）**（默认 Markdown；导出对话框还可渲染 XLSX/DOCX/PDF/HTML/JSON/GraphML）、**Redaction（脱敏）**（`none`、`masked`、`consented`）。
2. 勾选内容块：Summary（摘要）、Extracts（摘录）、Codebook（代码本）、Code × document（代码 × 文档）、Memos（备忘录）、Cases（案例）、Matrices（矩阵）、Frameworks（框架）、AI-use statement（AI 使用声明）、Relationships（关系）。
3. 点击 **Save report（保存报告）**，然后预览或下载它。

脱敏模式：

- `none`：内部数据原样保留。
- `masked`：一致地应用化名和 PII 模式。
- `consented`：仅包含由有效且未过期、用途为 `sharing` 的知情同意所覆盖的数据；知情同意筛选适用于案例、备忘录、摘录和范围。

排除资料或限定资料范围时，还会移除引用了被排除资料的备忘录溯源信息，以防泄露。

## 导出包与分享包

```bash
# Full export pack
python -m qualix.cli --project study.qlx export --format xlsx --out evidence.xlsx
python -m qualix.cli --project study.qlx export --format pdf --out report.pdf \
  --config '{"blocks":["summary","cases","matrices","frameworks"],"redaction":"masked"}'

# Single-dataset CSV/TSV extracts
python -m qualix.cli --project study.qlx export --format csv --dataset extracts --out extracts.csv
python -m qualix.cli --project study.qlx export --format csv --dataset cases --out cases.csv

# Self-contained read-only share package (HTML or zip)
python -m qualix.cli --project study.qlx share --format zip --out share.zip
```

- 格式：`xlsx`、`docx`、`pdf`、`html`、`md`、`csv`、`tsv`、`json`、`graphml`。XLSX 支持工作簿工作表（summary/codebook/extracts/code × document/memos/cases/AI statement）；CSV/TSV 接受 `--dataset extracts|codebook|cases|memos` 或显式的摘录块。
- 配置键（`--config` JSON 或 `@file`）：`blocks`、`title`、`excluded_source_ids`、`scope_ids`、`redaction`、`dataset`、`include_project_level`、`schema_version`。未知键会被拒绝。
- 文件名会进行 slug 化处理，上限 80 个字符；Windows 保留名称会加上 `qualix-` 前缀。以 `= + - @` 开头的 CSV 单元格会受到保护，以防电子表格公式注入。
- 项目中保存的报告可以通过 `--report <name-or-id>` 导出。
- **PDF** 使用内置/平台 Unicode 字体；在存在合适系统字体的环境中支持复杂文字。
- **GraphML** 导出显式关系/共现图，供 Gephi 或 yEd 等工具使用。

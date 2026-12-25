[English](../../manual/cases-classifications.md) | **中文**

# 案例、分类与比较

案例代表参与者、研究地点、文档或其他分析单元。分类用于对类型化属性进行分组；属性值可以驱动矩阵、交叉表和框架行。

## 案例工作区（React）

![案例与分类](../../screenshots/cases.png)

- **New case（新建案例）** - 名称（必填），可选的别名和描述。
- **Search cases（搜索案例）** 会匹配名称、别名、描述和属性显示值。
- **Edit case / Delete case（编辑案例 / 删除案例）** - 删除时会显示预览（子案例、资料链接、属性值、知情同意链接、数据集行、框架单元格），并且当知情同意记录仍关联该案例或其资料时会阻止删除。删除可撤销。
- **Linked sources（已链接资料）** - 可链接整份资料（`whole`）、文本跨度（`span`）或数据集行（`row`）；标签会显示链接类型（`· legacy` 绑定来自文件夹/关系结构，会被显式链接取代）。
- **Create cases from sources（从资料创建案例）** - 为每个选中的资料创建一个案例，并以整份（whole）方式链接。
- **Attribute values（属性值）** - 列出每个案例分类的每个属性；每行独立保存/清除。布尔值是一个下拉选择（Not set/true/false），日期使用日期选择器，多选在 UI 中只读（请通过分类工作表导入来编辑）。保存值会自动将该案例纳入该分类。
- **New classification（新建分类）** - 案例分类或文件分类，可带一个可选的初始属性（Text、Number、Date、Boolean、Single select、Multi select）。
- **Export sheet / Import sheet（导出 / 导入工作表）** - 见下文。

## 分类工作表（CSV / TSV / XLSX）

- **Export（导出）**：选择分类、格式和脱敏方式（`Unmasked` / `Masked` / `Consented only`，即未脱敏 / 遮蔽 / 仅已同意）。列：`item_id,name,alias,<attributes>`；多选值用 `; ` 连接。遮蔽/已同意导出会额外添加 `__qualix_redaction` 列，且无法重新导入（它们用于分享，而不是往返导入）。
- **Import（导入）**：上传工作表，预览计划（行数、创建/更新计数、新选项、带行号的校验错误），然后应用。选项：创建缺失的案例，以及对未知选择值的处理方式（拒绝 / 创建选项 / 清除）。空单元格不改变任何内容；非空的多选单元格会替换整个选择。限制：50,000 行 × 500 列，20 MB；拒绝 `.xls`（旧格式）。
- CLI：`classification sheet-export` / `classification sheet-import`（`--dry-run`、`--create-missing`、`--on-unknown-option`、`--separator`、`--types '{"Score": "number"}'`）。注意：撤回知情同意后，CLI 工作表导入会因隐私修订防护检查而失败 - 请使用 React UI 或 HTTP API，它们会发送 `expected_privacy_revision`。

## 问卷导入

两个入口会产生相同的结果（案例 + 属性 + 可编码回答资料 + 一个数据集文档）：

- React 的 **Sources → Import survey（资料 → 导入问卷）** 向导（选择文件 → 映射列 → 预览 → 导入）。
- CLI：

```bash
python -m qualix.cli --project study.qlx import-survey survey.csv --auto-plan --out-plan plan.json
# edit plan.json, then:
python -m qualix.cli --project study.qlx import-survey survey.csv --plan plan.json --dry-run
python -m qualix.cli --project study.qlx import-survey survey.csv --plan @plan.json --sheet Responses --into Data
```

布局：**每位受访者一份资料**（`per_response`）、**每个问题一份资料**（`per_question`）或 **一个数据集文档**（`single`）。列会被归类为 *可编码回答*（Codable response，成为资料文本）或 *分类属性*（Classifying attribute，类型化；选择属性可以声明选项）。`dataset list` / `dataset show <source-id>` 用于检查导入的行。`dataset provenance [<source-id>]` 报告属性 provenance 覆盖情况，`dataset repair-provenance <source-id>`（可选 `--apply`）只会关联导入 journal 证明确实来自数据集载荷的活跃属性值。数据集行可以被编码（`case code ... --row N [--col M]` 或通过 UI），并且行/单元格引用会保留其案例上下文。

## CLI 参考

`CASE_REF` = id、路径或唯一的案例名称；`ATTRIBUTE` = id、名称或 `Classification/Attribute`。

```bash
# Cases
python -m qualix.cli case create Ken --classification Participant \
  --set "Region=North" --set "Age Group=52" --json
python -m qualix.cli case list --attribute "Region=North" --has-sources --sort sources --json
python -m qualix.cli case update Ken --alias K --description "Fisher, 52" --json
python -m qualix.cli case link Ken interview-ken.txt --kind span --range 3:60 --json
python -m qualix.cli case link "Respondent 01" survey.csv --kind row --row 4 --json
python -m qualix.cli case from-sources a.txt b.txt --classification Participant --json
python -m qualix.cli case code Ken "Natural environment/Fishing" --source interview-ken.txt --range 0:14 --json
python -m qualix.cli case merge Ken "Ken (old)" --dry-run --json
python -m qualix.cli case merge Ken "Ken (old)" --yes --attribute-policy keep --json
python -m qualix.cli case split Ken --name "Ken follow-up" --copy-attribute Region --json
python -m qualix.cli case delete Ken --dry-run --json
python -m qualix.cli case delete Ken --yes --json

# Classifications and attributes
python -m qualix.cli classification create Participant --json
python -m qualix.cli classification attr-add Participant Region \
  --type single_select --option North --option South --json
python -m qualix.cli classification attr-option-add Participant Region East --json
python -m qualix.cli classification attr-option-remove Participant Region North --on-in-use retire --json
python -m qualix.cli classification sheet-export Participant sheets/participants.csv --json
python -m qualix.cli classification sheet-import Participant sheets/participants.csv --dry-run --json
```

说明与防护规则：

- 属性类型：`text`、`integer`、`number`（有限小数）、`date`（`YYYY-MM-DD`）、`boolean`、`single_select`、`multi_select`。存在属性值时无法更改类型。选择值仅在选择选项已定义时才会强制校验；已停用的选项保留历史值，但拒绝新值。
- `case set CASE REF ATTR VALUE`（使用 `--add` 追加多选值，使用 `--clear` 清空）。
- `case link --kind span --range START:END` 为 **start:end（不包含 end）**；`--kind row --row N` 链接一行数据集。显式链接会使旧版树/关系绑定失效；`case backfill` 会物化旧版绑定。
- `case merge`/`case split` 是原子操作且可撤销；合并会把已保存的矩阵和框架摘要重写到目标。
- 关联知情同意的案例/资料在撤回知情同意或解除关联之前无法删除（`consent_linked_case` / `consent_linked_source`）。

## 矩阵、交叉表与比较

![比较矩阵](../../screenshots/explore.png)

- **Compare（比较）** 选项卡（React）：矩阵模式有 **Codes × attributes（代码 × 属性）**、**Codes × codes（代码 × 代码）**、**Codes × sources（代码 × 资料）**，指标为 References/Sources/Characters（引用/资料/字符），百分比（列/行）、转置、总计，以及可点击的单元格（对应已保存的分析），其中列出贡献的引用。**Attribute crosstab（属性交叉表）** 按两个属性统计案例。已保存的分析可以重新运行；当项目发生变化时，会被标记为 `(stale)` 并给出原因。
- **CLI**：

```bash
python -m qualix.cli compare \
  --rows-json '[{"code":"Economy/Fishing"}]' \
  --columns-json '[{"attribute":"Community","value":"North"}]' \
  --metric references --percentages column --save "Fishing by community" --json
python -m qualix.cli crosstab --code "Economy/Fishing" --by-attribute Community \
  --metric cases --json
```

- **人工与 AI 对比**：`ai-coder compare`（可选 `--code`、`--source`）会报告一致性、Cohen's κ、AI 与人工引用对比以及按代码的细分；Compare（比较）选项卡会针对 AI 编码者身份提供相同内容。两个人工编码者之间的 κ 可通过经典的 **Analyze → Compare → Coding Comparison（分析 → 比较 → 编码比较）** 对话框（代码对代码）获得。

## 框架矩阵

![框架矩阵](../../screenshots/framework.png)

- **New framework（新建框架）** 选择行（案例和/或资料）和代码列。
- 每个单元格显示贡献的引用和一个可编辑的 **综合摘要（synthesis summary）**（≤ 8,000 字符，`Plain` 或 `Markdown` 格式），并提供 **Save（保存）** / **Save all (N)（全部保存）** / **Discard drafts（放弃草稿）**。并发编辑会提示 **Server summary changed（服务器摘要已更改）**，可选择 *Use server version（使用服务器版本）* / *Overwrite（覆盖）*。
- 之后可以添加行/列（**Add row…（添加行…）**、**Add code column…（添加代码列…）**）；移除行/列和删除框架目前仅支持 API。
- CLI：`framework-create NAME --row <item-id> --column <code-id>`。更丰富的单元格 API（摘录、证据链接）记录在 `/api/v1/openapi.json` 的 OpenAPI 模式中。

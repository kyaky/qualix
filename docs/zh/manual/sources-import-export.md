[English](../../manual/sources-import-export.md) | **中文**

# 资料来源、导入与导出

## 添加资料

在 React 工作台中：**Sources → Add（资料 → 添加）**（或 Overview（概览）的引导卡片）。**Add a source（添加资料）** 模态框有两个选项卡：

- **Paste text（粘贴文本）** - 输入或粘贴访谈文本，或点击 **Choose text file…（选择文本文件…）**（`.txt`、`.md`、`.csv`；由浏览器读入表单）。名称和文本均为必填。
- **Import local file（导入本地文件）** - 填写一个绝对的 **Local file path（本地文件路径）**。**引擎** 从同一台机器的磁盘读取文件（不会上传任何内容）：TXT、Markdown、DOCX、PDF、HTML、RTF、ODT、CSV/TSV、XLSX。会检测编码，并将文本规范化为 NFC。

导入后，资料会在阅读器中打开，显示 **Coverage（覆盖率）** 指示条、字数以及已编码段落数。可以在阅读器页眉中重命名或删除资料；删除会移除其编码/批注（可撤销）。Sources（资料）列表是平铺的 - 使用 `mkdir` / API 来组织文件夹。

对于 PDF、图片、音频和视频资料，阅读器还会显示 **原始文件** 面板：已存储的原件可预览（图片、PDF iframe、支持 HTTP 字节范围定位的音频/视频）并下载。内容端点仅在当前隐私版本匹配时提供字节，发送 `no-store` 与防嗅探头，并使用安全的下载文件名；HTML 与未知格式仅提供下载。原件缺失时（例如原生导入中的外部媒体），**关联本地文件…** 会根据资料格式校验用户选择的文件，将其复制到项目 blob 存储而不保留文件系统路径，并记录可撤销的审计事件。

PII 扫描：项目默认会扫描导入文本中的个人数据；警告会以通知形式出现（"Possible personal data found …"），也会显示在 Privacy（隐私）选项卡中。单次调用可以选择退出扫描，项目级默认值属于 CLI/API 功能（`import --scan-pii/--no-scan-pii`、`import-defaults`）。

## 通过 CLI 导入文件

```bash
# Any supported file into a folder
python -m qualix.cli --project study.qlx --json import "C:/data/Interview 01.docx" --into Interviews

# Explicit controls
python -m qualix.cli --project study.qlx --json import survey.xlsx \
  --name "Wave 1 survey" --duplicate-policy skip --consent-id <consent-uuid> --scan-pii

# Plain text (strict UTF-8; use `import` for encoding detection)
python -m qualix.cli --project study.qlx add-text "Field note 1" --file note.txt --into Interviews

# Project import defaults (duplicate policy, PII scan, consent linking)
python -m qualix.cli --project study.qlx --json import-defaults show
python -m qualix.cli --project study.qlx --json import-defaults set \
  --set '{"scan_pii_on_import": true, "pii_warn_threshold": 2, "duplicate_policy": "rename"}'
```

`--duplicate-policy rename|skip|replace|fail` 控制名称冲突。`--into` 接受文件夹 id 或路径（`Interviews`、`Files/Interviews`）。

## 问卷导入

关于向导和 CLI 计划工作流（`import-survey --auto-plan`、计划 JSON、`--dry-run`、`dataset list/show`），请参阅 [案例、分类与比较](cases-classifications.md#问卷导入)。

## QDPX / QDC 交换（REFI-QDA）

![QDPX 工作流](../../screenshots/reports.png)

- **Export（导出）**（`QDPX` 选项卡或 `export-qdpx`）：选择 **Redaction（脱敏）** - `none`（完整项目，含二进制资源）、`masked`（化名 + PII 模式；偏移量重新映射；省略二进制文件）或 `consented`（仅包含受有效 `sharing` 知情同意覆盖的资料）。**loss report（损失报告）** 会列出所有被省略或仅由扩展保留的内容；它嵌入在归档中，也可以选择写在归档旁边（`--loss-report`）。
- **Import（导入）**（`QDPX` 选项卡或 `import-qdpx`）：先校验再导入到新项目，或使用 `--merge` 合并到非空项目中并指定重复策略（`skip`/`rename`/`fail`）。所有内容会作为一个可撤销的命令组落地。标准 REFI-QDA 内容可往返保留；Qualix 特有的附加内容（注释坐标、AI 来源信息、分类选项/成员关系、类型化/参见链接、区域）存放在 Qualix 扩展附属文件中，并会在供其他工具查看的损失报告中列出。
- **代码本**：`codebook export --format qdc|csv|json|xlsx|docx` 与 `codebook import`（自动检测、冲突策略、`--skip-invalid`、`--dry-run`）。QDC 保留名称/颜色/描述/分类结构，但不保留昵称/聚合标志/文件夹与分类的区分；JSON 是无损的。

```bash
python -m qualix.cli --project study.qlx --json export-qdpx study.qdpx --loss-report study-loss.json
python -m qualix.cli --project imported.qlx --json import-qdpx study.qdpx --title "Imported study"
python -m qualix.cli --project study.qlx --json codebook export --format qdc --out codebook.qdc
```

## 原生 NVivo 项目

| 输入 | 支持情况 |
|---|---|
| `.nvp`（NVivo Windows） | ✅ 在 Windows 上原生支持，通过临时副本 + SQL Server LocalDB 桥接；已对照一个官方 NVivo R14.23.0 样本验证 |
| `.nvp15` | 同一路径，未单独验证 |
| `.nvpx`（NVivo for Mac） | 🧪 实验性，默认禁用（`QUALIX_ENABLE_NVPX=1` + SQL Anywhere 运行时 + `QUALIX_SQLANY_CONNECT`） |

```bash
python -m qualix.cli --project imported-study.qlx --json import-nvivo study.nvp
python -m qualix.cli --project existing.qlx --json import-nvivo study.nvp --merge --title "NVivo import"
# legacy bridge JSON (auto-detects .nvp/.nvp15/.nvpx too)
python -m qualix.cli --project legacy.qlx import-legacy export.json
```

问卷数据集可端到端物化：每个数据集行都会变成一个带单元格区域的生成回答资料，行会按受访者标识符绑定到现有案例，单元格引用/整列引用会携带数据集坐标一并导入。类型化属性从原生元数据映射，当出现原生哨兵值时回退为文本。

内嵌的 PDF/图片/音频/视频字节会连同 SHA-256 校验与导入诊断一起提取到内容寻址的 `source_blobs`；不会解析外部链接媒体文件。已知保真度限制（会在导入结果中报告）：查询/矩阵作为元数据/原始 XML 导入（不可执行），不会自动创建显式选择域选项。完整说明请参阅 [原生格式](formats-and-compatibility.md)。

## 报告与导出包

```bash
python -m qualix.cli --project study.qlx --json export --format xlsx --out study-pack.xlsx
python -m qualix.cli --project study.qlx --json export --format pdf --out report.pdf \
  --config '{"blocks":["summary","cases","matrices","frameworks"],"redaction":"masked"}'
python -m qualix.cli --project study.qlx --json export --format csv --dataset extracts --out extracts.csv
python -m qualix.cli --project study.qlx --json export --format graphml --out network.graphml
```

格式：`xlsx`、`docx`、`pdf`、`html`、`md`、`csv`、`tsv`、`json`、`graphml`。配置键：`blocks`、`title`、`excluded_source_ids`、`scope_ids`、`redaction`（`none|masked|consented`）、`dataset`（仅 CSV/TSV：`extracts|codebook|cases|memos`）、`include_project_level`。React 的 **Export project（导出项目）** 对话框提供相同的格式以及快捷导出（Codebook CSV、Quotes CSV、Summary Markdown），并且始终导出未脱敏的快照。

## 分享包

```bash
python -m qualix.cli --project study.qlx share --format zip --out share.zip --redaction masked
```

一个自包含、离线可用的 **HTML 查看器** 或 **zip 包**（`index.html`、`data.json`、`manifest.json`），供利益相关方使用 - 不发起网络调用、不携带项目设置、不携带 AI 状态。脱敏选项：`masked`（UI 中的默认值）、`consented sources only`（仅已同意的资料），或用于内部使用的 `none`。

## 备份 / 恢复 / 抢救

请参阅 [快速开始 → 健康检查、备份与恢复](getting-started.md#5-健康检查备份与恢复)：`backup`（一致性在线副本）、`restore`（经校验的原子替换，带 `--allow-privacy-rollback` 保护）、`rescue`（恢复损坏的数据库）、`audit-verify`（哈希链）。

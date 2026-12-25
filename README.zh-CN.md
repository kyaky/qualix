[English](README.md) | **中文**

<p align="center">
  <img src="docs/assets/qualix-hero.svg" alt="Qualix - 本地优先的定性数据分析工作台" width="100%" />
</p>

<h1 align="center">Qualix</h1>

<p align="center">
  <strong>Qualix 是 NVivo 的开源、本地优先替代方案。</strong><br/>
  在可移植的 SQLite 项目中对访谈进行编码、整理论据并探索主题，可选 AI 辅助，无需强制账号。
</p>

<p align="center">
  <em>别再为访问自己的研究数据而付费。</em>
</p>

<p align="center">
  <a href="docs/zh/manual/README.md"><strong>用户手册</strong></a> ·
  <a href="ROADMAP.md">路线图</a> ·
  <a href="docs/zh/NVIVO-COMPATIBILITY.md">原生格式说明</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: AGPL-3.0-or-later" src="https://img.shields.io/badge/license-AGPL--3.0--or--later-6f42c1.svg"></a>
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776ab.svg">
  <img alt="SQLite FTS5" src="https://img.shields.io/badge/storage-SQLite%20%2B%20FTS5-003b57.svg">
  <img alt="React + Tauri" src="https://img.shields.io/badge/UI-React%20%2B%20Tauri-2496ed.svg">
  <img alt="REFI-QDA QDPX / QDC" src="https://img.shields.io/badge/interchange-QDPX%20%2F%20QDC-2e7d32.svg">
  <img alt="Windows verified, macOS build path" src="https://img.shields.io/badge/platform-Windows%20verified%20%C2%B7%20macOS%20build%20path-555555.svg">
  <br><br>
  <a href="https://buymeacoffee.com/kyaky" target="_blank" rel="noopener noreferrer"><img src="docs/assets/buy-me-a-coffee.png" alt="Buy Me A Coffee" width="217" height="60"></a>
</p>

---

## 为什么选择 Qualix？

定性研究理应拥有能把数据留在自己手中的工具：一种您可以检视的项目格式、能完整保留编码簿的导出文件，以及明年仍能打开自己访谈资料的自由，无论供应商是否还在售卖相应授权。

**Qualix 采取本地优先的方式：**

- **一个项目，一个文件。** 每项研究都是一个可移植的 `.qlx` SQLite 数据库：复制它、归档它（请使用 `qualix backup`，或先关闭项目，以确保 `-wal`/`-shm` 状态一致），用任何 SQLite 工具检视它。
- **可检视的撤销与历史记录。** 大多数编辑都会记入日志并支持撤销/重做，各项操作记录在哈希链式事件日志中。部分操作被有意设计为不可逆：撤回知情同意会清除数据并重新封存审计历史，而此前生成的备份不会被改写。可选的自主策略可在显式白名单内自动确认低风险 AI 操作；否则需要人工确认。
- **知情同意是数据模型的一部分。** 参与者同意、AI 处理同意、撤回时的数据清除与墓碑标记都在模式（schema）中表示，并由服务层和 API 强制执行。
- **AI 提供辅助，由您做决定。** 有依据的建议必须逐字引用原文。对提供方的调用会先预览、经同意校验并记录审计；即使不配置任何 AI 提供方，应用也能完全离线工作。
- **互操作，无锁定。** 支持 REFI-QDA QDPX/QDC 导入导出，并可将 Windows `.nvp` 项目原生加载为 `.qlx`（已对照两份官方 NVivo Windows 样本验证；限制见下文）。
- **开源，无遥测。** AGPL-3.0-or-later；除非您显式配置 AI 提供方，否则无云端、无网络调用。Windows 桌面版构建已验证；macOS 打包已在构建路径上实现，但尚未在 macOS 运行器上验证。

## 您可以做什么

| 领域 | 亮点 |
|---|---|
| **来源** | 导入 TXT、Markdown、DOCX、PDF、HTML、RTF、ODT、CSV/TSV、XLSX 以及粘贴的文本；编码检测、NFC 规范化、转录稿/区域、FTS5 搜索 |
| **编码** | 层级主题/类别、Unicode 码点跨度、高亮、覆盖度、原位编码（in-vivo coding）、键盘/光标模式、编码条带 |
| **编码簿** | 树形/表格工作区、拆分/合并、批量移动、收藏/快捷方式、颜色/昵称/聚合汇总、QDC 导入导出 |
| **案例与调查** | 案例、分类、类型化属性、有序选项列表、分类表（CSV/XLSX）、调查数据集导入、行/单元格编码 |
| **分析** | 编码查询与 QQL、矩阵、交叉表、人工与 AI 对比、信度（reliability）、框架矩阵、共现图/可视化 |
| **报告与导出** | 已保存报告、项目摘要、XLSX/DOCX/PDF/HTML/Markdown/JSON/GraphML 导出、QDPX 损失报告 |
| **隐私与治理** | 同意登记簿、按用途限定的 AI 同意、撤回清除 + 墓碑标记 + vacuum 清理、PII 脱敏、化名、隐私修订围栏 |
| **AI（可选）** | 用于确定性测试的离线 fake 提供方、OpenAI 兼容的本地/远程端点、有依据的建议、自主策略、提供方预览/同意令牌、提示词库 + 对话、AI 使用声明 |
| **自动化** | CLI 工作流、本地 HTTP API/OpenAPI、带读取工具及需显式启用写入工具的 MCP 服务器、可撤销的导入命令组 |
| **桌面端** | React 工作台在本地提供服务；Tauri 原生外壳（Windows 安装程序已验证；macOS 构建路径尚未验证）；核心工作流提供离线英文与简体中文界面词库 |

## 走进工作台

以下截图来自内置演示项目（`PYTHONPATH=src python scripts/seed_demo.py`）。每个工作区的分步操作说明见[用户手册](docs/zh/manual/README.md)：

| | |
|---|---|
| **编码片段**：鼠标/键盘编码、高亮、引用检查器<br>![编码视图](docs/screenshots/coding.png) | **编码簿**：树形/表格、汇总计数、合并/拆分/导入<br>![编码簿](docs/screenshots/codebook.png) |
| **案例与分类**：类型化属性、表格、关联<br>![案例与分类](docs/screenshots/cases.png) | **框架矩阵**：用于综合归纳的案例 × 编码摘要<br>![框架矩阵](docs/screenshots/framework.png) |
| **探索**：共现图与层级图（SVG 导出）<br>![探索可视化](docs/screenshots/explore.png) | **报告**：可配置区块、脱敏模式、下载<br>![报告](docs/screenshots/reports.png) |

与现代化工作台并存的还有键盘友好的经典工作区（查询、矩阵、框架、图、报告）：

![经典工作区](docs/screenshots/classic-workspace.png)

### 特色工作流

| | |
|---|---|
| **同意登记簿**：用途、撤回清除 + 墓碑标记、化名、PII 扫描<br>![隐私与同意](docs/screenshots/privacy.png) | **带护栏的 AI**：精确预览发送内容、有依据的建议、自主策略<br>![AI 与自主策略](docs/screenshots/ai-autonomy.png) |
| **哈希链式审计**：每项操作均可筛选和导出<br>![审计](docs/screenshots/audit.png) | **REFI-QDA QDPX**：导入/导出并附带明确的损失报告<br>![QDPX 导入导出](docs/screenshots/qdpx.png) |
| **矩阵与交叉表**：编码 × 属性，分析可保存、可重跑<br>![对比与矩阵](docs/screenshots/compare.png) | **搜索与已保存查询**：短语/任意/布尔模式，一键重跑<br>![搜索](docs/screenshots/search.png) |

### 数据集网格

原生调查数据集可在注重隐私的**数据集网格**中打开：服务端分页的行与列、codable/classifying 标记、单元格级 region-bound code/case 引用计数、结构化整列引用、按同意状态限制的脱敏预览，以及一键跳转到精确的受访者原文或 Coding 工作区。在同一隐私版本内返回网格时会保留行页、列页、横向滚动位置和聚焦单元格。

![数据集网格](docs/screenshots/dataset-grid.png)

## Qualix 与主流 QDA 产品的对比

Qualix 不是任何产品的克隆，而是一个独立的、本地优先的工作台。下表将其与研究者通常评估的两大类工具进行对照：成熟的商业套件（如 NVivo、ATLAS.ti、MAXQDA、Dedoose）和轻量级开源工具（如 QualCoder、Taguette、LibreQDA）。产品能力会变化，请以各厂商当前文档为准。

| 能力 | Qualix | 商业 QDA 套件 | 轻量级开源 QDA |
|---|---|---|---|
| 在您的机器上完全离线运行 | ✅ Windows 已验证；macOS 构建路径未验证 | ✅ Windows/macOS/网页端 | ✅ 多为桌面端 |
| 可检视、可复制的项目格式 | ✅ 单一可移植 SQLite `.qlx` | ◐ 专有项目数据库；QDPX/QDC 交换 | ◐ 项目文件（通常为 SQLite 或 XML） |
| 文本编码、编码簿、覆盖度 | ✅ | ✅ | ✅ |
| PDF/DOCX/HTML/RTF/ODT/CSV/XLSX 来源 | ✅ | ✅ | ◐ 因工具而异 |
| 音视频/图像编码、内置转录 | ◐ 目前支持文本/PDF/数据集来源；内嵌 PDF/图片/音视频字节会提取到 source_blobs；交互式音视频/图像区域编码在路线图中；转录/OCR 为明确的非目标 | ✅ 强大的媒体 + AI 转录 | ◐ 有限 |
| 案例、分类、类型化属性、调查数据集 | ✅ 原生支持；原生 `.nvp` 调查导入仍不完整 | ✅ | ◐ 因工具而异 |
| 编码查询/QQL、矩阵、交叉表、框架矩阵、信度 | ✅ | ✅ | ◐ 有限 |
| 可视化 | ✅ 共现图 + 图表（尚无完整网络编辑器） | ✅ 成熟的网络/思维导图编辑器 | ◐ 有限 |
| REFI-QDA QDPX / QDC 交换 | ✅ 附带详细损失报告 | ✅（覆盖程度因工具而异） | ◐ 因工具而异 |
| 导入其他工具的原生项目 | ✅ Windows `.nvp` 已在两份官方样本上验证；`.nvpx` 为实验性/需开关启用 | ◐ 部分套件提供转换器 | ✖ 通常不支持 |
| AI 辅助 | ✅ 可选，本地或自带密钥（BYOK），原文逐字依据，需同意校验，按设计不使用嵌入/ASR | ✅ 内置（通常付费/云端） | ✖ / ◐ 因工具而异 |
| 多用户云端协作 | ✖ 按设计为单用户本地使用 | ✅ 团队/云端分层 | ✖ / ◐ |
| 数据模型中的同意登记簿、撤回清除、PII 脱敏 | ✅ | ◐ 审计/管理控制因产品而异 | ✖ / ◐ |
| 撤销/重做 + 可导出操作历史 | ✅ | ◐ 因产品而异 | ◐ 因产品而异 |
| 成本与许可 | 免费，AGPL-3.0-or-later | 付费许可/订阅 | 免费，多种开源许可 |

**如果所有权与可复现性最重要，请选择 Qualix**：离线单文件项目、无按席位许可、可检视的 SQLite 数据库、内置同意/撤回治理、原生 `.nvp` 导入，以及只有在您配置后才会发起网络通信的可选 AI。

**如果您需要主流商业套件当下已成熟的强项，请选择主流商业套件**：大量音视频编码与转录、精致的网络编辑器，或由厂商管理的多用户云端协作。

Qualix 计划弥补的差距记录在 [`ROADMAP.md`](ROADMAP.md) 中；它有意不做的事情（ASR/OCR、嵌入、云端账号）被列为非目标。

## 快速开始

环境要求：Python **3.10+** 和 Node **18+**（Node 仅用于重新构建 React 工作台；源码树中已包含预构建产物）。可选：Rust + Tauri 用于桌面外壳。

```bash
git clone https://github.com/kyaky/qualix.git
cd qualix
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
(cd frontend && npm install && npm run build)
PYTHONPATH=src python -m pytest -q
```

使用预置演示项目运行工作台：

```bash
PYTHONPATH=src python scripts/seed_demo.py
PYTHONPATH=src python -m qualix.cli --project demo.qlx serve --port 8765
# open http://127.0.0.1:8765/app/
```

> **警告：** `scripts/seed_demo.py` 会删除并重建当前目录下的 `demo.qlx`。请不要在 `demo.qlx` 是您珍视项目的文件夹中运行它。

Windows PowerShell 等效命令：

```powershell
$env:PYTHONPATH = "src"
python -m pytest -q
python scripts/seed_demo.py
python -m qualix.cli --project demo.qlx serve --port 8765
```

### 桌面应用

```powershell
pip install pyinstaller
cd desktop
npm install
npm run build       # runs the sidecar build, then Tauri app + installers for the host OS
```

`npm run build` 会自动调用 `npm run sidecar`，请勿两者都运行。Windows x64 安装程序已构建并验证。macOS 的 `.app`/`.dmg` 路径已存在于 Tauri 配置中，但仍需 macOS 运行器来完成构建、签名和验证。

桌面端的 **File → Open Project** 对话框接受 `.qlx` 文件，在 Windows 上还接受原生 NVivo `.nvp` / `.nvp15` 文件（自动转换为同目录下一个唯一的 `.qlx` 文件）。`.nvp15` 使用相同的原生路径，但尚未单独验证。macOS 的 `.nvpx` 支持为实验性且默认禁用，详见[原生项目兼容性](#原生项目兼容性)。

## 原生项目兼容性

| 输入 | Windows | macOS | 说明 |
|---|---|---|---|
| **`.qlx`**（Qualix 原生） | ✅ | ✅ | 单一 SQLite 文件，模式 v5，支持事务化迁移 |
| **`.nvp`**（NVivo Windows 数据库） | ✅ 原生（已在 R14.23.0 样本上验证） | 需转换 | 临时副本 → SQL Server LocalDB → 共享桥接 → `.qlx`；原文件绝不会被附加或修改。调查数据集具体化为按受访者划分的来源并带有单元格区域；类型化属性被简化；可执行查询/矩阵仅保留为元数据 |
| **`.nvp15`**（NVivo Windows 数据库） | ⚠️ 相同的原生路径，未单独验证 | 需转换 | 在真实 `.nvp15` 样本上验证之前，请视为尽力而为 |
| **`.nvpx`**（NVivo for Mac 数据库） | 需转换 | 🧪 实验性，默认禁用 | SQL Anywhere 16 适配器骨架。需要设置 `QUALIX_ENABLE_NVPX=1`、安装 SQL Anywhere 运行时，并提供显式的 `QUALIX_SQLANY_CONNECT` 凭据；尚未在真实有数据的 Mac 项目上验证 |
| **`.qdpx`**（REFI-QDA 项目） | ✅ | ✅ | 标准导入/导出，附带 v2 损失报告 + Qualix 扩展伴随文件 |
| **`.qdc`**（REFI-QDA 编码簿） | ✅ | ✅ | 编码簿导入/导出（树/嵌套/角色）；也支持 CSV/JSON/XLSX/DOCX |

当原生加载不可用或不完整时，推荐的交换路径是：整项目导出 **QDPX**，编码簿导出 **QDC**。

```bash
# Import a Windows .nvp into a new portable .qlx (use a dedicated destination path)
python -m qualix.cli --project imported-study.qlx --json import-nvivo study.nvp
# REFI-QDA import into separate destination projects
python -m qualix.cli --project imported-qdpx.qlx import-qdpx study.qdpx
python -m qualix.cli --project imported-qdc.qlx codebook import codebook.qdc
```

**`.nvp` 加载工作原理：** NVivo for Windows 项目是 Microsoft SQL Server 数据库文件。Qualix 将文件复制到临时目录，通过内嵌的 PowerShell 桥接把副本附加到 SQL Server LocalDB，将文档/编码/案例/属性表读入共享桥接载荷，随后删除临时数据库，在运行时校验原文件的 SHA-256（集成测试还会额外检查 mtime 未发生变化），并将所有内容作为一个普通的导入命令组导入，可在会话中撤销。

**实际验证过的内容：** 两份官方 NVivo Windows 样本。第一份是 **Top High School Alumnae Survey**（R14.23.0，Project.Version 20.8.0.3）。导入后：104 个编码、520 个案例、19 个属性、9,861 个属性值，**17,465 行 `NodeReference` 中导入了 6,318 条编码引用**（其余 11,147 条被跳过并记入损失诊断，主要是 Type 14 矩阵/结果连接节点），另有 3 个来源 + 3 份备忘录、8 个集合、13 个查询和 16 个矩阵。调查数据集现已完全具体化：全部 519 行都生成按受访者划分的来源，带有 2,608 个单元格区域、519 个案例绑定、6,312 条单元格引用外加 6 条结构化的整列引用、行级原始载荷，并且 `case code --row --col` 可解析到对应的受访者来源。搜索、编码簿、案例、报告、QDPX 导出/导入（单元格选择被投影并在该样本上验证了往返）、自检、审计校验、撤销/重做以及限定于数据集的查询均在该次运行中通过。已知限制：类型化属性使用原生元数据（例如 `01 Year graduated` 存为 integer），当存在原生哨兵值（"Unassigned"/"Not Applicable"）时回退为文本；9,342 条来自受访者的属性赋值已在 `dataset_row_attributes` 中建立撤回 provenance。由 codable 列派生的属性没有对应的物理分类列，仍会作为 provenance 不完整报告；查询和矩阵以元数据/原始 XML 形式导入，无法由 Qualix 执行。第二份官方样本 **Wellbeing OWN Phase1** 验证了内嵌媒体提取：14 个 PDF 来源的原始 `%PDF` 字节（共 14,284,394 字节）通过流式校验进入内容寻址的 `source_blobs`，支持 SHA-256 校验、去重以及撤销/重做保留；两个未内嵌内容的视频来源被明确报告为 `missing_content` 诊断。外部链接媒体文件不会自动解析，其他 NVivo 版本或样本仍未验证。

关于格式调研、适配器设计、版本说明、已知差距以及 macOS `.nvpx` 开关，请参阅 [`docs/NVIVO-COMPATIBILITY.md`](docs/zh/NVIVO-COMPATIBILITY.md)。

## 架构

```
┌─────────────────────────────────────────────────────────────────────┐
│  React + TypeScript workbench   ·   Tauri desktop shell (Win/macOS)  │
└───────────────────────────────┬─────────────────────────────────────┘
                                │ local HTTP API + OpenAPI
┌───────────────────────────────▼─────────────────────────────────────┐
│  Python services (stdlib sqlite3 + FTS5)                            │
│  sources · coding · codebook · cases · queries · matrices · framework│
│  reports · exports · privacy · AI trust/autonomy · MCP · audit/undo │
├─────────────────────────────────────────────────────────────────────┤
│  Single-file .qlx  (SQLite WAL, schema v5, hash-chained event_log)   │
├─────────────────────────────────────────────────────────────────────┤
│  Import/export adapters: QDPX/QDC · Windows .nvp (LocalDB) ·         │
│  macOS .nvpx (SQL Anywhere, gated) · legacy bridge JSON              │
└─────────────────────────────────────────────────────────────────────┘
```

- **默认本地：** 无遥测、无云端，除非您配置了 AI 提供方，否则不会发起网络调用。
- **历史模型：** `event_log` 通过数据库触发器保持仅追加，唯一的例外是显式的撤回路径（会擦除并重新封存日志）；`command_journal` 为已记入日志的编辑提供撤销/重做；导入以命令组形式运行。
- **AI 信任模型：** 原文逐字依据、预览 + 同意令牌、隐私/撤回围栏、自主策略控制以及审计事件。启用自主性的部署应审查其策略，因为它可以在不逐项提示的情况下确认匹配的建议。

## 路线图

已完成及未完成的工作记录在 [`ROADMAP.md`](ROADMAP.md) 中。仍未完成的事项要点：

- 原生 NVivo 调查数据集、单元格区域、类型化属性与内嵌 PDF/图片/音视频提取已实现；外部链接媒体重新关联、显式选择域选项、密码保护项目以及 `.nvp15` 验证仍未完成。
- Type 14 结果引用继续跳过并提供精确的损失报告；一致性矩阵中的差异已追溯至一处矩阵后的编码（历史矩阵 32/32 匹配；实时计数保持不变）。
- 已导入 NVivo 查询/矩阵/动态集合的可执行映射；事件日志/用户迁移。
- macOS `.nvpx` 运行时开关（使用真实有数据的 Mac 项目进行 SQL Anywhere 连接/提取）、连接隔离与提取超时，随后是经过验证的签名/公证 `.app`/`.dmg`。
- 工作台中的原生导入体验（预览、实体选择、进度、拖放/文件关联）。
- 外部真实世界的 QDPX 测试样本以及更完整的 QDC 文件夹/集合保真度；流式 QDPX/大数据集桥接；Windows + macOS 上的 CI；发布自动化。

## 测试

```bash
PYTHONPATH=src python -m pytest -q                 # full suite (1,200+ tests)
PYTHONPATH=src python -m pytest tests/acceptance -q
PYTHONPATH=src python scripts/bench_codebook.py --codes 2000 --refs 100000 --json
PYTHONPATH=src python scripts/bench_nvivo_datasets.py --rows 10000 --refs 100000 --json
QUALIX_NVIVO_SAMPLE=/path/to/sample.nvp PYTHONPATH=src python -m pytest tests/test_nvivo_native.py -q
```

测试套件涵盖服务、HTTP API、CLI、MCP、撤销/重做/审计行为、隐私/同意撤回、QDPX XSD 校验与损失报告、真实 NVivo 样本导入、规模基准测试以及静态 UI 契约。依赖真实商业样本导出（`tests/fixtures/sample_project_export.json`）的测试在缺少该本地专用 fixture 时会自动跳过；参见 [`tests/fixtures/README.md`](tests/fixtures/README.md)。

## 设计原则

1. **文本优先，范围坦诚**：不含 ASR/OCR/嵌入/情感分析黑盒；仅支持人工编码和有依据的 AI 辅助编码。
2. **本地、单文件、零云依赖**：SQLite WAL + FTS5；仅在需要时选用外部 AI。
3. **最小化维护**：纯 Python 标准库 + 少量依赖；React 无需图表库即可渲染 SVG 图表。
4. **历史与隐私内建设计**：编辑在可行处记入日志或事件日志；撤回同意有意设计为不可逆并留下墓碑标记。
5. **以证据说话**：功能由自动化测试覆盖，已知差距记录在 `ROADMAP.md` 中。
6. **中立、可移植的词汇**：`reference`、`source`、`code`、`case`、`framework matrix`、`set`、`reliability`；导出后数据仍可读。

## 支持 Qualix

Qualix 是免费的开源软件，在业余时间构建。如果它为您节省了数小时的研究工作，一杯咖啡总是令人感激，而且完全自愿。

<p align="center">
  <a href="https://buymeacoffee.com/kyaky" target="_blank" rel="noopener noreferrer"><img src="docs/assets/buy-me-a-coffee.png" alt="Buy Me A Coffee" width="180" height="50"></a>
</p>

## 贡献、安全与许可

- 贡献：[`CONTRIBUTING.md`](CONTRIBUTING.md) · 变更：[`CHANGELOG.md`](CHANGELOG.md)
- 安全报告：[`SECURITY.md`](SECURITY.md)（请勿为漏洞公开提交 issue）
- 第三方声明：[`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)

Qualix 基于 **GNU Affero 通用公共许可证 v3.0 或更高版本**（`AGPL-3.0-or-later`）发布。参见 [`LICENSE`](LICENSE)。

Qualix 是一个独立的开源项目。它与 QSR International / Lumivero 无关联，未获其认可或赞助。NVivo 是其所有者的商标；文件格式互操作通过数据库桥接与开放的 REFI-QDA 标准独立实现。

---

<p align="center"><strong>拥有您的研究。保持本地。让它可复现。</strong><br/>
<a href="https://github.com/kyaky/qualix">github.com/kyaky/qualix</a></p>

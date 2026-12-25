[English](../../manual/formats-and-compatibility.md) | **中文**

# 项目格式与原生兼容性

## `.qlx` 项目文件

- Qualix 项目是**单个 SQLite 数据库**（WAL 模式，schema v5）：包含源、编码簿、编码引用、案例、分类、数据集、框架、矩阵、同意记录、AI 设置/提示词、审计日志与命令日志。
- 打开期间会存在 `-wal`/`-shm` 附属文件；复制该文件前请使用 `qualix backup`（或关闭应用）。
- 任何能打开 SQLite 的工具都可以检查 `.qlx`；schema 位于 `src/qualix/schema.sql`。schema 版本之间的迁移是事务性的，并会先创建 `.vN.bak` 备份。
- 项目按设计不加密；磁盘加密（BitLocker/FileVault）是保密边界。

## REFI-QDA 交换（推荐）

| 格式 | 方向 | 说明 |
|---|---|---|
| `.qdpx`（项目） | 导入/导出 | 通过 XSD 校验；Qualix 扩展附属文件保留注释、AI 来源信息、分类选项/成员关系、类型化/参见链接、区域；**丢失报告**记录所有被省略的内容。脱敏：`none` / `masked` / `consented`。 |
| `.qdc`（编码簿） | 导入/导出 | 名称、颜色、描述、类别结构。昵称、聚合标志以及文件夹与类别的区分不在 QDC 中；JSON 是无损的。 |

QDPX/QDC 是 Qualix 与其他 QDA 工具（包括 NVivo 自身的导出功能）之间可靠的交换路径。

## 原生 NVivo 项目

| 输入 | Windows | macOS | 状态 |
|---|---|---|---|
| `.nvp` | ✅ 原生加载器 | 需要转换 | 已在**一个**官方 NVivo R14.23.0 样本上验证 |
| `.nvp15` | ⚠️ 同一路径 | 需要转换 | 未单独验证 |
| `.nvpx` | 需要转换 | 🧪 实验性 | 默认禁用；需要在真实 Mac + SQL Anywhere 上验证 |

### `.nvp` 加载如何工作（Windows）

1. Qualix 将 `.nvp` 复制到临时目录（原始文件从不被附加、写入或删除）。
2. 内嵌的 PowerShell 桥接将副本附加到 SQL Server LocalDB（依次探测 `MSSQLLocalDB`、`QSRNVIVO20.6`、`QSRNVIVO12` 或 `QUALIX_NVIVO_SQL_INSTANCE`）。
3. 各表（items、sources、coding references、regions、roles、annotations、queries、matrices、sets、users、event log、动态 `Dataset_*` 表……）被转储为 JSON 载荷；名称编码（key-887）会被解码。
4. 临时数据库被删除，原始文件的 SHA-256 经校验保持不变，载荷作为单个可撤销的命令组导入。

在官方 *Top High School Alumnae Survey*（R14.23.0，Project.Version 20.8.0.3）上的验证结果：104 个编码、520 个案例、19 个属性、9,861 个属性值，**17,465** 行 `NodeReference` 中导入了 **6,318** 行（其余行被跳过并报告，主要是 Type 14 矩阵/结果连接节点），3 个源 + 3 个备忘录、8 个集合、13 个查询、16 个矩阵。

调查数据集端到端物化：519 行变为生成的按响应源，包含 2,608 个单元格区域；全部 519 行按受访者标识符绑定到已有案例；6,312 个单元格引用映射到区域并带单元格局部偏移（另有 6 个位于数据集锚点上的结构化整列引用）；数据集范围的查询会展开到响应源；`case code --row --col` 可将锚点行/列解析到正确的响应。原始行值存储在 `dataset_row_payloads` 中，并在撤回时清除。QDPX 将单元格选择投影到响应文本（标准编码与情感选择，以及扩展保留的案例目标与整列引用）；官方样本完整往返全部 6,318 个引用。类型化属性从原生 `DataType` 代码映射，当存在原生哨兵值时回退为文本。

在 Sources 工作区打开数据集锚点会显示**数据集网格**（服务端分页的行与列并保留原始 ordinal、脱敏预览、单元格级引用计数、单元格到响应原文导航、Open in Coding，以及同一隐私版本内的视图恢复）。`dataset provenance <source-id>` 报告属性 provenance 覆盖情况；`dataset repair-provenance <source-id>` 默认 dry-run，只有 `--apply` 才会依据导入 journal 中证实的来源补齐 `dataset_row_attributes` 链接。

原生 `Source.Object` 中的内嵌 PDF/图片/音频/视频原始字节会流式写入内容寻址的 `source_blobs`，并经过大小、SHA-256 与文件魔数校验，支持去重、journal 安全引用和撤销/重做保留；缺失、超大、不支持或格式不匹配的内容会作为显式诊断报告（例如未内嵌字节的外部链接媒体）。导入后的已知限制：不会自动创建显式的选择域选项；查询/矩阵以元数据/原始 XML 存储（不可执行）；不会自动解析外部链接媒体文件；不处理受密码保护的项目；`.nvp15`/更旧版本未验证。详情与路线图：
[`docs/NVIVO-COMPATIBILITY.md`](../NVIVO-COMPATIBILITY.md)。

### macOS `.nvpx`（实验性）

`.nvpx` 是 SAP/Sybase SQL Anywhere 16 数据库，而非 SQL Server。适配器（`src/qualix/importers/nvpx_macos.py`）**默认禁用**：

```bash
export QUALIX_ENABLE_NVPX=1
export QUALIX_SQLANY_ENGINE=/path/to/dbeng16        # or rely on discovery
export QUALIX_SQLANY_CONNECT="UID=...;PWD=...;..."  # credentials are never guessed
python -m qualix.cli --project out.qlx --json import-nvivo study.nvpx
```

它会复制文件，启动只读、仅共享内存的引擎，过滤软删除行（`Deleted = 0`），并复用相同的导入路径。在针对真实的、有数据的 Mac 项目完成验证之前（兼容性文档中的门禁 C/D/E），请将其视为骨架，优先使用 QDPX/QDC 或在 Windows 上转换。

## 旧版桥接 JSON

`import-legacy` 使用原生桥接（或你自己的工具）生成的 JSON 载荷：包含项目、用户、项、源、扩展项、编码引用、区域、角色、链接、注释、查询、矩阵、类别、搜索文件夹、框架矩阵、数据集跟踪、事件日志和动态数据集的表。传递给 `import-legacy` 的 `.nvp`/`.nvp15`/`.nvpx` 文件会被自动路由到原生加载器。

## 其他格式

- `.nvb`（NVivo 备份）、`.nvcx`（捕获）、`.nvr`/`.nvx`（报告条件）：计划中，请参阅[路线图](../../../ROADMAP.md)。
- 调查文件（CSV/TSV/XLSX）与分类表各有自己的导入器，带严格校验（行/列限制、编码检测、类型检查），请参阅[案例](cases-classifications.md)。
- 媒体（音频/视频/图像）源已在路线图中；目前支持文本/PDF 源，转录稿可作为文本导入。

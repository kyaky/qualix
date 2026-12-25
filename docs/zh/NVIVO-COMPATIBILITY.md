# NVivo 原生项目格式兼容调研与实现记录

[English](../NVIVO-COMPATIBILITY.md) | **中文**

日期：2026-12-25

## 1. 结论摘要

- NVivo 项目不是 SQLite，也不是单一自定义二进制容器：
  - **Windows `.nvp` / `.nvp15`**：Microsoft SQL Server 数据库文件（MDF 页格式）。NVivo 把项目 attach 到随 NVivo 安装的 SQL Server LocalDB 实例（NVivo 15/14：`QSRNVIVO20.6`，NVivo 11/12：`QSRNVIVO12`；通用实例可用 `MSSQLLocalDB`）。
  - **macOS `.nvpx`**：SQL Anywhere 数据库文件，需要 SQL Anywhere 引擎/ODBC；Windows 上无法用 LocalDB 打开。
  - NVivo 自带交换格式仍支持 **QDPX（QDA-XML）**、**QDC（codebook XML）**、Excel/CSV survey、以及部分报告/搜索导出。
- 因此“完美兼容”分两层：
  1. **可落地的原生加载**：Windows 上直接读取 `.nvp`（本仓库已实现并通过真实官方 sample 验证）。
  2. **Mac `.nvpx` / 加密 / 老版本**：需要 SQL Anywhere 或 NVivo 自身转换；纯 stdlib 解析 SQL Anywhere 页格式不现实，建议通过明确错误 + QDPX/QDC/Windows 转换路径兼容。
- 现有 bridge JSON 路径（`import-legacy`）保留；新增原生 `import-nvivo` 复用同一映射器，避免两套语义。

## 2. 格式与访问技术

- `.nvp` 文件头：`01 0F 00 00`（SQL Server 数据页头）；文件是单个 MDF 数据文件，日志在 attach 时由 SQL Server 重建。
- `CREATE DATABASE ... ON (FILENAME = N'copy.nvp') FOR ATTACH_REBUILD_LOG` 可把**临时副本**挂到 LocalDB；`DROP DATABASE` 会删除临时副本，因此绝不能直接 attach 用户原文件。
- 核心表（真实 NVivo 14/15 sample 验证，schema 与旧 NVivo 10/11 大体一致但有列差异）：
  - `Item`：中央对象树（`TypeId`：0 folder, 2 text source, 3 memo, 4 external, 16 code node, 17 matrix, 19 relationship type, 20 attribute, 21 attribute value, 33/34/48 picture/PDF/dataset source, 50 dynamic set, 51/52 file/case classification, 62 case, 66 sentiment code, 14 matrix/result connection node 等）。
  - `Source`：PlainText、原始 Object/二进制、MetaData/Properties/ImportProperties XML、LengthX/Y/Z；数据集源（TypeId 20）的列定义在 `Source.MetaData`，行数据在动态表 `Dataset_<source-guid>`。
  - `NodeReference`：编码引用；StartX/LengthX 文本偏移，StartY/StartZ/OfX 为数据集行/列/字符位置，CompoundSourceRegion_Id 关联区域。
  - `CompoundSourceRegion`：媒体/PDF/嵌入区域。
  - `Role`：父子和属性关系（0 folder/container, 1 node parent, 2 top-level ordering, 6 attr↔value, 7 node↔value, 13 class↔attr, 14 node↔category, 15 node/aggregate 等）。
  - `Annotation`、`Link`、`Query`、`Matrix`、`Category`、`SearchFolder`、`FrameworkMatrix`、`DatasetTracking`、`EventLog`、`ExtendedItem`、`UserProfile`、`UserGroup`、`Member`、`ItemAuthorisation`、`Lock`、`DeletedRecordTracking`。
- 名称编码：Windows 数据库中的 Item.Name/Project.Title 等使用 key=887 的字符移位编码（仓库 `namecodec.py` 已有解码）；真实 sample 验证可还原为可读标题/名称。
- 密码保护：项目 Properties 中 ReadPassword/WritePassword 非空；当前 loader 未支持密码解密（需继续研究或提示用户去除密码导出 QDPX）。
- 权限/锁：项目是本地数据库文件，直接只读副本挂载避免写锁；并发运行时建议先复制（loader 已复制）。

## 3. 本仓库已实现

- `src/qualix/importers/nvp_project.py`（公共入口、检测、dispatch）
  - `detect_nvp_format(path)`：读取最多 64 KiB 前缀，按 MDF / SQL Anywhere 签名与厂商字符串识别 `nvp-project` / `nvpx-project`，冲突或损坏 header 直接拒绝。
  - `run_nvp_bridge(path)`：Windows `.nvp` 路径复制原文件到临时目录 → 内嵌 PowerShell (`System.Data.SqlClient`) attach LocalDB → 动态枚举表列（跳过二进制大字段）→ 输出与旧 bridge 兼容的 JSON → finally 强制 detach/drop 临时库并清理临时文件；自动尝试 `MSSQLLocalDB`、`QSRNVIVO20.6`、`QSRNVIVO12` 或环境变量 `QUALIX_NVIVO_SQL_INSTANCE`；`nvpx-project` 延迟分派到 `nvpx_macos.run_nvpx_bridge`。
  - 动态 `Dataset_*` 表以 `complete: true` + 全部按 RowId 排序的行 + 列描述导出（不再只导出前 50 行；默认上限 `QUALIX_NVP_MAX_DATASET_ROWS=100000`，超限直接报错避免静默截断）；Decimal/整数/大 ID 以不变量字符串输出，保留 null vs 空串，日期转 ISO，行计数与 SQL `COUNT_BIG(*)` 校验一致。
  - `import_nvp_project(project, path)`：校验原文件 SHA-256 在读取前后不变，调用 `legacy_project.import_legacy_export`，整次导入为单个可 Undo 的 `legacy.import` command group，并在报告中记录格式、版本、原文件 hash 与原生实体统计。
  - `.nvpx` 默认禁用，由 `nvpx_macos.py`（见第 8 节）在显式开关 + SQL Anywhere 运行时 + 显式连接串下尝试；否则返回可操作错误（建议 QDPX/QDC 或转换）。
- `src/qualix/importers/nvp_datasets.py`（native v5 数据集物化）
  - 解析 `Source.MetaData` 的 `<DatasetColumns>`：物理 `ColumnN` 与元数据文档顺序一一对应，`DisplayOrder` 另存；Decimal→number、Integer→integer、String→text、Boolean→boolean、Date→date、CodeableString→codable/text。
  - 每个数据行生成一个 per-response 文本 source（`Heading: answer` 块），每个非空 codable 单元格生成 `regions(kind='cell')`；写入 `datasets/dataset_columns/dataset_rows/dataset_value_tracking`；anchor 只保存无答案的 survey summary。
  - 案例绑定：按 `SurveyImportClassificationId` + `SurveyImportRespondentColumnIndex` 在分类成员内按解码后的 case 名称/标识符做 NFC 唯一匹配，排除 `SurveyImportCaseLocationId` 祖先案例；519 行匹配 519 个既有 case，不创建重复案例。
  - 坐标规则：native `StartY` 直接是 1-based `RowId`（`row_index = RowId - 1`，按 RowId 映射表非连续安全）；`StartZ` 是物理列序号（`ColumnN` 的 N）；`StartX/LengthX` 是单元格内 code point 偏移，`OfX` 是单元格长度。区域引用按 cell-local 偏移存储，读取时文档偏移 = `region.start_x + ref.start_x`。
  - 引用映射：6,312 个普通单元格引用 → generated response source + cell region，`ref_type='coding'`，保留 `start_y=row_index`、`start_z=column`、`of_x` 作为原生坐标 provenance；6 个整列引用（`StartY=-1`/`ReferenceTypeId=4`）以 `ref_type='rows'` 保留在 anchor（`start_y=NULL`, `start_z=列号`）；52 个 auto-code 引用存在 `LengthX = OfX + 4` 的尾部越界，按“整格覆盖”明确调整并计数 `dataset_span_adjusted`。Type 14 结果节点（11,147）继续跳过并在 `skipped_reference_reasons` 精确报告。
- `src/qualix/importers/nvp_attributes.py`（类型化属性辅助）
  - ExtendedItem `DataType` 映射（0=text, 1=integer, 2=number, 3=date, 4/5=text+诊断, 6=boolean）；仅当该属性所有实际赋值都可转换时采用 native 类型，否则保守回退 text 并记录 `attributes_special_value_fallback`（样本中的 "Unassigned"/"Not Applicable" 哨兵值）。
  - 赋值保留原解码文本在 `value_text`，同时写入 `value_number/value_date/value_bool`；不自动把 observation 字典转成闭合 `attribute_options`（仅显式枚举域才建 options）。
- `src/qualix/cli.py`
  - 新增 `qualix --project out.qlx import-nvivo sample.nvp [--merge] [--title] [--timeout]`。
  - `import-legacy` 自动识别 `.nvp/.nvp15/.nvpx` 并转交 native loader。
- `desktop/src-tauri/src/main.rs`
  - Open Project 对话框支持 `.qlx` 和 `.nvp/.nvp15/.nvpx`。
  - 选择 `.nvp` 时自动在源文件旁生成唯一 `.qlx`（不覆盖已有文件），调用 sidecar `import-nvivo` 转换后打开；命令行/`QUALIX_PROJECT` 指向 `.nvp` 同样生效。
  - `.nvpx` 给出明确转换提示。
- `src/qualix/importers/nvpx_macos.py`
  - 默认关闭的 macOS `.nvpx` SQL Anywhere 适配器骨架：运行时发现、临时副本、只读引擎参数、显式凭据、`Deleted=0` 过滤、统一 payload；详见第 8 节。
- `tests/test_nvivo_native.py`、`tests/test_nvpx_macos.py`
  - 格式识别/错误处理单测；设置 `QUALIX_NVIVO_SAMPLE=<real .nvp>` 时运行真实文件集成测试（导入、title、计数、self_check、搜索、Undo 审计、原文件 hash/mtime 不变、CLI 非空项目 gate）；`.nvpx` 门禁用伪 DB-API/伪引擎测试覆盖。

## 4. 真实 NVivo sample 验证结果

使用官方可下载 sample：
`https://download.qsrinternational.com/Document/NVivo14/SampleProjects/Top%20High%20School%20Alumnae%20Survey%20(NVivo%20R14.23.0).nvp`

- 文件大小：71,630,848 bytes；header `01 0f 00 00`；Project.Version `20.8.0.3`。
- 原文件在加载后 SHA-256 = `a40f43902c8428f5055b5d89372257f2d05f4b61398589ed944d0bc18762d364`，mtime 未变。
- 临时副本 attach → 读取耗时约 15-20s；数据库表 31 个 + 大量 view；`Item` 2543 行，`NodeReference` 17465 行，`Role` 15840 行，`EventLog` 4166 行，动态 Dataset 表 1 个（27 列）。
- 导入到 qualix 后：title=`Top High School Alumnae Survey 01032020`，codes=104，cases=520，attributes=19，attribute_values=9861，coding_references=6318，sources=3（2 text + 1 dataset anchor）＋519 个 generated response sources＋3 memos，sets=8（3 dynamic + 5 static），links=32，queries=13，matrices=16；`self_check().ok=True`、v5 一致性通过、审计链有效；搜索/代码本/案例/API（`/api/v1/project`、`/api/v1/codes`、`/api/v1/cases`、`/api/v1/codebook/tree`、`/api/v1/matrices`、`/api/v1/datasets/{anchor}`、`/api/v1/reports/summary`）均正常响应；单次 undo/redo 可完整撤销/恢复 datasets、regions 与 references。
- 数据集验收门禁（与 Codex high 对齐并实测）：datasets=1，rows=519，columns=25（codable=6，classifying=19），response sources=519，cell regions=2,608（等于 6 个 codable 列非空单元格数），dataset_rows.case_id 匹配=519/519（0 未匹配、0 重复标识符），18 个 classifying 列按名称直接匹配属性（第 19 个属性由 codable 列派生，`Respondent ID` 为标识列，均在 diagnostics 报告），cell refs=6,312 + whole-column refs=6 = 6,318，跳过 11,147 全部为 `unmapped_target_type:14`（450 个不同结果节点），`dataset_span_adjusted=52`。
- 消费侧验收：`coding.coded_text` 对 cell 引用返回精确单元格文本（前 2,000 条检查 0 差异），`coverage_for_source`/`coverage_for_code` 将 cell 引用投影到响应源文本并正确合并，`queries.sources_for_scope(dataset_anchor)` 展开为 519 个响应源（不把 summary 当证据），`case code --row --col` 将 anchor 坐标解析到对应响应源/区域并通过 attachment 校验；React 源码详情 API 为 cell 引用补充 `region_start_x`/`region_kind`，Sources 与 Coding 阅读器据此在响应源文本上高亮原生选择。
- 行级原始值：新增 `dataset_row_payloads` 表（v5 additive，按 `(dataset_id,row_index)` 主键、复合外键级联删除），保存 ordinal 索引的原始词法值数组（保留 null/空串）；随 legacy import 快照支持 undo/redo，隐私撤回时删除并在 journal 全表失效列表中清除引用；包含定向撤回测试（`Great service` 不再出现在 payload/command_journal）。
- QDPX 投影：普通 code/sentiment cell 引用（3,991）投影到 response source 文档偏移作为标准 `PlainTextSelection`；case-target cell 引用（2,321）与整列引用（6）通过 extension sidecar 投影保留；真实 sample export→import 回环得到 6,318 references（含 2,321 case-target、6 rows-type、0 region-bound），reimport losses 为空，import self-check 通过；loss report 新增 `coding_references.cell_projected`（partial）。
- 加固（Wave 3，与 Codex high 对齐）：属性类型归属改为通过 `attr_owner_value` 解析（`01 Year graduated` 等 native 整型属性存为 integer；含哨兵值的属性保持 text，且不再被数值推断覆盖）；本 sample 得到 1 个 typed 属性、18 个保守 text 回退、9,342 条 `dataset_row_attributes` provenance（18 个匹配 classifying 列 × 519 行），第 19 个派生属性报告为 provenance 不完整。身份校验拒绝缺失/重复 RowId、重复列序号与不支持的稀疏列序号；重复 respondent 标识符与缺失分类成员均不绑定（不再静默扩大到全部 case）；无效完整数据集的引用报告 `dataset_unavailable` 而不再落入通用路径。统一 span 解析器支持 code point 与 UTF-16（拒绝单位歧义与代理对拆分），仅接受已验证的 `StartX=0`、显式 `OfX`、`LengthX=OfX+4` 整格覆盖例外；引用计数按实际插入行统计。
- Wave 5 恢复与规模：普通 item/dataset 删除快照现在包含 `dataset_row_payloads`，undo 可逐字节恢复 519 条 payload；删除与 FK 修改快照辅助函数改用连接本地临时 ID 表，避免无界 `IN (...)` 参数。确定性 10,000 行 × 25 列合成数据集（60,000 cell regions、100,000 refs）完成 import、delete、undo、redo，计数精确、审计链与 self-check 通过：快照/journal 内存优化后，三次未追踪运行中位数：import 43.1s、undo 10.5s、redo 7.9s、dataset delete 0.48s、withdrawal 16.2s，journal 142.1MB、DB 304.4MB；一次 tracemalloc 追踪运行峰值 1006MiB（低于 1GiB 目标），追踪 import 72.0s（含追踪开销）。
- 保留统计：本 sample 中 17465 refs 有 6318 导入，其余 11,147 主要为 `unmapped_target_type:14`（NVivo 矩阵/自动编码结果连接节点，不应当作普通 code/case 导入）。

## 5. 已知差距 / “完美支持”下一步路线

P0（影响真实项目可用性）：
1. **数据集（survey）完整加载**：已完成核心链路（完整行导出 → per-response sources + cell regions + datasets 表 + case 绑定 + 引用映射）、行级原始值快照与撤回清理、QDPX cell 投影、阅读器高亮。Sources 工作区已提供注重隐私的数据集网格（行/列分页、返回状态保留、单元格导航、基于证据的 provenance 诊断/修复）。剩余：显式 select 域 options 策略、UTF-16 偏移与其他版本样本验证。
2. **Mac `.nvpx`**：SQL Anywhere 读取。当前已提供默认关闭的适配器骨架（见第 8 节）；真实 Mac 项目上仍需完成运行时、凭据、连接隔离、抽取超时与保真度验证，未验证前建议导出 QDPX/QDC 或在 Windows 转换。
3. **密码保护项目**：Read/Write password 的 `.nvp` 直接 attach 仍可能成功（NVivo 密码不是 SQL Server 加密），需要验证是否可读取并按策略拒绝/只读；`Source.Object` 内嵌 PDF/图片/音视频字节已支持流式提取到 `source_blobs` 并带有校验与诊断，外部链接媒体文件仍未解析。
4. **类型化属性**：已实现基础映射（ExtendedItem DataType → text/integer/number/date/boolean，`value_number/value_date/value_bool`），并对包含 native 哨兵值（Unassigned/Not Applicable）的属性保守回退 text；剩余：显式 options 域、更多版本 DataType 样本验证、QDPX/报表对 typed value 的完整覆盖。
5. **Queries / Matrices / Sets 可执行化**：目前存 raw XML（`legacy_options_xml`/`legacy_criteria_xml`），13 queries/16 matrices 不可在 qualix 运行/导出；需要解析 NVivo query/matrix options 或至少明确 loss，不谎报支持。
6. **Type14 等未映射节点**：报告 loss 原因（已加 `skipped_references`），评估是否应作为结果/矩阵节点保留或安全丢弃。

P1（完整性/体验）：
- NVivo 10/11 老版本列差异兼容（脚本已动态读取列，但部分表/role 语义可能不同；需要老版本样本）。
- `.nvcx`/`.nvpx`/报告 `.nvr`/`.nvx`/QDC Sets 与文件夹语义；QDPX 外部真实 archive fixture 回归。
- 用户/组/权限、EventLog 历史迁移与审计（当前只保留 users/links 等基础，event_log 未进 qualix 审计链）。
- 大数据集流式桥接（当前 JSON 15MB+；100k refs 项目需分页/流式或临时 SQLite 中转）。
- UI：原生导入进度/失败详情、预览/选择要导入的实体（类似 Import Project Report）、上传 `.nvp` 走本地引擎（浏览器场景）。

## 6. 验证方法

```powershell
$env:PYTHONPATH = "src"
$env:QUALIX_NVIVO_SAMPLE = "C:\path\to\TopHighSchoolAlumnae.nvp"
python -m pytest tests/test_nvivo_native.py -q
python -m qualix.cli --project out.qlx --json import-nvivo "C:\path\to\sample.nvp"
```

桌面端：打开 Qualix → File → Open Project → 选择 `.nvp`，自动生成同目录 `.qlx` 并打开工作台。


## 7. macOS 兼容方案（NVivo for Mac / `.nvpx`）

- NVivo 有 macOS 版本（NVivo for Mac，项目文件为 `.nvpx`），其数据库引擎不是 SQL Server，而是 **SAP/Sybase SQL Anywhere**（NVivo 10 Mac 使用 SQL Anywhere 12，NVivo 11+ 使用 SQL Anywhere 16；`.nvpx` 为 4 KiB 页数据库，前缀常见 `00 00 00 00 00 00 09 00` 或 `03 00 00 00 5E BA 7A DA`，并在文件前部含 `Sybase`/`SAP`/`SQL Anywhere` 版本串）。
- NVivo for Mac 应用包自带 SQL Anywhere 运行时（`dbeng16`/`dbsrv16`、`dbcapi`/`sqlanydb`）；Windows NVivo 通过按需下载的 ProjectConverter 也携带 SQL Anywhere 16 + `BlankMacProject.nvpx` 来把 `.nvpx` 转成 `.nvp`（要求主版本兼容；Mac 16+ 项目通常不能由旧版转换器打开）。
- Qualix 的跨平台目标架构是 **统一 bridge payload + OS 适配器**：
  1. Windows `.nvp` → SQL Server LocalDB attach 临时副本（已实现并验证）。
  2. macOS `.nvpx` → 检测 NVivo for Mac（或 `QUALIX_SQLANY_ENGINE` 指定的 SQL Anywhere 16 运行时）→ 复制到临时目录 → 启动临时个人数据库服务（本地/Unix socket，不监听外网）→ 用 `sqlanydb`/SQL Anywhere DB-API 读取 `wiwalisataob2aaf` schema 的表/视图（注意 Mac schema 有 `Deleted` 软删除列与 INSTEAD OF DELETE 触发器，查询时必须过滤 `Deleted=0`）→ 输出同一 JSON payload → 停止引擎并清理副本 → `import_nvp_project` 复用 `legacy_project` 导入 `.qlx`。
  3. Windows/macOS 上 `.nvpx` 若本机没有 SQL Anywhere 运行时：返回明确可操作错误（安装/打开 NVivo for Mac，或导出 QDPX/QDC，或 Windows NVivo 打开 `.nvpx` 另存 `.nvp`）。
  4. macOS 上 `.nvp`（SQL Server MDF）没有 LocalDB：可选用本机/容器中的 SQL Server（Docker `mssql/server` + `pymssql`/`pyodbc`，或远程 Windows SQL Server），否则提示在 Windows NVivo 转成 `.nvpx`/QDPX/QDC；不建议把纯 Python MDF 解析当生产方案（SQL Server 压缩记录、LOB、版本页格式复杂）。
- 交叉兼容的现实路径：
  - Mac 用户首选：直接在 Qualix macOS 中读取 `.nvpx`（需要 SQL Anywhere 16 运行时；优先复用 NVivo for Mac 自带引擎）。
  - Windows 用户：直接读取 `.nvp`（已实现）；如需读 `.nvpx`，可在 Windows NVivo 中打开并转换（会生成 `.nvp`）或导出 QDPX/QDC。
  - 无 NVivo 运行时的环境：QDPX/QDC 是唯一不依赖专有数据库引擎的开放互换路径（但 NVivo 自身导出 QDPX 会省略查询/矩阵/部分注解等，见 manual nvivo.md:579-584）。
- 当前实现状态：Windows `.nvp` 原生加载已完成；macOS `.nvpx` 的 SQL Anywhere 适配器骨架已落地但默认关闭（第 8 节）；本机无 SQL Anywhere 运行时和真实 `.nvpx` 数据样本，尚不能诚实宣称已验证（已有 NVivo 10/11 空 Mac 样本可供检测/门禁测试）。macOS 桌面安装包也需要在 macOS runner 上构建/签名（Tauri 无法从 Windows 交叉编译）。


## 8. macOS `.nvpx` 实施门禁与设计决策（2026-12-25）

经设计评审后，保留现有 Windows `.nvp` 流程不变，先落地共享架构和默认关闭的 `.nvpx` 适配器骨架：

- 模块拆分方向：`nvp_project.py` 继续作为公共 API/检测/dispatch/完整性校验；Windows LocalDB bridge 留在其中；新增 `nvpx_macos.py` 负责 SQL Anywhere 运行时发现、临时库生命周期与抽取；`legacy_project.py` 共用映射/事务/Undo。
- 检测统一读取最多 64 KiB 前缀：识别 SQL Server MDF `01 0F 00 00`、SQL Anywhere 4 KiB 页候选签名/厂商字符串；扩展名只作路由提示，签名冲突和损坏文件在启动任何引擎前拒绝。
- `.nvpx` 默认关闭，设置 `QUALIX_ENABLE_NVPX=1` 且本机有可信 SQL Anywhere 运行时（`QUALIX_SQLANY_ENGINE` 或已安装桌面应用自带 `dbeng16`）才尝试；否则返回可操作错误并建议 QDPX/QDC 或转换。CLI/桌面不再提前硬拒绝 `.nvpx`，由 Python 适配器统一决定可用性/报错。
- 运行时发现：`QUALIX_SQLANY_ENGINE` / `QUALIX_SQLANY_HOME` / `SQLANYSHOME` 或 macOS 应用包/标准安装目录；需要 `dbeng16`（`dbsrv16` 仅显式允许）与 `dbcapi` 库 + 可选 `sqlanydb` 驱动（`pip install .[nvpx]`，sidecar 构建时有则收集）。
- 临时副本 + 只读/仅共享内存候选参数（`-x none -xs none -r -ga`，`LINKS=ShMem;AutoStart=NO`），不猜凭据：连接串通过 `QUALIX_SQLANY_CONNECT` 显式提供；启动/抽取/关闭有界超时，owned 进程在 `finally` 终止/回收；原文件 SHA-256/mtime 前后校验。
- 抽取使用 DB-API `cursor.description` 动态列、只读 allowlist schema `wiwalisataob2aaf`，有 `Deleted` 列时强制 `Deleted = 0`，缺失核心表报错、缺失可选表报告；Mac 名称编码/Unicode 偏移需真实 Mac 项目再验证。
- 测试门禁 A/B 已落地：`tests/test_nvpx_macos.py`（检测/冲突、默认禁用、运行时发现、伪 DB-API Deleted 过滤/核心表校验、伪引擎只读参数与清理、缺凭据 fail-closed）+ 既有 Windows 真实 sample 回归；C/D/E（macOS 运行时、真实 Mac 项目、签名分发包）仍需 macOS runner 与真实 `.nvpx` 样本，未验证前不宣称生产可用。
- macOS 打包：原生 runner 上 build frontend → PyInstaller sidecar（可选 sqlanydb）→ Tauri `.app`/`.dmg`，含 `.icns`；SA16 若仅 Intel 先出 x86_64，Apple Silicon 需验证 Rosetta/arm64 运行时；代码签名/notarization 作为发布门禁。

## 9. 原生媒体提取样本验证（2026-12-25）

官方 Lumivero/QS 样本 **Wellbeing OWN Phase1**（47 MB，SHA-256 `8deb996c2e37748dae37bafad89550e44c7380eeaa15203cac2b6b1b9d89dc6a`，从公开 QSR 样本项目地址下载并保存在仓库之外）经 LocalDB 探查：`Source.Object` 列保存原始二进制内容，其中 14 个 PDF 来源包含合法 `%PDF-` 字节（共 14,284,394 字节）；两个视频来源（`Item.TypeId=32`）的 `Source.Object` 长度为 0，属于未内嵌/外部内容而非可提取字节流。

桥接脚本现在对媒体/PDF item 类型（31-34）使用 `GetBytes` 顺序流式读取 `Source.Object` 到私有临时文件，受 `QUALIX_NVP_MAX_MEDIA_BYTES`（单对象 64 MiB）和 `QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES`（单次导入 256 MiB）限制，并生成紧凑 manifest（来源 ID、临时 token、来源/item 类型、字节数、SHA-256、状态）。Python 导入器校验 token 格式、长度、哈希与文件魔数后，将字节流式写入内容寻址的 `source_blobs`，对相同内容去重，更新 `sources.blob_sha256` 与 metadata，并对缺失内容、超大对象、不支持类型、格式不匹配和暂存错误给出结构化诊断。原始字节不会进入 JSON、报告或 journal 快照；撤销/重做恢复 blob 引用，GC 会保留 journal 快照引用。该样本实测提取 14 个 PDF，并报告 2 个视频 `missing_content` 诊断；原 `.nvp` 的 SHA-256 保持不变。外部链接媒体文件不会自动解析，也不进行任何网络访问。

此版本的导入报告使用 `report_version: 2`，包含 `compatibility` 摘要（`status`、查询/矩阵/导入动态集的 `metadata_only` 计数，以及事件历史与组权限的 `unsupported` 标记）和 `media_skip_reasons`。带有不透明原生条件的导入动态集报告 `executable: false`、`count: null`；尝试求值或作为查询范围使用时会返回明确的 `legacy_criteria_unsupported` 错误而不是空结果。内嵌媒体预算在桥接与 Python 两侧通过 `QUALIX_NVP_MAX_MEDIA_BYTES` / `QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES` 独立强制执行。

媒体波次之后新增的原生保真守卫：当原生 `Project` 行的 `ReadPassword` 或 `WritePassword` 非空时，导入会在任何写入前拒绝（请在原厂商应用中移除密码，或导出 QDPX/QDC）。导入的旧版矩阵会暴露 `executable: false` 与 `execution_reason: legacy_options_unsupported`；重算与单元格下钻会明确失败，而不是展示空矩阵。QDPX 损失报告预检支持 `redaction=none|masked|consented`，便于用户在导出前看到对应模式的省略项。已验证的原生样本中不存在权威 select 域元数据；观察值推断仅限问卷 CSV/XLSX 导入，并会记录在 `dataset_inferred_options` 中且附带 `choices_inferred` 警告。

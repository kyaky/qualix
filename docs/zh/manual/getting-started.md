[English](../../manual/getting-started.md) | **中文**

# 快速开始

## 1. 环境要求

| 组件 | 要求 | 用途 |
|---|---|---|
| Python | 3.10 或更高版本（CI 测试 3.12） | 引擎、CLI、本地服务器 |
| SQLite | 编译时启用 FTS5 | 常规 Python 构建中内置；可用 `doctor` 检查 |
| Node.js | 18+（CI 使用 20） | 仅用于重新构建 React UI；预构建包已随 `src/qualix/web/static_next/` 提供 |
| Rust + Tauri + PyInstaller | 当前稳定版 | 仅用于桌面构建 |
| SQL Server LocalDB + PowerShell | Windows，随 NVivo / SQL Server Express LocalDB 安装 | 仅用于原生 `.nvp` 导入 |

Windows x64 桌面安装程序（`.exe` / `.msi`）和便携版 zip 发布在 GitHub 的 **Releases** 页面上；它们目前**未签名**，SmartScreen 可能提示"Windows 已保护你的电脑"；请先用 `SHA256SUMS.txt` 校验下载文件（PowerShell 中运行 `Get-FileHash <file> -Algorithm SHA256`），确认后再选择"更多信息"→"仍要运行"。维护者签名步骤见 `desktop/README.md`。macOS 桌面打包作为一条构建路径存在，但尚未验证。

## 2. 安装

### 从源码安装（所有平台）

```bash
git clone https://github.com/kyaky/qualix.git
cd qualix
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

安装完成后会获得 `qualix` 控制台脚本。如果你不想安装，可在命令前加上 `PYTHONPATH=src`（PowerShell：`$env:PYTHONPATH = "src"`）。

可选组件：

- `pip install -e ".[nvpx]"` 会安装 `sqlanydb`，用于实验性的 macOS `.nvpx` 适配器（仍需要本地 SQL Anywhere 16 运行时）。
- 修改 `frontend/` 后重新构建 React 工作台：`cd frontend && npm install && npm run build`。

### 桌面版（Windows）

1. 从最新的 `Qualix_0.1.3_x64-setup.exe`（NSIS）或 `Qualix_0.1.3_x64_en-US.msi` 发布资产安装，或运行便携版 zip。
2. 启动 **Qualix**。桌面外壳会在一个空闲的回环端口上启动内置引擎，并在 1440×900 的原生窗口中打开 React 工作台。
3. 除非通过 `QUALIX_PROJECT` 或命令行传入项目，否则首次启动会在 `Documents/qualix/study.qlx` 中打开或创建项目。

如需自行构建桌面外壳：

```powershell
pip install pyinstaller
cd desktop
npm install
npm run build      # runs the frozen sidecar build, then Tauri installers
```

## 3. 第一个项目

### 创建空项目

```bash
python -m qualix.cli init study.qlx --title "Field Study" --description "Interviews on estuary livelihoods"
python -m qualix.cli --project study.qlx serve --port 8765
```

打开 **http://127.0.0.1:8765/app/**（React 工作台）或 **http://127.0.0.1:8765/**（经典工作区）。请让服务器保持绑定在 `127.0.0.1` 上，因为浏览器界面没有登录层。

![Qualix 工作台](../../screenshots/coding.png)

> `init` 不会覆盖已存在的文件；请选择新的路径。

### 试用演示项目

```bash
PYTHONPATH=src python scripts/seed_demo.py
PYTHONPATH=src python -m qualix.cli --project demo.qlx serve --port 8765
```

演示项目会创建 **Community Fisheries Study**，其中包含三段访谈（Ken、Wanda、Helen）、代码（`Natural environment → Fishing`、`Development`、`Community`）、三个带属性的案例、两份备忘录、一个静态集合，以及 **Livelihoods framework**（生计框架）。

> **警告：** `seed_demo.py` 在填充数据前会先删除并重新创建**当前目录**中的 `demo.qlx`。切勿在 `demo.qlx` 是你所珍视的项目的文件夹中运行它，并请先停止任何正在使用它的服务器/桌面应用。

### 打开同事的项目

- 浏览器/CLI：将 `--project`（或 `QUALIX_PROJECT`）指向 `.qlx` 文件，然后重启 `serve`。
- 桌面版：**File → Open Project…**（文件 → 打开项目…）（`Ctrl/Cmd+O`）。对话框接受 `.qlx`，在 Windows 上还接受原生 `.nvp` / `.nvp15` 文件。`.nvp` 文件会被转换为同目录下唯一的 `<name>.qlx`；原始文件绝不会被修改。`.nvpx` 会转到受门控的 macOS 适配器，通常返回一条转换/QDPX 消息。
- **File → Open Recent**（文件 → 打开最近项目）最多保留 8 个项目（最新的在前）。
- **File → New Project…**（文件 → 新建项目…）默认使用 `study.qlx`，如果省略扩展名会自动追加 `.qlx`。如果所选路径已存在，则会打开该文件，而不会覆盖它。

## 4. CLI 约定

```text
python -m qualix.cli [--project PATH] [--json] COMMAND ...
```

- `--project` / `-p`（环境变量 `QUALIX_PROJECT`）选择 `.qlx` 文件；默认为 `./project.qlx`。
- `--json` 使输出可供机器读取。全局选项必须放在子命令**之前**：`qualix --project study.qlx --json doctor`。
- 会修改项目的命令在适用时会记入日志以支持撤销/重做；`--json` 错误会返回一个 `error` 字段和一个非零退出码。
- 即使不加 `--json`，`init`、`info`、`check`、`doctor`、`backup`、`restore`、`rescue` 和审计命令也会打印 JSON 结构的数据。

使用 `python -m qualix.cli --help` 和 `python -m qualix.cli <command> --help` 浏览所有命令。完整的命令族见[自动化、CLI、API 与 MCP](automation-cli-api-mcp.md)。

## 5. 健康检查、备份与恢复

### `doctor` - 环境探测

```bash
python -m qualix.cli --project study.qlx doctor
```

报告平台、Python/SQLite 版本、FTS5 可用性、项目是否存在、架构版本、`PRAGMA integrity_check`、外键违规情况以及云同步提示（`sync_provider`）。项目缺失会报告为 `project_exists False`，这不算错误。如果项目存在，`doctor` 会以读写方式打开它，因此较旧的项目可能会被迁移。

### `check` - 完整自检

```bash
python -m qualix.cli --project study.qlx --json check
```

检查架构版本、完整性、外键、缺失的表/列、审计哈希链、AI 一致性、区域一致性、隐私一致性和 v5 一致性；返回 `"ok": true|false`。它以读写方式打开（可能执行迁移），并且当 `ok` 为 false 时**不会**改变退出码；脚本必须自行检查 `ok`。

### `backup` - 一致性在线备份

```bash
python -m qualix.cli --project study.qlx backup study.backup.qlx
```

以只读方式使用 SQLite 的在线备份 API，因此未检查点的 WAL 页也会被包含在内，并且应用打开时也能工作。以原子方式写入，会静默覆盖目标文件，并拒绝将项目文件/锁文件本身作为目标。备份是所有项目数据的未加密副本（包括已获知情同意的参与者数据），请据此妥善保存。

### `restore` - 校验并替换

```bash
python -m qualix.cli --project recovered.qlx restore study.backup.qlx
python -m qualix.cli --project study.qlx restore study.backup.qlx --overwrite
python -m qualix.cli --project study.qlx restore before-withdrawal.qlx --overwrite --allow-privacy-rollback
```

`restore` 会在以原子方式替换目标之前，校验备份的架构、外键、审计链和知情同意撤回墓碑记录。恢复在知情同意**撤回之前**创建的备份会被拒绝，除非传入 `--allow-privacy-rollback`（否则同意记录和清除历史会重新出现）。在覆盖项目进行恢复之前，请先关闭应用。

### `rescue` - 恢复损坏的数据库

```bash
python -m qualix.cli --project broken.qlx rescue recovered.json
```

尽最大努力将仍可读取的表/行导出为 JSON，用于取证恢复或将数据迁移到全新项目。

### 审计链

```bash
python -m qualix.cli --project study.qlx audit-verify
python -m qualix.cli --project study.qlx audit-stats
```

事件日志采用哈希链；`audit-verify` 报告 `{"ok": ..., "events": ..., "errors": [...]}`。知情同意撤回会有意擦除并重新密封链的一部分，因此请将迁移/撤回事件视为预期的链边界。

## 6. 数据存放位置

- **项目**：单个 `.qlx` SQLite 文件（WAL 模式；打开期间会存在 `-wal`/`-shm` 伴随文件）。复制前请使用 `backup` 或先关闭项目。
- **设置**：项目设置、同意记录、AI 同意、自主策略和提示词都存储在**项目数据库内部**。
- **桌面应用数据**：`recent_projects.json`（最近打开列表）位于 Tauri 应用数据目录中。
- **无遥测 / 无云端**：除非你配置了 AI 提供方，否则 Qualix 不会发起任何网络调用。

## 7. 环境变量

| 变量 | 使用方 | 含义 |
|---|---|---|
| `QUALIX_PROJECT` | CLI、桌面版 | 默认项目路径 |
| `QUALIX_PORT` | 桌面版 | 覆盖回环后端端口 |
| `QUALIX_SIDECAR` | 桌面版 | 显式指定冻结的引擎可执行文件 |
| `QUALIX_PYTHON` | 桌面版开发回退 | Python 可执行文件 |
| `QUALIX_SRC` | 桌面版开发回退 | `qualix/src` 的路径 |
| `QUALIX_NVIVO_SQL_INSTANCE` | `.nvp` 加载器 | SQL Server LocalDB 实例名称（默认探测 `MSSQLLocalDB`、`QSRNVIVO20.6`、`QSRNVIVO12`） |
| `QUALIX_ENABLE_NVPX` | `.nvpx` 适配器 | 设为 `1` 以启用实验性的 macOS 适配器 |
| `QUALIX_SQLANY_ENGINE` / `QUALIX_SQLANY_HOME` | `.nvpx` 适配器 | SQL Anywhere 运行时位置 |
| `QUALIX_SQLANY_CONNECT` | `.nvpx` 适配器 | 显式的 SQL Anywhere 连接字符串/凭据 |
| `QUALIX_PREFERENCES_PATH` | 引擎、桌面版 | 覆盖用户级 `preferences.json` 路径（测试或便携配置） |
| `QUALIX_NVP_MAX_MEDIA_BYTES` | `.nvp` 加载器 | 单个内嵌媒体对象字节上限（默认 64 MiB） |
| `QUALIX_NVP_MAX_MEDIA_TOTAL_BYTES` | `.nvp` 加载器 | 单次导入内嵌媒体总字节上限（默认 256 MiB） |

## 8. 界面语言

React 工作台和经典工作区都提供界面语言选择器：React 侧边栏底部的“语言”，以及经典界面标题栏中的下拉框。英文与简体中文（`zh-CN`）离线词库随程序提供，并与 Tauri 桌面菜单标签共享。

选择会保存到浏览器 `localStorage`（`qualix.ui.locale`）和由 `GET/PUT /api/v1/preferences/ui` 管理的用户级 `preferences.json` 文件。保存在浏览器存储之外可确保桌面外壳切换本地引擎端口或项目时仍保留语言选择。Tauri 原生菜单会在下次启动或下一次切换项目时按已保存语言重建。项目内容、编码名称、查询语法、序列化枚举值和审计记录不会被翻译。

所有应用自有界面均已完成英文与简体中文翻译：React 工作台（全部面板与共享对话框）、经典工作区 HTML/JS（功能区、表单、视图、生成的表格、通知与状态栏）以及 Tauri 桌面菜单/对话框标签。项目内容、编码/案例/属性名称、查询语法、序列化枚举值、审计记录与后端诊断消息不翻译。原生媒体提取与本地化界面已包含在 v0.1.3 中。

## 9. 故障排查

| 症状 | 可能原因 / 修复方法 |
|---|---|
| `serve` 因地址已被占用而失败 | 另一个进程占用了该端口；请传入 `--port 8765`（或其他空闲端口）。 |
| 浏览器显示 “Could not open this project”（无法打开此项目） | `--project` 路径缺失/不可读，或另一个写入方持有锁。检查路径并运行 `doctor`。 |
| `No such option: --json` | 将全局选项放在子命令之前：`qualix --project x.qlx --json doctor`。 |
| React 工作台不可用（`/app/` 返回 404） | 预构建包缺失；运行 `cd frontend && npm install && npm run build`。 |
| 桌面版提示找不到引擎/立即退出 | 确认 `resources/qualix-engine.exe` 位于发布二进制文件旁，或设置 `QUALIX_SIDECAR`；开发运行时请安装 Python 依赖并设置 `QUALIX_PYTHON`/`QUALIX_SRC`。 |
| `.nvp` 导入失败 | 需要 Windows + PowerShell + SQL Server LocalDB（通常随 NVivo 一起安装）。用 `sqllocaldb info` 检查可用实例；用 `QUALIX_NVIVO_SQL_INSTANCE` 覆盖。 |
| `.nvpx` 导入提示已禁用/无运行时 | 属于预期情况：macOS 适配器是实验性的，默认关闭。请改用 QDPX/QDC 导出，或参阅[原生格式](formats-and-compatibility.md)。 |
| 打开位于 OneDrive/Dropbox 上的项目时出现警告 | `check`/`doctor` 报告 `sync_provider`，仅作为提示。编辑时请将项目移出实时同步文件夹，以避免冲突。 |
| 忘记编码某些内容/编辑错误 | 使用工具栏的 **Undo（撤销）** / `qualix undo`，或 **Redo（重做）**。撤回时的清除操作有意设计为不可撤销。 |

[English](../../manual/README.md) | **中文**

# Qualix 用户手册

> 英文版本为规范文档，位于 [`docs/manual/`](../../manual/README.md)；本目录为简体中文镜像。

Qualix 是一个开源、本地优先的质性数据分析工作台。本手册涵盖安装、各个工作区、隐私与 AI 控制、CLI/API 以及文件格式兼容性。

> **文档平台：** 本手册以纯 Markdown 编写，位于 `docs/manual/` 下，因此 GitHub 可以原生渲染（并且随代码一起进行版本管理）。仓库根目录提供了开箱即用的 `mkdocs.yml`，如果你之后想要一个专门的文档站点，可以在 GitHub Pages 上使用 **MkDocs Material** 将相同的页面发布为可搜索的站点：`pip install mkdocs-material && mkdocs serve`。

## 章节

| 章节 | 内容 |
|---|---|
| [快速开始](getting-started.md) | 环境要求、安装、首个项目、桌面外壳、健康检查、备份/恢复、环境变量、故障排查 |
| [工作台导览](workbench-tour.md) | 侧边栏标签页、资料、编码、代码本、框架、比较、报告、探索、经典工作区 |
| [资料来源、导入与导出](sources-import-export.md) | 添加资料、问卷导入、QDPX/QDC、原生 `.nvp`、报告包、分享包 |
| [编码与代码本](coding-codebook.md) | 编码工作区、键盘/光标模式、就地编码、代码本树/表格、合并/拆分/移动、QDC 导入/导出 |
| [案例、分类与比较](cases-classifications.md) | 案例、类型化属性、工作表、问卷计划、矩阵、交叉表、信度、框架矩阵 |
| [分析、检索、报告与导出](analysis-queries-reports.md) | 文本检索模式、QQL 语法、编码查询、已保存查询、可视化、报告、导出包 |
| [隐私、知情同意、AI 与审计](privacy-ai.md) | 知情同意登记、撤回、PII 扫描、化名、AI 预览/依据、自主策略、提示词/对话、AI 使用声明、审计 |
| [自动化：CLI、HTTP API、MCP](automation-cli-api-mcp.md) | 命令族、HTTP API 约定、OpenAPI、MCP 工具与令牌 |
| [项目格式与原生兼容性](formats-and-compatibility.md) | `.qlx` 架构、QDPX/QDC、`.nvp`/`.nvp15`/`.nvpx` 内部结构与保真度、旧版 JSON |
| [常见问题与故障排查](faq.md) | 常见问题、恢复、限制 |

## 快速链接

- [README](../../../README.zh-CN.md) · [路线图](../../../ROADMAP.md) · [原生格式说明](../NVIVO-COMPATIBILITY.md)
- [贡献指南](../../../CONTRIBUTING.md) · [安全策略](../../../SECURITY.md) · [更新日志](../../../CHANGELOG.md)

## 本手册的约定

- 命令使用 `python -m qualix.cli`；执行 `pip install -e .` 后，等价的 `qualix` 控制台脚本也可用。在使用代码检出时，请设置 `PYTHONPATH=src`。
- 全局选项（`--project`、`--json`）放在子命令**之前**。
- `CASE_REF`、`CODE_REF` 和 `SOURCE_REF` 接受 id、路径或唯一名称。
- 截图来自随附的演示项目（`scripts/seed_demo.py`）。
- 任何标注为**实验性（experimental）**、**受门控（gated）** 或**尚未验证（not yet validated）** 的内容都会在[路线图](../../../ROADMAP.md)中跟踪；未经测试，请勿依赖它开展正式研究。

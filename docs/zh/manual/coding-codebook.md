[English](../../manual/coding-codebook.md) | **中文**

# 编码与代码本

## 代码本工作区（Codes 选项卡）

![代码本](../../screenshots/codebook.png)

- **+ New code（新建代码）**（或空状态下的 **New code（新建代码）**）：名称、父级（默认为选中的节点或 Top level（顶层））、描述/编码规则、昵称、角色（**Theme（主题）** 或 **Category（分类）**）、聚合标志、颜色。
- **+ New folder（新建文件夹）**：只有一个字段（文件夹名称）。它会继承当前选中的节点作为父级，因此请先选中文件夹或 Top level（顶层）；文件夹不能放在代码之下。
- **Tree view（树视图）**：展开/折叠、颜色圆点、昵称标签、分类标签、聚合代码的 `Σ`、描述的 `✎`、`★` 收藏、快捷键槽位，以及 `own` / `Σ incl. subcodes` 计数。树视图和表格视图针对大型代码本（超过 300 个节点 / 200 行）进行了虚拟化。
- **Table view（表格视图）**：扁平代码列表，列为 Code/path、Role、Refs (own)、Refs incl. subcodes、Sources、Coded chars、Colour、Nickname、Aggregate、Memo 和 Modified；表头可排序，并提供选择复选框。
- **Filter（筛选）** 会搜索名称、完整路径、昵称和描述，同时保留其祖先节点；可按 Path、Name 或 Usage 排序。
- **Properties drawer（属性抽屉）**（点击节点）：名称、昵称（≤ 64 字符）、描述（≤ 20,000 字符）、颜色（16 个色板或十六进制）、角色、聚合子代码、父级、覆盖率条、带 **Open source（打开资料）** 的分页引用列表，以及 **Copy path / Split… / Delete…（复制路径 / 拆分… / 删除…）**。未保存的草稿在切换选项卡后仍会保留，丢弃前会提示确认。
- **Rename（重命名）**：`F2` 内联重命名（Enter 确认，Escape 取消），或在抽屉中编辑。
- **Move（移动）**：使用行上的 **Move（移动）** 或 `Ctrl/⌘+M`；选择目标位置和位次（兄弟节点之前/之后）。拖放也可移动代码/文件夹，但仅限有效目标。
- **Delete code（删除代码）**：打开预览（子代码、引用、矩阵、框架、已保存查询、集合、链接、批注）。可选择删除子树，或保留子代码并将自身引用移动到某个目标。确认操作可撤销；如果被删除的代码被自主策略引用，还会提供更新该策略的选项（该更新不会被撤销）。
- **Merge codes（合并代码）**：多选 ≥ 1 个可编码的代码 → **Merge…（合并…）** → 选择目标 → **Preview merge（预览合并）**（按来源代码显示就绪/受阻）→ **Merge（合并）**。引用会移动到目标（重复项合并），子节点提升到来源的父节点，依赖项被重写，一次撤销即可还原。如果自主策略引用了某个来源代码，或双方针对同一段落都持有已确认的 AI 建议，则合并会被阻止。
- **Split code（拆分代码）**：共三步。第 1 步选择模式（原代码成为带子代码的分类，或成为独立代码）、2-20 个新代码的名称/颜色、未分配引用的默认目标，以及可选的父级/描述复制。第 2 步分配引用（手动引用可以分配到多个目标；AI 关联的引用只能分配到一个）。第 3 步复核并确认。已保存的查询/矩阵会被重写，以使现有分析保持匹配；一次撤销即可还原拆分。
- **Export / Import（导出 / 导入）** 代码本：CSV、JSON（无损）、QDC、Excel、Word。导入会在应用前显示预览计划（创建/复用/重命名/跳过/错误），如果代码本或隐私状态发生变化会重新校验。
- 按 **?** 查看键盘快捷键：方向键、Home/End、Enter、F2、Delete、Space、`Ctrl/⌘+M`、使用 `Ctrl/⌘+click` 和 `Shift+click` 多选、Escape 清除选择。

```bash
python -m qualix.cli --project study.qlx --json add-code "Trust" --colour "#336699" \
  --nickname "TR" --role theme
python -m qualix.cli --project study.qlx --json codes
python -m qualix.cli --project study.qlx --json codebook export --format qdc --out codebook.qdc
python -m qualix.cli --project study.qlx codebook import codebook.qdc --dry-run
```

`codebook`/`coding`/`saved-query` 命令族提供相同的操作（`codebook merge`、`split`、`move`、`delete`、`coding code`、`coding in-vivo`、收藏/快捷键、引用调整大小/重新编码/移除）。每个子命令请使用 `--help` 查看确切的标志。

## 编码工作区

![编码视图](../../screenshots/coding.png)

布局：资料列表（左）、阅读器 + 编码栏（中）、**References（引用）** 检查器（右）。

1. **Select a source（选择资料）**（可筛选）。
2. 用鼠标/触摸拖动 **高亮** 文本，或在文档中按 `Enter` 进入 **键盘光标模式**：
   - `←/→` 按码点移动，`Shift+←/→` 扩展选区，`Ctrl/⌘/Alt+←/→` 按词移动，`↑/↓` 按可视行移动，`Home/End` 到行边界，`Ctrl/⌘+Home/End` 到文档边界，`PageUp/PageDown` 跳转到段落边界，`Ctrl/⌘+Enter` 提交，`Enter` 重新播报说明，`Escape` 退出并清除。
3. 在代码面板中 **勾选代码（Check codes）**（可筛选；排除分类；`★` 切换收藏；快捷键槽位 1-9）。计数器会显示已勾选的数量。
4. **Code selection（编码所选内容）** 应用已勾选的代码（或在 Coding（编码）选项卡任意位置按 `Ctrl/⌘+Enter`，或按 `Alt+1…9` 使用收藏槽位）。**Code whole source（编码整份资料）** 会将每个已勾选的代码应用到全文。
5. **Favourites / recents（收藏 / 最近使用）** 显示为一键式标签；没有收藏时，最多显示 8 个最近使用项。
6. **In-vivo coding（就地编码）**：输入名称，或使用 **Use selection（使用所选内容）** 填充名称（前 120 个字符，空白折叠），选择父级，然后点击 **Create & code selection（创建并编码所选内容）**。若已存在同名主题则复用；同名分类会报错。新代码会记录 in-vivo 来源信息。
7. **阅读器** 高亮使用存储的代码颜色；工具提示会列出覆盖该处的代码。生成的问卷回答资料上的单元格区域引用会投影到其文档偏移上，并与纯文本引用一起高亮。
8. **References（引用）检查器**：每个引用都会显示代码、偏移量和引文。手动引用可以 **Uncode（取消编码）**、**Resize（调整大小）**（以 Unicode 码点指定起点/长度）或 **Recode（重新编码）**。AI 关联的引用在此处为只读；请使用 AI 面板对其提出异议或拒绝。

**Sources（资料）** 选项卡还提供更简单的快速编码流程（单个代码或新代码输入框、覆盖率指示条、批注编辑器、编码者筛选器，包括隐藏的 AI 引用）。其高亮使用哈希调色板，而不是存储的代码颜色。

## 编码概念与规则

- 跨度以 **Unicode 码点** 为单位；UI、CLI 和 API 之间的偏移量一致。
- 引用会携带编码者（`Default User` 或某个 AI 编码者身份）、可选的区域/数据集坐标，以及由 AI 生成时的 AI 来源信息。
- 分类用于组织子代码，本身不可编码。`aggregate` 使主题在汇总中包含后代引用。
- 覆盖率基于合并后的跨度计算；编码查询按资料（以及按区域/行坐标组）对跨度求交集/并集。
- 编码操作会记入日志；`undo`/`redo` 可反转/重新应用这些操作（包括将多代码编码作为单个步骤）。
- AI 引用会带有 `AI` 徽标，并可通过 `ai-coder visibility --hide` 从编码列表中隐藏。

```bash
python -m qualix.cli --project study.qlx --json coding code --source Ken.txt \
  --code "Natural environment/Fishing" --start 0 --length 14
python -m qualix.cli --project study.qlx --json coding in-vivo --source Ken.txt \
  --start 0 --length 14 --name "Fishing life"
python -m qualix.cli --project study.qlx --json coding-query \
  '{"op":"AND","children":[{"code_id":"<uuid-1>"},{"code_id":"<uuid-2>"}]}'
```

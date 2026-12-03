# 拼图排版文件（`.cvlayout`）

更新：2026-12-03。面向使用者和二次开发者的公开格式说明。实现见
`cvanalysis/services/collage_layout_service.py`，界面入口为「工具 → 多项目拼图…」。

## 1. 定位

一个 `.cvlayout` 文件**只记录一次拼图的配方**：引用了哪些 `.cvproj` 项目、每个面板用了哪个标签页、面板顺序（含空白占位）、编号设置和版面参数。

- 文件是普通 JSON（UTF-8，2 空格缩进），可直接阅读、比较和手工修改；
- **不包含**任何测量数据、分析结果或样式副本，只存引用和元数据；
- **永远不会写入 `.cvproj`**，也不会修改被引用的项目文件；
- 不写入应用配置。最近使用的排版列表保存在 `config.json` 的 `app.recent_collage_layouts`（最多 10 条）。

## 2. 顶层结构

```json
{
  "format": "cvanalysis-collage",
  "version": 1,
  "saved_at": "2026-11-30T21:40:00+08:00",
  "layout": { "...": "见第 3 节" },
  "baseline_panel_index": 0,
  "export": {"dpi": 600, "format": "png"},
  "panels": [ "... 见第 4 节" ]
}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `format` | string | 固定为 `cvanalysis-collage`。不匹配时拒绝打开 |
| `version` | int | 当前为 `1`。高于程序支持版本时拒绝打开并提示升级 |
| `saved_at` | string | 保存时间（ISO 8601，含时区），仅用于溯源 |
| `layout` | object | 版面参数，见第 3 节 |
| `baseline_panel_index` | int 或 null | 基准面板在 `panels` 中的下标；缺失时回退到第一个可用面板 |
| `export` | object | 可选；导出对话框的默认 `dpi` / `format` |
| `panels` | array | 面板列表，最多 64 项，顺序即拼图顺序 |

## 3. `layout` 字段

| 字段 | 类型 | 取值 | 默认 |
|---|---|---|---|
| `page_width_mm` | number | 50–400 | 160 |
| `width_fraction` | number | 0.02–1.0（总宽占页面比例） | 1.0 |
| `panel_gap_mm` | number | 0–10（坐标框之间的额外间距） | 0.8 |
| `sync_typography` | bool | 统一字体与线宽为基准图设计 | true |
| `force_aspect` | bool | 是否强制所有面板使用同一坐标区宽高比 | false |
| `aspect_ratio` | number 或 null | 坐标轴**框线区域**宽÷高，0.1–10 | null |
| `columns` | int | 1–6 | 2 |
| `flow` | string | `row`（先行后列）或 `column`（先列后行） | `row` |
| `number_style` | string | `1` `1.` `(1)` `a` `a.` `(a)` `A` `A.` `(A)` | `1` |
| `typography_scale` | number | 0.5–2.0，字号/线宽的**整体倍率**（与页面宽度无关） | 1.0 |

任一字段无效时回退默认值并在打开时给出警告，文件仍可打开。

**字号语义**：`page_width_mm × width_fraction` 是导出的最终版面宽度，文字和线宽按各项目论文布局的**目标印刷字号**（body 阶梯）绘制，不随页面宽度、总宽占比或列数缩小——把总宽调小只会让图形占版面更少、文字相对更大更清楚。整体放大/缩小请用 `typography_scale`。

## 4. `panels` 条目

空白占位：

```json
{"blank": true, "label": {"visible": false, "text": "", "anchor": "top-left", "dx_pt": 4.0, "dy_pt": 4.0, "size_pt": null}}
```

真实面板：

```json
{
  "blank": false,
  "label": {"visible": true, "text": "(a)", "anchor": "top-left", "dx_pt": 6.0, "dy_pt": 6.0, "size_pt": null},
  "project": {
    "path": "..\\data\\CP.cvproj",
    "absolute_path": "C:\\Users\\...\\CP.cvproj",
    "file_name": "CP.cvproj",
    "size_bytes": 849836,
    "modified": "2026-11-13T00:34:05+08:00",
    "sha256": "9f2c..."
  },
  "plot": {
    "index": 1,
    "kind": "cp_capacity",
    "tab_name": "GCD 容量-循环",
    "label": "GCD 容量-循环",
    "run_count": 2,
    "axes_aspect_ratio": 1.0757,
    "has_right_axis": false
  }
}
```

- `label.anchor` 取值：`top-left` `top-center` `top-right` `center-left` `center` `center-right` `bottom-left` `bottom-center` `bottom-right`。
- `label.dx_pt` / `dy_pt` 是**印刷点**偏移（正 = 向右/向下、进入框内），与画布尺寸无关。若编号被偏移到超出页面，拼图会自动在对应方向扩展画布以容纳编号（保留正常页面边距）；扩展只由当前编号位置计算，**不写入排版文件**，编号移回页面内后画布恢复原尺寸，字号/线宽/坐标框尺寸不受影响。
- `label.size_pt` 是编号的显式绝对字号（4–48 pt）；`null` 表示跟随面板注释字号（含 `typography_scale`）。
- `project.path` 是**相对排版文件**的路径，优先使用；`absolute_path` 是回退。两者都没有时按条目损坏处理。
- `project.size_bytes` / `modified` / `sha256` 用于判断项目自排版后是否被修改；`sha256` 缺失时只比较大小。
- `plot.index` 只是首选匹配键，真正的身份是 `kind + tab_name`（再退到 `label`）；项目内标签页顺序变化仍可恢复。
- `plot.run_count`、`axes_aspect_ratio`、`has_right_axis` 是提示性元数据，恢复时不强校验。

## 5. 打开排版时的行为

1. 解析文件；格式/版本不合法直接拒绝并说明原因；
2. 逐项检查引用文件：不存在 → 「项目文件缺失」；内容与记录不同（大小或 sha256）→ 「已修改，仍按当前内容绘制」；
3. 加载项目（每个项目独立失败），再按 `kind + tab_name` 定位标签页；
4. **缺失不丢面板**：文件缺失、项目加载失败、标签页不存在时，该面板在原位置渲染为醒目的红框提示，面板文字以固定前缀区分原因：
   - `项目文件缺失`（文件不存在）
   - `项目未加载`（文件存在但被排除在本次加载之外）
   - `项目加载失败`（文件存在但解析失败）
   - `标签页缺失`（项目正常，但没有匹配到记录的标签页）
   - `排版条目损坏`（条目缺少项目路径）

   其余面板照常绘制，排版顺序、空白占位、编号和基准保持不变；
5. 重新保存排版时，缺失面板的原始引用会写回文件，因此在重新定位项目后可直接复用同一排版。
6. **图例与编号的自动更正**：打开排版后，编辑器先按保存的设置绘制一次并检查是否放得下。拼图会用与单图最终排版相同的紧凑图例几何重绘图例；若某个图例仍超出坐标框，或面板编号会压住图例/轴内文字，编辑器会弹窗提示一次，可选：
   - 「自动更正」：减少图例列数，或把图例移到坐标框上方、把编号移到框外，并为它们预留版面空间（页面可能因此变高，但坐标框仍等大对齐）；
   - 「保持原设置」：强行按文件中保存的锚点/偏移绘制，重叠部分保留，仅在警告里说明。

   选择只在本次会话有效，**不会写回排版文件**；文件里的 `label.anchor`、`dx_pt`、`dy_pt` 和项目设置保持不变。该检测不判断图例是否压住数据曲线。

## 6. 兼容与限制

- 未知字段被忽略；字段类型错误按默认值处理并记警告，不会因单个坏字段拒绝整个文件。
- `typography_scale` 与 `label.size_pt` 是 `version` 仍为 1 时新增的**可选**字段：缺失时分别按 100% 和“跟随注释字号”处理，旧排版可直接打开；从编辑器重新保存会补上这两个字段。
- 比当前程序更新的 `version` 会被拒绝，避免新版字段被静默丢弃。
- 项目重名（同名 `.cvproj`）仍被禁止，与新建拼图时的规则一致。
- 目标盘符不同、无法写成相对路径时只保存绝对路径；移动文件夹后需用入口对话框的「重新定位…」。

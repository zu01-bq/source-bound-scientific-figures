# 绘图规范、映射与校验方法

## 1. 数据流

```text
实际材料 → 来源台账 → figure-spec.json → Matplotlib 渲染（带 gid 的 SVG）
        → 解析 SVG 反算数值 → edit.json（可选，XML 保源编辑）
        → 由最终 SVG 重渲染 PDF/PNG → mapping/validation/result → 新进程独立复核
```

规范是唯一的数据入口。渲染器不猜列名、不做隐式单位换算、不自动补值；所有科学语义由 Agent 在来源台账中确认后写入规范。

## 2. 顶层字段

| 字段 | 必需 | 含义 |
|---|---|---|
| `schema_version` | 建议 | 固定为 `sbfc-spec/v1` |
| `case_id` | 有 case 时可省略 | 与 `case.json` 一致；case 中的值优先 |
| `figure` | 是 | 画布、字体、网格 |
| `panels` | 是 | 一个或多个面板 |
| `exports` | 否 | `formats`、`dpi`、`colorspace`（仅实现 sRGB/RGB） |
| `source_files` | 建议 | 文件相对 `--materials` 的路径、类型、版本；运行时补 SHA-256 与字节数 |
| `result_fields` | 有契约时是 | 按原始 `output_contract` 字段名提供结果值 |

`figure`：`width_in`、`height_in`、`dpi`、`grid:[rows,cols]`、`font_family:[...]`、`font_size:{title,axis_label,tick,legend}`。画布不使用 `bbox_inches='tight'`，以保证 SVG 坐标可复算；留白通过 `grid` 与面板参数控制。

## 3. 面板

共同字段：`panel_id`、`type`、`title`、`panel_label`、`grid:{row,col}`、`axes`、`legend`、`annotations`。

`axes`：`xlabel`、`ylabel`、`xlim`、`ylim`、`xscale`、`yscale`（`linear` 或 `log`）。对数轴要求坐标限和对应数据均为正的有限数；非正数据不得通过对数变换“修正”。柱状图可用 `baseline` 声明非零基线，支持正值和负值柱；对数纵轴上的柱状图必须显式使用正基线。

| `type` | 数据字段 | 说明与审计内容 |
|---|---|---|
| `grouped_bar` / `bar` | `categories`、`series[].points[]`（`category`、`value`、`error`），可选 `baseline` | 每根柱独立 `gid`；按柱值相对基线的方向反算数据端点与基线，支持负值柱；误差线端点单独复核；零高度柱是合法退化矩形 |
| `line` | `series[].points[]`（`x`、`value`） | 一条系列一个路径，映射项含 `locator.index` 指向顶点；逐点反算 x/y |
| `scatter` | 同 `line` | 每个标记是 `<use>` 实例，读取其实际 x/y；索引与源点一一对应 |
| `boxplot` | `groups[]`（`label`、`values[]`） | 仅绘制原始值的五数概括；反算箱体 Q1/Q3；显著性不由脚本计算 |
| `heatmap` | `rows`、`columns`、`cells[]`、`cmap`、`vmin/vmax` | 单元格为独立矢量矩形，逐格反算位置并比对填充色 RGB 与归一化色映射；色条为矢量色带 |

热图色条刻度目前只绘制、不纳入位置审计，映射中记为 `colorbar.tick_audit = not_checked`。多面板通过 `figure.grid` 与 `panel.grid` 定位；色条占用独立网格单元，因此面板在 SVG 中的 `axes_N` 序号按真实创建顺序记录，不能按面板序号猜测。

## 4. 数据点与来源

```json
{
  "element_id": "bar.a.WT.6h",
  "category": "6",
  "value": 1.2,
  "error": 0.11,
  "error_kind": "sem",
  "entity": "WT",
  "unit": "a.u.",
  "sample_size": 3,
  "source": {"file": "example_data.csv", "row": 3, "column": "WT_mean", "cell": "B3", "raw": "1.20", "error_column": "WT_sem"}
}
```

- `element_id` 必须全局唯一且稳定，是双向映射的键；脚本将其清洗为 `el.<element_id>` 形式的 SVG `gid`。
- `source.file` 或 `source.locator` 至少一项；推荐同时给 `row/column/cell/raw`。来自 PDF 时用 `page`、`figure`、`table`、`locator`（页内原文片段）替代行列。
- `value` 必须是有限数。空值、缺失、无穷、文本数值都不会被静默转换。
- `error` 非负，`error_kind` 声明 sd/sem/ci95 等含义；未声明会产生警告，因为误差线含义无法由图形推断。
- `sample_size` 与显著性标注只转写材料中已有的信息，不由脚本推算。

系列级 `source` 用于说明整列来源；图例标签通过 `legend::<panel>::<series>` 映射到最终 SVG 文本，可发现“图例与系列错配”或被后续编辑改坏的标签。

## 5. 保源编辑 `edit.json`

```json
[
  {"gid": "value.cell.e.6", "set_text": "1.00"},
  {"gid": "series.c.scat", "set_style": {"stroke": "#d95f02", "fill": "#d95f02"}},
  {"gid": "ann.a.n", "set_attributes": {"font-size": "9"}}
]
```

按 `gid` 在 XML 树上修改；未命中的节点、`<defs>`、样式、裁剪路径和未知属性原样保留。每项编辑在 `change_records.json` 中记录目标、前后文本/样式/属性和 `applied` 或 `target_not_found` 状态。编辑后重新审计最终 SVG，并由最终 SVG 重渲染导出件，因此不存在“源已改、预览未改”的一致性缺口。编辑造成的语义错误（例如改掉图例名）会被对应检查判为失败。

## 6. 映射与双向回查

`mapping.json` 包含：规范哈希、坐标单位说明、每个面板的实际坐标范围/比例/类别表/渲染器轴框、每个图元的 `gid`、定位器、源值、源位置、实体、单位、样本量与不确定性。

- 图元 → 源：`elements[].source` 给出文件、行/列/单元格或 PDF 定位。
- 源 → 图元：以 `source.file + row + column` 检索即可得到 `element_id`、`gid` 与 `locator`，再在 SVG 中按 `gid` 找到真实节点。
- 线和散点的多点共用一个系列 `gid`，由 `locator.index` 区分顶点；误差线用 `error_locator` 指向独立的误差路径组。

## 7. 校验的实际含义

| 检查 | 方法 | 不能证明什么 |
|---|---|---|
| `axes_bbox_consistency` | SVG 解析的轴框 vs 渲染器轴框，容差 0.75 pt | 轴范围本身选得是否合理 |
| `geometry_matches_source` | 由轴框和实际坐标限建立正/逆变换，反算图元数值 | 源数据本身的科学真实性 |
| `error_bars_match_source` | 误差路径端点反算半宽 | 误差类型选择是否恰当 |
| `tick_labels_match_position` | 刻度标记位置对应的数值/类别 vs 刻度文字；对数刻度从保留的 mathtext 注释解析 `10^n` | 单位写法是否符合期刊习惯 |
| `axis_unit_scale_consistency` | 多个刻度的“标签值/位置值”比是否恒为非 1 | 有意的轴单位换算是否被正确记录 |
| `legend_series_labels_match` / `annotations_match_source` | 最终 SVG 文本与声明文本比对 | 文本表述的科学准确性 |
| `font_glyph_coverage` | 对实际解析到的字体文件逐字符查字模 | 所有查看器的字体替换行为 |
| `no_embedded_raster`、`text_remains_editable` | 检查 `<image>` 与 `<text>` | PDF 阅读器中的进一步编辑体验 |
| `marks_within_axes`、`labels_inside_canvas` | 坐标越界检测 | 轻微文字重叠；仍需看渲染图 |

数值容差来自坐标精度而非放宽判定：柱值相对误差阈值约 $10^{-5}$，线/散点按坐标轴跨度的 $10^{-5}$，误差线半宽按相对 $10^{-4}$。空检查不会被记为通过：没有恢复到任何数值几何时，几何检查为 `not_checked` 或 `fail`，最终状态降为 `partial`。

科学判断、统计方法适用性和图面审美不在脚本判定范围内，`validation.json` 明确写 `scientific_judgement = not_evaluated_by_script`、`human_confirmation = not_performed`。

## 8. 性能与确定性

逐图元写组和逐点审计的开销与元素数近似线性。热图单元格超过约 2000 个、散点超过约 20000 个时，SVG 体积和 CairoSVG 重渲染时间会明显上升；应先确认是否真的需要逐点矢量，而不是无条件栅格化。若任务允许聚合，聚合规则必须写进规范并保留来源，不能由脚本擅自抽稀。

元素 ID 由 `element_id` 决定，与运行次数无关；坐标轴范围由规范与实际数据决定；时间戳只出现在变更记录中。输入或规范哈希变化时不得复用旧产物。

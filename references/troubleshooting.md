# 异常处理与适用限制

原则：能定位的错误写清字段与图元，能保留的产物先保留；不确定就降级为 `partial`，不要用默认值掩盖问题。

| 情况 | 检测位置 | 处理 | 状态影响 |
|---|---|---|---|
| 输入文件不存在 | `source_manifest` | 记 `located=false`，给实际查找路径；不得改写成他人文件 | 缺主数据时 `failed`，否则 `partial` |
| `case.json`/`output_contract` 缺失 | `load_case` | 记 `missing_contract`，保留规范中的 `case_id`，说明契约覆盖无法核验 | 不阻断渲染，但不得声称契约齐全 |
| 必需契约值未提供 | `validate_spec`/`finalize` | 字段保留为 `null`，列出字段名 | `partial` |
| 缺列、缺行、单元格无法定位 | 来源台账（Agent） | 不绘制该元素；在 `uncertainty` 列出受影响元素与原因 | `partial`；全部缺失则 `failed` |
| 空值、`NaN`、`Inf`、文本数值 | `validate_spec` → `non_finite_value` | 拒绝渲染，给出 `panel/series/element_id` | `failed`（退出码 2） |
| `element_id` 重复或缺失 | `validate_spec` | 报首次与再次出现的上下文 | `failed` |
| 数据点无来源 | `validate_spec` → `missing_source` | 要求补 `source.file` 或 `source.locator` | `failed` |
| 误差含义未声明 | `validate_spec` 警告 | 可绘制但记录 `error_kind_missing`；不得把 SD 当 SEM 解释 | 警告，需在结果中保留 |
| 负误差、非正对数轴限/数据、对数柱的非正基线 | `validate_spec` | 拒绝；不得取绝对值或平移数据掩盖；对数柱必须显式给出正基线 | `failed` |
| 单位/量级不一致 | 来源台账 + `axis_unit_scale_consistency` | 统一单位必须在规范和来源中显式记录；若刻度标签与位置呈恒定非 1 比例，判失败并给出比例 | `partial`，返修规范 |
| 科学实体名称歧义 | 来源台账（Agent） | 保留原始命名；不得按领域标签改名或补齐基因/蛋白全称 | `partial` 并说明待确认项 |
| 字体未安装 | `resolve_font_families` | 从回退列表移除并记 `font_unavailable`，列出实际使用字体 | 可完成，但结果保留该不确定性 |
| 中文/特殊字符缺字模 | `font_glyph_coverage` | 列出未覆盖字符的码位与出现次数；换用实际覆盖的字体后重渲染 | `partial`，不能宣称中文正常 |
| 长标签、面板标签出界 | `labels_inside_canvas` + 查看 PNG | 调整画布、网格、字号或换行后重渲染；不靠裁切隐藏 | `partial` 直至修正 |
| 标注重叠、轻微遮挡 | 脚本只查锚点越界 | 必须查看真实 PNG/PDF；脚本不声称完成重叠检测 | 记为未检查项，人工/视觉判断 |
| 图例与系列错配 | `legend_series_labels_match` | 定位到 `legend::<panel>::<series>`，修正标签或系列映射 | `partial` |
| 编辑目标不存在 | `apply_edits` | 该操作记 `target_not_found`，其余节点不动；检查是否用了清洗前的 ID | 若影响必需修改则 `partial` |
| 编辑改变科学语义 | 编辑后重审计 | 例如图例文字被改会判失败；保留编辑前后值便于回滚 | `partial` |
| 无 CairoSVG 且未编辑 | `export` | 使用初次渲染同一图对象保存的 PDF/PNG，并说明非同源于 SVG 再解析 | 可完成，记录 `missing_dependency` |
| 无 CairoSVG 且已编辑 | `export` | 导出标记 `stale`，不刷新、不冒充最终预览；交付可编辑 SVG 与映射 | `partial` + `runtime_export_failure` |
| PDF/PNG 生成失败 | `export` | 记录格式与异常；其他产物保留 | `partial` |
| PNG 尺寸与请求不符 | `export_checks` | 比较实际像素与 `width_in×dpi`、`height_in×dpi`（容差 2 px） | `partial` |
| 请求 CMYK、专色或透明背景的特殊要求 | `validate_spec`/`exports` | 仅实现 sRGB/RGB；声明 `unsupported_capability`，不改扩展名冒充 | `partial` |
| 需要 PPTX/Office 母版 | `capabilities` | 仅当 `python-pptx` 真实存在且任务明确要求时另行实现，并附真实 PDF/PNG；否则声明不支持 | `partial` |
| PDF 论文取数 | 来源台账（Agent） | 用环境的 PDF 文本/渲染工具定位页、图、表与相邻正文；无预抽取答案层时不臆造数值 | 无法定位则 `partial` |
| 超大数据量 | 规范审查 | 单元格/点过多会先评估是否确需逐点矢量；聚合规则必须显式记录，不擅自抽稀 | 必要时 `partial` 说明性能边界 |
| 900 秒/64 请求预算不足 | Agent 流程控制 | 先 `validate-spec`，保存 SVG 与映射后再做定向返修；每阶段写 `result.json` | 保留最近可用状态 |

## 明确不做的事

- 不选择统计方法、不重新计算显著性，不替用户判断误差类型是否恰当。
- 不用图像相似度或“能导出”替代源数据一致性；也不把脚本通过当作科学正确。
- 不生成正式案例答案、白板、测试成绩或虚构运行日志。
- 不在运行时静默联网安装依赖，不把 Token、个人路径或本机字体路径写进 Skill 资源；运行产物中的实际字体路径只作为该次运行证据。

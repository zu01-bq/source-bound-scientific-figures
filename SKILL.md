---
name: source-bound-scientific-figures
description: 有源数据或源图约束的科研图表生成、样式调整与保源编辑。用于依据 CSV/TSV/XLSX/JSON/实验记录或论文图表生成柱状图、折线图、散点图、箱线图、热图及多面板组合图，并交付可编辑 SVG、PDF/PNG 预览、图元—源数据双向映射和导出核查；也用于在不栅格化、不转曲的前提下修改本流程生成且保留映射的 Matplotlib SVG 标注、字体、配色与布局。不用于统计方法选择、显著性重新计算、实验方案设计、无来源数据的艺术插画，或把论文自动排成学术 PPT。
---

# Source-bound scientific figures

把每一张图当作一次可复核的数据转换：源材料 → 显式绘图规范 → 可编辑矢量源 → 导出件 → 独立回查。图面美观不替代数值、单位、实体名称和图例系列的正确性。

## 适用边界

触发：用户给出真实科研材料并要求出图、改图、统一期刊样式、校验标注、保留可编辑源文件或建立数据溯源。

不触发：只要求统计分析或显著性检验；只要求实验设计；没有来源且允许自由发挥的示意图；论文转演示文稿。

本题具体工作单为 `source_value_chart`。优先把柱状图、折线图、散点图、箱线图、热图和多面板图做准；不要声称支持未实现的机制图、化学结构式或 Office 母版。

## 运行契约

评测侧输入为 `/input/case.json`、`/input/task.md` 及其实际材料；工作目录为 `/app/work`，最终交付写入 `/app/output`。本地复用时用 `--case`、`--materials`、`--workdir`、`--outdir` 显式替换这些路径。

先读实际文件，不看标签猜内容。PDF 没有预抽取答案层：用环境提供的 PDF 文本/渲染工具定位页码、图号、表号和相邻正文，再决定取数。资源与预装工具以 `environment/resources.yaml` 为准；该文件不存在时记录缺失，不虚构环境能力。

预算是 64 次模型请求、900 秒、单次响应 16384 tokens。把探索限制在一次材料清点、一次规范编写和少量定向返修；映射、校验、日志全部由脚本本地生成，不让模型手写大段 SVG 或映射 JSON。每个阶段结束立即保存可用的部分结果。

## 执行步骤

1. **清点材料与契约。** 列出输入文件、大小、格式与 SHA-256；读取 `case_id` 和原始 `output_contract` 的全部字段。记录数据来源版本、表/页/图定位及缺失项。保留原始 `output_contract` 的字段名、层级和类型，不自创一套结果结构替代它。
2. **建立来源台账。** 对每个拟使用数值记录文件、sheet/页码、行/列或单元格、原始字符串、单位、实体名称、误差含义、样本量及提取置信度。缺列、空值、非有限值、单位冲突、实体歧义分别登记；不得把缺失填成 0，不得按领域标签补数。
3. **编写绘图规范。** 复制 `assets/spec.example.json` 的结构到 `/app/work/figure-spec.json`，只写入来源台账支持的字段。每个数据点给出稳定 `element_id` 与 `source`；分类轴、系列、图例标签和显著性标注保持原始科学命名。样式集中在 `figure` 与各 `panel`，不隐含单位换算。需要变换时在 `axes.*scale`、`xlim/ylim` 和 `transform` 中显式声明。
4. **先做廉价校验。** 运行 `scripts/figure_pipeline.py --stage validate-spec`。只有契约字段、数据点来源、有限数值、唯一 ID 和导出要求通过后才渲染。校验失败时修复规范，不绕过检查。
5. **渲染可编辑源。** 运行 `--stage render`。脚本用 Matplotlib 生成带有逐图元 `gid` 的 SVG，文字保持 `<text>` 而非转曲路径；热图用独立矢量单元格而非嵌入位图。保留每个坐标轴实际范围和 SVG 轴框，供后续反算。
6. **回查最终 SVG。** `--stage audit` 重新解析 SVG：由轴框和刻度位置建立坐标变换，反算柱高、线/散点坐标、误差线端点、箱线图统计量和热图单元格位置，与源值逐项比较；核对刻度文字与其位置对应的数量级，检测图例—系列错配、ID 重复、越界裁切、缺字和栅格化。未执行的检查写 `not_checked`，不能写成通过。
7. **保源编辑并同步导出。** 需要改标注或样式时，把操作写入 `edit.json`，用 `--stage export --edit ...` 在 XML 树上按 `gid` 修改，未命中的节点原样保留。最终 PDF/PNG 一律从**最终 SVG**重渲染；无法重渲染时保留旧件但标记 `stale`，整体状态降为 `partial`，绝不把编辑前预览当作最终结果。
8. **装配并独立复核。** `result.json` 先含全部原始 `output_contract` 字段和 `case_id`，再含 `status`、`artifacts`、`sources`、`uncertainty`、`change_records`、`validation`。最后在新进程中运行 `scripts/verify_outputs.py`，确认文件可打开、哈希一致、映射能定位到真实图元、预览不陈旧、契约字段齐全。
9. **汇报限制。** `complete` 仅用于所有必需产物存在、相互一致且关键检查通过。材料缺失、科学含义无法判断、能力不支持、运行/导出失败分别说明；人工确认未发生就写 `not_performed`。科学判断交给原生模型/LLM Judge，脚本只提供证据，不自评科学正确性或分数。

## 调用

在加载本 Skill 的目录作为 `$SKILL_DIR` 时：

```bash
python "$SKILL_DIR/scripts/figure_pipeline.py" \
  --case /input/case.json --materials /input \
  --spec /app/work/figure-spec.json \
  --workdir /app/work --outdir /app/output --stage all

python "$SKILL_DIR/scripts/verify_outputs.py" \
  --case /input/case.json --outdir /app/output
```

分阶段调试时依次使用 `validate-spec`、`render`、`audit`、`export`、`finalize`；`all` 按上述顺序执行。存在 `edit.json` 时追加 `--edit /app/work/edit.json`。

## 依赖与异常

必需：Python 3.10+、NumPy、Matplotlib。SVG→PDF/PNG 重渲染优先用 CairoSVG；PNG 尺寸/DPI 检查用 Pillow；XLSX 读取用 openpyxl。先用 `--stage capabilities` 检查实际环境，不联网隐式安装依赖。无 CairoSVG 且规范未编辑时可使用 Matplotlib 同源导出；有编辑时标记导出缺失/陈旧并交付部分结果。PPTX 仅在 `python-pptx` 实际存在且任务明确要求时另行生成，且必须附真实 PDF/PNG 预览；否则声明不支持。

缺列、空值、无穷值、单位冲突、长标签、字体缺字、导出失败和标注遮挡的处理矩阵见 `references/troubleshooting.md`。规范字段、映射结构和方法细节见 `references/spec-and-methods.md`；结果契约、状态和部分交付规则见 `references/contract-and-outputs.md`。

## 最小示例

`assets/example_data.csv` 与 `assets/spec.example.json` 是**合成演示数据**，只用于说明接口，不是正式案例答案：

```bash
python "$SKILL_DIR/scripts/figure_pipeline.py" \
  --case "$SKILL_DIR/assets/case.example.json" \
  --materials "$SKILL_DIR/assets" \
  --spec "$SKILL_DIR/assets/spec.example.json" \
  --workdir /tmp/sbfc-work --outdir /tmp/sbfc-output --stage all

python "$SKILL_DIR/scripts/verify_outputs.py" \
  --case "$SKILL_DIR/assets/case.example.json" --outdir /tmp/sbfc-output
```

预期生成 `figure.svg`、`figure.pdf`、`figure.png`、`mapping.json`、`validation.json`、`change_records.json`、`result.json` 和独立复核报告。示例数值、运行状态和检查结果均以本次真实运行写出，不预写成绩或日志。

再运行 `python "$SKILL_DIR/scripts/selftest.py"` 可复现正向流程、独立复核、柱高篡改与刻度数量级篡改两个负对照、错误图例编辑后的再审计，以及非法规范的失败路径；自测只在临时目录写文件。

## 交付前自查

- 只提交 Skill 及必要文本资源，不含正式案例、白板、预生成答案或成绩。
- 所有资源为 UTF-8 文本，至多 50 个文件，单文件不超过 500 KB，总计不超过 2 MB，无符号链接。
- `SKILL.md` frontmatter 只有 `name` 与 `description`；脚本路径均相对 Skill 根目录解析，不嵌入作者机器路径。
- 最小示例实跑成功，并至少验证一个缺列/非有限值失败用例；异常时仍有诚实的 `result.json`。
- SVG 保留可编辑文本和唯一图元 ID；PDF/PNG 来自最终 SVG；映射可从图元回源行、也可从源行定位图元。
- `result.json` 覆盖原始 `output_contract` 全字段和 `case_id`，未把未做检查、人工确认或科学判断写成已完成。

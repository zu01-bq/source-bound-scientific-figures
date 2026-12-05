# 输出契约、状态与独立复核

## 1. 产物

默认写入 `--outdir`（评测为 `/app/output`）：

| 文件 | 内容 |
|---|---|
| `figure.svg` | 可编辑分层矢量源，逐图元 `gid`，文字未转曲，无嵌入位图 |
| `figure.pdf` / `figure.png` | 由最终 SVG 重渲染的预览；PNG 写入 DPI 元数据 |
| `mapping.json` | 图元 ↔ 源数据双向映射、坐标范围、类别表、字体与导出请求 |
| `validation.json` | 逐项检查、逐图元反算结果、失败定位、未检查项 |
| `change_records.json` | 时间戳化的阶段记录与每次编辑的前后值 |
| `result.json` | 契约字段、`case_id`、状态、产物、来源、不确定性与校验摘要 |
| `verification.json` | `verify_outputs.py` 在新进程中的独立复核结果 |

工作文件（`figure.spec.svg`、同图对象的备用导出、`capabilities.json`、规范副本）留在 `--workdir`，不冒充最终交付。

## 2. 原始 `output_contract` 的处理

1. 从 `case.json` 递归查找 `output_contract`（兼容 `result_contract`、`outputContract`、`expected_output`、`outputs`），支持字段数组、`fields` 容器和 JSON Schema 风格的 `properties`/`required`。
2. 字段名、顺序与层级原样保留；值来自规范的 `result_fields`。不重命名为自定义结果结构，也不因失败而丢弃字段。
3. 未提供的必需字段写 `null`，同时登记 `contract_value_missing`/`contract_incomplete` 不确定性并把状态降为 `partial`。不用 0、空字符串或编造路径冒充已完成的值。
4. `case_id` 取自 case 文件；没有 case 文件时才用规范中的 `case_id`，并记录契约覆盖无法核验。
5. 详细诊断放入 `validation.json` 等产物，`result.json` 只保留摘要与文件名，避免巨型 JSON 被截断。产物记录同时给出文件名、绝对路径、字节数和 SHA-256。

若实际契约声明了额外的格式或字段类型，以该契约为准；本 Skill 不假设契约一定宽松。无法产出的类型要声明 `unsupported_capability`，不能仅改扩展名冒充。

## 3. 状态语义

| 状态 | 条件 |
|---|---|
| `complete` | 规范有效、全部必需产物存在且哈希一致、几何等关键检查通过、导出未失败/未陈旧、必需契约值非空 |
| `partial` | 已有可用产物，但存在检查失败、几何未被实际审计、导出缺失/陈旧、必需契约值为空或不支持的要求 |
| `failed` | 规范无效或运行异常，尚无可用主产物；仍写出含错误定位的 `result.json` |

不确定性的 `kind` 区分：`missing_material`（材料缺失）、`missing_contract`（契约缺失）、`contract_value_missing`、`font_unavailable`、`unsupported_capability`、`runtime_export_failure`、`validation_failed`、`validation_incomplete`、`runtime_failure`。

`validation.scientific_judgement` 恒为 `not_evaluated_by_script`；未执行的人工确认写 `not_performed`。脚本报“通过”只表示它实际执行的检查通过，不代表科学结论正确，也不代表比赛得分。

## 4. 分阶段与断点

每个阶段结束都原子写出 `result.json`（临时文件 + 替换），因此中断后仍保留最近可用状态。

```bash
python scripts/figure_pipeline.py --stage capabilities --workdir /app/work --outdir /app/output
python scripts/figure_pipeline.py --case /input/case.json --materials /input \
  --spec /app/work/figure-spec.json --workdir /app/work --outdir /app/output --stage validate-spec
# 通过后再 render / audit / export / finalize；--stage all 一次执行全部
```

退出码：`0` 完整成功；`2` 规范无效或运行失败；`3` 部分交付或审计未通过。评测 Agent 应根据退出码决定返修还是保留部分结果，不要把非零退出当作“无输出”。

## 5. 独立复核

```bash
python scripts/verify_outputs.py --case /input/case.json --outdir /app/output
```

复核器在新进程中检查：`result.json` 可读、状态合法、`case_id` 一致、契约字段存在且必需值非空、产物存在且 SHA-256 匹配、SVG 文本可编辑且无栅格、导出未陈旧且其 `source_svg_sha256` 等于最终 SVG 哈希、PNG 可解码、PDF 头与页对象存在、已记录审计针对最终 SVG。PDF 检查会解码 `/ObjStm` 对象流后再查找页面、页面框和字体程序，避免把 Cairo 的压缩对象流误判为缺页。

默认还会在临时目录中对最终 SVG 重新执行一次几何审计，并确认恢复的数值几何元素数大于零，防止“空审计被当成通过”。复核不修改交付文件，只新增 `verification.json`；`--no-deep` 可跳过这一步（会留下 `not_checked`）。

## 6. 一键自测

```bash
python scripts/selftest.py
```

自测只使用 `assets/` 中的合成示例，在临时目录运行，覆盖正向流程、独立复核、柱高篡改负对照、刻度数量级篡改负对照、错误图例编辑后的最终 SVG 再审计和非法规范处理，输出真实的通过/失败计数。它不是正式案例、对照白板或成绩证明。

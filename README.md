# Source-Bound Scientific Figures

A SciMaster Skill for generating and editing scientific charts **without severing the link between visual elements and their source values**.

The Skill is designed for the Bohrium Playground Harbor runtime, but its pipeline also runs locally with Python. It produces editable SVG, synchronized PDF/PNG previews, a bidirectional element-to-source mapping, machine-readable validation, change records, and a contract-compliant `result.json`.

![Synthetic grouped-bar and line example](docs/synthetic-example.png)

## What is verified

- Every numeric mark receives a stable SVG `gid` and a source locator.
- An independent SVG parser recovers bar heights, line/scatter coordinates, heatmap cells, boxplot quartiles, and error-bar spans from exported geometry.
- Tick positions are compared with their labels, including categorical axes and mathtext `10^n` labels on logarithmic axes.
- Legend and annotation text is recovered from the final SVG and compared with the declared text.
- Font glyph coverage, canvas bounds, editable text, embedded rasters, PNG dimensions, and PDF structure are checked explicitly.
- Source-preserving XML edits are followed by a fresh audit and fresh PDF/PNG exports from the **edited** SVG.
- Empty or unavailable audits are reported as `not_checked` or failures, never promoted to `pass`.

Scientific correctness, statistical-method suitability, and human visual approval are **not** self-awarded by the scripts.

## Supported panels

`grouped_bar`, `bar`, `line`, `scatter`, `boxplot`, and `heatmap`, including multipanel grids, annotations, symmetric error bars, categorical axes, linear/logarithmic scales, and a vector heatmap colour strip.

## Quick start

Requires Python with NumPy and Matplotlib. CairoSVG is recommended for SVG-synchronized PDF/PNG export; Pillow enables independent PNG decoding and DPI metadata.

```bash
python scripts/figure_pipeline.py \
  --case assets/case.example.json \
  --materials assets \
  --spec assets/spec.example.json \
  --workdir /tmp/sbfc-work \
  --outdir /tmp/sbfc-output \
  --stage all

python scripts/verify_outputs.py \
  --case assets/case.example.json \
  --outdir /tmp/sbfc-output
```

The bundled example is explicitly synthetic. It is an interface example, not an official contest case or a benchmark result.

## Self-test

```bash
python scripts/selftest.py
```

The self-test uses only temporary directories and covers:

1. positive end-to-end generation;
2. independent output verification and fresh SVG re-audit;
3. a negative control that corrupts one bar and requires exact element localization;
4. a negative control that changes a tick label by a factor of ten;
5. rejection of a semantically incorrect legend edit after the final-SVG re-audit;
6. honest failure on non-finite values and missing source locators.

No score, official-case answer, whiteboard result, or fabricated execution log is included.

## Repository layout

```text
SKILL.md                         trigger boundaries and Agent workflow
scripts/figure_pipeline.py       rendering, mapping, editing, auditing, export
scripts/verify_outputs.py        fresh-process contract and artifact verification
scripts/selftest.py              portable synthetic self-test
references/spec-and-methods.md   specification schema and audit methods
references/contract-and-outputs.md
references/troubleshooting.md
assets/                          synthetic interface example
docs/                            synthetic preview and repository documentation
```

## Output contract

`result.json` preserves the original `output_contract` field names and `case_id`, and adds artifact paths and SHA-256 hashes, sources, uncertainty, change records, and validation status. Missing required values remain explicit `null` fields with a `partial` status rather than being replaced by invented values.

See [the output-contract reference](references/contract-and-outputs.md) for status semantics and exit codes.

## Limits

- The Skill does not choose statistical methods or infer whether SD, SEM, or confidence intervals are appropriate.
- Implemented colour output is sRGB/RGB; CMYK, spot colours, and Office/PPTX masters are not silently emulated.
- Heatmap colour-strip ticks and subtle text overlaps still require visual inspection.
- Very large heatmaps or scatter sets can make fully vector output expensive; aggregation must be declared, never silently applied.
- A PDF source requires page/figure/table/text-location evidence from the Agent; the pipeline does not invent missing tabular values.

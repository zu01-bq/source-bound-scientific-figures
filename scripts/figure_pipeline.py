#!/usr/bin/env python3
"""Source-bound scientific figure pipeline.

Stages: capabilities -> validate-spec -> render -> audit -> export -> finalize.

The renderer writes an editable SVG whose groups carry stable ``gid`` values.
The auditor re-parses that SVG and recovers numeric values from geometry, so the
check is anchored in the exported artifact rather than only in the renderer's
own data structures. Exports are regenerated from the *final* SVG so that a
source-preserving edit can never leave stale previews presented as final.

Only stdlib + numpy + matplotlib are required for render/audit. CairoSVG and
Pillow are optional and their absence is reported, never silently ignored.
"""
from __future__ import annotations

import argparse
import copy
import datetime as _dt
import hashlib
import json
import math
import os
import re
import sys
import traceback
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

PIPELINE_VERSION = "sbfc-pipeline/1.0"
SPEC_VERSION = "sbfc-spec/v1"
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
NS = {"s": SVG_NS}
SUPPORTED_PANELS = {"grouped_bar", "bar", "line", "scatter", "boxplot", "heatmap"}
ARTIFACT_NAMES = {
    "svg": "figure.svg",
    "pdf": "figure.pdf",
    "png": "figure.png",
    "mapping": "mapping.json",
    "validation": "validation.json",
    "changes": "change_records.json",
}


# --------------------------------------------------------------------------
# generic helpers
# --------------------------------------------------------------------------
def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_obj(obj) -> str:
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def read_json(path: Path):
    with path.open("r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def atomic_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def as_float(value, field: str, errors: list, context: str):
    if finite(value):
        return float(value)
    errors.append({"code": "non_finite_value", "field": field, "context": context, "value": repr(value)})
    return None


def safe_id(text: str) -> str:
    out = re.sub(r"[^0-9A-Za-z_.:-]+", "_", str(text)).strip("_")
    return out or "unnamed"


def module_available(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


class Run:
    """Mutable run state with atomic checkpoints and honest status handling."""

    def __init__(self, args):
        self.args = args
        self.outdir = Path(args.outdir)
        self.workdir = Path(args.workdir)
        self.outdir.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.started = utc_now()
        self.changes = []
        self.uncertainty = []
        self.errors = []
        self.warnings = []
        self.status = "partial"
        self.stage_done = "initialized"
        self.spec = None
        self.case = None
        self.case_id = None
        self.contract = {"fields": [], "source": None, "raw": None}
        self.artifacts = {}
        self.mapping = None
        self.validation = None
        self.axes_info = {}
        self.final_svg = None
        self.exports = {}
        self.work_exports = {}

    def log(self, action: str, **detail):
        entry = {"timestamp": utc_now(), "action": action}
        entry.update(detail)
        self.changes.append(entry)
        atomic_json(self.outdir / ARTIFACT_NAMES["changes"], {
            "pipeline_version": PIPELINE_VERSION,
            "started_at": self.started,
            "records": self.changes,
        })

    def add_uncertainty(self, kind: str, message: str, **detail):
        item = {"kind": kind, "message": message}
        item.update(detail)
        self.uncertainty.append(item)

    def checkpoint(self, stage: str):
        self.stage_done = stage
        self.write_result()

    def contract_values(self) -> dict:
        supplied = {}
        if isinstance(self.spec, dict):
            supplied = self.spec.get("result_fields") or {}
        values = {}
        for field in self.contract["fields"]:
            name = field["name"]
            if name in supplied:
                values[name] = supplied[name]
            else:
                values[name] = None
        return values

    def write_result(self):
        result = {}
        # Original contract fields keep their names and order; nothing is renamed.
        for name, value in self.contract_values().items():
            result[name] = value
        result["case_id"] = self.case_id
        result["status"] = self.status
        result["stage_completed"] = self.stage_done
        result["artifacts"] = self.artifacts
        result["exports"] = self.exports
        result["sources"] = self.source_manifest()
        result["uncertainty"] = self.uncertainty
        result["change_records"] = ARTIFACT_NAMES["changes"]
        result["validation"] = self.validation_summary()
        result["pipeline_version"] = PIPELINE_VERSION
        result["generated_at"] = utc_now()
        atomic_json(self.outdir / "result.json", result)

    def validation_summary(self):
        if not self.validation:
            return {"state": "not_run", "report": ARTIFACT_NAMES["validation"]}
        checks = self.validation.get("checks", [])
        failed = [c for c in checks if c.get("state") == "fail"]
        return {
            "state": "fail" if failed else "pass",
            "checks_total": len(checks),
            "checks_failed": len(failed),
            "failed_check_ids": [c.get("check_id") for c in failed],
            "report": ARTIFACT_NAMES["validation"],
        }

    def source_manifest(self):
        if not self.spec:
            return []
        manifest = []
        for item in self.spec.get("source_files", []) or []:
            entry = dict(item)
            path = resolve_material(self.args, entry.get("path", ""))
            if path and path.exists():
                entry["sha256"] = sha256_file(path)
                entry["bytes"] = path.stat().st_size
                entry["located"] = True
            else:
                entry["located"] = False
            manifest.append(entry)
        return manifest


def resolve_material(args, raw: str):
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    base = Path(args.materials) if args.materials else Path.cwd()
    direct = base / candidate
    if direct.exists():
        return direct
    matches = list(base.rglob(candidate.name)) if base.exists() else []
    return matches[0] if matches else direct


# --------------------------------------------------------------------------
# contract handling
# --------------------------------------------------------------------------
CONTRACT_KEYS = ("output_contract", "result_contract", "outputContract", "expected_output", "outputs")


def find_contract(obj, depth=0):
    if depth > 6 or not isinstance(obj, dict):
        return None, None
    for key in CONTRACT_KEYS:
        if key in obj and obj[key]:
            return key, obj[key]
    for value in obj.values():
        if isinstance(value, dict):
            key, found = find_contract(value, depth + 1)
            if found is not None:
                return key, found
    return None, None


def parse_contract(raw):
    """Return ordered field descriptors without inventing any contract content."""
    fields = []
    if raw is None:
        return fields
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                fields.append({"name": item, "type": None, "required": True})
            elif isinstance(item, dict) and item.get("name"):
                fields.append({
                    "name": item["name"],
                    "type": item.get("type"),
                    "required": item.get("required", True),
                })
        return fields
    if not isinstance(raw, dict):
        return fields
    if isinstance(raw.get("properties"), dict):
        required = set(raw.get("required") or [])
        for name, descriptor in raw["properties"].items():
            fields.append({
                "name": name,
                "type": descriptor.get("type") if isinstance(descriptor, dict) else None,
                "required": name in required if required else True,
            })
        return fields
    for container in ("fields", "required_fields", "artifacts"):
        value = raw.get(container)
        if isinstance(value, (list, dict)):
            return parse_contract(value)
    reserved = {"type", "description", "title", "additionalProperties", "$schema", "strict"}
    for name, descriptor in raw.items():
        if name in reserved:
            continue
        fields.append({
            "name": name,
            "type": descriptor.get("type") if isinstance(descriptor, dict) else None,
            "required": descriptor.get("required", True) if isinstance(descriptor, dict) else True,
        })
    return fields


def load_case(run: Run):
    if not run.args.case:
        run.add_uncertainty("missing_contract", "No --case file supplied; output_contract coverage cannot be verified.")
        return
    path = Path(run.args.case)
    if not path.exists():
        run.add_uncertainty("missing_material", f"case file not found: {path}")
        return
    run.case = read_json(path)
    if isinstance(run.case, dict):
        run.case_id = run.case.get("case_id") or run.case.get("id") or run.case.get("caseId")
    key, raw = find_contract(run.case)
    run.contract = {"fields": parse_contract(raw), "source": key, "raw": raw}
    if not run.contract["fields"]:
        run.add_uncertainty("missing_contract", "No output_contract fields found in the case file.")
    run.log("case_loaded", case=str(path), case_id=run.case_id,
            contract_key=key, contract_fields=[f["name"] for f in run.contract["fields"]])


# --------------------------------------------------------------------------
# spec validation
# --------------------------------------------------------------------------
def iter_points(spec):
    for panel in spec.get("panels", []) or []:
        pid = panel.get("panel_id", "panel")
        if panel.get("type") == "heatmap":
            for cell in panel.get("cells", []) or []:
                yield panel, pid, None, cell
            continue
        if panel.get("type") == "boxplot":
            for group in panel.get("groups", []) or []:
                yield panel, pid, group, group
            continue
        for series in panel.get("series", []) or []:
            sid = series.get("series_id", "series")
            for point in series.get("points", []) or []:
                yield panel, pid, sid, point


def validate_spec(run: Run) -> bool:
    errors = []
    warnings = []
    spec = run.spec
    if not isinstance(spec, dict):
        run.errors.append({"code": "invalid_spec", "message": "spec root must be an object"})
        return False
    if spec.get("schema_version") not in (None, SPEC_VERSION):
        warnings.append({"code": "spec_version", "message": f"expected {SPEC_VERSION}"})
    panels = spec.get("panels")
    if not isinstance(panels, list) or not panels:
        errors.append({"code": "no_panels", "message": "spec.panels must be a non-empty list"})
    seen_ids = {}
    for index, panel in enumerate(panels or []):
        ptype = panel.get("type")
        pid = panel.get("panel_id") or f"panel{index}"
        panel["panel_id"] = pid
        if ptype not in SUPPORTED_PANELS:
            errors.append({"code": "unsupported_panel", "panel_id": pid, "type": ptype})
        axes = panel.get("axes", {}) or {}
        if ptype in ("grouped_bar", "bar"):
            baseline = panel.get("baseline", 0.0)
            if not finite(baseline):
                errors.append({"code": "invalid_baseline", "panel_id": pid, "value": repr(baseline)})
            elif axes.get("yscale") == "log" and baseline <= 0:
                errors.append({"code": "invalid_log_baseline", "panel_id": pid,
                               "message": "bars on a log axis require an explicit positive baseline"})
        for scale_key in ("xscale", "yscale"): 
            if axes.get(scale_key, "linear") not in ("linear", "log"):
                errors.append({"code": "unsupported_scale", "panel_id": pid, "scale": axes.get(scale_key)})
            if axes.get(scale_key) == "log":
                for lim_key in (scale_key[0] + "lim",):
                    lim = axes.get(lim_key)
                    if lim and any((not finite(v)) or v <= 0 for v in lim):
                        errors.append({"code": "invalid_log_limit", "panel_id": pid, "limit": lim})
    for panel, pid, sid, point in iter_points(spec):
        eid = point.get("element_id")
        context = f"{pid}/{sid}/{eid}"
        if not eid:
            errors.append({"code": "missing_element_id", "context": context})
            continue
        if eid in seen_ids:
            errors.append({"code": "duplicate_element_id", "element_id": eid,
                           "first": seen_ids[eid], "second": context})
        seen_ids[eid] = context
        source = point.get("source")
        if not isinstance(source, dict) or not (source.get("file") or source.get("locator")):
            errors.append({"code": "missing_source", "element_id": eid,
                           "message": "each plotted element needs source.file or source.locator"})
        if panel.get("type") == "boxplot":
            values = point.get("values")
            if not isinstance(values, list) or len(values) < 2:
                errors.append({"code": "boxplot_values", "element_id": eid,
                               "message": "boxplot groups need >=2 raw values"})
                continue
            for i, value in enumerate(values):
                numeric = as_float(value, "values", errors, f"{context}[{i}]")
                if numeric is not None and (panel.get("axes", {}) or {}).get("yscale") == "log" and numeric <= 0:
                    errors.append({"code": "nonpositive_log_value", "element_id": eid,
                                   "field": f"values[{i}]", "value": numeric})
            continue
        if panel.get("type") == "heatmap":
            as_float(point.get("value"), "value", errors, context)
            for key in ("row", "column"):
                if point.get(key) is None:
                    errors.append({"code": "heatmap_index", "element_id": eid, "missing": key})
            continue
        numeric_value = as_float(point.get("value"), "value", errors, context)
        axes = panel.get("axes", {}) or {}
        if numeric_value is not None and axes.get("yscale") == "log" and numeric_value <= 0:
            errors.append({"code": "nonpositive_log_value", "element_id": eid,
                           "field": "value", "value": numeric_value})
        if panel.get("type") in ("line", "scatter"):
            if point.get("x") is not None and not finite(point.get("x")) and not isinstance(point.get("x"), str):
                errors.append({"code": "invalid_x", "element_id": eid, "value": repr(point.get("x"))})
            elif axes.get("xscale") == "log" and finite(point.get("x")) and point.get("x") <= 0:
                errors.append({"code": "nonpositive_log_value", "element_id": eid,
                               "field": "x", "value": point.get("x")})
        if point.get("error") is not None:
            err = as_float(point.get("error"), "error", errors, context)
            if err is not None and err < 0:
                errors.append({"code": "negative_error", "element_id": eid})
            if not point.get("error_kind"):
                warnings.append({"code": "error_kind_missing", "element_id": eid,
                                 "message": "error bar meaning (sd/sem/ci95/...) is not declared"})
    if not run.case_id:
        run.case_id = spec.get("case_id")
    supplied = set((spec.get("result_fields") or {}).keys())
    for field in run.contract["fields"]:
        if field["name"] not in supplied and field.get("required", True):
            run.add_uncertainty("contract_value_missing",
                                f"result_fields lacks value for contract field '{field['name']}'; emitted as null",
                                field=field["name"])
    exports = spec.get("exports", {}) or {}
    if str(exports.get("colorspace", "srgb")).lower() not in ("srgb", "rgb"):
        run.add_uncertainty("unsupported_capability",
                            "Only sRGB/RGB output is implemented; requested color space was not produced.",
                            requested=exports.get("colorspace"))
    run.errors.extend(errors)
    run.warnings.extend(warnings)
    run.log("spec_validated", errors=len(errors), warnings=len(warnings),
            elements=len(seen_ids), spec_sha256=sha256_obj(spec))
    return not errors


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def configure_matplotlib():
    import matplotlib
    matplotlib.use("Agg")
    matplotlib.rcParams["svg.fonttype"] = "none"   # keep text editable, never outlined
    matplotlib.rcParams["pdf.fonttype"] = 42
    matplotlib.rcParams["ps.fonttype"] = 42
    matplotlib.rcParams["axes.unicode_minus"] = False
    # Stable internal IDs make repeated runs and edit diffs easier to compare.
    matplotlib.rcParams["svg.hashsalt"] = "source-bound-scientific-figures-v1"
    import matplotlib.pyplot as plt
    return matplotlib, plt


def resolve_font_families(requested):
    """Keep only installed families so Matplotlib does not emit fallback noise."""
    from matplotlib import font_manager as fm

    available = {f.name.lower(): f.name for f in fm.fontManager.ttflist}
    resolved, dropped = [], []
    for family in requested:
        hit = available.get(str(family).lower())
        if hit and hit not in resolved:
            resolved.append(hit)
        elif not hit:
            dropped.append(family)
    if "DejaVu Sans" not in resolved:
        resolved.append("DejaVu Sans")
    return resolved, dropped


def apply_figure_style(fig, spec, matplotlib):
    figure = spec.get("figure", {}) or {}
    families = figure.get("font_family") or ["DejaVu Sans"]
    if isinstance(families, str):
        families = [families]
    families, dropped = resolve_font_families(families)
    matplotlib.rcParams["font.family"] = families
    sizes = figure.get("font_size", {}) or {}
    matplotlib.rcParams["font.size"] = sizes.get("tick", 9)
    matplotlib.rcParams["axes.titlesize"] = sizes.get("title", 11)
    matplotlib.rcParams["axes.labelsize"] = sizes.get("axis_label", 9.5)
    matplotlib.rcParams["legend.fontsize"] = sizes.get("legend", 8.5)
    return families, dropped


def axis_transform(limits, scale):
    lo, hi = float(limits[0]), float(limits[1])
    if scale == "log":
        llo, lhi = math.log10(lo), math.log10(hi)
        return (lambda v: (math.log10(v) - llo) / (lhi - llo),
                lambda f: 10 ** (llo + f * (lhi - llo)))
    span = hi - lo
    if span == 0:
        span = 1.0
    return (lambda v: (v - lo) / span, lambda f: lo + f * span)


def render(run: Run) -> bool:
    matplotlib, plt = configure_matplotlib()
    import numpy as np

    spec = run.spec
    figure = spec.get("figure", {}) or {}
    width = float(figure.get("width_in", 6.5))
    height = float(figure.get("height_in", 4.0))
    dpi = int(figure.get("dpi", 300))
    families, dropped_fonts = apply_figure_style(None, spec, matplotlib)
    if dropped_fonts:
        run.add_uncertainty("font_unavailable",
                            "Requested font families are not installed and were removed from the fallback list.",
                            dropped=dropped_fonts, used=families)
    fig = plt.figure(figsize=(width, height), dpi=dpi, layout="constrained")
    panels = spec["panels"]
    grid = figure.get("grid") or [1, len(panels)]
    gs = fig.add_gridspec(int(grid[0]), int(grid[1]))
    axes_info = {}
    elements = []
    panel_axes = []
    panel_cax = {}
    categorical = {}

    for index, panel in enumerate(panels):
        pid = panel["panel_id"]
        ptype = panel["type"]
        placement = panel.get("grid") or {}
        row = int(placement.get("row", index // int(grid[1])))
        col = int(placement.get("col", index % int(grid[1])))
        if ptype == "heatmap":
            # Reserve a layout-managed cell for a vector colour strip. The
            # default Matplotlib colourbar embeds a raster gradient in the SVG.
            sub = gs[row, col].subgridspec(1, 2, width_ratios=[24, 1], wspace=0.12)
            ax = fig.add_subplot(sub[0])
            panel_cax[pid] = fig.add_subplot(sub[1])
        else:
            ax = fig.add_subplot(gs[row, col])
        panel_axes.append((pid, ax))
        ax.set_gid(f"panel.{safe_id(pid)}")
        ax.set_title(panel.get("title", ""))
        axes_spec = panel.get("axes", {}) or {}
        if axes_spec.get("xlabel"):
            ax.set_xlabel(axes_spec["xlabel"])
        if axes_spec.get("ylabel"):
            ax.set_ylabel(axes_spec["ylabel"])
        if axes_spec.get("xscale", "linear") == "log":
            ax.set_xscale("log")
        if axes_spec.get("yscale", "linear") == "log":
            ax.set_yscale("log")
        if panel.get("grid_lines", True):
            ax.grid(True, axis=panel.get("grid_axis", "y"), alpha=0.25, linewidth=0.6)
            ax.set_axisbelow(True)

        if ptype in ("grouped_bar", "bar"):
            cat = render_bars(ax, panel, pid, elements)
            categorical[pid] = {"x": cat}
        elif ptype in ("line", "scatter"):
            cat = render_xy(ax, panel, pid, ptype, elements)
            if cat:
                categorical[pid] = {"x": cat}
        elif ptype == "boxplot":
            cat = render_boxplot(ax, panel, pid, elements, np)
            categorical[pid] = {"x": cat}
        elif ptype == "heatmap":
            cat_x, cat_y = render_heatmap(ax, panel, pid, elements, matplotlib, np, panel_cax.get(pid))
            categorical[pid] = {"x": cat_x, "y": cat_y}

        for ann in panel.get("annotations", []) or []:
            aid = safe_id(ann.get("element_id", "annotation"))
            text = ax.text(float(ann.get("x", 0.5)), float(ann.get("y", 0.95)),
                           str(ann.get("text", "")),
                           transform=ax.transAxes if ann.get("coordinate", "axes") == "axes" else ax.transData,
                           ha=ann.get("ha", "center"), va=ann.get("va", "center"),
                           fontsize=ann.get("fontsize", 9), color=ann.get("color", "#222222"))
            text.set_gid(f"ann.{aid}")
            elements.append({
                "element_id": ann.get("element_id", aid), "panel_id": pid, "series_id": None,
                "kind": "annotation", "gid": f"ann.{aid}", "locator": {"kind": "text"},
                "text": str(ann.get("text", "")), "source": ann.get("source"),
                "uncertainty": ann.get("uncertainty"),
            })
        if axes_spec.get("xlim"):
            ax.set_xlim(axes_spec["xlim"])
        if axes_spec.get("ylim"):
            ax.set_ylim(axes_spec["ylim"])
        series_list = panel.get("series", []) or []
        if panel.get("legend", True) and ptype != "heatmap" and any(s.get("label") for s in series_list):
            legend_spec = panel.get("legend") if isinstance(panel.get("legend"), dict) else {}
            legend = ax.legend(loc=legend_spec.get("loc", "best"),
                               frameon=legend_spec.get("frameon", False))
            legend.set_gid(f"legend.{safe_id(pid)}")
            for series in series_list:
                if series.get("label"):
                    elements.append({
                        "element_id": f"legend::{pid}::{series.get('series_id')}",
                        "panel_id": pid, "series_id": series.get("series_id"),
                        "kind": "legend_label", "gid": f"legend.{safe_id(pid)}",
                        "locator": {"kind": "legend_text"}, "text": series["label"],
                        "source": series.get("source") or {"locator": "spec.series.label"},
                    })
        if panel.get("panel_label"):
            label = ax.text(-0.12, 1.05, panel["panel_label"], transform=ax.transAxes,
                            fontweight="bold", fontsize=11, va="top", ha="left")
            label.set_gid(f"panel_label.{safe_id(pid)}")

    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    scale = 72.0 / fig.dpi
    canvas_h_svg = fig.get_size_inches()[1] * 72.0
    for pid, ax in panel_axes:
        # Colorbar axes also receive axes_N ids in the SVG, so use the real
        # figure-level creation index rather than the panel ordinal.
        index = list(fig.axes).index(ax)
        bbox = ax.get_window_extent(renderer=renderer)
        axes_info[pid] = {
            "axes_index": index,
            "svg_gid": f"panel.{safe_id(pid)}",
            "xlim": list(ax.get_xlim()), "ylim": list(ax.get_ylim()),
            "xscale": ax.get_xscale(), "yscale": ax.get_yscale(),
            "categories": categorical.get(pid, {}),
            "mpl_bbox_svg": {
                "x0": bbox.x0 * scale, "x1": bbox.x1 * scale,
                "y0": canvas_h_svg - bbox.y1 * scale, "y1": canvas_h_svg - bbox.y0 * scale,
            },
        }
    work_svg = run.workdir / "figure.spec.svg"
    fig.savefig(work_svg, format="svg")
    # Same-figure exports are kept as a fallback for environments without
    # CairoSVG. They are valid only while the SVG remains unedited.
    run.work_exports = {}
    requested_formats = [f.lower() for f in (spec.get("exports", {}).get("formats") or ["svg", "pdf", "png"])]
    export_dpi = int(spec.get("exports", {}).get("dpi", dpi))
    if "pdf" in requested_formats:
        run.work_exports["pdf"] = run.workdir / "figure.spec.pdf"
        fig.savefig(run.work_exports["pdf"], format="pdf")
    if "png" in requested_formats:
        run.work_exports["png"] = run.workdir / "figure.spec.png"
        fig.savefig(run.work_exports["png"], format="png", dpi=export_dpi)
    plt.close(fig)
    run.axes_info = axes_info
    run.mapping = {
        "schema_version": "sbfc-mapping/v1",
        "spec_sha256": sha256_obj(spec),
        "coordinate_note": "SVG user units are points (1/72 inch); y increases downward.",
        "axes": axes_info,
        "elements": elements,
        "font_families_requested": families,
        "figure": {"width_in": width, "height_in": height, "dpi": dpi},
        "exports_requested": spec.get("exports", {}) or {},
    }
    atomic_json(run.workdir / "mapping.spec.json", run.mapping)
    run.log("rendered", svg=str(work_svg), elements=len(elements),
            panels=list(axes_info), families=families)
    return True


def assign_errorbar_gids(container, pid, sid) -> str:
    """Give every drawn errorbar artist a distinct gid; return the y-span group."""
    base = f"err.{safe_id(pid)}.{safe_id(sid)}"
    try:
        _data_line, caplines, barlinecols = container.lines
    except (AttributeError, ValueError):
        return base
    for i, collection in enumerate(barlinecols):
        try:
            collection.set_gid(base if i == 0 else f"{base}.x{i}")
        except AttributeError:
            pass
    for i, cap in enumerate(caplines):
        try:
            cap.set_gid(f"{base}.cap{i}")
        except AttributeError:
            pass
    return base


def render_bars(ax, panel, pid, elements):
    series_list = panel.get("series", []) or []
    categories = panel.get("categories")
    if not categories and series_list:
        categories = [p.get("category") for p in series_list[0].get("points", [])]
    categories = categories or []
    n_series = max(1, len(series_list))
    baseline = float(panel.get("baseline", 0.0))
    width = float(panel.get("bar_width", 0.8)) / n_series
    ax.set_xticks(range(len(categories)))
    ax.set_xticklabels(categories)
    for s_index, series in enumerate(series_list):
        sid = series.get("series_id", f"series{s_index}")
        points = series.get("points", []) or []
        by_category = {p.get("category"): p for p in points}
        positions, values, errors = [], [], []
        for c_index, category in enumerate(categories):
            point = by_category.get(category)
            if point is None:
                continue
            x = c_index - 0.4 + width * (s_index + 0.5)
            positions.append(x)
            values.append(float(point["value"]))
            errors.append(float(point.get("error") or 0.0))
            eid = point["element_id"]
            gid = f"el.{safe_id(eid)}"
            elements.append({
                "element_id": eid, "panel_id": pid, "series_id": sid, "kind": "bar",
                "gid": gid, "locator": {"kind": "rect"}, "category": category,
                "x_svg_data": x, "value": float(point["value"]), "baseline": baseline,
                "error": point.get("error"), "error_kind": point.get("error_kind"),
                "source": point.get("source"), "entity": point.get("entity"),
                "unit": point.get("unit"), "sample_size": point.get("sample_size"),
                "uncertainty": point.get("uncertainty"),
            })
        created = [e for e in elements if e["panel_id"] == pid and e["series_id"] == sid and e["kind"] == "bar"]
        bars = ax.bar(positions, [value - baseline for value in values], bottom=baseline,
                      width=width * 0.92,
                      color=series.get("color"), alpha=series.get("alpha", 1.0),
                      label=series.get("label"), edgecolor=series.get("edgecolor", "none"),
                      linewidth=series.get("linewidth", 0.6))
        for rect, element in zip(bars, created):
            rect.set_gid(element["gid"])
        if any(e > 0 for e in errors):
            container = ax.errorbar(positions, values, yerr=errors, fmt="none",
                                    ecolor=panel.get("error_color", "#222222"),
                                    elinewidth=panel.get("error_linewidth", 1.0),
                                    capsize=panel.get("capsize", 3))
            gid = assign_errorbar_gids(container, pid, sid)
            for i, element in enumerate(created):
                element["error_locator"] = {"gid": gid, "kind": "error_path", "index": i}
    return {"labels": [str(c) for c in categories], "positions": list(range(len(categories)))}


def render_xy(ax, panel, pid, ptype, elements):
    categorical_payload = None
    for s_index, series in enumerate(panel.get("series", []) or []):
        sid = series.get("series_id", f"series{s_index}")
        points = series.get("points", []) or []
        xs = [p.get("x", i) if p.get("x") is not None else i for i, p in enumerate(points)]
        numeric_x = all(finite(x) for x in xs)
        if not numeric_x:
            ax.set_xticks(range(len(xs)))
            ax.set_xticklabels([str(x) for x in xs])
            xs_plot = list(range(len(xs)))
            if categorical_payload is None:
                categorical_payload = {"labels": [str(x) for x in xs], "positions": list(xs_plot)}
        else:
            xs_plot = [float(x) for x in xs]
        ys = [float(p["value"]) for p in points]
        gid = f"series.{safe_id(pid)}.{safe_id(sid)}"
        line, = ax.plot(xs_plot, ys,
                        linestyle="none" if ptype == "scatter" else series.get("linestyle", "-"),
                        marker=series.get("marker", "o"),
                        markersize=series.get("markersize", 4),
                        color=series.get("color"), label=series.get("label"),
                        linewidth=series.get("linewidth", 1.4), alpha=series.get("alpha", 1.0))
        line.set_gid(gid)
        for i, point in enumerate(points):
            elements.append({
                "element_id": point["element_id"], "panel_id": pid, "series_id": sid,
                "kind": ptype, "gid": gid,
                "locator": {"kind": "line_vertex" if ptype == "line" else "marker", "index": i},
                "x": xs_plot[i], "x_raw": point.get("x"), "value": float(point["value"]),
                "error": point.get("error"), "error_kind": point.get("error_kind"),
                "source": point.get("source"), "entity": point.get("entity"),
                "unit": point.get("unit"), "sample_size": point.get("sample_size"),
                "uncertainty": point.get("uncertainty"),
            })
        if any(p.get("error") for p in points):
            errors = [float(p.get("error") or 0.0) for p in points]
            container = ax.errorbar(xs_plot, ys, yerr=errors, fmt="none",
                                    ecolor=series.get("color", "#222222"), elinewidth=1.0, capsize=3)
            err_gid = assign_errorbar_gids(container, pid, sid)
            for i, element in enumerate([e for e in elements if e["gid"] == gid][-len(points):]):
                element["error_locator"] = {"gid": err_gid, "kind": "error_path", "index": i}
    return categorical_payload


def render_boxplot(ax, panel, pid, elements, np):
    groups = panel.get("groups", []) or []
    labels = [g.get("label", g.get("element_id")) for g in groups]
    data = [[float(v) for v in g.get("values", [])] for g in groups]
    box_kwargs = dict(patch_artist=True, widths=panel.get("width", 0.55),
                      medianprops={"color": panel.get("median_color", "#b2182b"), "linewidth": 1.4})
    try:
        bp = ax.boxplot(data, tick_labels=labels, **box_kwargs)
    except TypeError:
        # Matplotlib < 3.9 calls the same argument ``labels``.
        bp = ax.boxplot(data, labels=labels, **box_kwargs)
    for i, group in enumerate(groups):
        eid = group["element_id"]
        gid = f"el.{safe_id(eid)}"
        bp["boxes"][i].set_gid(gid)
        bp["medians"][i].set_gid(f"median.{safe_id(eid)}")
        values = data[i]
        elements.append({
            "element_id": eid, "panel_id": pid, "series_id": group.get("series_id"),
            "kind": "boxplot", "gid": gid, "locator": {"kind": "box"},
            "median_gid": f"median.{safe_id(eid)}",
            "label": labels[i], "values": values, "n": len(values),
            "q1": float(np.percentile(values, 25)), "median": float(np.percentile(values, 50)),
            "q3": float(np.percentile(values, 75)),
            "source": group.get("source"), "entity": group.get("entity"),
            "unit": group.get("unit"), "sample_size": group.get("sample_size", len(values)),
            "uncertainty": group.get("uncertainty"),
        })
    return {"labels": [str(x) for x in labels], "positions": list(range(1, len(labels) + 1))}


def render_heatmap(ax, panel, pid, elements, matplotlib, np, cax=None):
    from matplotlib.patches import Rectangle
    from matplotlib import colors as mcolors

    cells = panel.get("cells", []) or []
    rows = panel.get("rows") or sorted({str(c.get("row")) for c in cells})
    columns = panel.get("columns") or sorted({str(c.get("column")) for c in cells})
    values = [float(c["value"]) for c in cells]
    vmin = panel.get("vmin", min(values) if values else 0.0)
    vmax = panel.get("vmax", max(values) if values else 1.0)
    cmap = matplotlib.colormaps.get_cmap(panel.get("cmap", "viridis"))
    norm = mcolors.Normalize(vmin=vmin, vmax=vmax)
    for cell in cells:
        r = rows.index(str(cell["row"]))
        c = columns.index(str(cell["column"]))
        value = float(cell["value"])
        color = cmap(norm(value))
        rect = Rectangle((c, len(rows) - 1 - r), 1, 1, facecolor=color, edgecolor=panel.get("cell_edge", "white"), linewidth=0.4)
        gid = f"el.{safe_id(cell['element_id'])}"
        rect.set_gid(gid)
        ax.add_patch(rect)
        elements.append({
            "element_id": cell["element_id"], "panel_id": pid, "series_id": None,
            "kind": "heatmap_cell", "gid": gid, "locator": {"kind": "rect"},
            "row": str(cell["row"]), "column": str(cell["column"]), "row_index": r, "column_index": c,
            "value": value, "vmin": vmin, "vmax": vmax, "cmap": panel.get("cmap", "viridis"),
            "expected_rgba": [float(x) for x in color],
            "source": cell.get("source"), "entity": cell.get("entity"), "unit": cell.get("unit"),
            "uncertainty": cell.get("uncertainty"),
        })
        if panel.get("annotate", True):
            txt = ax.text(c + 0.5, len(rows) - 1 - r + 0.5, format(value, panel.get("value_format", ".3g")),
                          ha="center", va="center", fontsize=panel.get("annotation_fontsize", 8),
                          color=panel.get("annotation_color", "white" if norm(value) < 0.55 else "black"))
            txt.set_gid(f"value.{safe_id(cell['element_id'])}")
    ax.set_xlim(0, len(columns))
    ax.set_ylim(0, len(rows))
    ax.set_xticks([i + 0.5 for i in range(len(columns))])
    ax.set_xticklabels(columns)
    ax.set_yticks([i + 0.5 for i in range(len(rows))])
    ax.set_yticklabels(list(reversed(rows)))
    ax.set_aspect("equal")
    if cax is not None:
        stripes = int(panel.get("colorbar_stripes", 128))
        for i in range(stripes):
            level = vmin + (vmax - vmin) * (i + 0.5) / stripes
            cax.add_patch(Rectangle((0, i / stripes), 1, 1.0 / stripes,
                                    facecolor=cmap(norm(level)), edgecolor="none"))
        cax.set_xlim(0, 1)
        cax.set_ylim(0, 1)
        cax.set_xticks([])
        fractions = np.linspace(0, 1, 5)
        cax.set_yticks(fractions)
        cax.set_yticklabels([format(vmin + f * (vmax - vmin), panel.get("value_format", ".3g")) for f in fractions])
        cax.yaxis.tick_right()
        cax.yaxis.set_label_position("right")
        if panel.get("colorbar_label"):
            cax.set_ylabel(panel["colorbar_label"])
        for spine in cax.spines.values():
            spine.set_visible(False)
        cax.set_gid(f"colorbar.{safe_id(pid)}")
        for element in elements:
            if element["panel_id"] == pid and element["kind"] == "heatmap_cell":
                element["colorbar"] = {"kind": "vector_stripes", "stripes": stripes,
                                       "tick_audit": "not_checked"}
    return ({"labels": [str(c) for c in columns], "positions": [i + 0.5 for i in range(len(columns))]},
            {"labels": [str(r) for r in reversed(rows)], "positions": [i + 0.5 for i in range(len(rows))]})


# --------------------------------------------------------------------------
# SVG parsing + geometry audit
# --------------------------------------------------------------------------
PATH_TOKEN = re.compile(r"[AaCcHhLlMmQqSsTtVvZz]|-?\d*\.?\d+(?:[eE][+-]?\d+)?")
PATH_ARITY = {"M": 2, "L": 2, "C": 6, "Q": 4, "S": 4, "T": 2, "H": 1, "V": 1, "A": 7, "Z": 0}


def parse_path(d: str):
    tokens = PATH_TOKEN.findall(d or "")
    segments = []
    i = 0
    command = None
    while i < len(tokens):
        token = tokens[i]
        if re.fullmatch(r"[A-Za-z]", token):
            command = token.upper()
            i += 1
            if command == "Z":
                segments.append(("Z", []))
                continue
        if command is None:
            break
        arity = PATH_ARITY.get(command, 0)
        values = []
        for j in range(arity):
            if i + j < len(tokens):
                try:
                    values.append(float(tokens[i + j]))
                except ValueError:
                    pass
        i += arity
        if command in ("M", "L") and len(values) == 2:
            segments.append((command, values))
    return segments


def local_name(tag: str) -> str:
    # Comment nodes have a callable tag in ElementTree.
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def parse_svg_with_comments(svg_path: Path):
    # Matplotlib records the original mathtext (for example 10^{-1}) in an
    # XML comment. Retaining comments enables log-tick audits and makes
    # source-preserving edits less destructive.
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    return ET.parse(svg_path, parser=parser)


def build_svg_index(svg_path: Path):
    tree = parse_svg_with_comments(svg_path)
    root = tree.getroot()
    groups = {}
    duplicates = []
    texts = []
    for element in root.iter():
        if local_name(element.tag) == "text":
            texts.append(element)
        eid = element.attrib.get("id")
        if eid:
            if eid in groups:
                duplicates.append(eid)
            groups.setdefault(eid, element)
    view_box = [float(v) for v in (root.attrib.get("viewBox") or "0 0 0 0").split()]
    return tree, root, groups, duplicates, texts, view_box


def style_of(element) -> dict:
    style = {}
    for part in (element.attrib.get("style") or "").split(";"):
        if ":" in part:
            key, value = part.split(":", 1)
            style[key.strip()] = value.strip()
    for key in ("fill", "stroke"):
        if key in element.attrib:
            style[key] = element.attrib[key]
    return style


def rect_from_segments(segments):
    points = [v for cmd, v in segments if cmd in ("M", "L")]
    if len(points) < 4:
        return None
    xs = sorted({round(p[0], 6) for p in points})
    ys = sorted({round(p[1], 6) for p in points})
    # Zero-height bars and zero-width cells degenerate to a line or a point.
    # They are valid marks (value == baseline), not missing geometry.
    if len(xs) > 2 or len(ys) > 2 or not xs or not ys:
        return None
    return {"x0": xs[0], "x1": xs[-1], "y0": ys[0], "y1": ys[-1]}


def first_rect_in_group(group):
    for element in group.iter():
        if local_name(element.tag) == "path":
            rect = rect_from_segments(parse_path(element.attrib.get("d", "")))
            if rect:
                return rect, element
    return None, None


def axes_bbox_from_svg(axes_group):
    best = None
    best_area = -1.0
    for child in list(axes_group):
        if local_name(child.tag) != "g":
            continue
        cid = child.attrib.get("id", "")
        if not cid.startswith("patch_"):
            continue
        rect, path = first_rect_in_group(child)
        if not rect:
            continue
        area = (rect["x1"] - rect["x0"]) * (rect["y1"] - rect["y0"])
        if area > best_area:
            best, best_area = rect, area
    return best


def axes_svg_group(root, axes_index: int, svg_gid: str = None):
    targets = [t for t in (svg_gid, f"axes_{axes_index + 1}") if t]
    for target in targets:
        for element in root.iter():
            if element.attrib.get("id") == target:
                return element
    return None


def walk_without_defs(element):
    if local_name(element.tag) == "defs":
        return
    yield element
    for child in list(element):
        yield from walk_without_defs(child)


def tick_position(group, axis: str):
    """Tick marks are usually <use> instances of a marker defined in <defs>.

    Reading the marker definition's own path would return local coordinates near
    zero and silently corrupt the tick-position audit, so <use> is authoritative.
    """
    uses = [e for e in walk_without_defs(group)
            if local_name(e.tag) == "use" and "x" in e.attrib and "y" in e.attrib]
    if uses:
        return float(uses[0].attrib["x" if axis == "x" else "y"])
    for element in walk_without_defs(group):
        if local_name(element.tag) != "path":
            continue
        points = [v for cmd, v in parse_path(element.attrib.get("d", "")) if cmd in ("M", "L")]
        if len(points) >= 2:
            return points[0][0] if axis == "x" else points[0][1]
    return None


def parse_tick_value(label_text: str, mathtext: str | None):
    """Return (display_label, numeric_value) for plain or mathtext tick labels."""
    source = (mathtext or label_text).strip()
    source = source.replace("−", "-").replace("–", "-").replace(",", "")
    source = re.sub(r"\s+", "", source)
    if mathtext:
        source = source.replace("$", "")
        source = re.sub(r"\\mathdefault\{", "{", source)
        source = re.sub(r"\\[A-Za-z]+", lambda m: "e" if m.group(0) == "\\times" else "", source)
        # 10^{-1} / 10^3 / 2e3 after the TeX command cleanup above.
        source = re.sub(r"(\d+(?:\.\d+)?)\^\{([+-]?\d+)\}", r"\1e\2", source)
        source = re.sub(r"(\d+(?:\.\d+)?)\^([+-]?\d+)", r"\1e\2", source)
        source = source.replace("{", "").replace("}", "")
        source = source.replace("10e", "1e") if re.fullmatch(r"10e[+-]?\d+", source) else source
    superscripts = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")
    if any(c in source for c in "⁰¹²³⁴⁵⁶⁷⁸⁹⁻"):
        match = re.fullmatch(r"(10)([⁰¹²³⁴⁵⁶⁷⁸⁹⁻]+)", source)
        if match:
            source = "1e" + match.group(2).translate(superscripts)
    try:
        return source, float(source)
    except ValueError:
        return source, None


def tick_audit(axes_group, bbox, axis_info, axis: str):
    """Compare tick label numbers with the value implied by their SVG position."""
    results = []
    prefix = "xtick_" if axis == "x" else "ytick_"
    limits = axis_info["xlim" if axis == "x" else "ylim"]
    scale = axis_info["xscale" if axis == "x" else "yscale"]
    _, inverse = axis_transform(limits, scale)
    for group in axes_group.iter():
        if not group.attrib.get("id", "").startswith(prefix):
            continue
        tick_coord = tick_position(group, axis)
        label_text = None
        mathtext = None
        for element in group.iter():
            if element.tag is ET.Comment and element.text and "mathdefault" in element.text:
                mathtext = element.text.strip()
            elif local_name(element.tag) == "text":
                label_text = "".join(element.itertext()).strip()
        if tick_coord is None or not (label_text or mathtext):
            continue
        if axis == "x":
            fraction = (tick_coord - bbox["x0"]) / max(bbox["x1"] - bbox["x0"], 1e-9)
        else:
            fraction = (bbox["y1"] - tick_coord) / max(bbox["y1"] - bbox["y0"], 1e-9)
        implied = inverse(fraction)
        categories = (axis_info.get("categories") or {}).get(axis)
        if categories and categories.get("labels"):
            positions = categories.get("positions") or list(range(len(categories["labels"])))
            nearest = min(range(len(positions)), key=lambda i: abs(positions[i] - implied))
            expected = str(categories["labels"][nearest])
            offset = abs(positions[nearest] - implied)
            results.append({
                "label": label_text, "expected_category": expected,
                "position_implied_index": implied, "index_offset": offset,
                "state": "pass" if (label_text == expected and offset <= 1e-3) else "fail",
            })
            continue
        cleaned, labelled = parse_tick_value(label_text or "", mathtext)
        if labelled is None:
            results.append({"label": cleaned or label_text, "state": "categorical"})
            continue
        tolerance = max(abs(implied) * 1e-6, (abs(limits[1] - limits[0])) * 1e-6, 1e-9)
        results.append({
            "label": cleaned, "labelled_value": labelled, "position_implied_value": implied,
            "absolute_difference": abs(labelled - implied),
            "state": "pass" if abs(labelled - implied) <= max(tolerance, abs(labelled) * 1e-4) else "fail",
        })
    mismatches = [r for r in results if r.get("state") == "fail"]
    ratios = [r["labelled_value"] / r["position_implied_value"] for r in results
              if r.get("position_implied_value") not in (None, 0) and r.get("labelled_value") is not None]
    scale_suspect = None
    if ratios:
        positive = [r for r in ratios if r > 0]
        if positive:
            median_ratio = sorted(positive)[len(positive) // 2]
            if all(abs(r / median_ratio - 1) < 1e-3 for r in positive) and abs(median_ratio - 1) > 1e-3:
                scale_suspect = median_ratio
    return {"ticks": results, "mismatch_count": len(mismatches), "consistent_label_scale_factor": scale_suspect}


def audit(run: Run, svg_path: Path = None) -> bool:
    svg_path = svg_path or run.workdir / "figure.spec.svg"
    mapping = run.mapping or read_json(run.workdir / "mapping.spec.json")
    tree, root, groups, duplicates, texts, view_box = build_svg_index(svg_path)
    checks = []
    element_results = []

    def add(check_id, state, **detail):
        entry = {"check_id": check_id, "state": state}
        entry.update(detail)
        checks.append(entry)

    add("svg_parseable", "pass", root=local_name(root.tag))
    add("unique_element_ids", "fail" if duplicates else "pass", duplicates=sorted(set(duplicates)))
    add("text_remains_editable", "pass" if texts else "fail", text_nodes=len(texts),
        note="matplotlib svg.fonttype=none keeps <text>; no glyph outlining")
    raster = [e for e in root.iter() if local_name(e.tag) == "image"]
    add("no_embedded_raster", "pass" if not raster else "fail", raster_nodes=len(raster))

    axes_svg = {}
    bbox_mismatches = []
    for pid, info in mapping["axes"].items():
        group = axes_svg_group(root, info["axes_index"], info.get("svg_gid"))
        if group is None:
            bbox_mismatches.append({"panel_id": pid, "error": "axes group missing"})
            continue
        bbox = axes_bbox_from_svg(group)
        if bbox is None:
            bbox_mismatches.append({"panel_id": pid, "error": "axes rectangle not found"})
            continue
        axes_svg[pid] = {"group": group, "bbox": bbox}
        expected = info["mpl_bbox_svg"]
        deviation = max(abs(bbox[k] - expected[k]) for k in ("x0", "x1", "y0", "y1"))
        if deviation > 0.75:
            bbox_mismatches.append({"panel_id": pid, "max_abs_deviation_pt": deviation})
    add("axes_bbox_consistency", "fail" if bbox_mismatches else "pass", mismatches=bbox_mismatches,
        note="SVG-parsed axes rectangle compared with renderer-reported axes extent")

    def inverse_for(pid, axis):
        info = mapping["axes"][pid]
        bbox = axes_svg[pid]["bbox"]
        limits = info["xlim" if axis == "x" else "ylim"]
        scale = info["xscale" if axis == "x" else "yscale"]
        _, inverse = axis_transform(limits, scale)
        if axis == "x":
            return lambda coord: inverse((coord - bbox["x0"]) / max(bbox["x1"] - bbox["x0"], 1e-12))
        return lambda coord: inverse((bbox["y1"] - coord) / max(bbox["y1"] - bbox["y0"], 1e-12))

    def forward_for(pid, axis):
        info = mapping["axes"][pid]
        bbox = axes_svg[pid]["bbox"]
        limits = info["xlim" if axis == "x" else "ylim"]
        scale = info["xscale" if axis == "x" else "yscale"]
        forward, _ = axis_transform(limits, scale)
        if axis == "x":
            return lambda value: bbox["x0"] + forward(value) * (bbox["x1"] - bbox["x0"])
        return lambda value: bbox["y1"] - forward(value) * (bbox["y1"] - bbox["y0"])

    missing_gids = []
    clipped = []
    for element in mapping["elements"]:
        pid = element["panel_id"]
        kind = element["kind"]
        record = {"element_id": element["element_id"], "kind": kind, "panel_id": pid}
        group = groups.get(element["gid"])
        if group is None:
            missing_gids.append(element["element_id"])
            record["state"] = "missing_gid"
            element_results.append(record)
            continue
        if kind in ("annotation", "legend_label"):
            found = ["".join(t.itertext()).strip() for t in group.iter() if local_name(t.tag) == "text"]
            record["expected_text"] = element.get("text")
            record["svg_texts"] = found
            record["state"] = "pass" if element.get("text") in found else "fail"
            element_results.append(record)
            continue
        if pid not in axes_svg:
            record["state"] = "no_axes"
            element_results.append(record)
            continue
        inv_y = inverse_for(pid, "y")
        fwd_y = forward_for(pid, "y")
        bbox = axes_svg[pid]["bbox"]
        locator = element.get("locator", {})
        try:
            if kind in ("bar", "heatmap_cell", "boxplot"):
                rect, path = first_rect_in_group(group)
                if kind == "boxplot":
                    points = []
                    for el in group.iter():
                        if local_name(el.tag) == "path":
                            points.extend([v for cmd, v in parse_path(el.attrib.get("d", "")) if cmd in ("M", "L")])
                    if points:
                        ys = [p[1] for p in points]
                        rect = {"x0": min(p[0] for p in points), "x1": max(p[0] for p in points),
                                "y0": min(ys), "y1": max(ys)}
                if rect is None:
                    record["state"] = "geometry_not_found"
                else:
                    top_value = inv_y(rect["y0"])
                    bottom_value = inv_y(rect["y1"])
                    record["svg_rect_pt"] = rect
                    if kind == "bar":
                        expected_baseline = float(element.get("baseline", 0.0))
                        source_value = float(element["value"])
                        if source_value >= expected_baseline:
                            recovered_value, recovered_baseline = top_value, bottom_value
                        else:
                            recovered_value, recovered_baseline = bottom_value, top_value
                        record["source_value"] = source_value
                        record["recovered_value"] = recovered_value
                        record["source_baseline"] = expected_baseline
                        record["baseline_value"] = recovered_baseline
                        error = abs(recovered_value - source_value)
                        baseline_error = abs(recovered_baseline - expected_baseline)
                        scale = max(abs(source_value), abs(expected_baseline), 1e-12)
                        record["relative_error"] = error / scale
                        record["baseline_absolute_error"] = baseline_error
                        tolerance = max(1e-6, scale * 1e-5)
                        record["state"] = "pass" if error <= tolerance and baseline_error <= tolerance else "fail"
                    elif kind == "boxplot":
                        record["recovered_q1"] = bottom_value
                        record["recovered_q3"] = top_value
                        record["source_q1"] = element["q1"]
                        record["source_q3"] = element["q3"]
                        span = max(abs(element["q3"] - element["q1"]), 1e-9)
                        err = max(abs(top_value - element["q3"]), abs(bottom_value - element["q1"]))
                        record["normalized_error"] = err / span
                        record["state"] = "pass" if err / span < 1e-4 else "fail"
                    else:
                        record["recovered_top"] = top_value
                        record["recovered_bottom"] = bottom_value
                        record["state"] = "pass"
                        fill = style_of(path).get("fill") if path is not None else None
                        expected = element.get("expected_rgba")
                        if fill and expected:
                            rgb = tuple(int(round(c * 255)) for c in expected[:3])
                            match = re.fullmatch(r"#([0-9a-fA-F]{6})", fill)
                            if match:
                                actual = tuple(int(match.group(1)[i:i + 2], 16) for i in (0, 2, 4))
                                record["expected_rgb"] = rgb
                                record["svg_rgb"] = actual
                                delta = max(abs(a - b) for a, b in zip(rgb, actual))
                                record["color_channel_max_delta"] = delta
                                record["state"] = "pass" if delta <= 2 else "fail"
                            else:
                                record["state"] = "not_checked"
                                record["note"] = f"unparsed fill {fill}"
            elif kind in ("line", "scatter"):
                coords = []
                if kind == "line":
                    for el in group.iter():
                        if local_name(el.tag) == "path":
                            coords = [v for cmd, v in parse_path(el.attrib.get("d", "")) if cmd in ("M", "L")]
                            break
                else:
                    for el in group.iter():
                        if local_name(el.tag) == "use":
                            coords.append([float(el.attrib.get("x", "nan")), float(el.attrib.get("y", "nan"))])
                index = int(locator.get("index", 0))
                if index >= len(coords):
                    record["state"] = "geometry_not_found"
                    record["vertices_found"] = len(coords)
                else:
                    x_pt, y_pt = coords[index]
                    inv_x = inverse_for(pid, "x")
                    record["recovered_x"] = inv_x(x_pt)
                    record["source_x"] = element.get("x")
                    record["source_value"] = element["value"]
                    record["recovered_value"] = inv_y(y_pt)
                    err_y = abs(record["recovered_value"] - element["value"])
                    err_x = abs(record["recovered_x"] - float(element["x"]))
                    record["absolute_error_y"] = err_y
                    record["absolute_error_x"] = err_x
                    lim = mapping["axes"][pid]
                    tol_y = max(abs(lim["ylim"][1] - lim["ylim"][0]) * 1e-5, 1e-9)
                    tol_x = max(abs(lim["xlim"][1] - lim["xlim"][0]) * 1e-5, 1e-9)
                    record["state"] = "pass" if err_y <= tol_y and err_x <= tol_x else "fail"
                    if not (bbox["x0"] - 0.5 <= x_pt <= bbox["x1"] + 0.5 and bbox["y0"] - 0.5 <= y_pt <= bbox["y1"] + 0.5):
                        clipped.append(element["element_id"])
            if element.get("error") and element.get("error_locator"):
                loc = element["error_locator"]
                err_group = groups.get(loc["gid"])
                if err_group is None:
                    record["error_bar_state"] = "missing_gid"
                else:
                    paths = [el for el in err_group.iter() if local_name(el.tag) == "path"]
                    idx = int(loc.get("index", 0))
                    if idx < len(paths):
                        pts = [v for cmd, v in parse_path(paths[idx].attrib.get("d", "")) if cmd in ("M", "L")]
                        if len(pts) >= 2:
                            values = sorted(inv_y(p[1]) for p in pts)
                            half_span = (values[-1] - values[0]) / 2.0
                            record["source_error"] = float(element["error"])
                            record["recovered_error"] = half_span
                            record["error_absolute_difference"] = abs(half_span - float(element["error"]))
                            tol = max(abs(float(element["error"])) * 1e-4, 1e-7)
                            record["error_bar_state"] = "pass" if abs(half_span - float(element["error"])) <= tol else "fail"
        except Exception as exc:  # audit failure must be reported, not swallowed
            record["state"] = "audit_error"
            record["error"] = f"{type(exc).__name__}: {exc}"
        element_results.append(record)

    add("mapped_gids_present", "fail" if missing_gids else "pass", missing=missing_gids)
    geometry_failures = [r for r in element_results
                         if r["kind"] not in ("annotation", "legend_label")
                         and r.get("state") in (
                             "fail", "audit_error", "geometry_not_found", "missing_gid", "no_axes")]
    for kind, check_id in (("legend_label", "legend_series_labels_match"),
                           ("annotation", "annotations_match_source")):
        subset = [r for r in element_results if r["kind"] == kind]
        bad = [r for r in subset if r.get("state") != "pass"]
        add(check_id, "fail" if bad else ("pass" if subset else "not_checked"),
            checked=len(subset), failures=bad[:20],
            note="text recovered from the final SVG is compared with the declared label/annotation")
    numeric_states = {"pass", "fail"}
    numeric_checked = [r for r in element_results
                       if r["kind"] in ("bar", "line", "scatter", "boxplot", "heatmap_cell")
                       and r.get("state") in numeric_states]
    if not mapping["elements"]:
        geometry_state = "fail"
        geometry_reason = "no mapped elements were produced"
    elif geometry_failures:
        geometry_state = "fail"
        geometry_reason = "one or more elements failed or could not be audited"
    elif not numeric_checked:
        geometry_state = "not_checked"
        geometry_reason = "no numeric geometry was recovered; an empty audit is not a pass"
    else:
        geometry_state = "pass"
        geometry_reason = None
    add("geometry_matches_source", geometry_state,
        elements_mapped=len(element_results), numeric_elements_audited=len(numeric_checked),
        failures=geometry_failures[:40], reason=geometry_reason,
        method="inverse coordinate transform derived from SVG axes rectangle and realized axis limits")
    error_failures = [r["element_id"] for r in element_results if r.get("error_bar_state") == "fail"]
    error_checked = [r for r in element_results if r.get("error_bar_state") in ("pass", "fail")]
    error_missing = [r["element_id"] for r in element_results if r.get("error_bar_state") == "missing_gid"]
    error_state = "fail" if (error_failures or error_missing) else ("pass" if error_checked else "not_checked")
    add("error_bars_match_source", error_state, failures=error_failures, missing=error_missing,
        error_bars_audited=len(error_checked),
        note="vertical error path endpoints recovered from SVG; error meaning is reported separately, not recomputed")
    add("marks_within_axes", "fail" if clipped else "pass", clipped_elements=clipped)

    tick_reports = {}
    tick_bad = []
    scale_suspects = []
    for pid, payload in axes_svg.items():
        info = mapping["axes"][pid]
        tick_reports[pid] = {
            "x": tick_audit(payload["group"], payload["bbox"], info, "x"),
            "y": tick_audit(payload["group"], payload["bbox"], info, "y"),
        }
        for axis in ("x", "y"):
            report = tick_reports[pid][axis]
            if report["mismatch_count"]:
                tick_bad.append({"panel_id": pid, "axis": axis, "mismatches": report["mismatch_count"]})
            if report["consistent_label_scale_factor"]:
                scale_suspects.append({"panel_id": pid, "axis": axis,
                                       "factor": report["consistent_label_scale_factor"]})
    numeric_ticks = sum(
        1 for panel_report in tick_reports.values() for axis in ("x", "y")
        for tick in panel_report[axis]["ticks"] if tick.get("state") in ("pass", "fail"))
    tick_state = "fail" if tick_bad else ("pass" if numeric_ticks else "not_checked")
    add("tick_labels_match_position", tick_state, problems=tick_bad,
        ticks_audited=numeric_ticks, panels=tick_reports)
    add("axis_unit_scale_consistency", "fail" if scale_suspects else "pass", suspects=scale_suspects,
        note="a constant non-unit label/position ratio indicates a magnitude or unit-conversion error")

    glyph = glyph_audit(texts, mapping.get("font_families_requested") or [])
    add("font_glyph_coverage", glyph["state"], **{k: v for k, v in glyph.items() if k != "state"})
    layout = layout_audit(texts, view_box)
    add("labels_inside_canvas", layout["state"], **{k: v for k, v in layout.items() if k != "state"})

    run.validation = {
        "schema_version": "sbfc-validation/v1",
        "audited_svg": svg_path.name,
        "svg_sha256": sha256_file(svg_path),
        "generated_at": utc_now(),
        "checks": checks,
        "element_results": element_results,
        "scientific_judgement": "not_evaluated_by_script",
        "human_confirmation": "not_performed",
        "notes": [
            "Geometry, labels and encodings are checked against the exported SVG; scientific meaning remains for native/LLM judgement.",
            "Checks absent from this report were not run; none are implicitly promoted to pass.",
        ],
    }
    atomic_json(run.outdir / ARTIFACT_NAMES["validation"], run.validation)
    atomic_json(run.outdir / ARTIFACT_NAMES["mapping"], mapping)
    failed = [c["check_id"] for c in checks if c["state"] == "fail"]
    run.log("audited", svg=str(svg_path), checks=len(checks), failed=failed)
    return not failed


def glyph_audit(texts, families):
    try:
        from matplotlib import font_manager as fm
        from matplotlib.ft2font import FT2Font
    except Exception as exc:
        return {"state": "not_checked", "reason": f"matplotlib font tools unavailable: {exc}"}
    resolved = None
    fallback_used = False
    for family in families or ["DejaVu Sans"]:
        try:
            resolved = fm.findfont(fm.FontProperties(family=family), fallback_to_default=False)
            break
        except Exception:
            continue
    if resolved is None:
        resolved = fm.findfont(fm.FontProperties(family="DejaVu Sans"))
        fallback_used = True
    try:
        font = FT2Font(resolved)
    except Exception as exc:
        return {"state": "not_checked", "reason": str(exc), "font_file": resolved}
    missing = {}
    for text in texts:
        content = "".join(text.itertext())
        for char in content:
            if ord(char) < 128 or char.isspace():
                continue
            try:
                if font.get_char_index(ord(char)) == 0:
                    missing.setdefault(char, 0)
                    missing[char] += 1
            except Exception:
                missing.setdefault(char, 0)
                missing[char] += 1
    return {
        "state": "fail" if missing else "pass",
        "font_file": resolved,
        "font_family_fallback_used": fallback_used,
        "requested_families": families,
        "uncovered_characters": {f"U+{ord(c):04X}": {"character": c, "occurrences": n} for c, n in sorted(missing.items())},
        "note": "Coverage is tested against the font actually resolved for the SVG text; missing glyphs indicate tofu risk.",
    }


def layout_audit(texts, view_box):
    problems = []
    if len(view_box) == 4:
        x0, y0, x1, y1 = view_box[0], view_box[1], view_box[0] + view_box[2], view_box[1] + view_box[3]
        for text in texts:
            try:
                x = float(text.attrib.get("x", "nan"))
                y = float(text.attrib.get("y", "nan"))
            except ValueError:
                continue
            if math.isfinite(x) and math.isfinite(y) and not (x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1):
                problems.append({"text": "".join(text.itertext())[:60], "x": x, "y": y})
    return {"state": "fail" if problems else "pass", "outside_canvas": problems[:40],
            "note": "Anchor positions are checked against viewBox; detailed glyph-level overlap requires visual inspection."}


# --------------------------------------------------------------------------
# source-preserving edit + final exports
# --------------------------------------------------------------------------
def apply_edits(svg_in: Path, svg_out: Path, edits: list):
    tree = parse_svg_with_comments(svg_in)
    root = tree.getroot()
    by_id = {}
    for element in root.iter():
        if element.attrib.get("id"):
            by_id[element.attrib["id"]] = element
    applied = []
    for index, edit in enumerate(edits or []):
        gid = edit.get("gid") or edit.get("target_gid")
        entry = {"index": index, "gid": gid, "operation": edit}
        node = by_id.get(gid)
        if node is None:
            entry["state"] = "target_not_found"
            applied.append(entry)
            continue
        if edit.get("set_text") is not None:
            targets = [node] if local_name(node.tag) == "text" else [e for e in node.iter() if local_name(e.tag) == "text"]
            before = ["".join(t.itertext()) for t in targets]
            for target in targets:
                target.text = str(edit["set_text"])
                for child in list(target):
                    target.remove(child)
            entry["before_text"] = before
            entry["after_text"] = str(edit["set_text"])
        if edit.get("set_style"):
            for key, value in edit["set_style"].items():
                targets = [node] if local_name(node.tag) != "g" else list(node.iter())
                for target in targets:
                    style = style_of(target)
                    entry.setdefault("before_style", {})[key] = style.get(key)
                    style[key] = str(value)
                    target.attrib["style"] = "; ".join(f"{k}: {v}" for k, v in style.items())
        for key, value in (edit.get("set_attributes") or {}).items():
            entry.setdefault("before_attributes", {})[key] = node.attrib.get(key)
            node.attrib[key] = str(value)
        entry["state"] = "applied"
        applied.append(entry)
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    svg_out.parent.mkdir(parents=True, exist_ok=True)
    tree.write(svg_out, encoding="utf-8", xml_declaration=True)
    return applied


def export(run: Run) -> bool:
    spec = run.spec
    figure = run.mapping["figure"]
    dpi = int(spec.get("exports", {}).get("dpi", figure["dpi"]))
    formats = [f.lower() for f in (spec.get("exports", {}).get("formats") or ["svg", "pdf", "png"])]
    final_svg = run.outdir / ARTIFACT_NAMES["svg"]
    edits = []
    if run.args.edit:
        edits = read_json(Path(run.args.edit))
        if isinstance(edits, dict):
            edits = edits.get("edits", [])
    if edits:
        applied = apply_edits(run.workdir / "figure.spec.svg", final_svg, edits)
        run.log("source_preserving_edit", edits=applied,
                note="XML nodes not matched by gid are preserved; exports are regenerated from this edited SVG")
        # Re-audit the final edited SVG, never the pre-edit one.
        run.validation = None
        audit(run, final_svg)
    else:
        final_svg.write_bytes((run.workdir / "figure.spec.svg").read_bytes())
        run.log("svg_finalized", edits=0)
    run.final_svg = final_svg
    run.artifacts["editable_source"] = artifact_record(final_svg, "image/svg+xml", "layered editable vector source with per-element gid")

    stale = []
    failures = []
    if edits:
        if not module_available("cairosvg"):
            for fmt in ("pdf", "png"):
                if fmt in formats:
                    stale.append(fmt)
            run.add_uncertainty("runtime_export_failure",
                                "The SVG was edited but CairoSVG is unavailable, so PDF/PNG could not be regenerated from the final source.",
                                missing_dependency="cairosvg")
        else:
            import cairosvg
            if "pdf" in formats:
                try:
                    target = run.outdir / ARTIFACT_NAMES["pdf"]
                    cairosvg.svg2pdf(url=str(final_svg), write_to=str(target))
                    run.artifacts["pdf"] = artifact_record(target, "application/pdf", "rendered from final SVG")
                except Exception as exc:
                    failures.append({"format": "pdf", "error": f"{type(exc).__name__}: {exc}"})
            if "png" in formats:
                try:
                    target = run.outdir / ARTIFACT_NAMES["png"]
                    cairosvg.svg2png(url=str(final_svg), write_to=str(target), dpi=dpi)
                    stamp_png_dpi(target, dpi)
                    run.artifacts["png"] = artifact_record(target, "image/png", "rendered from final SVG")
                except Exception as exc:
                    failures.append({"format": "png", "error": f"{type(exc).__name__}: {exc}"})
    else:
        if "pdf" in formats or "png" in formats:
            # Re-render from the same SVG even without edits, keeping one source of truth.
            if module_available("cairosvg"):
                import cairosvg
                try:
                    if "pdf" in formats:
                        target = run.outdir / ARTIFACT_NAMES["pdf"]
                        cairosvg.svg2pdf(url=str(final_svg), write_to=str(target))
                        run.artifacts["pdf"] = artifact_record(target, "application/pdf", "rendered from final SVG")
                    if "png" in formats:
                        target = run.outdir / ARTIFACT_NAMES["png"]
                        cairosvg.svg2png(url=str(final_svg), write_to=str(target), dpi=dpi)
                        stamp_png_dpi(target, dpi)
                        run.artifacts["png"] = artifact_record(target, "image/png", "rendered from final SVG")
                except Exception as exc:
                    failures.append({"format": "svg_export", "error": f"{type(exc).__name__}: {exc}"})
            else:
                run.add_uncertainty("missing_dependency",
                                    "CairoSVG unavailable; using PDF/PNG saved from the same unedited Matplotlib figure object as the SVG.",
                                    consequence="previews share the SVG's figure object but are not re-parsed from the SVG file")
                for fmt in ("pdf", "png"):
                    source = getattr(run, "work_exports", {}).get(fmt)
                    if fmt in formats and source and Path(source).exists():
                        target = run.outdir / ARTIFACT_NAMES[fmt]
                        target.write_bytes(Path(source).read_bytes())
                        if fmt == "png":
                            stamp_png_dpi(target, dpi)
                        run.artifacts[fmt] = artifact_record(
                            target, "application/pdf" if fmt == "pdf" else "image/png",
                            "same-figure Matplotlib export; SVG unedited")
                    elif fmt in formats:
                        failures.append({"format": fmt, "error": "same-figure fallback export is unavailable"})
    for fmt in stale:
        run.exports[fmt] = {"state": "stale", "reason": "source edited but export could not be refreshed"}
    for failure in failures:
        run.exports[failure["format"]] = {"state": "failed", **failure}
        run.add_uncertainty("runtime_export_failure", failure["error"], format=failure["format"])
    for key in ("pdf", "png"):
        if key in run.artifacts:
            run.exports[key] = export_checks(run, key, run.outdir / run.artifacts[key]["path"], dpi)
    failed_checks = [key for key, record in run.exports.items() if record.get("state") == "fail"]
    unverified = [key for key, record in run.exports.items() if record.get("state") == "not_checked"]
    run.log("exported", exports=run.exports, stale=stale, failures=failures,
            failed_checks=failed_checks, unverified=unverified)
    return not failures and not stale and not failed_checks


def stamp_png_dpi(path: Path, dpi: int):
    if not module_available("PIL"):
        return
    from PIL import Image

    with Image.open(path) as image:
        image.save(path, dpi=(dpi, dpi))


def artifact_record(path: Path, mime: str, role: str):
    return {"path": path.name, "absolute_path": str(path), "mime": mime, "role": role,
            "bytes": path.stat().st_size, "sha256": sha256_file(path)}


def pdf_object_bytes(blob: bytes) -> bytes:
    """Include decoded PDF object streams so page/font markers are visible.

    Cairo may place /Type /Page and /MediaBox only inside a Flate-compressed
    /ObjStm. Content streams are deliberately not scanned as document objects.
    """
    parts = [blob]
    for match in re.finditer(rb"stream\r?\n", blob):
        context = blob[max(0, match.start() - 600):match.start()]
        if b"/ObjStm" not in context:
            continue
        end = blob.find(b"endstream", match.end())
        if end < 0:
            continue
        try:
            parts.append(zlib.decompress(blob[match.end():end].rstrip(b"\r\n")))
        except zlib.error:
            continue
    return b"\n".join(parts)


def export_checks(run: Run, kind: str, path: Path, dpi: int):
    result = {"state": "pass", "path": path.name, "source_svg_sha256": sha256_file(run.final_svg)}
    if kind == "png":
        if not module_available("PIL"):
            return {**result, "state": "not_checked", "reason": "Pillow unavailable; PNG was written but not decoded"}
        from PIL import Image
        try:
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                width, height = image.size
                expected_w = round(run.mapping["figure"]["width_in"] * dpi)
                expected_h = round(run.mapping["figure"]["height_in"] * dpi)
                result.update({
                    "pixels": [width, height], "expected_pixels": [expected_w, expected_h],
                    "dpi_metadata": image.info.get("dpi"), "mode": image.mode,
                })
                if abs(width - expected_w) > 2 or abs(height - expected_h) > 2:
                    result["state"] = "fail"
                    result["reason"] = "pixel dimensions differ from requested size and DPI"
        except Exception as exc:
            return {**result, "state": "fail", "reason": f"PNG decode failed: {exc}"}
    else:
        blob = path.read_bytes()
        objects = pdf_object_bytes(blob)
        result["pdf_header"] = blob[:8].decode("latin-1", "replace")
        result["page_objects"] = len(re.findall(rb"/Type\s*/Page[^s]", objects))
        result["embedded_font_markers"] = len(re.findall(rb"/FontFile[23]?", objects))
        media = re.search(rb"/MediaBox\s*\[([^\]]+)\]", objects)
        result["media_box"] = media.group(1).decode("latin-1") if media else None
        if not blob.startswith(b"%PDF"):
            result["state"] = "fail"
            result["reason"] = "missing %PDF header"
        elif result["page_objects"] < 1:
            result["state"] = "fail"
            result["reason"] = "no page object found"
        result["font_embedding"] = "embedded_font_program_detected" if result["embedded_font_markers"] else "not_confirmed"
        if not result["embedded_font_markers"] and result["state"] == "pass":
            svg_text = run.final_svg.read_text(encoding="utf-8")
            if "<text" in svg_text:
                result["state"] = "not_checked"
                result["reason"] = "PDF contains text but no embedded font-program marker was detected"
    return result


# --------------------------------------------------------------------------
# finalize
# --------------------------------------------------------------------------
def finalize(run: Run, spec_ok: bool, audit_ok: bool, export_ok: bool):
    critical_uncertainty = [u for u in run.uncertainty if u["kind"] in ("unsupported_capability", "runtime_export_failure")]
    if run.errors or critical_uncertainty or not spec_ok or not export_ok:
        run.status = "failed" if run.errors and not run.artifacts else "partial"
    elif audit_ok:
        run.status = "complete"
    else:
        run.status = "partial"
        run.add_uncertainty("validation_failed", "One or more artifact checks failed; see validation.json.",
                            failed_checks=run.validation_summary().get("failed_check_ids"))
    if run.validation:
        for check in run.validation.get("checks", []):
            if check["check_id"] == "geometry_matches_source" and check["state"] != "pass":
                run.status = "partial"
                run.add_uncertainty("validation_incomplete",
                                    "Numeric geometry was not fully verified against the exported SVG.",
                                    detail=check.get("reason"))
    unverified_exports = [key for key, record in run.exports.items() if record.get("state") == "not_checked"]
    if unverified_exports:
        if run.status != "failed":
            run.status = "partial"
        run.add_uncertainty("export_not_verified",
                            "One or more requested exports exists but could not be fully verified.",
                            formats=unverified_exports)
    if run.contract["fields"]:
        missing = [f["name"] for f in run.contract["fields"]
                   if f.get("required", True) and run.contract_values().get(f["name"]) is None]
        if missing:
            run.status = "partial" if run.status == "complete" else run.status
            run.add_uncertainty("contract_incomplete", "Required contract values were not supplied.", fields=missing)
    # Write the last change record before hashing artifacts: hashing the change
    # log first and appending to it afterwards would invalidate its own digest.
    run.log("finalized", status=run.status,
            status_input={"spec_ok": spec_ok, "audit_ok": audit_ok, "export_ok": export_ok})
    for name, key in (("mapping", "data_element_mapping"), ("validation", "validation_report"),
                      ("changes", "change_records")):
        path = run.outdir / ARTIFACT_NAMES[name]
        if path.exists():
            run.artifacts[key] = artifact_record(path, "application/json", key)
    run.checkpoint("finalized")


def capabilities(run: Run):
    caps = {
        "python": sys.version.split()[0],
        "numpy": module_available("numpy"),
        "matplotlib": module_available("matplotlib"),
        "cairosvg": module_available("cairosvg"),
        "Pillow": module_available("PIL"),
        "openpyxl": module_available("openpyxl"),
        "python-pptx": module_available("pptx"),
    }
    if module_available("matplotlib"):
        import matplotlib
        caps["matplotlib_version"] = matplotlib.__version__
    atomic_json(run.workdir / "capabilities.json", caps)
    run.log("capabilities", **caps)
    return caps


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case")
    parser.add_argument("--materials")
    parser.add_argument("--spec")
    parser.add_argument("--edit")
    parser.add_argument("--workdir", default="/app/work")
    parser.add_argument("--outdir", default="/app/output")
    parser.add_argument("--stage", default="all",
                        choices=["capabilities", "validate-spec", "render", "audit", "export", "finalize", "all"])
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    run = Run(args)
    spec_ok = audit_ok = export_ok = False
    try:
        capabilities(run)
        load_case(run)
        run.checkpoint("case_loaded")
        if args.stage == "capabilities":
            return 0
        if not args.spec:
            raise ValueError("--spec is required for every stage except capabilities")
        run.spec = read_json(Path(args.spec))
        run.log("spec_loaded", spec=str(args.spec))
        spec_ok = validate_spec(run)
        run.checkpoint("spec_validated")
        if not spec_ok:
            run.status = "failed"
            run.validation = {"checks": [{"check_id": "spec_valid", "state": "fail", "errors": run.errors}],
                              "warnings": run.warnings}
            atomic_json(run.outdir / ARTIFACT_NAMES["validation"], run.validation)
            run.checkpoint("spec_rejected")
            return 2
        if args.stage == "validate-spec":
            run.status = "partial"
            run.checkpoint("validate_spec_only")
            return 0
        render(run)
        run.artifacts["spec_svg_work_copy"] = {"path": str(run.workdir / "figure.spec.svg"), "role": "pre-edit working source"}
        run.checkpoint("rendered")
        audit_ok = audit(run)
        run.checkpoint("audited")
        if args.stage in ("render", "audit"):
            run.status = "partial"
            run.checkpoint(args.stage)
            return 0 if audit_ok else 3
        export_ok = export(run)
        # export() re-audits an edited final SVG. Final status must use that
        # report, not the pre-edit audit result.
        if isinstance(run.validation, dict) and run.validation.get("checks"):
            audit_ok = not any(c.get("state") == "fail" for c in run.validation["checks"])
        finalize(run, spec_ok, audit_ok, export_ok)
        print(json.dumps({
            "status": run.status,
            "outdir": str(run.outdir),
            "artifacts": sorted(run.artifacts),
            "validation": run.validation_summary(),
            "uncertainty_count": len(run.uncertainty),
        }, ensure_ascii=False, indent=2))
        return 0 if run.status == "complete" else (3 if run.status == "partial" else 2)
    except Exception as exc:
        run.errors.append({"code": "unhandled_exception", "error": f"{type(exc).__name__}: {exc}",
                           "traceback": traceback.format_exc(limit=8)})
        run.add_uncertainty("runtime_failure", f"{type(exc).__name__}: {exc}", stage=run.stage_done)
        run.status = "failed" if not run.artifacts else "partial"
        try:
            run.log("failed", error=str(exc))
            run.checkpoint("failed")
        except Exception:
            pass
        print(json.dumps({"status": run.status, "error": str(exc),
                          "result": str(run.outdir / "result.json")}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

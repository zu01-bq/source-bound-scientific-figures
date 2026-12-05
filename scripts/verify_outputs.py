#!/usr/bin/env python3
"""Independent post-hoc verification of a figure_pipeline output directory.

Runs in a fresh process, re-opens every deliverable, checks hashes and contract
coverage, and re-audits the final SVG into a temporary directory so that the
recorded report cannot simply be trusted at face value.

Exit code 0 = all critical checks pass; 3 = partial/non-critical issues;
2 = verification failure or unreadable deliverables.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_pipeline():
    module_path = Path(__file__).with_name("figure_pipeline.py")
    spec = importlib.util.spec_from_file_location("sbfc_pipeline", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outdir", default="/app/output")
    parser.add_argument("--case")
    parser.add_argument("--report", default="verification.json")
    parser.add_argument("--no-deep", action="store_true", help="skip the fresh SVG re-audit")
    args = parser.parse_args()
    outdir = Path(args.outdir)
    checks = []

    def add(cid, state, **detail):
        checks.append({"check_id": cid, "state": state, **detail})

    result_path = outdir / "result.json"
    if not result_path.exists():
        add("result_json_exists", "fail", path=str(result_path))
        report = {"state": "fail", "checks": checks}
        (outdir / args.report).write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
        return 2
    result = json.loads(result_path.read_text(encoding="utf-8"))
    add("result_json_exists", "pass")
    add("status_declared", "pass" if result.get("status") in ("complete", "partial", "failed") else "fail",
        status=result.get("status"))

    pipeline = load_pipeline()
    contract_fields = []
    if args.case and Path(args.case).exists():
        case = json.loads(Path(args.case).read_text(encoding="utf-8-sig"))
        _, raw = pipeline.find_contract(case)
        contract_fields = pipeline.parse_contract(raw)
        expected_case_id = case.get("case_id") or case.get("id")
        add("case_id_matches", "pass" if result.get("case_id") == expected_case_id else "fail",
            expected=expected_case_id, actual=result.get("case_id"))
    missing = [f["name"] for f in contract_fields if f["name"] not in result]
    null_required = [f["name"] for f in contract_fields
                     if f.get("required", True) and result.get(f["name"]) is None]
    add("contract_fields_present", "fail" if missing else "pass", missing=missing,
        fields_checked=len(contract_fields))
    add("contract_values_non_null", "pass" if not null_required else "fail", null_required=null_required)

    artifacts = result.get("artifacts") or {}
    hash_problems = []
    for key, record in artifacts.items():
        if not isinstance(record, dict) or not record.get("path"):
            continue
        candidate = Path(record.get("absolute_path") or "") if record.get("absolute_path") else outdir / record["path"]
        if not candidate.exists():
            candidate = outdir / Path(record["path"]).name
        if not candidate.exists():
            hash_problems.append({"artifact": key, "problem": "missing", "path": record["path"]})
            continue
        if record.get("sha256") and sha256_file(candidate) != record["sha256"]:
            hash_problems.append({"artifact": key, "problem": "sha256_mismatch", "path": candidate.name})
    add("artifact_hashes_match", "fail" if hash_problems else "pass", problems=hash_problems)

    svg_path = outdir / "figure.svg"
    svg_ok = svg_path.exists()
    text_nodes = 0
    raster_nodes = 0
    if svg_ok:
        try:
            root = ET.parse(svg_path).getroot()
            for element in root.iter():
                tag = element.tag.rsplit("}", 1)[-1]
                text_nodes += tag == "text"
                raster_nodes += tag == "image"
            add("svg_editable_text", "pass" if text_nodes else "fail", text_nodes=text_nodes)
            add("svg_without_raster", "pass" if not raster_nodes else "fail", raster_nodes=raster_nodes)
        except ET.ParseError as exc:
            add("svg_parseable", "fail", error=str(exc))
            svg_ok = False
    else:
        add("svg_exists", "fail")

    exports = result.get("exports") or {}
    stale = [k for k, v in exports.items() if isinstance(v, dict) and v.get("state") in ("stale", "failed")]
    add("exports_not_stale", "fail" if stale else "pass", stale_or_failed=stale)
    svg_hash = sha256_file(svg_path) if svg_ok else None
    mismatch = [k for k, v in exports.items()
                if isinstance(v, dict) and v.get("source_svg_sha256") and v["source_svg_sha256"] != svg_hash]
    add("exports_derive_from_final_svg", "fail" if mismatch else "pass", mismatched=mismatch)

    png_path = outdir / "figure.png"
    if png_path.exists():
        try:
            from PIL import Image
            with Image.open(png_path) as image:
                image.verify()
            with Image.open(png_path) as image:
                add("png_decodable", "pass", pixels=list(image.size), dpi=image.info.get("dpi"))
        except ImportError:
            add("png_decodable", "not_checked", reason="Pillow unavailable")
        except Exception as exc:
            add("png_decodable", "fail", error=str(exc))
    pdf_path = outdir / "figure.pdf"
    if pdf_path.exists():
        blob = pdf_path.read_bytes()
        objects = pipeline.pdf_object_bytes(blob)
        pages = len(re.findall(rb"/Type\s*/Page[^s]", objects))
        add("pdf_readable", "pass" if blob.startswith(b"%PDF") and len(blob) > 500 and pages >= 1 else "fail",
            bytes=len(blob), pages=pages)
        font_programs = len(re.findall(rb"/FontFile[23]?", objects))
        add("pdf_font_embedding", "pass" if font_programs else "not_checked",
            embedded_font_programs=font_programs,
            note="no font-program marker does not prove missing glyphs; inspect the rendered PDF")

    validation_path = outdir / "validation.json"
    recorded = None
    if validation_path.exists():
        recorded = json.loads(validation_path.read_text(encoding="utf-8"))
        add("validation_targets_final_svg",
            "pass" if recorded.get("svg_sha256") == svg_hash else "fail",
            recorded=recorded.get("svg_sha256"), actual=svg_hash)
        failed = [c["check_id"] for c in recorded.get("checks", []) if c.get("state") == "fail"]
        add("recorded_checks_pass", "pass" if not failed else "fail", failed=failed)
    else:
        add("validation_exists", "fail")

    if recorded and svg_ok and not args.no_deep:
        mapping_path = outdir / "mapping.json"
        if mapping_path.exists():
            try:
                with tempfile.TemporaryDirectory(prefix="sbfc-verify-") as tmp:
                    run = object.__new__(pipeline.Run)
                    run.mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
                    run.outdir = Path(tmp)
                    run.workdir = Path(tmp)
                    run.changes = []
                    run.started = "independent-verification"
                    run.validation = None
                    fresh_ok = pipeline.audit(run, svg_path)
                    fresh = json.loads((Path(tmp) / "validation.json").read_text(encoding="utf-8"))
                    fresh_failed = [c["check_id"] for c in fresh["checks"] if c["state"] == "fail"]
                    add("fresh_svg_reaudit", "pass" if fresh_ok else "fail", failed=fresh_failed)
                    geometry = next(c for c in fresh["checks"] if c["check_id"] == "geometry_matches_source")
                    add("fresh_geometry_not_vacuous",
                        "pass" if geometry.get("numeric_elements_audited", 0) > 0 else "fail",
                        numeric_elements_audited=geometry.get("numeric_elements_audited"))
            except Exception as exc:
                add("fresh_svg_reaudit", "fail", error=f"{type(exc).__name__}: {exc}")
        else:
            add("mapping_exists", "fail")

    failed = [c for c in checks if c["state"] == "fail"]
    not_checked = [c["check_id"] for c in checks if c["state"] == "not_checked"]
    report = {
        "state": "fail" if failed else ("partial" if not_checked else "pass"),
        "outdir": str(outdir),
        "declared_status": result.get("status"),
        "checks": checks,
        "not_checked": not_checked,
        "scientific_judgement": "not_evaluated_by_script",
    }
    report_path = outdir / args.report
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"state": report["state"], "failed": [c["check_id"] for c in failed],
                      "not_checked": not_checked, "report": str(report_path)}, ensure_ascii=False, indent=2))
    return 2 if failed else (3 if not_checked else 0)


if __name__ == "__main__":
    sys.exit(main())

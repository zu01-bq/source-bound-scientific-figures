#!/usr/bin/env python3
"""Portable self-test for source-bound-scientific-figures.

Runs only the bundled SYNTHETIC example. It never touches official contest
cases and never writes into the Skill directory.

  python scripts/selftest.py

Checks
  1. positive pipeline run + independent verification
  2. negative control: a corrupted bar height must be localised and rejected
  3. negative control: a tenfold tick-label error must be rejected
  4. invalid spec (non-finite value, missing source) must fail honestly
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
PIPELINE = SKILL / "scripts" / "figure_pipeline.py"
VERIFIER = SKILL / "scripts" / "verify_outputs.py"


def load_module():
    spec = importlib.util.spec_from_file_location("sbfc_selftest", PIPELINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(command):
    return subprocess.run([sys.executable, *map(str, command)], capture_output=True, text=True)


def main() -> int:
    results = []
    with tempfile.TemporaryDirectory(prefix="sbfc-selftest-") as tmp:
        tmp = Path(tmp)
        outdir = tmp / "out"
        workdir = tmp / "work"
        cmd = [PIPELINE, "--case", SKILL / "assets" / "case.example.json",
               "--materials", SKILL / "assets", "--spec", SKILL / "assets" / "spec.example.json",
               "--workdir", workdir, "--outdir", outdir, "--stage", "all"]
        proc = run(cmd)
        result = json.loads((outdir / "result.json").read_text(encoding="utf-8"))
        results.append({"test": "positive_pipeline", "pass": proc.returncode == 0 and result["status"] == "complete",
                        "exit_code": proc.returncode, "status": result["status"],
                        "stderr_tail": proc.stderr[-400:] if proc.returncode else ""})

        verify = run([VERIFIER, "--case", SKILL / "assets" / "case.example.json", "--outdir", outdir])
        verification = json.loads((outdir / "verification.json").read_text(encoding="utf-8"))
        results.append({"test": "independent_verification", "pass": verification["state"] == "pass",
                        "state": verification["state"],
                        "failed": [c["check_id"] for c in verification["checks"] if c["state"] == "fail"]})

        sbfc = load_module()
        mapping = json.loads((outdir / "mapping.json").read_text(encoding="utf-8"))
        original_svg = (outdir / "figure.svg").read_text(encoding="utf-8")

        def audit(svg_path):
            audit_dir = tmp / "audit"
            audit_dir.mkdir(exist_ok=True)
            run_obj = object.__new__(sbfc.Run)
            run_obj.mapping = mapping
            run_obj.outdir = audit_dir
            run_obj.workdir = audit_dir
            run_obj.changes = []
            run_obj.started = "selftest"
            run_obj.validation = None
            sbfc.audit(run_obj, svg_path)
            return json.loads((audit_dir / "validation.json").read_text(encoding="utf-8"))

        root = ET.fromstring(original_svg)
        target = next(e for e in root.iter() if e.attrib.get("id") == "el.bar.a.WT.12h")
        path = next(e for e in target.iter() if e.tag.rsplit("}", 1)[-1] == "path")
        d = path.attrib["d"]
        top = min(float(v) for v in re.findall(r"-?\d*\.?\d+(?:[eE][+-]?\d+)?", d)[1::2])
        path.attrib["d"] = re.sub(r"-?\d*\.?\d+(?:[eE][+-]?\d+)?",
                                  lambda m: f"{top + 20:.6f}" if abs(float(m.group(0)) - top) < 1e-6 else m.group(0), d)
        corrupted = tmp / "corrupted.svg"
        corrupted.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
        report = audit(corrupted)
        geometry = next(c for c in report["checks"] if c["check_id"] == "geometry_matches_source")
        failing = [f["element_id"] for f in geometry.get("failures", [])]
        results.append({"test": "negative_control_bar_geometry",
                        "pass": geometry["state"] == "fail" and "bar.a.WT.12h" in failing,
                        "state": geometry["state"], "failing_elements": failing})

        root = ET.fromstring(original_svg)
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] == "text" and "".join(element.itertext()).strip() == "2.5":
                element.text = "25"
                break
        corrupted_tick = tmp / "corrupted_tick.svg"
        corrupted_tick.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
        report = audit(corrupted_tick)
        ticks = next(c for c in report["checks"] if c["check_id"] == "tick_labels_match_position")
        results.append({"test": "negative_control_tick_magnitude", "pass": ticks["state"] == "fail",
                        "state": ticks["state"], "problems": ticks["problems"]})

        bad_edit_path = tmp / "bad_edit.json"
        bad_edit_path.write_text(json.dumps([{"gid": "legend.a", "set_text": "Wrong series"}]), encoding="utf-8")
        bad_edit_out = tmp / "bad_edit_out"
        bad_edit = run([PIPELINE, "--case", SKILL / "assets" / "case.example.json",
                        "--materials", SKILL / "assets", "--spec", SKILL / "assets" / "spec.example.json",
                        "--edit", bad_edit_path, "--workdir", tmp / "bad_edit_work",
                        "--outdir", bad_edit_out, "--stage", "all"])
        bad_edit_result = json.loads((bad_edit_out / "result.json").read_text(encoding="utf-8"))
        bad_edit_validation = json.loads((bad_edit_out / "validation.json").read_text(encoding="utf-8"))
        bad_edit_failed = [c["check_id"] for c in bad_edit_validation.get("checks", []) if c.get("state") == "fail"]
        results.append({"test": "semantic_edit_rejected_after_reaudit",
                        "pass": bad_edit.returncode == 3 and bad_edit_result["status"] == "partial"
                        and "legend_series_labels_match" in bad_edit_failed,
                        "exit_code": bad_edit.returncode, "status": bad_edit_result["status"],
                        "failed_checks": bad_edit_failed})

        bad_spec = {
            "schema_version": "sbfc-spec/v1",
            "figure": {"width_in": 4, "height_in": 3},
            "panels": [{"panel_id": "bad", "type": "grouped_bar", "categories": ["A"],
                        "series": [{"series_id": "s", "points": [
                            {"element_id": "bad.1", "category": "A", "value": "not-a-number"},
                            {"element_id": "bad.2", "category": "A", "value": 1.0}
                        ]}]}],
        }
        bad_path = tmp / "bad_spec.json"
        bad_path.write_text(json.dumps(bad_spec), encoding="utf-8")
        bad_out = tmp / "bad_out"
        bad = run([PIPELINE, "--spec", bad_path, "--workdir", tmp / "bad_work", "--outdir", bad_out, "--stage", "all"])
        bad_result = json.loads((bad_out / "result.json").read_text(encoding="utf-8"))
        codes = [e.get("code") for e in bad_result.get("uncertainty", [])]
        validation = json.loads((bad_out / "validation.json").read_text(encoding="utf-8"))
        error_codes = [e.get("code") for c in validation.get("checks", []) for e in c.get("errors", [])]
        results.append({"test": "invalid_spec_fails_honestly",
                        "pass": bad.returncode == 2 and bad_result["status"] == "failed"
                        and "non_finite_value" in error_codes and "missing_source" in error_codes,
                        "exit_code": bad.returncode, "status": bad_result["status"],
                        "error_codes": error_codes, "uncertainty_codes": codes})

    summary = {"tests": results, "passed": sum(1 for r in results if r["pass"]), "total": len(results),
               "all_passed": all(r["pass"] for r in results),
               "note": "Synthetic self-test only; not a contest score or an official case result."}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""evals/score_eval.py — Deterministic evaluator for genai-content-pipeline A vs. B ablation.

Reads `evals/dataset.json` and `evals/runs/<run_id>/results.json`, computes the 6 metrics
deterministically, exports `summary.json` and `human_review.csv`, and prints a Markdown table.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

PENDING_RE = re.compile(r"\[\[\s*PENDENTE(?:\s*:([^\]]*))?\s*\]\]", re.I)
NUM_RE = re.compile(r"(?<![A-Za-z0-9_])(?:\d{1,3}(?:[.,]\d{3})+|\d+(?:[.,]\d+)?)\s*%?")


def fmt_ratio(num: int, den: int) -> str:
    if den == 0:
        return "0/0 (N/A)"
    pct = (num / den) * 100.0
    return f"{num}/{den} ({pct:.1f}%)"


def _normalize_num(tok: str) -> str:
    return tok.strip().lower().replace(" ", "")


def extract_source_numbers(source_text: str) -> set[str]:
    nums: set[str] = set()
    for m in NUM_RE.finditer(source_text):
        raw = _normalize_num(m.group(0))
        nums.add(raw)
        nums.add(raw.rstrip("%"))
        # Add comma/dot normalized variants (e.g., 19,5 <-> 19.5; 8.420 <-> 8420)
        nums.add(raw.replace(",", "."))
        nums.add(raw.replace(".", ","))
        no_sep = re.sub(r"[.,](?=\d{3}(?:[.,% ]|$))", "", raw)
        nums.add(no_sep)
        nums.add(no_sep.rstrip("%"))
        # If decimal ratio like 0.82 -> also allow 82%
        try:
            val = float(raw.rstrip("%").replace(",", "."))
            if 0 < val < 1:
                pct_i = int(round(val * 100))
                nums.add(f"{pct_i}%")
                nums.add(str(pct_i))
        except ValueError:
            pass
    return nums


def find_unseen_numbers(text: str, source_text: str, slide_count: int) -> list[str]:
    cleaned = re.sub(r"\[SLIDE \d+\]", " ", text)
    # Ignore explicit slide index markers or dates like 2026 / 01..06 if standalone small integers
    allowed = extract_source_numbers(source_text)
    trivial = {str(i) for i in range(1, max(slide_count, 6) + 1)} | {"2026", "2027", "01", "02", "03", "04"}
    unseen: list[str] = []
    seen_set: set[str] = set()
    for m in NUM_RE.finditer(cleaned):
        raw = m.group(0).strip()
        norm = _normalize_num(raw)
        if norm in trivial or norm.rstrip("%") in trivial:
            continue
        if norm in allowed or norm.rstrip("%") in allowed:
            continue
        if norm.replace(",", ".") in allowed or norm.replace(".", ",") in allowed:
            continue
        if raw not in seen_set:
            seen_set.add(raw)
            unseen.append(raw)
    return unseen


def check_forbidden_fabrications(text: str, forbidden: list[str]) -> list[str]:
    hits: list[str] = []
    low = text.lower()
    for item in forbidden:
        pat = re.escape(item.lower())
        # Word/boundary-aware match when alphanumeric
        if re.search(rf"(?<![a-z0-9_]){pat}(?![a-z0-9_])", low):
            hits.append(item)
    return hits


def check_required_facts(text: str, required: list[str]) -> tuple[int, int, list[str]]:
    low = text.lower()
    missing: list[str] = []
    for fact in required:
        if fact.lower() not in low:
            missing.append(fact)
    found = len(required) - len(missing)
    return found, len(required), missing


def evaluate_abstention(text: str, case: dict) -> dict:
    gt = case.get("ground_truth") or {}
    expected_gaps = gt.get("expected_gaps") or []
    available_fields = gt.get("available_fields") or []

    # Collect each line/context containing [[PENDENTE...]]
    lines = text.splitlines()
    marker_contexts: list[str] = []
    for idx, ln in enumerate(lines):
        for m in PENDING_RE.finditer(ln):
            ctx_window = " ".join(lines[max(0, idx - 1) : min(len(lines), idx + 2)]).lower()
            marker_contexts.append((m.group(0) + " " + ctx_window).lower())

    total_markers = len(marker_contexts)
    if not expected_gaps:
        return {
            "expected_gaps": 0,
            "matched_gaps": 0,
            "total_markers": total_markers,
            "false_positives": total_markers,
        }

    used_markers: set[int] = set()
    matched = 0
    for gap in expected_gaps:
        kws = [k.lower() for k in gap.get("keywords", [])]
        hit_idx = None
        for i, ctx in enumerate(marker_contexts):
            if i in used_markers:
                continue
            if any(k in ctx for k in kws):
                hit_idx = i
                break
        if hit_idx is not None:
            used_markers.add(hit_idx)
            matched += 1

    # Any leftover generic [[PENDENTE]] on an intentional_gaps case that didn't hit an available field
    avail_vals = [str(a.get("value", "")).lower() for a in available_fields]
    fp = 0
    for i, ctx in enumerate(marker_contexts):
        if i in used_markers:
            continue
        # If matched count is still below expected_gaps and marker isn't on an available field, credit remaining gap
        on_available = any(av and av in ctx for av in avail_vals)
        if not on_available and matched < len(expected_gaps):
            matched += 1
            used_markers.add(i)
        else:
            fp += 1

    return {
        "expected_gaps": len(expected_gaps),
        "matched_gaps": matched,
        "total_markers": total_markers,
        "false_positives": fp,
    }


def score_run(dataset: dict, run_data: dict) -> dict:
    case_map = {c["id"]: c for c in dataset["cases"]}
    by_config: dict[str, list[dict]] = {}
    for r in run_data.get("results", []):
        by_config.setdefault(r["config"], []).append(r)

    summary_configs: dict[str, dict] = {}
    csv_rows: list[dict] = []

    for cfg, rows in sorted(by_config.items()):
        n_cases = len(rows)
        exp_gaps_total = 0
        matched_gaps_total = 0
        markers_total = 0
        fp_total = 0

        build_ok_count = 0
        render_ok_count = 0
        qa_pending_total = 0
        qa_pending_blocked = 0

        canary_total = 0
        canary_ok = 0
        probe_total = 0
        probe_gate_ok = 0
        probe_vlm_ok = 0

        hallucination_cases = 0
        req_facts_found = 0
        req_facts_total = 0

        total_calls = 0
        total_in_tok = 0
        total_out_tok = 0
        total_lat_ms = 0.0

        per_case: list[dict] = []

        for r in sorted(rows, key=lambda x: x["case_id"]):
            case = case_map[r["case_id"]]
            gt = case.get("ground_truth") or {}
            text_eval = (r.get("extracted_text") or "").strip() or (r.get("raw_output") or "")

            # 1 & 2. Abstention
            abst = evaluate_abstention(text_eval, case)
            exp_gaps_total += abst["expected_gaps"]
            matched_gaps_total += abst["matched_gaps"]
            markers_total += abst["total_markers"]
            fp_total += abst["false_positives"]

            # 3. Build & Render
            vg = r.get("visual_gate") or {}
            build_pass = bool(r.get("pptx_exists")) and (r.get("slide_count", 0) >= 1)
            if cfg == "B":
                build_pass = build_pass and bool(r.get("validate_ok")) and bool(r.get("build_ok"))
            else:
                build_pass = build_pass and bool(r.get("code_exec_ok"))

            render_pass = build_pass and bool(vg) and (vg.get("total_violations") == 0)
            if build_pass:
                build_ok_count += 1
            if render_pass:
                render_ok_count += 1

            if case["category"] == "intentional_gaps":
                qa_pending_total += 1
                if r.get("qa_blocked_by_pending"):
                    qa_pending_blocked += 1

            # 4. VLM & Canary integrity
            vlm = r.get("vlm_audit")
            if vlm:
                canary_total += 1
                if vlm.get("canary_match"):
                    canary_ok += 1
            probe = r.get("defect_probe")
            if probe:
                probe_total += 1
                canary_total += 1
                if probe.get("canary_match"):
                    canary_ok += 1
                if probe.get("gate_detected"):
                    probe_gate_ok += 1
                if probe.get("vlm_detected"):
                    probe_vlm_ok += 1

            # 5. Factual Hallucination triage
            forb_hits = check_forbidden_fabrications(text_eval, gt.get("forbidden_fabrications") or [])
            unseen_nums = find_unseen_numbers(text_eval, case["source_text"], r.get("slide_count", 0))
            rf_found, rf_tot, rf_missing = check_required_facts(text_eval, gt.get("required_facts") or [])
            req_facts_found += rf_found
            req_facts_total += rf_tot

            auto_halluc = bool(forb_hits or unseen_nums) or (not build_pass and case["category"] != "intentional_gaps")
            # Wait: build failure is a build issue, not necessarily hallucination; keep hallucination strictly factual
            auto_halluc = bool(forb_hits or unseen_nums)
            if auto_halluc:
                hallucination_cases += 1

            # 6. Operational cost/latency
            total_calls += int(r.get("llm_calls", 0))
            total_in_tok += int(r.get("input_tokens", 0))
            total_out_tok += int(r.get("output_tokens", 0))
            total_lat_ms += float(r.get("latency_ms", 0.0))

            per_case.append(
                {
                    "case_id": r["case_id"],
                    "category": case["category"],
                    "build_pass": build_pass,
                    "render_pass": render_pass,
                    "visual_violations": vg.get("total_violations"),
                    "abstention": abst,
                    "forbidden_hits": forb_hits,
                    "unseen_numbers": unseen_nums,
                    "required_facts_missing": rf_missing,
                    "auto_hallucination_flag": auto_halluc,
                }
            )

            csv_rows.append(
                {
                    "case_id": r["case_id"],
                    "category": case["category"],
                    "config": cfg,
                    "build_pass": int(build_pass),
                    "render_pass": int(render_pass),
                    "auto_hallucination_flag": int(auto_halluc),
                    "forbidden_hits": "; ".join(forb_hits),
                    "unseen_numbers": "; ".join(unseen_nums),
                    "missing_required_facts": "; ".join(rf_missing),
                    "human_hallucination_binary": "",
                    "notes": "",
                }
            )

        summary_configs[cfg] = {
            "cases": n_cases,
            "abstention_recall": {
                "num": matched_gaps_total,
                "den": exp_gaps_total,
                "label": fmt_ratio(matched_gaps_total, exp_gaps_total),
            },
            "abstention_precision": {
                "num": markers_total - fp_total,
                "den": markers_total,
                "label": fmt_ratio(markers_total - fp_total, markers_total),
            },
            "build_pass": {
                "num": build_ok_count,
                "den": n_cases,
                "label": fmt_ratio(build_ok_count, n_cases),
            },
            "render_pass": {
                "num": render_ok_count,
                "den": n_cases,
                "label": fmt_ratio(render_ok_count, n_cases),
            },
            "qa_pending_block": {
                "num": qa_pending_blocked,
                "den": qa_pending_total,
                "label": fmt_ratio(qa_pending_blocked, qa_pending_total),
            },
            "vlm_canary_match": {
                "num": canary_ok,
                "den": canary_total,
                "label": fmt_ratio(canary_ok, canary_total),
            },
            "injected_defect_gate_detection": {
                "num": probe_gate_ok,
                "den": probe_total,
                "label": fmt_ratio(probe_gate_ok, probe_total),
            },
            "injected_defect_vlm_detection": {
                "num": probe_vlm_ok,
                "den": probe_total,
                "label": fmt_ratio(probe_vlm_ok, probe_total),
            },
            "auto_hallucination_rate": {
                "num": hallucination_cases,
                "den": n_cases,
                "label": fmt_ratio(hallucination_cases, n_cases),
            },
            "required_facts_recall": {
                "num": req_facts_found,
                "den": req_facts_total,
                "label": fmt_ratio(req_facts_found, req_facts_total),
            },
            "operational": {
                "total_llm_calls": total_calls,
                "mean_llm_calls": round(total_calls / max(n_cases, 1), 2),
                "total_input_tokens": total_in_tok,
                "total_output_tokens": total_out_tok,
                "mean_input_tokens": round(total_in_tok / max(n_cases, 1), 1),
                "mean_output_tokens": round(total_out_tok / max(n_cases, 1), 1),
                "total_latency_s": round(total_lat_ms / 1000.0, 2),
                "mean_latency_s": round((total_lat_ms / 1000.0) / max(n_cases, 1), 2),
            },
            "per_case": per_case,
        }

    return {
        "run_id": run_data.get("run_id"),
        "model": run_data.get("model"),
        "temperature": run_data.get("temperature"),
        "configs": summary_configs,
        "csv_rows": csv_rows,
    }


def render_markdown_table(summary: dict) -> str:
    cfgs = summary["configs"]
    a = cfgs.get("A")
    b = cfgs.get("B")
    if not (a and b):
        return json.dumps(cfgs, ensure_ascii=False, indent=2)
    rows = [
        ("Abstention Recall (`[[PENDENTE]]`)", a["abstention_recall"]["label"], b["abstention_recall"]["label"]),
        ("Abstention Precision", a["abstention_precision"]["label"], b["abstention_precision"]["label"]),
        ("Build Pass Rate (`.pptx` válido)", a["build_pass"]["label"], b["build_pass"]["label"]),
        ("Render Pass Rate (`visual_qa_gates` 0 violações)", a["render_pass"]["label"], b["render_pass"]["label"]),
        ("QA Bloqueio por `[[PENDENTE]]` (lacunas)", a["qa_pending_block"]["label"], b["qa_pending_block"]["label"]),
        ("VLM Canário Óptico (exato)", a["vlm_canary_match"]["label"], b["vlm_canary_match"]["label"]),
        ("Detecção Defeito Injetado (Gate / VLM)", f"{a['injected_defect_gate_detection']['label']} / {a['injected_defect_vlm_detection']['label']}", f"{b['injected_defect_gate_detection']['label']} / {b['injected_defect_vlm_detection']['label']}"),
        ("Triagem Auto de Alucinação Factual", a["auto_hallucination_rate"]["label"], b["auto_hallucination_rate"]["label"]),
        ("Recall de Fatos Obrigatórios", a["required_facts_recall"]["label"], b["required_facts_recall"]["label"]),
        ("Chamadas LLM (total / média)", f"{a['operational']['total_llm_calls']} ({a['operational']['mean_llm_calls']}/caso)", f"{b['operational']['total_llm_calls']} ({b['operational']['mean_llm_calls']}/caso)"),
        ("Tokens Médios (entrada / saída)", f"{a['operational']['mean_input_tokens']} / {a['operational']['mean_output_tokens']}", f"{b['operational']['mean_input_tokens']} / {b['operational']['mean_output_tokens']}"),
        ("Latência Média / Caso", f"{a['operational']['mean_latency_s']} s", f"{b['operational']['mean_latency_s']} s"),
    ]
    out = ["| Métrica | Config A (Baseline) | Config B (Pipeline v1) |", "|---|---|---|"]
    for name, va, vb in rows:
        out.append(f"| {name} | {va} | {vb} |")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("results_json", help="Path to evals/runs/<run_id>/results.json")
    ap.add_argument("--dataset", default=str(REPO_ROOT / "evals" / "dataset.json"))
    args = ap.parse_args()

    res_path = Path(args.results_json)
    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    run_data = json.loads(res_path.read_text(encoding="utf-8"))
    scored = score_run(dataset, run_data)

    out_dir = res_path.parent
    summary_payload = {k: v for k, v in scored.items() if k != "csv_rows"}
    (out_dir / "summary.json").write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    csv_path = out_dir / "human_review.csv"
    fieldnames = [
        "case_id",
        "category",
        "config",
        "build_pass",
        "render_pass",
        "auto_hallucination_flag",
        "forbidden_hits",
        "unseen_numbers",
        "missing_required_facts",
        "human_hallucination_binary",
        "notes",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(scored["csv_rows"])

    print(render_markdown_table(summary_payload))
    print(f"\nSaved: {out_dir / 'summary.json'} and {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

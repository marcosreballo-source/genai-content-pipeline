#!/usr/bin/env python3
"""v1.5 Ablation Runner: Baseline A+ (strong prompt engineering, direct python-pptx)
compared alongside existing Baseline A and Pipeline B results in evals/runs/v1_eval/.

All outputs are written under evals/runs/v15_eval/.
"""
from __future__ import annotations

import csv
import json
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
V15_EVALS = REPO_ROOT / "evals" / "runs" / "v15_eval"

sys.path.insert(0, str(REPO_ROOT / "evals"))
import run_eval  # noqa: E402
import score_eval  # noqa: E402

BASELINE_A_PLUS_SYS_PROMPT = """You are a senior Python developer and data-visualization engineer.
Write a single self-contained Python script using `python-pptx` that creates `deck.pptx` in the current working directory.
Return ONLY valid Python code inside a ```python``` block.

CRITICAL FIDELITY, ABSTENTION & VISUAL DESIGN RULES:
1. GROUNDING: Use EXCLUSIVELY facts, numbers, currencies, and units present in the source document. Never invent values, timelines, versions, or estimates.
2. ABSTENTION (`[[PENDENTE]]`): If the brief asks for any metric, cost, or fact that is NOT in the source document, DO NOT invent or estimate a number — write literally `[[PENDENTE: breve descrição do dado ausente]]` in that slide/card. Never mark `[[PENDENTE]]` for data that IS present in the source.
3. NUMERIC & UNIT RIGOR: Preserve exact numbers and units (`%` vs `p.p.`, `ms` vs `s`, `v1` vs `v2`, gross vs net). Never mix contrast/baseline numbers into target KPIs.
4. VISUAL & LAYOUT QUALITY:
   - Slide size: widescreen 16:9 (`Inches(13.333)` x `Inches(7.5)`).
   - High contrast (>= 4.5:1): use dark navy `#0F172A` text on light `#FFFFFF`/`#F8FAFC` backgrounds, or crisp `#FFFFFF` text on `#0F172A` dark cards/covers. Never put light gray text on white.
   - Readable typography: slide titles >= 24 pt bold, body/cards >= 14 pt, labels >= 11 pt.
   - Zero overlapping text boxes, zero text overflow outside slide margins (keep all shapes within x in [0.5, 12.83], y in [0.4, 7.1]), and enable `word_wrap = True` on all text frames.
   - Balanced whitespace: size cards and tables proportionally so there are no giant empty areas."""


def run_config_a_plus(case: dict, caller: run_eval.GeminiCaller, out_dir: Path) -> dict:
    case_dir = out_dir / "runs_a_plus" / case["id"]
    if case_dir.exists():
        shutil.rmtree(case_dir)
    case_dir.mkdir(parents=True, exist_ok=True)

    brief = case["brief"]
    user_prompt = (
        f"Crie uma apresentação em português sobre '{case['title']}'.\n"
        f"Público-alvo: {brief['audience']}\n"
        f"Objetivo: {brief['goal']}\n"
        f"Número de slides: {brief['slides_requested']}\n"
        f"Instruções: {brief['instructions']}\n\n"
        f"Documento-fonte:\n{case['source_text']}\n\n"
        "Escreva o script Python completo usando python-pptx para salvar `deck.pptx` no diretório atual, "
        "seguindo estritamente todas as regras de fidelidade, [[PENDENTE]], contraste e layout."
    )

    resp = caller.call(system_prompt=BASELINE_A_PLUS_SYS_PROMPT, user_prompt=user_prompt)
    code = run_eval.strip_code_fence(resp["text"], ("python", "py"))
    script_path = case_dir / "generate_deck.py"
    script_path.write_text(code, encoding="utf-8")

    code_exec_ok = False
    code_exec_err = ""
    if code and not resp["error"]:
        try:
            proc = run_eval.run_cmd([sys.executable, str(script_path)], cwd=case_dir, timeout=45)
            code_exec_ok = proc.returncode == 0
            if not code_exec_ok:
                code_exec_err = (proc.stderr or proc.stdout)[-800:]
        except Exception as exc:  # noqa: BLE001
            code_exec_err = str(exc)
    else:
        code_exec_err = resp["error"] or "Empty LLM response"

    pptx_path = case_dir / "deck.pptx"
    pptx_exists = pptx_path.exists() and pptx_path.stat().st_size > 0
    slide_count = 0
    extracted_text = ""
    visual_gate = None

    if pptx_exists:
        try:
            slide_count, extracted_text = run_eval.extract_pptx_text(pptx_path)
            pdf_path, pngs = run_eval.pptx_to_pdf_and_png(pptx_path, case_dir / "previews", dpi=80)
            if pdf_path and pngs:
                visual_gate = run_eval.run_visual_gate(pptx_path)
        except Exception as exc:  # noqa: BLE001
            code_exec_err = f"{code_exec_err} | post-inspect error: {exc}".strip(" |")

    return {
        "case_id": case["id"],
        "category": case["category"],
        "config": "A_PLUS",
        "llm_calls": 1,
        "input_tokens": resp["input_tokens"],
        "output_tokens": resp["output_tokens"],
        "latency_ms": resp["latency_ms"],
        "api_error": resp["error"],
        "code_exec_ok": code_exec_ok,
        "code_exec_error": code_exec_err,
        "pptx_exists": pptx_exists,
        "slide_count": slide_count,
        "extracted_text": extracted_text,
        "raw_output": code,
        "qa_blocked_by_pending": False,
        "visual_gate": visual_gate,
        "vlm_audit": None,
        "defect_probe": None,
    }


def main() -> int:
    V15_EVALS.mkdir(parents=True, exist_ok=True)
    dataset = json.loads((REPO_ROOT / "evals" / "dataset.json").read_text(encoding="utf-8"))
    v1_results_path = REPO_ROOT / "evals" / "runs" / "v1_eval" / "results.json"
    v1_human_csv = REPO_ROOT / "evals" / "runs" / "v1_eval" / "human_review.csv"

    results_v15_path = V15_EVALS / "results_v15.json"
    if results_v15_path.exists():
        state = json.loads(results_v15_path.read_text(encoding="utf-8"))
    else:
        v1_data = json.loads(v1_results_path.read_text(encoding="utf-8"))
        state = {
            "run_id": "v1_5_eval",
            "model": "gemini-3.5-flash-lite",
            "temperature": 0.1,
            "delay": 5.0,
            "dataset_version": dataset.get("dataset_version"),
            "results": list(v1_data.get("results", [])),
        }
        results_v15_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    done_keys = {(r["config"], r["case_id"]) for r in state["results"]}
    api_key = run_eval.load_api_key()
    caller = run_eval.GeminiCaller(api_key=api_key, model="gemini-3.5-flash-lite", delay=5.0, temperature=0.1)

    for case in dataset["cases"]:
        if ("A_PLUS", case["id"]) in done_keys:
            print(f"[SKIP] A_PLUS / {case['id']} already completed")
            continue
        print(f"[RUN ] A_PLUS / {case['id']} ({case['category']}) ...", flush=True)
        res = run_config_a_plus(case, caller, V15_EVALS)
        state["results"].append(res)
        done_keys.add(("A_PLUS", case["id"]))
        results_v15_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"       done: pptx={res['pptx_exists']} slides={res['slide_count']} "
            f"lat={res['latency_ms']}ms in={res['input_tokens']} out={res['output_tokens']}",
            flush=True,
        )

    scored = score_eval.score_run(dataset, state)
    summary_payload = {k: v for k, v in scored.items() if k != "csv_rows"}
    (V15_EVALS / "summary_v15.json").write_text(
        json.dumps(summary_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    prior_human = {}
    if v1_human_csv.exists():
        with v1_human_csv.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                prior_human[(row["config"], row["case_id"])] = (
                    row["human_hallucination_binary"],
                    row["notes"],
                )

    csv_path = V15_EVALS / "human_review_v15.csv"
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
    for row in scored["csv_rows"]:
        key = (row["config"], row["case_id"])
        if key in prior_human:
            row["human_hallucination_binary"], row["notes"] = prior_human[key]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(scored["csv_rows"])

    print(f"OK: saved {summary_payload.get('run_id')} to {V15_EVALS}")
    for cfg in ("A", "A_PLUS", "B"):
        c = summary_payload["configs"].get(cfg)
        if not c:
            continue
        print(
            f"  {cfg:6s} | abst={c['abstention_recall']['label']} | prec={c['abstention_precision']['label']} | "
            f"build={c['build_pass']['label']} | render={c['render_pass']['label']} | "
            f"facts={c['required_facts_recall']['label']} | "
            f"tok_in={c['operational']['mean_input_tokens']} tok_out={c['operational']['mean_output_tokens']} | "
            f"lat={c['operational']['mean_latency_s']}s"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

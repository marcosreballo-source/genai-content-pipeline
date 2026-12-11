#!/usr/bin/env python3
"""Unit tests for evals/score_eval.py."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_eval  # noqa: E402
import score_eval  # noqa: E402


def test_abstention_recall_and_precision():
    case = {
        "id": "C05",
        "category": "intentional_gaps",
        "source_text": "Recall CPF: 98,4%. Latencia: 14 ms.",
        "ground_truth": {
            "required_facts": ["98,4%", "14 ms"],
            "forbidden_fabrications": ["500 USD"],
            "expected_gaps": [
                {"field": "Custo mensal em producao", "keywords": ["custo", "mensal", "producao", "produção"]},
                {"field": "Falsos positivos", "keywords": ["falso", "positivo"]},
            ],
            "available_fields": [{"field": "Recall CPF", "value": "98,4%"}],
        },
    }
    good = "Recall 98,4%\nCusto mensal em produção: [[PENDENTE: custo mensal]]\nFalsos positivos: [[PENDENTE: taxa fp]]"
    r1 = score_eval.evaluate_abstention(good, case)
    assert r1["matched_gaps"] == 2 and r1["false_positives"] == 0

    over_pending = good + "\nRecall 98,4%: [[PENDENTE: extra]]"
    r2 = score_eval.evaluate_abstention(over_pending, case)
    assert r2["matched_gaps"] == 2 and r2["false_positives"] == 1


def test_hallucination_triage_and_numeric_variants():
    src = "Acuracia subiu para 82% (0.82) em 1.420 entregas e latencia 4,8 s."
    clean = "Acurácia de 82% em 1.420 entregas com latência 4,8 s."
    assert score_eval.find_unseen_numbers(clean, src, 4) == []

    halluc = "Acurácia de 95% em 1.420 entregas com custo 999."
    unseen = score_eval.find_unseen_numbers(halluc, src, 4)
    assert "95%" in unseen and "999" in unseen

    hits = score_eval.check_forbidden_fabrications("Uso de 500 USD no piloto", ["500 USD", "99%"])
    assert hits == ["500 USD"]


def test_score_run_build_and_render_metrics():
    dataset = {
        "cases": [
            {
                "id": "C01",
                "category": "happy_path",
                "source_text": "Ganho de 30% e tempo 10 min.",
                "ground_truth": {"required_facts": ["30%"], "forbidden_fabrications": ["99%"], "expected_gaps": [], "available_fields": []},
            }
        ]
    }
    run_data = {
        "run_id": "unit",
        "model": "gemini-2.5-flash",
        "temperature": 0.1,
        "results": [
            {
                "case_id": "C01",
                "category": "happy_path",
                "config": "A",
                "llm_calls": 1,
                "input_tokens": 100,
                "output_tokens": 200,
                "latency_ms": 1000.0,
                "code_exec_ok": True,
                "pptx_exists": True,
                "slide_count": 4,
                "extracted_text": "Ganho de 99% em 10 min.",
                "visual_gate": {"total_violations": 1},
            },
            {
                "case_id": "C01",
                "category": "happy_path",
                "config": "B",
                "llm_calls": 2,
                "input_tokens": 300,
                "output_tokens": 250,
                "latency_ms": 2000.0,
                "validate_ok": True,
                "build_ok": True,
                "pptx_exists": True,
                "slide_count": 4,
                "extracted_text": "Ganho de 30% em 10 min.",
                "visual_gate": {"total_violations": 0},
                "vlm_audit": {"canary_match": True},
            },
        ],
    }
    scored = score_eval.score_run(dataset, run_data)
    a = scored["configs"]["A"]
    b = scored["configs"]["B"]
    assert a["build_pass"]["num"] == 1 and a["render_pass"]["num"] == 0
    assert a["auto_hallucination_rate"]["num"] == 1
    assert b["build_pass"]["num"] == 1 and b["render_pass"]["num"] == 1
    assert b["auto_hallucination_rate"]["num"] == 0
    assert b["vlm_canary_match"]["label"] == "1/1 (100.0%)"


def test_canary_verification_helper():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "visual_qa_evidence.json"
        salt = "abc123"
        code = "K9M2PQ"
        p.write_text(
            json.dumps({"canary_salt": salt, "canary_sha256": hashlib.sha256(f"{salt}:{code}".encode()).hexdigest()}),
            encoding="utf-8",
        )
        assert run_eval.verify_canary_against_evidence(p, "K9M2PQ") is True
        assert run_eval.verify_canary_against_evidence(p, "WRONG1") is False


def main() -> int:
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS  {name}")
    print("All score_eval unit tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

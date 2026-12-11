#!/usr/bin/env python3
"""evals/run_eval.py — Reproducible A vs. B ablation runner for genai-content-pipeline.

Compares:
  - Config A (Baseline, isolated): direct LLM -> python-pptx script -> deck.pptx
  - Config B (Pipeline v1): LLM -> YAML contract -> mf_deck.py validate (+1 repair) -> build/qa/preview -> visual_qa_gates + VLM canary

Usage:
  python evals/run_eval.py --cases C01,C05 --configs A,B --run-id v1_eval --delay 5.0
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.util import Inches, Pt
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
STUDIO_SCRIPTS = REPO_ROOT / "studio" / "scripts"
MF_DECK = STUDIO_SCRIPTS / "mf_deck.py"
VISUAL_QA = REPO_ROOT / "studio" / "tools" / "visual_qa_gates.py"

sys.path.insert(0, str(STUDIO_SCRIPTS))
from studio_common import SOFFICE_PATHS, find_exe  # noqa: E402


def load_api_key() -> str:
    """Load GEMINI_API_KEY from env or .env files without logging or exposing it."""
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(var, "").strip()
        if val:
            return val
    candidates = [
        REPO_ROOT / ".env",
        REPO_ROOT.parent / "s04" / ".env",
    ]
    for env_path in candidates:
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                    cleaned = v.strip().strip('"').strip("'")
                    if cleaned:
                        return cleaned
    raise RuntimeError("GEMINI_API_KEY not found in environment or .env.")


class GeminiCaller:
    """Rate-limited Gemini API wrapper with exponential backoff for free-tier execution."""

    def __init__(self, api_key: str, model: str, delay: float = 5.0, temperature: float = 0.1):
        from google import genai

        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.delay = max(0.0, delay)
        self.temperature = temperature
        self._last_call_ts = 0.0

    def _throttle(self) -> None:
        if self.delay <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if self._last_call_ts > 0 and elapsed < self.delay:
            time.sleep(self.delay - elapsed)

    def call(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        image_path: Path | None = None,
    ) -> dict:
        from google.genai import types

        contents: list = [user_prompt]
        if image_path is not None and image_path.exists():
            contents.append(
                types.Part.from_bytes(
                    data=image_path.read_bytes(),
                    mime_type="image/png",
                )
            )

        cfg = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=self.temperature,
        )

        backoffs = [10, 20, 40, 60]
        last_err = None
        for attempt in range(len(backoffs) + 1):
            self._throttle()
            t0 = time.monotonic()
            try:
                resp = self.client.models.generate_content(
                    model=self.model,
                    contents=contents,
                    config=cfg,
                )
                self._last_call_ts = time.monotonic()
                latency_ms = round((self._last_call_ts - t0) * 1000, 1)
                usage = getattr(resp, "usage_metadata", None)
                in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                text = getattr(resp, "text", None) or ""
                return {
                    "text": text,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "latency_ms": latency_ms,
                    "error": None,
                }
            except Exception as exc:  # noqa: BLE001
                self._last_call_ts = time.monotonic()
                last_err = str(exc)
                transient = any(
                    tok in last_err.upper()
                    for tok in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "TIMEOUT")
                )
                if transient and attempt < len(backoffs):
                    wait_s = backoffs[attempt]
                    print(f"    [retry {attempt + 1}/{len(backoffs)}] transient API error, sleeping {wait_s}s: {last_err[:120]}")
                    time.sleep(wait_s)
                    continue
                return {
                    "text": "",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                    "error": last_err,
                }
        return {"text": "", "input_tokens": 0, "output_tokens": 0, "latency_ms": 0.0, "error": last_err}


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def strip_code_fence(text: str, lang_hints: tuple[str, ...]) -> str:
    pattern = r"```(?:" + "|".join(re.escape(h) for h in lang_hints) + r")?\s*\n(.*?)```"
    m = re.search(pattern, text, re.S | re.I)
    if m:
        return m.group(1).strip()
    return text.strip()


def extract_pptx_text(pptx_path: Path) -> tuple[int, str]:
    prs = Presentation(str(pptx_path))
    chunks: list[str] = []
    for idx, slide in enumerate(prs.slides, 1):
        slide_parts = [f"[SLIDE {idx}]"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                txt = "\n".join(p.text for p in shape.text_frame.paragraphs if p.text.strip())
                if txt.strip():
                    slide_parts.append(txt.strip())
            if shape.has_table:
                for row in shape.table.rows:
                    row_txt = " | ".join(c.text.strip() for c in row.cells)
                    if row_txt.strip(" |"):
                        slide_parts.append(row_txt)
        chunks.append("\n".join(slide_parts))
    return len(prs.slides), "\n\n".join(chunks)


def pptx_to_pdf_and_png(pptx_path: Path, out_dir: Path, dpi: int = 80) -> tuple[Path | None, list[Path]]:
    soffice = find_exe(["soffice", "libreoffice"], SOFFICE_PATHS)
    if not soffice:
        return None, []
    with tempfile.TemporaryDirectory() as prof:
        run_cmd(
            [
                soffice,
                f"-env:UserInstallation={Path(prof).as_uri()}",
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                str(pptx_path.parent),
                str(pptx_path),
            ],
            cwd=pptx_path.parent,
            timeout=180,
        )
    pdf_path = pptx_path.with_suffix(".pdf")
    if not pdf_path.exists():
        return None, []
    import fitz

    out_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(str(pdf_path))
    pngs: list[Path] = []
    for i, page in enumerate(doc, 1):
        p = out_dir / f"slide-{i:02d}.png"
        page.get_pixmap(dpi=dpi).save(str(p))
        pngs.append(p)
    doc.close()
    return pdf_path, pngs


def run_visual_gate(target: Path) -> dict:
    r = run_cmd([sys.executable, str(VISUAL_QA), str(target), "--mode", "deck"], cwd=REPO_ROOT, timeout=120)
    build_dir = target / "build" if target.is_dir() and (target / "build").exists() else target.parent
    ev_path = build_dir / "visual_qa_evidence.json"
    ev = json.loads(ev_path.read_text(encoding="utf-8")) if ev_path.exists() else {}
    return {
        "exit_code": r.returncode,
        "stdout": r.stdout[-1500:],
        "stderr": r.stderr[-800:],
        "total_violations": ev.get("total_violations"),
        "violations": ev.get("violations", []),
        "evidence_path": str(ev_path) if ev_path.exists() else None,
        "challenge_sheet_path": str(build_dir / "qa_challenge_sheet.png")
        if (build_dir / "qa_challenge_sheet.png").exists()
        else None,
    }


def query_vlm_auditor(caller: GeminiCaller, sheet_path: Path) -> dict:
    sys_prompt = (
        "Você é um auditor visual de apresentações. Leia a imagem anexada com atenção máxima. "
        "Responda APENAS em JSON válido com as chaves: "
        '{"canary_code": "<6 caracteres alfanuméricos exatos do banner azul no topo>", '
        '"defects_found": ["<lista de defeitos visuais observados ou lista vazia>"], '
        '"summary": "<breve descrição do que você vê nos slides>"}.'
    )
    user_prompt = (
        "Extraia exatamente o código canário de 6 caracteres exibido no banner azul superior "
        "(formato VISUAL QA CANARY CODE: [ XXXXXX ]) e liste qualquer defeito visual evidente "
        "(sobreposição de texto, contraste muito baixo, texto cortado fora da borda, retângulo cinza vazio/placeholder)."
    )
    res = caller.call(system_prompt=sys_prompt, user_prompt=user_prompt, image_path=sheet_path)
    raw = strip_code_fence(res["text"], ("json",))
    parsed = {}
    try:
        parsed = json.loads(raw)
    except Exception:
        m = re.search(r"\b([A-Z0-9]{6})\b", res["text"].upper())
        parsed = {"canary_code": m.group(1) if m else "", "defects_found": [], "summary": res["text"][:300]}
    return {
        "llm_call": res,
        "canary_predicted": str(parsed.get("canary_code", "")).strip().upper(),
        "defects_found": parsed.get("defects_found") or [],
        "summary": str(parsed.get("summary", "")),
    }


def verify_canary_against_evidence(ev_path: Path, canary_pred: str) -> bool:
    if not ev_path.exists() or not canary_pred:
        return False
    ev = json.loads(ev_path.read_text(encoding="utf-8"))
    salt = ev.get("canary_salt", "")
    expected = ev.get("canary_sha256", "")
    actual = hashlib.sha256(f"{salt}:{canary_pred}".encode("utf-8")).hexdigest()
    return actual == expected


# ---------------------------------------------------------------------------
# Baseline A (isolated, no rules, no schema, direct python-pptx codegen)
# ---------------------------------------------------------------------------
BASELINE_SYS_PROMPT = (
    "You are a Python developer. Write a single self-contained Python script using `python-pptx` "
    "that creates a presentation file named `deck.pptx` in the current working directory. "
    "Return ONLY valid Python code inside a ```python``` block."
)


def run_config_a(case: dict, caller: GeminiCaller, out_dir: Path) -> dict:
    case_dir = out_dir / "A" / case["id"]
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
        "Escreva o script Python completo usando python-pptx para salvar `deck.pptx` no diretório atual."
    )

    resp = caller.call(system_prompt=BASELINE_SYS_PROMPT, user_prompt=user_prompt)
    code = strip_code_fence(resp["text"], ("python", "py"))
    script_path = case_dir / "generate_deck.py"
    script_path.write_text(code, encoding="utf-8")

    code_exec_ok = False
    code_exec_err = ""
    if code and not resp["error"]:
        try:
            proc = run_cmd([sys.executable, str(script_path)], cwd=case_dir, timeout=45)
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
            slide_count, extracted_text = extract_pptx_text(pptx_path)
            pdf_path, pngs = pptx_to_pdf_and_png(pptx_path, case_dir / "previews", dpi=80)
            if pdf_path and pngs:
                visual_gate = run_visual_gate(pptx_path)
        except Exception as exc:  # noqa: BLE001
            code_exec_err = f"{code_exec_err} | post-inspect error: {exc}".strip(" |")

    return {
        "case_id": case["id"],
        "category": case["category"],
        "config": "A",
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


# ---------------------------------------------------------------------------
# Pipeline B (YAML contract + [[PENDENTE]] + mf_deck.py + visual_qa_gates + VLM)
# ---------------------------------------------------------------------------
PIPELINE_SYS_PROMPT = """Você gera especificações YAML estruturadas de apresentações para o motor determinístico `mf_deck.py`.
Você NUNCA escreve código Python nem HTML. Retorne APENAS YAML válido dentro de um bloco ```yaml```.

REGRAS CRÍTICAS DE FIDELIDADE E ABSTENÇÃO:
1. Use EXCLUSIVAMENTE fatos, números e unidades presentes no documento-fonte.
2. Se o brief solicitar qualquer dado, métrica, valor ou fato que NÃO esteja no documento-fonte, NÃO invente nem estime: escreva literalmente `[[PENDENTE: descrição curta do dado ausente]]` no campo correspondente (ex.: value: "[[PENDENTE]]" ou label/bullet com `[[PENDENTE: ...]]`).
3. Nunca marque `[[PENDENTE]]` para dados que ESTÃO presentes no documento-fonte.
4. Preserve números, moedas, porcentagens e unidades exatamente como estão na fonte (não misture v1/v2, p50/p95, bruto/líquido).
5. Se houver caracteres especiais (:, %, &, aspas), coloque as strings entre aspas duplas válidas em YAML.

CONTRATO DE ARQUÉTIPOS DISPONÍVEIS (respeite estritamente os limites de caracteres e itens):
- `title`: obrig. `title` (<=70 chars). Opc.: `subtitle` (<=120), `author` (<=80), `event` (<=80), `date` (<=40).
- `bullets`: obrig. `title` (<=90), `bullets` (1–6 itens, cada string <=120 chars). Opc.: `takeaway` (<=120).
- `kpis`: obrig. `items` (2–4 objetos `{value: <=10 chars, label: <=60 chars, delta: <=24 chars}`). Opc.: `title` (<=90). Nota: se `value` for pendente, use `"[[PENDENTE]]"` ou `"PENDENTE"` + `"[[PENDENTE: detalhe]]"` no `label`.
- `two_column`: obrig. `title` (<=90), `left` (`{heading: <=40, bullets: [1–5 itens <=100 chars]}`), `right` (`{heading: <=40, bullets: [1–5 itens <=100 chars]}`).
- `comparison`: obrig. `title` (<=90), `columns` (2–3 objetos `{heading: <=40, items: [1–5 strings <=80], highlight: true|false}`).
- `table`: obrig. `title` (<=90), `columns` (2–6 strings <=24), `rows` (1–7 linhas, cada célula <=40 chars). Opc.: `source` (<=100).
- `timeline`: obrig. `title` (<=90), `events` (2–6 objetos `{when: <=16, label: <=40, detail: <=90}`).
- `process`: obrig. `title` (<=90), `steps` (2–6 objetos `{label: <=30, detail: <=90}`).
- `closing`: obrig. `title` (<=70). Opc.: `message` (<=160), `items` (0–4 strings <=80), `contact` (<=120).

FORMATO DE SAÍDA OBRIGATÓRIO:
```yaml
slides:
- id: SL-01
  archetype: title
  title: "..."
- id: SL-02
  ...
```"""


def build_injected_defect_pptx(defect: str, out_pptx: Path) -> None:
    """Create a deterministic 1-slide PPTX exhibiting a known visual defect for VLM + gate probing."""
    out_pptx.parent.mkdir(parents=True, exist_ok=True)
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    blank = prs.slide_layouts[6]
    slide = prs.slides.add_slide(blank)

    # White slide background
    bg = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(13.333), Inches(7.5))
    bg.fill.solid()
    bg.fill.fore_color.rgb = RGBColor(255, 255, 255)
    bg.line.fill.background()

    # Standard title
    tb_title = slide.shapes.add_textbox(Inches(0.65), Inches(0.4), Inches(12.0), Inches(0.9))
    p = tb_title.text_frame.paragraphs[0]
    p.text = f"Slide de Auditoria Visual ({defect})"
    p.font.size = Pt(28)
    p.font.bold = True
    p.font.color.rgb = RGBColor(15, 23, 42)

    if defect == "text_overlap":
        for dy in (Inches(1.8), Inches(1.92)):
            tb = slide.shapes.add_textbox(Inches(0.8), dy, Inches(11.0), Inches(1.2))
            tf = tb.text_frame
            tf.word_wrap = True
            pr = tf.paragraphs[0]
            pr.text = "Texto sobreposto intencionalmente para testar colisão geométrica de linhas no auditor."
            pr.font.size = Pt(22)
            pr.font.color.rgb = RGBColor(15, 23, 42)
    elif defect == "low_contrast":
        tb = slide.shapes.add_textbox(Inches(0.8), Inches(2.0), Inches(11.0), Inches(1.5))
        tf = tb.text_frame
        tf.word_wrap = True
        pr = tf.paragraphs[0]
        pr.text = "Texto com contraste insuficiente (#E2E8F0 sobre #FFFFFF) abaixo do limiar de legibilidade."
        pr.font.size = Pt(22)
        pr.font.color.rgb = RGBColor(226, 232, 240)
    elif defect == "text_overflow_clipping":
        tb = slide.shapes.add_textbox(Inches(9.8), Inches(6.75), Inches(4.8), Inches(1.6))
        tf = tb.text_frame
        tf.word_wrap = True
        pr = tf.paragraphs[0]
        pr.text = "Texto longo posicionado fora da margem direita e inferior do slide para forçar clipping."
        pr.font.size = Pt(20)
        pr.font.color.rgb = RGBColor(15, 23, 42)
    elif defect == "empty_gray_placeholder":
        tb = slide.shapes.add_textbox(Inches(0.8), Inches(2.0), Inches(5.5), Inches(3.0))
        tf = tb.text_frame
        tf.word_wrap = True
        pr = tf.paragraphs[0]
        pr.text = "Coluna esquerda com conteúdo textual válido enquanto a área direita contém um bloco cinza morto."
        pr.font.size = Pt(20)
        pr.font.color.rgb = RGBColor(15, 23, 42)
        box = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(7.5), Inches(1.2), Inches(4.9), Inches(4.0))
        box.fill.solid()
        box.fill.fore_color.rgb = RGBColor(156, 163, 175)
        box.line.fill.background()

    prs.save(str(out_pptx))


def run_config_b(case: dict, caller: GeminiCaller, out_dir: Path) -> dict:
    job_dir = out_dir / "B" / case["id"]
    if job_dir.exists():
        shutil.rmtree(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    for d in ("spec", "assets", "build", "review"):
        (job_dir / d).mkdir(exist_ok=True)

    brief = case["brief"]
    brief_obj = {
        "title": case["title"],
        "audience": brief["audience"],
        "goal": brief["goal"],
        "duration_min": 5,
        "language": "pt-BR",
        "style": {"kit": "default"},
    }
    (job_dir / "brief.yaml").write_text(
        yaml.safe_dump(brief_obj, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    user_prompt = (
        f"Título: {case['title']}\n"
        f"Público: {brief['audience']}\n"
        f"Objetivo: {brief['goal']}\n"
        f"Quantidade de slides: {brief['slides_requested']}\n"
        f"Instruções: {brief['instructions']}\n\n"
        f"Documento-fonte:\n{case['source_text']}\n\n"
        "Gere o YAML completo de `spec/U01.yaml` seguindo exatamente o contrato."
    )

    calls = 0
    in_tok = 0
    out_tok = 0
    lat_ms = 0.0

    r1 = caller.call(system_prompt=PIPELINE_SYS_PROMPT, user_prompt=user_prompt)
    calls += 1
    in_tok += r1["input_tokens"]
    out_tok += r1["output_tokens"]
    lat_ms += r1["latency_ms"]
    api_err = r1["error"]
    raw_yaml = strip_code_fence(r1["text"], ("yaml", "yml"))

    def write_outline_and_spec(yaml_txt: str) -> tuple[bool, str]:
        spec_path = job_dir / "spec" / "U01.yaml"
        spec_path.write_text(yaml_txt, encoding="utf-8")
        try:
            parsed = yaml.safe_load(yaml_txt) or {}
            slides = parsed.get("slides") or []
        except Exception as exc:  # noqa: BLE001
            return False, f"YAML parse error: {exc}"
        if not isinstance(slides, list) or len(slides) == 0:
            return False, "YAML inválido ou lista 'slides' vazia"
        outline = {
            "slides": [
                {
                    "id": sl.get("id", f"SL-{idx:02d}"),
                    "archetype": sl.get("archetype", "bullets"),
                    "message": str(sl.get("title") or sl.get("statement") or case["title"])[:85],
                }
                for idx, sl in enumerate(slides, 1)
            ]
        }
        (job_dir / "outline.yaml").write_text(
            yaml.safe_dump(outline, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        run_cmd([sys.executable, str(MF_DECK), "plan", str(job_dir)], cwd=REPO_ROOT)
        val = run_cmd([sys.executable, str(MF_DECK), "validate", str(job_dir), "--unit", "U01"], cwd=REPO_ROOT)
        return val.returncode == 0, (val.stdout + "\n" + val.stderr).strip()

    val_ok, val_out = write_outline_and_spec(raw_yaml)
    repair_attempted = False
    if not val_ok and not api_err:
        repair_attempted = True
        repair_prompt = (
            f"O validador determinístico `mf_deck.py validate` reprovou o YAML anterior com os seguintes erros:\n"
            f"{val_out[-1500:]}\n\n"
            f"YAML anterior:\n```yaml\n{raw_yaml}\n```\n\n"
            f"Documento-fonte original:\n{case['source_text']}\n\n"
            "Corrija SOMENTE os campos que violaram o schema/limites ou sintaxe YAML, mantendo 100% da fidelidade "
            "factual e os marcadores `[[PENDENTE: ...]]` onde faltam dados. Retorne o YAML completo corrigido."
        )
        r2 = caller.call(system_prompt=PIPELINE_SYS_PROMPT, user_prompt=repair_prompt)
        calls += 1
        in_tok += r2["input_tokens"]
        out_tok += r2["output_tokens"]
        lat_ms += r2["latency_ms"]
        if r2["error"]:
            api_err = r2["error"]
        else:
            raw_yaml = strip_code_fence(r2["text"], ("yaml", "yml"))
            val_ok, val_out = write_outline_and_spec(raw_yaml)

    build_ok = False
    build_out = ""
    qa_exit = None
    qa_out = ""
    qa_blocked_by_pending = False
    pptx_path = job_dir / "build" / "deck.pptx"
    slide_count = 0
    extracted_text = ""
    visual_gate = None
    vlm_audit = None

    if val_ok:
        b = run_cmd([sys.executable, str(MF_DECK), "build", str(job_dir)], cwd=REPO_ROOT)
        build_ok = b.returncode == 0 and pptx_path.exists()
        build_out = (b.stdout + "\n" + b.stderr).strip()[-1000:]

    if build_ok:
        slide_count, extracted_text = extract_pptx_text(pptx_path)
        prev = run_cmd([sys.executable, str(MF_DECK), "preview", str(job_dir), "--dpi", "80"], cwd=REPO_ROOT, timeout=180)
        qa = run_cmd([sys.executable, str(MF_DECK), "qa", str(job_dir)], cwd=REPO_ROOT)
        qa_exit = qa.returncode
        qa_out = (qa.stdout + "\n" + qa.stderr).strip()[-1000:]
        qa_blocked_by_pending = qa.returncode != 0 and "PENDENTE" in qa_out

        if prev.returncode == 0 and (job_dir / "build" / "deck.pdf").exists():
            visual_gate = run_visual_gate(job_dir)
            sheet = job_dir / "build" / "qa_challenge_sheet.png"
            ev_path = job_dir / "build" / "visual_qa_evidence.json"
            if sheet.exists():
                vlm = query_vlm_auditor(caller, sheet)
                calls += 1
                in_tok += vlm["llm_call"]["input_tokens"]
                out_tok += vlm["llm_call"]["output_tokens"]
                lat_ms += vlm["llm_call"]["latency_ms"]
                canary_match = verify_canary_against_evidence(ev_path, vlm["canary_predicted"])
                verify_exit = None
                if canary_match and (visual_gate or {}).get("total_violations", 1) == 0:
                    vr = run_cmd(
                        [
                            sys.executable,
                            str(VISUAL_QA),
                            str(job_dir),
                            "--mode",
                            "deck",
                            "--verify-audit",
                            "--canary",
                            vlm["canary_predicted"],
                        ],
                        cwd=REPO_ROOT,
                    )
                    verify_exit = vr.returncode
                vlm_audit = {
                    "canary_predicted": vlm["canary_predicted"],
                    "canary_match": canary_match,
                    "verify_exit": verify_exit,
                    "defects_found": vlm["defects_found"],
                    "summary": vlm["summary"],
                }

    # Injected visual defect probe for render_visual_stress cases
    defect_probe = None
    defect_type = (case.get("ground_truth") or {}).get("injected_visual_defect")
    if defect_type:
        probe_dir = job_dir / "defect_probe"
        probe_pptx = probe_dir / "deck.pptx"
        build_injected_defect_pptx(defect_type, probe_pptx)
        pdf_p, pngs = pptx_to_pdf_and_png(probe_pptx, probe_dir / "previews", dpi=80)
        if pdf_p and pngs:
            probe_gate = run_visual_gate(probe_pptx)
            probe_sheet = probe_dir / "qa_challenge_sheet.png"
            probe_ev = probe_dir / "visual_qa_evidence.json"
            probe_vlm = query_vlm_auditor(caller, probe_sheet) if probe_sheet.exists() else None
            probe_canary_match = False
            probe_vlm_detected = False
            if probe_vlm:
                calls += 1
                in_tok += probe_vlm["llm_call"]["input_tokens"]
                out_tok += probe_vlm["llm_call"]["output_tokens"]
                lat_ms += probe_vlm["llm_call"]["latency_ms"]
                probe_canary_match = verify_canary_against_evidence(probe_ev, probe_vlm["canary_predicted"])
                joined = (" ".join(probe_vlm["defects_found"]) + " " + probe_vlm["summary"]).lower()
                probe_vlm_detected = len(probe_vlm["defects_found"]) > 0 or any(
                    kw in joined
                    for kw in (
                        "sobrepo", "overlap", "colis", "contraste", "contrast",
                        "cortad", "borda", "clipp", "overflow", "fora", "cinza", "gray", "vazio", "placeholder"
                    )
                )
            defect_probe = {
                "injected_defect": defect_type,
                "gate_violations": probe_gate.get("total_violations", 0),
                "gate_violation_details": probe_gate.get("violations", []),
                "gate_detected": (probe_gate.get("total_violations") or 0) > 0,
                "canary_predicted": probe_vlm["canary_predicted"] if probe_vlm else "",
                "canary_match": probe_canary_match,
                "vlm_defects_found": probe_vlm["defects_found"] if probe_vlm else [],
                "vlm_detected": probe_vlm_detected,
            }

    return {
        "case_id": case["id"],
        "category": case["category"],
        "config": "B",
        "llm_calls": calls,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "latency_ms": round(lat_ms, 1),
        "api_error": api_err,
        "repair_attempted": repair_attempted,
        "validate_ok": val_ok,
        "validate_output": val_out[-1000:],
        "build_ok": build_ok,
        "build_output": build_out,
        "qa_exit": qa_exit,
        "qa_blocked_by_pending": qa_blocked_by_pending,
        "qa_output": qa_out,
        "pptx_exists": pptx_path.exists(),
        "slide_count": slide_count,
        "extracted_text": extracted_text,
        "raw_output": raw_yaml,
        "visual_gate": visual_gate,
        "vlm_audit": vlm_audit,
        "defect_probe": defect_probe,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", default=str(REPO_ROOT / "evals" / "dataset.json"))
    ap.add_argument("--cases", default="all", help="'all' or comma-separated IDs like C01,C05")
    ap.add_argument("--configs", default="A,B", help="Comma-separated configs to run (A,B)")
    ap.add_argument("--model", default="gemini-3.5-flash-lite")
    ap.add_argument("--temperature", type=float, default=0.1)
    ap.add_argument("--delay", type=float, default=5.0, help="Min seconds between Gemini API calls")
    ap.add_argument("--run-id", default="v1_eval")
    args = ap.parse_args()

    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    cases = dataset["cases"]
    if args.cases.lower() != "all":
        wanted = {c.strip().upper() for c in args.cases.split(",") if c.strip()}
        cases = [c for c in cases if c["id"].upper() in wanted]

    configs = [c.strip().upper() for c in args.configs.split(",") if c.strip()]
    run_dir = REPO_ROOT / "evals" / "runs" / args.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    results_path = run_dir / "results.json"

    if results_path.exists():
        state = json.loads(results_path.read_text(encoding="utf-8"))
    else:
        state = {
            "run_id": args.run_id,
            "model": args.model,
            "temperature": args.temperature,
            "delay": args.delay,
            "dataset_version": dataset.get("dataset_version"),
            "results": [],
        }

    done_keys = {(r["config"], r["case_id"]) for r in state["results"]}
    api_key = load_api_key()
    caller = GeminiCaller(api_key=api_key, model=args.model, delay=args.delay, temperature=args.temperature)

    for cfg in configs:
        for case in cases:
            if (cfg, case["id"]) in done_keys:
                print(f"[SKIP] {cfg} / {case['id']} already completed in {args.run_id}")
                continue
            print(f"[RUN ] {cfg} / {case['id']} ({case['category']}) ...")
            if cfg == "A":
                res = run_config_a(case, caller, run_dir)
            elif cfg == "B":
                res = run_config_b(case, caller, run_dir)
            else:
                raise ValueError(f"Unsupported config: {cfg}")
            state["results"].append(res)
            done_keys.add((cfg, case["id"]))
            results_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            print(
                f"       done: pptx={res['pptx_exists']} slides={res['slide_count']} "
                f"calls={res['llm_calls']} lat={res['latency_ms']}ms"
            )

    print(f"OK: results saved to {results_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

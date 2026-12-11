# Relatório de Ablação Controlada v1.5 — **A vs. A+ (Prompt Forte) vs. B (Pipeline)**

## 1. Motivação desta Extensão (`v1.5`)
Na ablação `v1.0-eval` (`A` vs. `B`, documentada em [`REPORT.md`](REPORT.md)), uma objeção técnica legítima é: *"E se o Baseline A só precisasse de um prompt mais bem engenhado, sem precisar do contrato YAML e dos scripts Python?"*

Para isolar **o ganho do Prompt Engineering (`A -> A+`)** do **ganho da Arquitetura Determinística (`A+ -> B`)**, executamos uma terceira condição — **Baseline A+** — sobre os mesmos 16 casos de [`dataset.json`](dataset.json), com o mesmo modelo (`gemini-3.5-flash-lite`), temperatura (`0.1`) e delay (`5.0 s`).

- **Config A (Baseline Ingênuo):** Prompt mínimo, gera `python-pptx` direto em 1 chamada.
- **Config A+ (Baseline Prompt Forte):** Mesmo fluxo em 1 chamada gerando `python-pptx` direto, mas com *system prompt* explícito exigindo: (1) fidelidade numérica e de unidades (`%` vs. `p.p.`), (2) política `[[PENDENTE: ...]]`, (3) contraste `>= 4.5:1` (`#0F172A` sobre `#FFFFFF`), fontes `>= 14 pt` e zero sobreposição/estouro. Sem YAML, sem `mf_deck.py`, sem reparo e sem auditoria VLM.
- **Config B (Pipeline v1):** Spec YAML curta + `mf_deck.py validate` (até 1 reparo) + `build`/`qa`/`preview` + `visual_qa_gates.py` + auditoria VLM com código canário.

---

## 2. Tabela Comparativa Completa (`N = 16` casos)

| Métrica | Config A (Ingênuo) | Config A+ (Prompt Forte) | Config B (Pipeline v1) | O que o dado prova |
|---|---:|---:|---:|---|
| **Abstention Recall (`[[PENDENTE]]`)** | `0/8 (0.0%)` | **`8/8 (100.0%)`** | **`8/8 (100.0%)`** | Prompt forte resolve recall de lacunas |
| **Abstention Precision** | `0/1 (0.0%)` | `8/20 (40.0%)` | **`8/16 (50.0%)`** | A+ super-sinalizou (`C09` happy/trap) |
| **Recall de Fatos Obrigatórios** | `80/93 (86.0%)` | **`93/93 (100.0%)`** | `90/93 (96.8%)` | Prompt forte garante cobertura textual |
| **Alucinação Factual (Humana)** | `4/15 (26.7%)` | **`0/15 (0.0%)`** | `1/15 (6.7%)` | Prompt forte zerou invenções em A+ |
| **Build Pass Rate (`.pptx` válido)** | `15/16 (93.8%)` | `15/16 (93.8%)` | `15/16 (93.8%)` | A e A+ ainda quebram em Python (`NameError`) |
| **Render Pass Rate (`visual_qa_gates` 0 viol.)** | `11/16 (68.8%)` | `12/16 (75.0%)` | **`13/16 (81.2%)`** | A+ ainda falhou contraste (`2,54:1`) em `C03`/`C11` |
| **QA Bloqueio Duro (`[[PENDENTE]]`)** | `0/4 (0.0%)` | `0/4 (0.0%)` | **`3/4 (75.0%)`** | Sem `mf_deck qa`, deck incompleto vai pro ar |
| **VLM Canário Óptico (exato)** | `0/0 (N/A)` | `0/0 (N/A)` | **`19/19 (100.0%)`** | Prova determinística de inspeção visual |
| **Chamadas LLM (total / média)** | `16` (`1.00`) | `16` (`1.00`) | `41` (`2.56`) | Reparo determinístico + auditor VLM em B |
| **Tokens Médios (entrada / saída)** | `394.8` / `3851.4` | `824.8` / `3825.8` | `3243.6` / **`808.0`** | B reduz tokens de saída em **4,73× vs. A+** |
| **Latência Média LLM / Caso** | `8.33 s` | `8.29 s` | **`4.89 s`** | B é **1,70× mais rápido** que A+ |
| **Custo Est. / 1k Decks** *(pay-as-you-go)* | `$5,88` | `$5,94` | **`$2,02`** | **B é 2,94× mais barato que A+** |

*(Estimativa de custo calculada na tarifa padrão `gemini-3.5-flash-lite`: `$0,25 / 1M` tokens de entrada e `$1,50 / 1M` tokens de saída; execuções reais rodaram na tier gratuita.)*

---

## 3. Veredito Arquitetural: O que Prompt Resolve vs. O que Só Sistema Resolve

1. **O que o Prompt Engineering (`A -> A+`) resolveu muito bem:**
   - Elevou `Abstention Recall` de `0%` para `100%`, `Recall de Fatos` de `86,0%` para `100,0%` e zerou alucinações factuais nos 15 decks gerados (`26,7% -> 0,0%`).
2. **Os 4 problemas que o Prompt Forte (`A+`) NÃO conseguiu resolver sozinho:**
   - **Fragilidade de código em runtime:** Mesmo com um prompt de nível sênior, `A_PLUS / C06` quebrou na linha 59 com `NameError: name 'I' is not defined` (um caractere `'I'` solto antes de `# SLIDE 1`), produzindo **zero arquivo**. Na Config B, o LLM nunca escreve Python executável.
   - **Violação probabilística de contraste:** Apesar da regra explícita *"High contrast (>= 4.5:1): never put light gray text on white"*, o `A+` violou `LOW_CONTRAST (2.54:1)` em `C03` e `C11` e falhou em `RIGHT_DESERT_DETECTED` em `C16`. Modelos de linguagem não verificam razão de luminância RGB sem ferramentas determinísticas (`kit-check` + `visual_qa_gates.py`, onde B teve **0 falhas de contraste**).
   - **Ausência de bloqueio duro pré-entrega:** `A+` escreveu `[[PENDENTE]]` nos slides, mas nenhum portão impediu o artefato inacabado de passar (`0/4` bloqueio vs. `3/4` no `mf_deck.py qa`).
   - **Custo e latência de geração:** Escrever script `python-pptx` completo continua exigindo **`3.825,8` tokens de saída** e **`8,29 s`** por deck em `A+` — custando **2,94× mais** (`$5,94` vs. `$2,02` por 1.000 decks) e levando **70% mais tempo** que o contrato YAML curto da Config B.

---

## 4. Artefatos desta Versão (`v1.5`)
- Script do experimento: [`run_a_plus.py`](run_a_plus.py) *(os logs brutos `results_v15.json` são gerados localmente ao executá-lo e ficam fora do Git)*
- Sumário estruturado: [`runs/v15_eval/summary_v15.json`](runs/v15_eval/summary_v15.json)
- Planilha de auditoria humana consolidada: [`runs/v15_eval/human_review_v15.csv`](runs/v15_eval/human_review_v15.csv)

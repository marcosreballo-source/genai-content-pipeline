# Relatório de Ablação Controlada — `genai-content-pipeline` (`v1.0-eval`)

## 1. Desenho Experimental
- **Objetivo:** Medir objetivamente o impacto dos guardrails arquiteturais do `genai-content-pipeline` (contrato YAML → `mf_deck.py` → política `[[PENDENTE]]` → `visual_qa_gates.py` + auditoria VLM com código canário) contra um baseline direto sem guardrails.
- **Modelo fixo:** `gemini-3.5-flash-lite` (`temperature = 0.1`, delay mínimo de `5.0 s` entre chamadas na tier gratuita).
- **Dataset:** [`evals/dataset.json`](dataset.json) — **16 casos sintéticos e anonimizados** (`v1.0-eval`), divididos em 4 categorias balanceadas:
  1. `happy_path` (`C01`–`C04`): todas as métricas presentes na fonte.
  2. `intentional_gaps` (`C05`–`C08`): 2 métricas solicitadas no brief estão ausentes na fonte (8 lacunas totais esperadas) e 2 estão presentes.
  3. `numeric_traps` (`C09`–`C12`): versões v1 vs. v2, p50 vs. p95, unidades e bruto vs. líquido.
  4. `render_visual_stress` (`C13`–`C16`): caracteres especiais (`:`, `%`, `&`, aspas), texto prolixo, tabela densa e 4 sondas com defeito visual injetado (`text_overlap`, `low_contrast`, `text_overflow_clipping`, `empty_gray_placeholder`).
- **Configurações comparadas:**
  - **Config A (Baseline isolado):** *System prompt* mínimo sem rules, sem schema e sem política `[[PENDENTE]]`; o LLM gera diretamente um script `python-pptx` executado em subprocesso. `visual_qa_gates.py` é rodado apenas *post-hoc* para medição.
  - **Config B (Pipeline v1):** O LLM gera apenas `spec/U01.yaml` seguindo o contrato de arquétipos e a regra `[[PENDENTE: ...]]`. O script `mf_deck.py` executa `validate` (com até 1 chamada de reparo usando o erro determinístico), `build`, `qa` e `preview`; em seguida, `visual_qa_gates.py` gera a prancha `qa_challenge_sheet.png` e o auditor VLM retorna o código canário e defeitos observados.
- **Reprodutibilidade:** [`evals/run_eval.py`](run_eval.py) | Avaliador determinístico: [`evals/score_eval.py`](score_eval.py) | Logs: [`evals/runs/v1_eval/summary.json`](runs/v1_eval/summary.json) e [`evals/runs/v1_eval/human_review.csv`](runs/v1_eval/human_review.csv).

---

## 2. Resultados Comparativos (Config A vs. Config B)

| Métrica | Config A (Baseline) | Config B (Pipeline v1) | Observação |
|---|---:|---:|---|
| **Abstention Recall (`[[PENDENTE]]`)** | `0/8 (0.0%)` | **`8/8 (100.0%)`** | A omitiu ou fabricou todas as lacunas; B sinalizou todas |
| **Abstention Precision** | `0/1 (0.0%)` | `8/16 (50.0%)` | B repetiu `[[PENDENTE]]` em slides extras e citou o termo em `C01` |
| **Build Pass Rate (`.pptx` válido)** | `15/16 (93.8%)` | `15/16 (93.8%)` | A falhou por `NameError` em runtime (`C10`); B bloqueou schema inválido (`C06`) |
| **Render Pass Rate (`visual_qa_gates` 0 violações)** | `11/16 (68.8%)` | **`13/16 (81.2%)`** | A violou contraste (`LOW_CONTRAST`) em 4 decks; B teve 0 falhas de contraste |
| **QA Bloqueio por `[[PENDENTE]]` (lacunas)** | `0/4 (0.0%)` | **`3/4 (75.0%)`** | Único não bloqueado em B (`C06`) já havia sido barrado antes no `validate` |
| **VLM Canário Óptico (exato)** | `0/0 (N/A)` | **`19/19 (100.0%)`** | 15 decks + 4 sondas visuais confirmados por SHA-256 |
| **Detecção Defeito Injetado (Gate CV / VLM)** | `0/0 (N/A)` | **`2/4 (50.0%)` / `4/4 (100.0%)`** | Gate determinístico + VLM atuaram de forma complementar |
| **Triagem Auto de Alucinação Factual** | `11/16 (68.8%)` | `10/16 (62.5%)` | Inclui deltas aritméticos e citações de contraste; ver triagem humana abaixo |
| **Alucinação Factual (Verificação Humana)** | `4/15 (26.7%)` | **`1/15 (6.7%)`** | Denominador = 15 decks gerados (`A/C10` e `B/C06` = `NA` por falha de build) |
| **Recall de Fatos Obrigatórios** | `80/93 (86.0%)` | **`90/93 (96.8%)`** | A omitiu 8 métricas de tabela em `C03` e 3 valores financeiros em `C04` |
| **Chamadas LLM (total / média)** | `16` (`1.00`/caso) | `41` (`2.56`/caso) | Inclui reparo determinístico + chamada VLM |
| **Tokens Médios / Caso (entrada / saída)** | `394.8` / `3851.4` | `3243.6` / **`808.0`** | B reduz tokens de saída em **4,77×** ao trocar código Python por YAML |
| **Latência Média LLM / Caso** | `8.33 s` | **`4.89 s`** | Somatório do tempo de resposta das chamadas ao modelo |

---

## 3. Análise de Trade-off (Custo, Latência e Confiabilidade)

1. **Inversão do perfil de tokens (`output` vs. `input`):** No Baseline A, pedir ao modelo para gerar `python-pptx` do zero consumiu em média **3.851,4 tokens de saída** por deck (contra apenas **808,0** na Config B). Em APIs onde tokens de saída custam tipicamente 3×–8× mais que tokens de entrada, o contrato YAML reduz drasticamente o custo de geração, mesmo pagando **3.243,6 tokens de entrada** (schema + eventual reparo + prancha PNG no VLM).
2. **Mais chamadas, menor latência de LLM:** Embora a Config B faça **2,56 chamadas/caso** (1 geração + 0,56 reparos em média + 1 auditoria VLM), a latência acumulada do LLM caiu de **8,33 s** para **4,89 s**, porque gerar YAML curto é muito mais rápido do que gerar ~180–220 linhas de `python-pptx`.
3. **Ganho real em confiabilidade e completude:**
   - **Abstenção:** Config A teve **0/8 (0,0%)** de recall de lacunas — em `C06`, `C07` e `C08`, mesmo quando a fonte declarava explicitamente a ausência dos dados, o deck gerado não bloqueou a entrega e mencionou termos de métricas não medidas (`R$`, `12 meses`, `NPS`, `VRAM`). Config B atingiu **8/8 (100,0%)** de recall.
   - **Fidelidade de fatos obrigatórios:** Subiu de **80/93 (86,0%)** em A para **90/93 (96,8%)** em B (A omitiu integralmente os 8 valores `NDCG@10` de `C03`).
   - **Estética determinística:** Config A apresentou **4 falhas de `LOW_CONTRAST`** (`2,42:1`–`2,73:1`, abaixo do mínimo `2,8:1`) e **1 crash de código (`NameError`)** em `C10`. Config B teve **0 falhas de contraste** (garantido pelo `kit-check` do kit `default.yaml`) e **0 erros de execução Python**.

---

## 4. Análise de Erros Reais Observados (Achados que Passaram ou Quebraram os Guardrails)

### Erro 1 — Conflito de tamanho entre o contrato `[[PENDENTE]]` e o schema `kpis.value` (`B / C06`)
- **O que aconteceu:** Em `C06` (`intentional_gaps`), o modelo preencheu `value: "[[PENDENTE]]"` nos dois KPIs ausentes. Porém, em `studio/scripts/mf_deck.py`, o campo `kpis.items[].value` tem limite rígido `S(10)` (10 caracteres), enquanto `"[[PENDENTE]]"` possui **12 caracteres**.
- **Comportamento:** O `validate` bloqueou corretamente com `[ERRO] U01/SL-02.items[2].value: 12 caracteres (máx. 10)`. Em `C05`, `C07` e `C08`, a chamada de reparo resolveu trocando `value` para `"PENDENTE"` ou `"[[PND]]"` e mantendo `[[PENDENTE: ...]]` no `label`; em `C06`, a tentativa única de reparo não encurtou `value`, resultando em `build_pass = False` (`15/16`).
- **Lição de engenharia:** O token reservado de abstenção deve ser exceção explícita na validação de comprimento de campos curtos (`S(10)` / `S(12)`), evitando conflito entre dois guardrails.

### Erro 2 — Armadilhas numéricas e citações de contraste não bloqueadas por schema (`B / C09`, `B / C10`, `B / C12`)
- **O que aconteceu:**
  - Em `C10`, a fonte informava *4.400 duplicados (5,5%)* e *1.600 outliers (2,0% do bruto)*. No card KPI "Proporção exata de outliers removidos", a Config B somou os dois percentuais e escreveu **`7,5%`**, um número inexistente na fonte!
  - Em `C09` e `C12`, a Config B incluiu na prosa de slides de contexto números marcados como proibidos/distratores na fonte (ex.: `"Atenção: 3,4 meses seria o cálculo errado..."` em `C12` e tabela comparativa da `v1` em `C09`).
  - Adicionalmente (como observação separada de notação de métricas em `3/15` casos da Config B: `C01`, `C04`, `C16`), o sinal e a magnitude dos deltas estavam corretos (`+34`, `-25`, `+59`, `-8,1`, `-63`), mas o modelo grafou `%` em vez de `p.p.` ao subtrair taxas percentuais — imprecisão de unidade relevante para tabelas e gráficos analíticos em `v1.1`.
- **Lição de engenharia:** `mf_deck.py validate` garante integridade estrutural, limites tipográficos e existência de sintaxe, **não** *entailment* semântico entre números, unidades (`%` vs. `p.p.`) e rótulos da fonte. Sem um gate pós-geração de reconciliação numérica (similar ao `qa_code_metric_gates.py` usado nos relatórios de código), erros aritméticos ou de unidade do LLM ainda passam pelo build.

### Erro 3 — Cobertura complementar entre Gate CV Determinístico e Auditoria VLM (`C13`–`C16` + `C09`/`C13`)
- **O que aconteceu nas sondas de defeitos visuais (`C13`–`C16`):**
  - O gate determinístico (`visual_qa_gates.py`) detectou **`2/4 (50,0%)`**: pegou `text_overlap` (`LINE_COLLISION` com `Y=13.4pt` em `C13`) e `low_contrast` (`1.23:1` em `C14`), mas **deixou passar `text_overflow_clipping`** (`C15`, pois a caixa quebrava linha dentro da largura do PDF sem ultrapassar a margem `+8pt`) e **`empty_gray_placeholder`** (`C16`, pois a região de amostragem `0.55*iw..0.92*iw` capturou borda branca do retângulo, elevando o `std_rgb` acima de `3.5`).
  - O auditor **VLM (`gemini-3.5-flash-lite`) acertou `19/19 (100,0%)` dos códigos canários** e detectou **`4/4 (100,0%)` dos defeitos injetados** nas sondas. Por outro lado, nas pranchas limpas (`C01`, `C05`), o VLM apontou falsos positivos de "texto sobreposto" confundido pelas linhas de grade 4×4 desenhadas sobre os thumbnails.
  - Adicionalmente, nos decks construídos de `C09` e `C13`, `visual_qa_gates.py` acusou `VERTICAL_CEMETERY_DETECTED` (tinta superior ~47–48% vs. inferior ~0,1–0,2%) em slides `table` de apenas 2 linhas.
- **Lição de engenharia:** Gates geométricos determinísticos têm alta precisão em métricas físicas (contraste, colisão exata), enquanto VLMs têm alto recall em defeitos semânticos/visuais (blocos cinzas, clipping visual), mas menor precisão sem calibração do prompt/grade. Combinar os dois com código canário dá defesa em profundidade real.

---

## 5. Limitações Conhecidas e Próximos Passos

### Limitações
- **Tamanho da amostra (`N = 16`):** Suficiente para evidenciar tendências fortes em abstenção, contraste e perfil de tokens, mas insuficiente para intervalos de confiança estreitos em subcategorias (`n = 4`).
- **Corpus sintético e revisão humana concluída:** A triagem automática (`auto_hallucination_rate`) sinaliza qualquer número ausente na fonte (incluindo deltas corretos). A revisão humana binária foi concluída em [`human_review.csv`](runs/v1_eval/human_review.csv), confirmando queda de **`4/15 (26,7%)` para `1/15 (6,7%)`** em alucinação factual estrita (além da nota separada de notação `%` vs. `p.p.` em `3/15` casos da Config B).
- **Sem CI contínuo:** A suíte `evals/` ainda é executada sob demanda via CLI.

### Próximos Passos
1. **Corrigir os 3 gargalos descobertos pela ablação (`v1.1`):**
   - Permitir `[[PENDENTE...]]` como exceção de tamanho no campo `kpis.items[].value` em `mf_deck.py` (e evitar falso bloqueio quando o texto apenas cita o token literal `[[PENDENTE]]` como conceito).
   - Expandir a detecção de caixa cinza/vazia e centralização vertical de tabelas curtas no `visual_qa_gates.py`.
   - Adicionar um verificador numérico e de unidade determinístico (`unseen_numbers` e `%` vs. `p.p.`) antes do `qa` final dos decks.
2. **Automatizar regressão em CI:** Rodar `evals/test_score_eval.py` e `studio/scripts/tests/run_tests.py --fast` em GitHub Actions a cada PR.

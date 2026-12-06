# 10 · Models and AI Stack

| | |
|---|---|
| Version | 0.9 · 6 December 2026 (§0 = as built) · 0.6 |
| Read with | `01` §3 (C7 LLM access), `08` (Summary and RCA agents), `11` (resilience), `04` (build steps B09a, B09b) |
| Principle | **Right-size every call.** Fast typed decisions go to a local decision model (Laya). Language and reasoning go to hosted frontier models through **your LiteLLM server**. Retrieval uses local embedding and reranker models. Deterministic code does arithmetic and policy. |

---

## 0. As built (v0.9)

| Blueprint item | As built | Still planned |
|---|---|---|
| Model access | **Your LiteLLM** through its OpenAI-compatible API, aliases `mi-fast` and `mi-reasoning`; mode, URL, key, aliases and prices set in **Admin → AI models** (live). The LOB agents follow the same Admin settings (sent with each A2A request; their API key stays their own) | `mi-decide` (Laya), `mi-deep`, `mi-embed`, `mi-rerank` |
| Modes | `rules` (no model calls; deterministic templates), `live`, `record`, `replay` (cassettes). Any failure degrades to the rules output; an incident never fails because of a model | — |
| What the model does | Rewording only: Commander narrative (`reasoning`), exec update and summary text (`fast`), RCA narrative (`reasoning`), Scribe extra tags (`fast`), LOB narrative (`fast`). **Numbers, tags, decisions and approvals always come from code** | Laya decisions D1–D9 |
| **AI usage metering** | Every call → `mi_llm_call`: time, MI, agent, alias, model, **input tokens, output tokens**, latency, success, estimated **cost** (Admin price list, USD per 1M tokens by model, alias or `*`). Views: MI → *AI usage* (that MI's agents), **My AI usage** (only MIs the user handled), **Admin → AI usage** (totals, per day, by agent, model, alias and MI, with filters) | Budgets enforced per MI/agent; LiteLLM virtual keys per agent |
| Demo model server | **LiteLLM emulator** (`mock-litellm` :8800): real request/response shapes with a `usage` block; returns given text unchanged for rewrites and keyword tags for tagging, so it never invents facts | — |
| Local models (§2, §5) | — | Laya, Qwen3 embeddings/reranker, pinned weights (`make models` pulls pinned weights; not wired to the agents yet) |

---

## 1. Model tiers
| Tier | What it does | Model(s) | Where it runs | License |
|---|---|---|---|---|
| **T0 Deterministic** | Thresholds, counts, impact maths, OPA policy, dedup | No model | Code | — |
| **T1 Decide** (System 1) | Fast, grounded, typed decisions with calibrated confidence | **Laya**: `convaiinnovations/laya-typed-decisions` (421M), `laya` (421M, English), `laya-multilingual` (322M) | **Local**, container `mi-decide` (CPU; GPU optional) | Apache 2.0 |
| **T2 Generate (fast)** | Short drafts, chat answers, exec summaries, decision fallback | `mi-fast` → **Claude Haiku 5.5** (`claude-haiku-5-5`) | Your LiteLLM → Anthropic API / Amazon Bedrock | Commercial |
| **T3 Reason** | Triage, LOB diagnosis, runbook interpretation, Commander decisions, full summaries, comms | `mi-reasoning` → **Claude Sonnet 5.5** (`claude-sonnet-5-5`) | Your LiteLLM | Commercial |
| **T4 Deep** | Final RCA, RCA self-critique, PIR, hard ambiguous cases | `mi-deep` → **Claude Opus 5.5** (`claude-opus-5-5`) | Your LiteLLM | Commercial |
| **Retrieve** | Embeddings for knowledge, history, memory; reranking | **Qwen3-Embedding-0.6B** (1024-dim) + **Qwen3-Reranker-0.6B** | Local (`mi-embed`, `mi-rerank` containers) or via LiteLLM | Apache 2.0 |
| **Protect** | PII detection and anonymisation | Presidio + spaCy `en_core_web_lg` | Local | MIT |

> **Aliases, not model names, in code.** Agents only ever ask for `mi-decide`, `mi-fast`, `mi-reasoning`, `mi-deep`, `mi-embed`, `mi-rerank`. You map aliases to models on your LiteLLM server (or in `models.lock.yaml` for local ones). On Bedrock, use the Claude model IDs available in your region. Swapping models is a config change, followed by `make eval`.

### 1.1 Open-weight alternatives (optional, local, behind your LiteLLM)
Use these for a fully offline demo, a cost-free development loop, or data-residency tests:

| Alias it can back | Model | Notes |
|---|---|---|
| `mi-fast` (offline) | **gpt-oss-20b** (Apache 2.0) | MoE, ~16 GB VRAM class; good tool use; serve with vLLM or Ollama |
| `mi-fast` / `mi-reasoning` (offline) | **Gemma 4** or a **Qwen** instruct model (check each checkpoint's licence) | Pick by GPU memory; run evals before use |
| `mi-reasoning` (offline, larger GPU) | **gpt-oss-120b** (Apache 2.0) | Needs a large single GPU |

**Default stays hosted Claude.** Open-weight models must pass the same eval gate (file 04, B22) before an alias points at them.

---

## 2. Laya: where it fits

### 2.1 What it is
- An open-weight, non-autoregressive decision model from Convai Innovations, released under **Apache 2.0** as an open alternative to TypeSafe's Jev.
- It doesn't write text. It scores predefined options and returns typed answers with probabilities.
- **Question types:** `choice` (labels with descriptions), `score` (ordered scale) and `noul` (yes/no; the output is the probability of "yes").
- **Install:** `pip install laya` (Python 3.10+); `laya[serve]` adds an HTTP server.
- **Latency:**
  - GPU (T4): about 33–40 ms for one question.
  - CPU (preloaded): about 193–464 ms per request. That's fine for our decision gates, so **no GPU is required**.
- **Context:** 512 tokens (English `laya`); 1,024 tokens for `laya-multilingual` and `laya-typed-decisions`. **Feed it selected evidence, not whole documents.**

### 2.2 Caveats we design around
- **Fine-tune it on our decisions.** Zero-shot accuracy is low: the base English checkpoint scored 0.362 on Convai's typed-decision benchmark, against 0.766 for the fine-tuned typed-decisions checkpoint. Convai's notebook covers building the dataset, training, calibration, evaluation and pushing to the Hub, and runs on Kaggle's free 2× T4 GPUs.
- **Recalibrate before trusting probabilities.** The shipped checkpoints are over-confident, so refit calibration on our own data. Gate on `confidence`, because `action.act_probability` has no usable signal yet.
- **Check `noul` answers.** On the English checkpoint they can be pulled toward their own `false:`/`true:` labels, so validate them on our data.
- **No continuous learning** in the package. Retraining is our job (section 2.6).

### 2.3 Decisions Laya makes (T1), with escalation
| # | Decision point | Question(s) | Grounding input (≤ 512–1,024 tokens) | Act if confidence ≥ | Else |
|---|---|---|---|---|---|
| D1 | **Alert actionability** (intake) | `choice`: actionable / noise / duplicate / maintenance | OpsRamp alert JSON + CI + open-change flag | 0.90 | Keep the alert; the LLM decides at triage |
| D2 | **Incident relationship** (Coordinator) | `choice`: child / duplicate / independent | Two incident digests + shared CIs + deterministic score | 0.90 **and** agrees with the score | Coordinator LLM review (Tier 2 proposal) |
| D3 | **MI criteria pre-check** (P2 watch) | `noul`: meets MI criteria? `score`: impact 1–5 | Impact counts (deterministic) + service criticality | 0.85 | Commander LLM decides |
| D4 | **LOB engagement** (triage) | `noul` per LOB: ERP, Security, Network, Cloud | Alert cluster summary + CI classes | 0.80 per LOB | Engage anyway (cheap) and let the LOB agent rule out |
| D5 | **Inbound email triage** | `choice`: exec ETA request / user complaint / vendor advisory / customer escalation / noise; `score`: urgency | Email subject + first 800 chars + sender role | 0.85 | Comms LLM classifies |
| D6 | **Teams/A2A message intent** | `choice`: command / question / status update / chatter | Message text | 0.90 | Chat responder LLM |
| D7 | **Comms safety gate** (before send) | `noul`: contains unverified ETA? contains IOC or security detail? contains blame? | Draft + current summary facts | Block if p(yes) ≥ 0.30 | Human review |
| D8 | **Grounding check** (Summary and RCA) | `noul`: "statement supported by evidence?" | One statement + its cited evidence snippets | Keep if ≥ 0.80 | Rewrite as "unconfirmed" or LLM re-check |
| D9 | **Runbook match pre-filter** | `choice` among top-3 retrieved runbooks + "none" | Symptom summary + runbook symptom lists | 0.85 | Runbook agent LLM decides |

**Never delegated to Laya:** approvals (Tier 2/3 stay human), remediation choice, RCA conclusions, or any free-text output.

**Escalation ladder:** Laya (ms, local) → `mi-fast` → `mi-reasoning` → human. Every decision records model, version, confidence, the path taken and the final outcome, for calibration and audit.

### 2.4 Serving
- Container **`mi-decide`**: `laya[serve]` behind our thin FastAPI wrapper `POST /decide/{decision_id}`.
  - The wrapper holds the question templates (D1–D9) and per-decision **calibration temperature**.
  - It also holds per-decision thresholds and a Redis cache (60 s), and emits OTel spans.
- `decision_client` in `mi_common` supports `live | record | replay`, the same as `llm_client`.
- Settings: `Router(max_loaded=1)` on CPU to save memory, preloaded at start (avoids the 7–10 s reload); `USE_TF=0`.

### 2.5 Shipping the model weights with the code (git-pulled, pinned)
The application repo **references** the Hugging Face model repos at **pinned commits**. Weights are pulled, not committed: about 1.7 GB per 421M checkpoint at fp32.

```
models/
├─ models.lock.yaml              # source of truth: repo, revision (commit SHA), files, sha256, licence
├─ laya-typed-decisions/         # git submodule → https://huggingface.co/convaiinnovations/laya-typed-decisions  (LFS)
├─ laya/                         # git submodule → https://huggingface.co/convaiinnovations/laya                    (LFS)
├─ qwen3-embedding-0.6b/         # git submodule → https://huggingface.co/Qwen/Qwen3-Embedding-0.6B                (LFS)
├─ qwen3-reranker-0.6b/          # git submodule → https://huggingface.co/Qwen/Qwen3-Reranker-0.6B                 (LFS)
└─ mi-laya-ft/                   # our fine-tuned + calibrated Laya (private HF repo or internal git LFS)
```

**`models.lock.yaml` (example):**
```yaml
models:
  - alias: mi-decide-base
    repo: convaiinnovations/laya-typed-decisions
    revision: <commit-sha>            # pin; never "main"
    license: Apache-2.0
    files: [config.json, model.safetensors, tokenizer.json]
    sha256: { model.safetensors: <sha256> }
  - alias: mi-decide
    repo: northwind/mi-laya-ft        # produced by B09b fine-tuning
    revision: <commit-sha>
  - alias: mi-embed
    repo: Qwen/Qwen3-Embedding-0.6B
    revision: <commit-sha>
    license: Apache-2.0
  - alias: mi-rerank
    repo: Qwen/Qwen3-Reranker-0.6B
    revision: <commit-sha>
    license: Apache-2.0
```

**`scripts/models_pull.sh`** (run by `make models`; idempotent):
```bash
#!/usr/bin/env bash
set -euo pipefail
git lfs install --skip-repo
git submodule update --init --recursive models/        # clones HF repos at the pinned commits
( cd models && for d in */; do (cd "$d" && git lfs pull); done )
uv run python scripts/models_verify.py models/models.lock.yaml   # checks revision + sha256 + licence
```
- **Alternative** (no submodules): `hf download <repo> --revision <sha> --local-dir models/<name>` driven by the lock file.
- **Air-gapped / corporate proxy:** mirror the pinned repos to an internal Git LFS or artifact store and point `HF_ENDPOINT` or the submodule URLs at it.
- **Docker:** `mi-decide`, `mi-embed` and `mi-rerank` images `COPY models/<name>`. The CI image build fails if `models_verify.py` fails.

### 2.6 Fine-tuning and calibration pipeline (build step B09b)
1. **Dataset:** `synth/decisions/` builds labelled examples for D1–D9 from the scenario ground truth, the 24-month synthetic history, the knowledge repo and mutated variants. Target ≥ 2,000 examples per decision, 20% held out.
2. **Train:** Convai's fine-tuning notebook (free Kaggle 2× T4, or any GPU) → `northwind/mi-laya-ft`.
3. **Calibrate:** temperature scaling per decision on the held-out set; store temperatures in `models/mi-laya-ft/calibration.json`.
4. **Evaluate:** accuracy, ECE (calibration error), the escalation rate at each threshold, and agreement with `mi-reasoning`.
5. **Shadow mode first:** in development, Laya runs **alongside** the LLM for 2 weeks of scenario replays. It's enabled per decision only when agreement ≥ 95% at the chosen threshold.
6. **Pin** the new revision in `models.lock.yaml`. Retrain when new incident data or new decision types arrive (no continuous learning).

---

## 3. Model routing by agent
| Agent / component | T1 Laya | T2 `mi-fast` | T3 `mi-reasoning` | T4 `mi-deep` | Retrieve |
|---|---|---|---|---|---|
| Intake / Coordinator | D1, D2 | fallback | merge/major-event reasoning | — | similar incidents |
| MIM Commander | D3, D4 | — | triage, next step | hard ambiguous cases | history, KB |
| LOB agents (ERP, Security, Network, Cloud) | — | — | diagnosis | — | KB, logs |
| Runbook agent | D9 | — | output interpretation | — | runbooks |
| Summary agent | D8 | exec variant | full / handover variants | — | — |
| Comms agent | D5, D7 | short posts | stakeholder / exec drafts | — | templates |
| RCA agent | D8 | — | preliminary RCA | **final RCA + critic** | history, KEDB, PIRs |
| Scribe / PIR | D8 | — | — | PIR | PIRs |
| Chat responder | D6 | answers | complex questions | — | everything |

## 4. Cost and latency controls
- Per-agent virtual keys and budgets on your LiteLLM server; a per-incident token budget in Redis (file 07, A5).
- **Prompt caching** for long, stable system prompts and runbooks, where the provider supports it.
- Laya removes a large share of small LLM calls (classification and gating), which cuts cost and tail latency at incident peaks.
- Under overload, **prioritised shedding** sends P2 and background LLM work to `mi-fast` or defers it (file 11).

## 5. Hardware impact (single host)
| Component | CPU-only | With GPU |
|---|---|---|
| Laya (`mi-decide`), 1 checkpoint loaded | ~2 GB RAM; 0.2–0.5 s per request | T4-class: ~40 ms |
| Qwen3-Embedding-0.6B + Reranker-0.6B | ~3 GB RAM; fine for our corpus size | faster indexing |
| Optional local LLM (gpt-oss-20b) | not recommended | 16–24 GB VRAM |

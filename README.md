# Multi-Agent Cross-Region Research System

A runnable, message-driven multi-agent system that answers research questions —
from broad cross-jurisdiction comparisons ("Compare lithium-ion vs. solid-state
batteries across the US, EU, and China") to narrow factual lookups and vague,
ambiguous prompts — by **dynamically decomposing** each question, researching the
pieces concurrently from **real web sources**, and reconciling the findings into a
fully-cited report.

Every agent uses Claude (Anthropic API, here hosted on **Azure AI Foundry** — Opus
and Sonnet only) as its reasoning engine, with the model chosen per role from a
single `config.py`. Retrieval is **always real** — no synthetic evidence ever.

---

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env            # add your Azure Anthropic endpoints/keys (see below)

# 1) One question -> all observability + output files in the repo root
python main.py "Are solid-state batteries actually better?"

# 2) A whole file of questions -> output/ and observation/ folders
python main.py --suite questions.txt

# 3) Score existing runs with the built-in LLM-as-a-judge
python main.py --judge            # or: python main.py --judge 1 3 5
```

### What each mode writes

| Command | Produces |
|---|---|
| `python main.py "<question>"` | `observability.json`, `observability_run.md`, `output.md`, `output.json` |
| `python main.py --suite questions.txt` | `output/N.md` + `observation/observation_N.{json,md}` per question |
| `python main.py --judge [N ...]` | `eval/scores.json` + a per-question rubric table on stdout |
| `python run_labeled_eval.py [Q1 Q2 ...]` | `Q<i>/` folders, each with `observation.{json,md}` + `output.md` + `eval.{json,md}` |

### Configuration (`.env`)

```bash
# Azure-hosted Claude (Opus + Sonnet only)
ANTHROPIC_ENDPOINT_OPUS="https://<resource>.services.ai.azure.com/anthropic"
ANTHROPIC_DEPLOYMENT_NAME_OPUS="claude-opus-4-7-..."
ANTHROPIC_KEY_OPUS="..."
ANTHROPIC_ENDPOINT_SONNET="https://<resource>.services.ai.azure.com/anthropic"
ANTHROPIC_DEPLOYMENT_NAME_SONNET="claude-sonnet-4-6-..."
ANTHROPIC_KEY_SONNET="..."
```

Useful runtime knobs (all optional, env-overridable):

| Variable | Default | Meaning |
|---|---|---|
| `MARS_SEARCH_ENGINES` | `mojeek,marginalia` | search cascade order (e.g. `google,bing`) |
| `MARS_MAX_SEARCH_QUERIES_PER_NODE` | `5` | cap on searched queries per node |
| `MARS_SEARCH_THROTTLE_LO/HI` | `5/8` | seconds between live searches (global) |
| `MARS_HTTP_TIMEOUT` | `20` | per page-fetch timeout (s) |
| `MARS_LLM_TIMEOUT` | `120` | per LLM-request timeout (s) — a hung call can't stall the run |
| `MARS_OFFLINE` | off | mock the **non-retrieval** LLM steps (retrieval stays real) |

#### Offline mode (`MARS_OFFLINE=1`)

Makes the **non-retrieval** Claude calls (understanding, planning, pruning,
validation, synthesis, report, polish) return deterministic, structurally-valid
canned data, so the whole pipeline — decomposition, concurrent pods, the message
bus, the confidence gate, the citation linter — runs cheaply. **Retrieval is
exempt:** search, page fetching, and the batched extraction always run for real.
With no credentials at all, retrieval simply yields no evidence rather than
fabricating.

---

## Agents and subagents

The system is two tiers: **top-level pipeline agents** that run once per query, and
**per-node subagents** (a "research pod") that run concurrently — one pod per leaf
node of the decomposition.

### Top-level agents

| Agent | File | Model | Role |
|---|---|---|---|
| **Query Understanding** | `agents/query_understanding.py` | Sonnet | Parses the query into `topic`, `regions`, `concepts`, `audiences`, `output_format`, and detects **ambiguity** (emitting `assumptions` + a `scope_note`). Drives dynamic decomposition. |
| **Planner** | `agents/planner.py` | Opus | Builds the DAG of leaf nodes. Decomposition is **dynamic**: a narrow question → 1 node; an ambiguous question → 1 node + explicit scope; a "compare X vs Y across A,B,C" question → a `concept × region` grid. |
| **Orchestrator** | `core/orchestrator.py` | — (asyncio) | Runs ready nodes concurrently in topological waves (`asyncio.gather`), emitting submitted/running/completed CONTROL events for real-parallelism visibility. |
| **Cross-Region Synthesizer** | `agents/synthesizer.py` | Opus | Reconciles each concept's findings across regions, surfacing contradictions rather than averaging them away. |
| **Comparative Reasoner** | `agents/reasoner.py` | Opus | Builds the `concept × region` comparison matrix + key contrasts. |
| **Report Generator** | `agents/reporter.py` | Opus | Assembles the final report, **numbers references `[1]…[n]`**, runs the citation linter, and does an Opus polish pass. Report shape adapts to `output_format` (comparison table / direct answer / stakeholder views). |
| **Judge** (eval) | `eval/judge.py` | Opus | LLM-as-a-judge: scores a completed run against a fixed rubric (see [Evaluation](#evaluation)). |

### Subagents — the research pod (one per node, run concurrently)

A pod is `orchestrator._run_pod()` — a plain async function, not a class hierarchy.
For each `concept × region` (or single) node it runs:

| Subagent | File | Model | Role |
|---|---|---|---|
| **Retrieval Agent** | `agents/retriever.py` | Sonnet | Orchestrates the per-node retrieval pipeline (expand → prune → search → filter/dedupe → fetch → batched extract). Writes `Evidence` to the store. |
| **Search Agent** | `agents/google_search.py` | — (no LLM) | Real web search only. Returns ranked organic results from the active engine; nothing synthetic. |
| **Query Pruner** | `agents/query_pruner.py` | Opus | Collapses over-generated query variants to the minimal set hitting *different* source populations; logs a reason for every dropped query. |
| **Validation Agent** | `agents/validator.py` | Sonnet | Sanity-checks each claim's relevance and may adjust confidence/status. |
| **Organizer** | `agents/organizer.py` | Sonnet | Structures the gated evidence for the node into `OrganizedKnowledge`. |

---

## Architecture (current)

```
User Query
  -> Query Understanding   (topic, regions, concepts, output_format, ambiguity)
  -> Planner               (DYNAMIC DAG: 1 node, or concept x region grid)
  -> Orchestrator          (topological asyncio waves)
       -> Research Pod (one per leaf node, concurrent)
            Retrieval (expand->prune->search->filter->fetch->extract)
              -> Validation -> [confidence gate] -> Organizer
            (writes Evidence into the Evidence Store)
  -> Cross-Region Synthesizer   (reconcile per concept)
  -> Comparative Reasoner        (concept x region matrix)
  -> Report Generator            (numbered refs, linter, Opus polish)
        -> output.md / output.json (+ observability)
  -> [optional] Judge            (rubric scores + combined 0-100)
```

### Retrieval pipeline — REAL results only

Per node: **expand → prune → search → filter/dedupe → fetch → batched extraction**
(gather everything, decide what's worth reading, *then* read it):

1. **Query expansion** (Sonnet) over-generates query variants.
2. **Query pruning** (Opus) keeps the minimal subset hitting *different* source
   populations; each dropped query is logged with a reason.
3. **Search Agent** returns the top real organic results, each tagged with its
   **rank** (1 = top). See [search cascade](#search-engine-cascade--sticky-lock).
4. **Filter + dedupe**: URLs in `dead_sources.json` are skipped; results are
   deduped by URL (best rank kept) and **ranked by source quality** (news /
   `.gov` / `.edu` / reputable orgs preferred over bare files / aggregators).
5. **Fetch** real page text (HTML/text only, capped per node), with a title-match
   check that flags wrong/hallucinated URLs as `title_mismatch`.
6. **One batched extraction call per node** (Sonnet, `force_live`) turns the
   fetched page texts into claims, each tagged with its supporting source.

Every `Evidence` carries a real `source_url` + `source_title` that was **fetched
successfully this run**; claims with no resolvable real source are dropped, so the
report's numbered `[n]` references are all real, working URLs.

### Confidence = source count + rank

```
n           = number of distinct supporting sources
best_rank   = min(rank)                              # 1 = top result
source_term = 1 - 0.5**n                             # 1->.50, 2->.75, 3->.875
rank_term   = max(0, 1 - (best_rank-1)/GOOGLE_TOP_K) # rank1->1.0, rank20->.05
confidence  = 0.5*source_term + 0.5*rank_term
```

Validation may adjust it, but this is the primary driver. The gate
(`CONFIDENCE_THRESHOLD = 0.5`) quarantines anything below it (or marked
`insufficient_evidence`) into `low_confidence_claims.json`.

---

## Agents, message flow, and tool access

Every agent-to-agent handoff is a typed `Message` pushed through the **single
`MessageBus`** (the message `type` labels each arrow). Dashed arrows are tool /
external-service access. No agent returns data without first calling `bus.send()`.

```mermaid
flowchart TD
    U([User query]) --> QU[Query Understanding<br/>sonnet]
    QU -- "CONTROL: scope + ambiguity" --> PL[Planner<br/>opus]
    PL -- "TASK per node" --> ORCH{{Orchestrator<br/>asyncio topo-waves}}

    subgraph POD[Research Pod - one per node, concurrent]
        direction TB
        RET[Retrieval Agent<br/>sonnet] -- EVIDENCE --> VAL[Validation Agent<br/>sonnet]
        VAL -- "VALIDATION + gate" --> ORG[Organizer<br/>sonnet]
        RET --> QP[Query Pruner<br/>opus]
        RET --> SA[Search Agent<br/>no LLM]
    end

    ORCH -- TASK --> RET
    RET -- "CONTROL: search/fetch events" --> BUS[(MessageBus<br/>+ JSONL log)]
    ORG -- ORGANIZED --> SYN[Cross-Region Synthesizer<br/>opus]
    SYN -- SYNTHESIS --> CMP[Comparative Reasoner<br/>opus]
    CMP -- COMPARISON --> REP[Report Generator + linter + polish<br/>opus]
    REP -- REPORT --> OUT([output.md / output.json])
    OUT -. scored by .-> JG[Judge<br/>opus]

    %% evidence + gate
    RET -. writes .-> ES[(Evidence Store)]
    VAL -. confidence .-> ES
    ORG -. reads kept evidence .-> ES
    VAL -. gated claims .-> LC[(low_confidence_claims.json)]
    REP -. citation resolves? .-> ES

    %% tool access (dashed = external)
    SA -. "real search: Mojeek/Marginalia/Bing/Google" .-> WS{{Search engines}}
    RET -. "httpx GET page text" .-> WEB{{Web pages}}
    RET -. "skip known-bad" .-> DS[(dead_sources.json)]

    %% every agent calls the LLM via the one entrypoint
    QU & PL & RET & VAL & ORG & SYN & CMP & REP & QP & JG -. "config.call_claude()" .-> LLM{{Claude<br/>Azure Opus/Sonnet}}
```

### Tool access per agent

| Agent | Tier | LLM | Real search | `httpx` fetch | Reads / writes |
|---|---|---|---|---|---|
| Query Understanding | sonnet | ✅ | – | – | – |
| Planner | opus | ✅ | – | – | – |
| Retrieval | sonnet | ✅ | via Search Agent | ✅ page text | writes Evidence Store; reads/writes `dead_sources.json` |
| Search Agent | — | – | ✅ (Selenium/httpx) | – | – |
| Query Pruner | opus | ✅ | – | – | – |
| Validation | sonnet | ✅ | – | – | sets confidence; writes quarantine |
| Organizer | sonnet | ✅ | – | – | reads kept Evidence |
| Synthesizer | opus | ✅ | – | – | – |
| Comparative Reasoner | opus | ✅ | – | – | – |
| Report Generator | opus | ✅ | – | – | reads Evidence Store (citation linter) |
| Judge | opus | ✅ | – | – | reads observation + output |

All LLM access funnels through the single `config.call_claude()` entrypoint, so
model routing, timeouts, retries, offline mode, and tracing live in one place.

### Message backbone

One shared `MessageBus`, one universal `Message` envelope (`type` is the
discriminator, `payload` carries the serialized typed model). Each send prints live
**and** appends to `logs/run_<conversation_id>.jsonl`:

```
[MSG 7f3a] Planner -> Pod(EU_RegulatoryFramework)   type=TASK
{ ...payload... }
```

---

## How multiple failures are handled

The system is built to **degrade, not crash** — any single failing piece is
isolated, logged, and the run continues with whatever real evidence survived.

| Failure | Handling |
|---|---|
| **Hung / slow LLM call** | Each request has a hard `LLM_TIMEOUT` (120s, `max_retries=0` on the client) so a stalled Azure connection can't wedge the run. `call_claude` wraps a retry loop (`MAX_RETRIES=4`, exponential backoff) for transient errors (rate-limit / overloaded / timeout). |
| **Extraction fails after retries** | The forced-live batched extraction catches the exception, emits an `extraction_failed` CONTROL message, and returns **no evidence** for that node — never fabricated claims. |
| **A search returns nothing** | The Search Agent retries once after a longer back-off (most empties are transient rate-limits), then emits `search_retry` / `search_failed`. |
| **A search engine is blocked / errors** | Engines cascade in strict order; a hard-failing engine is marked **dead** and never re-probed this run. See sticky lock below. |
| **All engines fail** | The node yields **zero** evidence and logs `search_failed` — nothing synthetic is produced. |
| **Bad / hallucinated / unreadable URL** | `core/dead_sources.py` persists a registry (`fetch_error`, `empty_claim`, `title_mismatch`) keyed by URL across runs; known-bad URLs are skipped before any fetch. Non-HTML/binary and too-short pages are rejected. |
| **A page fetch hangs** | `httpx` per-request `HTTP_TIMEOUT` (20s); failures are recorded as dead sources and skipped. |
| **A claim is weak / off-topic** | The confidence gate quarantines it (`confidence < 0.5` or `insufficient_evidence`) into `low_confidence_claims.json` instead of letting it reach the report. |
| **Report has unsupported sentences** | The citation linter requires every factual sentence to resolve to a real `evidence_id`; a failing section is regenerated once, and still-unresolved sentences are dropped and logged. |
| **No evidence at all** | The report emits an honest "no evidence found / scope" note (graceful degradation) rather than inventing content — and the judge **rewards** this, not penalizes it. |
| **An entire stage raises** | `run_query` wraps the whole pipeline in try/except: it records the error, keeps **all partial artifacts + the trace**, and never raises. |
| **Judge call fails** | `ResearchJudge` falls back to a deterministic-only verdict (timing, tokens, decomposition, redundancy, citation grounding) and flags `judge_error`. |

### Search engine cascade + sticky lock

```
ENGINE_ORDER (default: mojeek, marginalia; override via MARS_SEARCH_ENGINES)
   probe in order, skipping engines already marked dead this run
   -> first engine that returns REAL results is LOCKED for the rest of the run
   -> if the locked engine later hard-fails, the lock is released and the next
      query re-probes the remaining live engines
```

Default engines are Mojeek + Marginalia (independent indexes that don't CAPTCHA /
IP-block automated access, so they're reliable from restricted/sandbox
environments). Google (Selenium Chrome) and Bing (httpx) are higher-quality but
frequently bot-blocked; enable them with `MARS_SEARCH_ENGINES="google,bing"` where
reachable. Live searches are globally serialized + throttled to avoid rate limits.

---

## Model routing

All model tiers live in `config.py` (`MODELS`); swapping a role is a one-line edit.

| Role | Tier |
|---|---|
| Query Understanding | sonnet |
| Planner | opus |
| Retrieval (expansion + batched extraction) | sonnet |
| Query Pruner | opus |
| Validation | sonnet |
| Synthesizer | opus |
| Comparative Reasoner | opus |
| Report Generator | opus |
| Judge | opus |

---

## Observability

Three layers on every run:

1. **Live console** — each `bus.send()` and each `config.call_claude()` print
   (role · purpose · tokens · latency), plus per-stage banners.
2. **Per-call trace** — every LLM call records role, model, the exact system +
   user prompt (the agent's input), raw output, latency, and **input/output
   tokens**.
3. **Structured artifacts** — JSON + Markdown:
   - single run → `observability.json` / `observability_run.md`
   - suite → `observation/observation_N.json` / `observation_N.md`

Each observability file includes **totals** (agent calls, input/output tokens,
wall-clock vs summed latency), a **per-agent breakdown**, the decomposition scope,
and **every agent call** with full input/output.

---

## Evaluation

`eval/judge.py` is a built-in **LLM-as-a-judge** that scores a finished run from its
`observation_*.json` + `output_*.md`. It combines:

- **Deterministic metrics** (no LLM, objective): wall-clock, tokens, node count,
  duplicate-fetch ratio, pruner kept/dropped, ungrounded reference URLs, citation
  density.
- **Opus judgment** (1–5, fed the deterministic metrics as ground truth):
  `decomposition_quality`, `retrieval_efficiency`, `summarization_quality`,
  `answer_quality`, `groundedness` (anti-hallucination), `format_appropriateness`.

These combine into a weighted **0–100** score, plus a per-claim hallucination list
and a hallucination rate. Run with `python main.py --judge`.

---

## File layout

```
main.py                  entry point: single / --suite / --judge, run_query, observability
config.py                model routing, knobs, timeouts/retries, the single call_claude(), offline
run_labeled_eval.py      run labeled questions -> Q<i>/ folders (obs + output + eval)
core/
  models.py              pydantic contracts (incl. the universal Message)
  message_bus.py         shared bus: print + JSONL log on every send
  orchestrator.py        topological asyncio waves + the research pod
  evidence_store.py      evidence + low-confidence quarantine + citation resolution
  dead_sources.py        persistent registry of bad URLs (never re-fetched)
agents/
  query_understanding.py planner.py query_pruner.py
  google_search.py       REAL search (engine cascade + sticky lock)
  retriever.py validator.py organizer.py synthesizer.py reasoner.py reporter.py
eval/
  judge.py               LLM-as-a-judge (deterministic metrics + Opus rubric)
prompts/
  planner_prompt.py research_prompt.py synthesis_prompt.py report_prompt.py
```

> Real search needs network (and, for the Google engine, Chrome). The httpx
> engines (Mojeek / Marginalia / Bing) work without Chrome. Engines rate-limit
> aggressive scraping, so searches are serialized and throttled.

See `WRITEUP.md` for the iteration log and what I'd do differently.

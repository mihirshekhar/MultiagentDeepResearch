# Writeup — how I built this, what broke, and what I'd do next

This is a fairly honest account of how the system came together. It did not start
clean — most of the design decisions here are reactions to something that went
wrong when I actually ran it.

## How it started

I began with the obvious skeleton: an **orchestrator**, a **question understanding**
module, a **retrieval engine**, and then an **answer generator** at the end. The
flow was simple — understand the question, pull some material, write an answer.

At first I was basically using Claude as the content generator. You give it the
question (plus whatever context), and it writes the answer. That worked on the
surface, but the results had a lot of problems — **hallucination**, confidently
wrong facts, and references that either didn't exist or didn't say what the model
claimed they said. For a research system that is supposed to be trustworthy, that's
a dealbreaker. The model was essentially writing plausible text, not grounded text.

## Getting real references in (the search engine saga)

So I decided the answer had to be built from **real search results**, with real
links, instead of from the model's memory. The plan was to run an actual web search
per sub-question and only let the system use what it actually found.

That turned into its own fight:

- **Google** was the first choice (best results), but it blocks automated search —
  it throws CAPTCHA / "unusual traffic" pages at a scripted browser almost
  immediately, even with a real Chrome via Selenium.
- **Bing** and **DuckDuckGo** — tried both as fallbacks. They also failed/blocked in
  this environment.
- I'm currently on **Mojeek** and **Marginalia**. They're independent search
  engines that don't aggressively block automated access, so they actually return
  real results reliably from a restricted/sandbox environment.

The honest tradeoff: Mojeek and Marginalia **don't return great results** for these
questions — their indexes are much smaller than Google's, so for some queries you
get mid-tier pages or nothing. Fixing that properly is a whole separate project: I'd
either have to **crawl a large chunk of the web myself and search against my own
index**, or **pay for a search engine API** (Tavily/Brave/Serper/etc.). I didn't
want to bring in a paid API for now, so I'm living with the weaker engines and have
built the rest of the system to degrade gracefully when search comes back thin.

To make the search layer survive a flaky environment, it **cascades** through the
engines in order and, once one actually returns results, it **locks onto that
engine** for the rest of the run. If the locked engine later dies, it releases the
lock and re-probes the others. Searches are throttled and serialized so I don't trip
rate limits, and the engine order is overridable (`MARS_SEARCH_ENGINES`) so I can
switch to Google/Bing wherever they're reachable.

## Verifying the content is actually grounded

Even with real search, the writer can still drift and state things the sources
don't support. So I added a **validator subagent**. Its job is to check that each
generated claim is actually verified — that it has real grounding in the fetched
references — and to lower confidence (or reject) anything that doesn't. On top of
that there's a hard rule downstream: every fact in the final report has to resolve
to a real source that was **successfully fetched this run**, otherwise it gets
dropped. Between the validator and that citation check, the report's references are
all real, working links.

## Retries, because retrieval fails a lot

Retrieval is the flakiest part of the whole thing — searches come back empty,
pages time out, the LLM extraction call occasionally stalls. So there are **retries
built into the retriever**: a search that returns nothing is retried once after a
longer back-off (most empties are just transient rate-limits), the LLM calls have a
timeout plus bounded exponential-backoff retries so a hung call can't wedge the
whole run, and known-bad URLs get written to a persistent `dead_sources.json` so I
never waste a fetch on them again. When something genuinely can't be recovered, that
node just yields **no evidence** rather than anything made up.

## Cutting down the over-decomposition

Early on I was breaking each question into a **large number of parts**. It looked
thorough, but it was wasteful: lots of those sub-questions were near-duplicates that
hit the same pages and produced the **same answer repeated**, and the token usage
was huge. A single question could fan out into roughly **51–100 queries**.

The fix was to add a **query-pruning subagent**. Now I over-generate candidate
sub-queries cheaply, then send the whole list to this subagent whose only job is to
pick the **best minimal set** — the queries that actually hit *different* sources,
not just differently-worded versions of the same one. It logs a reason for each
query it drops, so I can see why. That brought it down to roughly **10–30 queries**
per question and cut tokens dramatically, with basically no loss in coverage.

## Making the final output read like a real answer

I also didn't want the output to be a pile of bullet points and repeated stakeholder
views. So I built the final stage to **decide the best way to present the answer in
plain text** — a direct answer to the question that was actually asked, written to be
**subjective/decisive** and with **as little repetition as possible**. The shape
adapts to the question: a comparison gets a table, a narrow factual question gets a
tight direct answer, an ambiguous one gets its scope/assumptions stated up front.

**What I missed (and will add):** a proper **summarization** pass on the final
output. Right now the report is assembled and polished but not separately
summarized; I'd add that next.

## The agents and subagents (what each one does and how it works)

After all the back-and-forth, this is the full set. The top-level agents run once
per question; the subagents run inside each research "pod", one pod per part the
orchestrator decided on, all concurrently.

| Agent / subagent | Type | What it does | How it works |
|---|---|---|---|
| **Question Understanding** | agent (Sonnet) | Reads the raw question and figures out the topic, the regions, the concepts, the desired output format, and whether the question is **ambiguous**. | One LLM call returning structured fields; if it's ambiguous it also emits explicit assumptions + a scope note instead of guessing. |
| **Planner** | agent (Opus) | Decides **how many parts** to break the question into. | Dynamic: a narrow question stays 1 part, an ambiguous one stays 1 part + scope, a "compare X vs Y across A, B, C" fans out into a concept × region grid. This is the piece I tuned hard to stop over-decomposing. |
| **Orchestrator** | agent (asyncio, no LLM) | Runs all the ready parts concurrently and collects their results. | Topological waves with `asyncio.gather`; emits start/running/done events so I can see real parallelism in the logs. |
| **Retrieval** | subagent (Sonnet) | Runs the per-part pipeline: expand → prune → search → filter → fetch → extract. | Coordinates the search/pruner/fetch steps and turns fetched page text into claims in **one batched extraction call** per part (forced to run live so evidence is never mocked). |
| **Query Expansion** | subagent (Sonnet) | Over-generates candidate sub-queries for a part. | Cheap LLM call; deliberately generous because the pruner cleans it up. |
| **Query Pruner** | subagent (Opus) | Picks the minimal best set of sub-queries. | The thing that took me from 51–100 queries down to 10–30; drops near-duplicates and logs why. |
| **Search Agent** | subagent (no LLM) | Real web search only. | Cascades Mojeek/Marginalia (or Google/Bing if reachable), locks onto whichever works, returns ranked real results — nothing synthetic. |
| **Validator** | subagent (Sonnet) | Checks each claim is actually grounded in the references. | Verifies relevance/grounding and adjusts confidence; weak/off-topic claims get quarantined out before they reach the report. |
| **Organizer** | subagent (Sonnet) | Structures the surviving evidence for a part. | Turns the kept claims into organized knowledge for that concept/region. |
| **Cross-Region Synthesizer** | agent (Opus) | Combines each concept's findings across regions into one coherent answer. | Reconciles and surfaces contradictions instead of averaging them; this is also where I put the **human-style quality instructions** (see eval section). |
| **Comparative Reasoner** | agent (Opus) | Builds the comparison matrix + key contrasts. | Produces the concept × region table content for comparison questions. |
| **Report Generator** | agent (Opus) | Writes the final text answer. | Picks the best presentation, numbers references `[1]…[n]`, runs a citation linter that drops any unsupported sentence, and does a final polish pass. |
| **Judge** | agent (Opus, eval) | Scores a finished run. | LLM-as-a-judge combined with deterministic metrics (see below). |

## How I built and evaluated it

I treated my **own 6 questions** as the design driver. I wrote 6 questions in the
same spirit as the assignment, and I built **everything — the architecture, the
prompts, the answer format — against those**. Then I ran the actual assignment
questions through the finished system.

- The **assignment questions** (main / narrow / ambiguous) are in **`Q1/`, `Q2/`,
  `Q3/`** — each folder has the observability trace, the output, and the eval.
- My **6 questions'** final results are in the **`output/`** and **`observation/`**
  folders.

For evaluation I did it in two stages, on purpose:

1. **Manual evaluation first.** I went through my 6 questions' outputs by hand and
   fixed a lot of real issues — fragmented sentences, repeated views, bad/missing
   references, over-decomposition. A lot of the prompt and system changes above came
   directly out of reading those outputs.
2. **Then LLM-as-a-judge** to make it repeatable. The thing I weight **highest is
   references / grounding** — that's the whole point of the system. After that I look
   at **time and tokens used**, and the **number of parts the orchestrator created**,
   because those three together are great at *identifying issues*: a run that's slow,
   token-heavy, and split into many parts is almost always doing redundant work.

One deliberate gap: I **don't score "quality of output" directly**, because there's
no honest automatic metric for it — that really needs a human. What I did instead is
encode the quality expectations **into the prompt of the synthesizer agent** (after
several reiterations), so quality is enforced where the text is actually written
rather than pretended-to-be-measured afterward. The judge's quality-ish dimensions
exist, but I trust the reference/time/token/parts signals more for catching problems.

## What I'd do differently / next

- **A real search backend.** The single biggest limiter right now is the search
  engines. Either crawl + index a chunk of the web myself, or (more realistically)
  put a proper search API behind the existing retrieval path. Everything downstream
  is already built to use real results — it's just starved of good ones.
- **Add the summarization pass** I skipped.
- **Concurrency limits.** Right now every ready part fires at once; a big grid can
  hit rate limits. A semaphore + per-tier budget would help.
- **Use DAG dependencies.** Parts are independent today; a shared "definitions" part
  could run first and feed the rest for consistency.
- **Tighter citation binding** so the writer physically carries each evidence id
  instead of re-typing it (fewer dropped sentences).
- **Tests** for the gate, the linter, and the schema coercion, plus a cheap offline
  regression run in CI.

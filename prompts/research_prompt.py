"""Prompts for the retrieval pipeline (query expansion, pruning, batched
extraction) plus validation and the organizer.

Pipeline shape per node: expand -> prune -> GoogleSearchAgent (real) ->
filter/dedupe -> ONE batched extraction over the real fetched page texts.
"""

# --- Query Expansion (sonnet) — over-generate -------------------------------
QUERY_EXPANSION_SYSTEM = """You generate web search queries for ONE facet (concept) \
of a research subject, in one region. Over-generate: produce many query variants \
hitting DIFFERENT source populations and angles — the regulator/government site, \
primary legislation, academic literature, industry analysis, and recent news — and \
different phrasings/scopes.

The concept name alone is generic; always interpret it against the research subject
(e.g. "Safety Standards" for subject "EV batteries" = battery safety standards).

If Region is "Global" (or empty) the question is NOT jurisdiction-specific: do NOT
add any geographic qualifier to the queries — just search the subject/concept.

Return ONLY JSON: { "queries": ["...", "..."] }  (6-12 queries). JSON only."""

QUERY_EXPANSION_USER = "Research subject: {subject}\nConcept (facet): {concept}\nRegion: {region}"


# --- Query Pruning (opus) — keep minimal distinct-source subset --------------
QUERY_PRUNE_SYSTEM = """You are given a list of candidate web search queries for one \
research node. Return the MINIMAL subset that is genuinely likely to surface \
DIFFERENT sources — not just differently worded queries.

- Collapse queries that would hit the same page/source population from different
  angles into a single kept query.
- Keep queries that target genuinely different source populations (e.g. a
  government domain vs. recent industry analysis vs. academic literature).
- For every dropped query, give a one-line reason naming the kept query it is
  redundant with.

Return ONLY JSON:
{ "kept": ["..."],
  "dropped": [ {"query": "...", "reason": "redundant with '<kept query>' — same source"} ] }"""

QUERY_PRUNE_USER = """Research subject: {subject}
Concept (facet): {concept}
Region: {region}
Candidate queries:
{candidates}"""


# --- Batched extraction (sonnet, force_live) --------------------------------
BATCH_EXTRACT_SYSTEM = """You are given the REAL fetched page text of several sources \
for one research node (each with an index, title, URL, and Google rank). Extract the \
concrete factual claims they support about the research subject's facet in the region.

STRICT RULES:
- Use ONLY the provided source texts. Never invent facts or URLs.
- Every claim MUST cite the source indices it is actually supported by (one or more
  of the provided sources). If a fact appears in multiple sources, list them all —
  multiple independent sources make a claim stronger.
- A claim that no provided source supports must be omitted.
- Interpret the facet against the research subject, not generically.

Return ONLY JSON:
{ "claims": [ {"claim": "<specific factual claim>", "source_indices": [<int>, ...]} ] }
JSON only."""

BATCH_EXTRACT_USER = """Research subject: {subject}
Concept (facet): {concept}
Region: {region}

Sources (real, fetched this run):
{sources}

Extract claims, each tagged with the source_indices that support it."""


# --- Validation -------------------------------------------------------------
VALIDATION_SYSTEM = """You are the Validation agent. Each candidate claim already has \
a BASE confidence derived from how many distinct sources support it and how highly \
Google ranked them (more sources + higher rank => higher base confidence). Treat that \
base as the primary signal.

For each claim return a confidence and status. Keep the base confidence UNLESS the
claim is off-topic (not actually about the research subject), internally
contradicted, or clearly unsupported — in those cases lower it (and explain via
status). Do not inflate a weakly-sourced claim just because it sounds plausible.

Return ONLY JSON:
{ "results": [
    {"claim": "<claim text>", "confidence": <float 0-1>,
     "supporting_evidence_ids": ["<evidence_id>", ...],
     "contradicting_evidence_ids": [],
     "status": "confirmed" | "contested" | "insufficient_evidence"}
] }
One result per input claim, preserving its evidence_id."""

VALIDATION_USER = """Research subject: {subject}
Concept (facet): {concept}
Region: {region}
Candidate claims (each with its base confidence from source-count + rank):
{claims_json}"""


# --- Organizer --------------------------------------------------------------
ORGANIZER_SYSTEM = """You are the Organizer. Sort the validated claims for one node into \
structured knowledge. Every item you output MUST come from the provided claims — do \
NOT invent filler. Empty categories are expected and fine.

Return ONLY JSON:
{ "definitions": [], "regulations": [], "timelines": [],
  "market_effects": [], "risks": [], "evidence_ids": [] }

evidence_ids must list every evidence_id whose claim you used."""

ORGANIZER_USER = """Research subject: {subject}
Concept (facet): {concept}
Region: {region}
Validated claims (with evidence_ids):
{claims_json}"""

"""Central configuration: model routing, runtime knobs, and the single Claude
entrypoint every agent uses.

This is the ONLY place model routing lives. Each role maps to a capability tier
(``opus`` / ``sonnet``); swapping a role is a one-line edit here.

Providers are resolved from the environment:
  * If ``ANTHROPIC_ENDPOINT_{OPUS,SONNET}`` + ``ANTHROPIC_DEPLOYMENT_NAME_*`` +
    ``ANTHROPIC_KEY_*`` are set, calls go to Azure-hosted Claude (base_url +
    deployment name + ``api-key`` header).
  * Otherwise, calls go to the public Anthropic API using ``ANTHROPIC_API_KEY``.

If NO credentials are configured (or ``MARS_OFFLINE=1``), every call_claude()
returns deterministic, structurally-valid canned data instead of hitting any API.
That OFFLINE mode exists so the orchestration, message bus, confidence gate and
report linter can be exercised end-to-end without tokens or network.

Web search: Azure-hosted Claude does not expose Anthropic's server-side
``web_search`` tool, so it's disabled by default when an Azure endpoint is
configured (override with ``MARS_WEB_SEARCH=1``). With it off, retrieval falls
back to the model's own knowledge; direct paper fetching (Path A) still runs.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# --------------------------------------------------------------------------- #
# Model routing  (edit here, nowhere else)
# --------------------------------------------------------------------------- #
# Each role maps to a capability TIER ("opus" | "sonnet"). The tier is resolved
# at call time to a concrete (endpoint, deployment, key) provider — public
# Anthropic API or Azure-hosted Claude — based on the environment. Swapping a
# role from opus -> sonnet is still a one-line edit here.
MODELS: dict[str, str] = {
    "query_understanding": "sonnet",   # cheap classification
    "planner":             "opus",     # strong decomposition reasoning
    "retrieval":           "sonnet",   # query expansion + batched extraction (high volume)
    "query_pruner":        "opus",     # dedup candidate queries (orchestration decision)
    "validation":          "sonnet",   # high volume, per-node
    "synthesizer":         "opus",     # reconcile contradictions
    "reasoner":            "opus",     # the analytical payoff
    "reporter":            "opus",     # final output quality
    "judge":               "opus",     # LLM-as-a-judge evaluation of a run
}

# Public-Anthropic model names, used when not pointed at Azure.
PUBLIC_MODELS = {"opus": "claude-opus-4-7", "sonnet": "claude-sonnet-4-6"}


def tier_for(role: str) -> str:
    try:
        return MODELS[role]
    except KeyError as exc:
        raise KeyError(f"No model configured for role {role!r}. Add it to MODELS in config.py.") from exc


# --------------------------------------------------------------------------- #
# Providers: where each tier's requests actually go.
# --------------------------------------------------------------------------- #
class _Provider:
    """Resolved endpoint for one capability tier."""

    __slots__ = ("base_url", "model", "api_key", "is_azure")

    def __init__(self, base_url: str, model: str, api_key: str):
        self.base_url = base_url.rstrip("/") if base_url else ""
        self.model = model
        self.api_key = api_key
        self.is_azure = "azure.com" in self.base_url


def _provider_for_tier(tier: str) -> _Provider:
    suffix = "OPUS" if tier == "opus" else "SONNET"
    azure_endpoint = os.getenv(f"ANTHROPIC_ENDPOINT_{suffix}", "").strip()
    azure_deployment = os.getenv(f"ANTHROPIC_DEPLOYMENT_NAME_{suffix}", "").strip()
    azure_key = os.getenv(f"ANTHROPIC_KEY_{suffix}", "").strip()

    if azure_endpoint and azure_deployment and azure_key:
        return _Provider(azure_endpoint, azure_deployment, azure_key)

    # Fall back to the public Anthropic API.
    return _Provider("", PUBLIC_MODELS.get(tier, PUBLIC_MODELS["sonnet"]),
                     os.getenv("ANTHROPIC_API_KEY", "").strip())


# --------------------------------------------------------------------------- #
# Runtime knobs
# --------------------------------------------------------------------------- #
GOOGLE_TOP_K = 20                  # organic results scraped per query
MAX_FETCH_PER_NODE = 8             # cap on pages actually fetched+read per node (post dedupe)
MAX_CANDIDATE_QUERIES = 12         # ceiling on expanded query variants per node
MAX_SEARCH_QUERIES_PER_NODE = int(os.getenv("MARS_MAX_SEARCH_QUERIES_PER_NODE", "5"))  # cap on kept queries we actually search
CONFIDENCE_THRESHOLD = 0.5         # claims below this are gated out of the report
HTTP_TIMEOUT = float(os.getenv("MARS_HTTP_TIMEOUT", "20.0"))
LLM_TIMEOUT = float(os.getenv("MARS_LLM_TIMEOUT", "120.0"))   # per-request cap so a hung call can't stall the run
DEFAULT_MAX_TOKENS = 4096
MAX_RETRIES = 4                    # retries on transient API errors (rate limit / overload)
RETRY_BACKOFF = 2.0               # base seconds for exponential backoff
TITLE_MATCH_THRESHOLD = 0.25      # min token overlap between claimed and real page title
_throttle_lo = float(os.getenv("MARS_SEARCH_THROTTLE_LO", "5.0"))
_throttle_hi = float(os.getenv("MARS_SEARCH_THROTTLE_HI", "8.0"))
SEARCH_THROTTLE = (_throttle_lo, _throttle_hi)  # min spacing (s) between live searches (global)

# Domains we treat as "papers" -> fetched directly (Path A) rather than trusted via snippet.
PAPER_DOMAINS = (
    "arxiv.org", "doi.org", "ncbi.nlm.nih.gov", "ssrn.com/abstract",
    "researchgate.net", "nature.com", "sciencedirect.com", "pubmed",
    "springer.com", "wiley.com", "tandfonline.com", "jstor.org",
)

# Paths
ROOT = Path(__file__).resolve().parent
LOGS_DIR = ROOT / "logs"
REPORT_MD = ROOT / "report.md"
REPORT_JSON = ROOT / "report.json"
LOW_CONFIDENCE_FILE = ROOT / "low_confidence_claims.json"
DEAD_SOURCES_FILE = ROOT / "dead_sources.json"

LOGS_DIR.mkdir(exist_ok=True)

# --------------------------------------------------------------------------- #
# Offline mode + web search availability
# --------------------------------------------------------------------------- #
def _truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes", "on"}


# Offline if no credentials are configured at all, or forced via MARS_OFFLINE.
_HAS_CREDS = bool(
    os.getenv("ANTHROPIC_API_KEY", "").strip()
    or os.getenv("ANTHROPIC_KEY_OPUS", "").strip()
    or os.getenv("ANTHROPIC_KEY_SONNET", "").strip()
)
OFFLINE = (not _HAS_CREDS) or _truthy(os.getenv("MARS_OFFLINE"))

# Are we (mostly) pointed at Azure? Azure-hosted Claude does not expose the
# Anthropic server-side `web_search` tool, so default it OFF there. Override with
# MARS_WEB_SEARCH=1/0 either way.
_AZURE_DEFAULT = _provider_for_tier("sonnet").is_azure or _provider_for_tier("opus").is_azure
_ws_env = os.getenv("MARS_WEB_SEARCH")
WEB_SEARCH_ENABLED = _truthy(_ws_env) if _ws_env is not None else (not _AZURE_DEFAULT)

# --------------------------------------------------------------------------- #
# Browser (Selenium) controls for the Google scraping path.
#   MARS_CHROME_BINARY   explicit path to a Chrome/Chromium binary
#   MARS_CHROME_PROFILE  persistent user-data-dir (keeps consent cookies / a
#                        once-solved CAPTCHA session across runs)
#   MARS_BROWSER_HEADFUL run a VISIBLE Chrome window (less bot-detection than
#                        headless; lets a human solve a CAPTCHA if one appears)
#   MARS_CAPTCHA_WAIT    seconds to pause on a CAPTCHA so a human can solve it
#                        (only useful with a visible/headful browser)
# --------------------------------------------------------------------------- #
_DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_BINARY = os.getenv("MARS_CHROME_BINARY", _DEFAULT_CHROME).strip()
CHROME_PROFILE = os.getenv("MARS_CHROME_PROFILE", "").strip()
BROWSER_HEADFUL = _truthy(os.getenv("MARS_BROWSER_HEADFUL"))
CAPTCHA_WAIT_S = float(os.getenv("MARS_CAPTCHA_WAIT", "0") or 0)

# Cache one AsyncAnthropic client per (base_url, key) pair.
_clients: dict[tuple[str, str], object] = {}


def _client_for(provider: "_Provider"):
    key = (provider.base_url, provider.api_key)
    if key not in _clients:
        from anthropic import AsyncAnthropic

        kwargs: dict = {"api_key": provider.api_key, "timeout": LLM_TIMEOUT, "max_retries": 0}
        if provider.base_url:
            kwargs["base_url"] = provider.base_url
        if provider.is_azure:
            # Azure authenticates with the `api-key` header; send both so the
            # request works whether the gateway expects Azure- or Anthropic-style auth.
            kwargs["default_headers"] = {"api-key": provider.api_key}
        _clients[key] = AsyncAnthropic(**kwargs)
    return _clients[key]


def is_paper_url(url: str) -> bool:
    u = (url or "").lower()
    return any(dom in u for dom in PAPER_DOMAINS)


# --------------------------------------------------------------------------- #
# LLM call tracing: every call_claude() invocation is recorded here so a full
# per-agent transcript (input + system/user prompt + raw output) can be dumped.
# --------------------------------------------------------------------------- #
TRACE: list[dict] = []
_TRACE_SEQ = 0


def reset_trace() -> None:
    global TRACE, _TRACE_SEQ
    TRACE = []
    _TRACE_SEQ = 0


def record_event(role: str, purpose: str, input_text: str, output_text: str, *,
                 tags: dict | None = None, latency_ms: float = 0.0,
                 model: str = "(tool)") -> None:
    """Record a NON-LLM step (e.g. Google search, source filtering) into the same
    trace stream so it shows up in the observability log in the Call #N format."""
    _record(role, "-", model, purpose, "", input_text, None, output_text, tags,
            latency_ms=latency_ms)


def _record(role, tier, model, purpose, system, user, tools, response, tags,
            latency_ms=0.0, error=False, input_tokens=0, output_tokens=0) -> None:
    global _TRACE_SEQ
    _TRACE_SEQ += 1
    TRACE.append({
        "seq": _TRACE_SEQ, "role": role, "tier": tier, "model": model,
        "purpose": purpose,
        "agent": (tags or {}).get("agent"), "node_id": (tags or {}).get("node_id"),
        "latency_ms": round(latency_ms, 1), "error": error,
        "input_tokens": int(input_tokens or 0), "output_tokens": int(output_tokens or 0),
        "total_tokens": int(input_tokens or 0) + int(output_tokens or 0),
        "system": system, "user": user,
        "tools": [t.get("name") for t in (tools or [])],
        "response": response, "tags": tags or {},
    })


# --------------------------------------------------------------------------- #
# The single Claude entrypoint
# --------------------------------------------------------------------------- #
async def call_claude(
    role: str,
    system: str,
    user: str,
    *,
    purpose: str,
    tools: list | None = None,
    offline_ctx: dict | None = None,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    tags: dict | None = None,
    force_live: bool = False,
) -> str:
    """Return the model's text output. ``role`` selects the model; ``purpose`` is
    used for offline routing and observability. ``offline_ctx`` carries the
    structured context the offline responder needs to fabricate consistent data.
    ``tags`` (e.g. node_id, agent, section) are recorded for trace grouping.

    ``force_live=True`` bypasses OFFLINE mocking and always calls the real model.
    Retrieval's batched extraction uses this so evidence is NEVER synthetic — even
    when MARS_OFFLINE mocks the planning/synthesis/report LLM steps. It requires
    real credentials; without them the call raises and the node yields no evidence.
    """
    tier = tier_for(role)
    if OFFLINE and not force_live:
        t0 = time.perf_counter()
        out = _offline_response(purpose, offline_ctx or {})
        _record(role, tier, "OFFLINE", purpose, system, user, tools, out, tags,
                latency_ms=(time.perf_counter() - t0) * 1000)
        return out

    provider = _provider_for_tier(tier)
    client = _client_for(provider)
    kwargs: dict = {
        "model": provider.model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    if tools:
        kwargs["tools"] = tools

    last_exc: Exception | None = None
    t0 = time.perf_counter()
    for attempt in range(MAX_RETRIES + 1):
        try:
            resp = await client.messages.create(**kwargs)
            out = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text").strip()
            usage = getattr(resp, "usage", None)
            in_tok = getattr(usage, "input_tokens", 0) or 0
            out_tok = getattr(usage, "output_tokens", 0) or 0
            latency_ms = (time.perf_counter() - t0) * 1000
            _record(role, tier, provider.model, purpose, system, user, tools, out, tags,
                    latency_ms=latency_ms, input_tokens=in_tok, output_tokens=out_tok)
            print(f"  [llm] {(tags or {}).get('agent') or role}/{purpose} "
                  f"{provider.model} :: {in_tok}+{out_tok} tok, {latency_ms/1000:.1f}s")
            return out
        except Exception as exc:
            last_exc = exc
            if attempt < MAX_RETRIES and _is_retryable(exc):
                await asyncio.sleep(RETRY_BACKOFF * (2 ** attempt))
                continue
            break

    _record(role, tier, provider.model, purpose, system, user, tools,
            f"<ERROR {type(last_exc).__name__}: {last_exc}>", tags,
            latency_ms=(time.perf_counter() - t0) * 1000, error=True)
    raise last_exc


def extract_json(text: str) -> dict:
    """Tolerantly pull a JSON object out of a model response.

    Handles fenced code blocks and leading/trailing prose by locating the first
    balanced ``{...}`` span. Returns {} if nothing parses.
    """
    if not text:
        return {}
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    if start == -1:
        return {}
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return {}
    return {}


def confidence_from_sources(ranks: list[int]) -> float:
    """PRIMARY confidence signal, derived from how many distinct sources support a
    claim and how highly Google ranked them (rank 1 = strongest):

        n              = number of distinct supporting sources (len(ranks))
        best_rank      = min(ranks)                       # 1 is best
        source_term    = 1 - 0.5**n                       # 1->.50, 2->.75, 3->.875
        rank_term      = max(0, 1 - (best_rank-1)/GOOGLE_TOP_K)   # rank1->1.0, rank20->.05
        confidence     = 0.5*source_term + 0.5*rank_term

    So a single mid/low-ranked source falls under the 0.5 gate, while multiple or
    top-ranked sources push confidence well above it. Validation may adjust this
    afterwards, but this formula is the main driver.
    """
    if not ranks:
        return 0.0
    n = len(ranks)
    best_rank = min(ranks)
    source_term = 1 - 0.5 ** n
    rank_term = max(0.0, 1 - (best_rank - 1) / GOOGLE_TOP_K)
    return round(0.5 * source_term + 0.5 * rank_term, 3)


_RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if status in _RETRYABLE_STATUS:
        return True
    text = str(exc).lower()
    return any(s in text for s in ("rate limit", "overloaded", "timeout", "timed out",
                                   "temporarily", "503", "529", "502", "500"))


# --------------------------------------------------------------------------- #
# Deterministic offline responders
#
# NOTE: there is intentionally NO offline handler for retrieval extraction
# (`batch_extract`) or Google search — those always run for real (real results
# only). Offline only mocks the planning / synthesis / report LLM steps.
# --------------------------------------------------------------------------- #
def _slug(s: str) -> str:
    return "".join(c.lower() if c.isalnum() else "-" for c in s).strip("-")


def _offline_response(purpose: str, ctx: dict) -> str:
    handler = _OFFLINE_HANDLERS.get(purpose)
    if handler is None:
        return json.dumps({"text": f"[offline:{purpose}]"})
    result = handler(ctx)
    # Some purposes (report sections) return raw markdown, not JSON.
    return result if isinstance(result, str) else json.dumps(result)


def _off_query_understanding(ctx: dict) -> dict:
    q = ctx.get("query", "")
    low = q.lower()
    known_regions = {
        "us": "US", "u.s.": "US", "united states": "US", "america": "US",
        "eu": "EU", "europe": "EU", "european union": "EU",
        "china": "China", "singapore": "Singapore", "india": "India",
        "uk": "UK", "japan": "Japan",
    }
    regions: list[str] = []
    for key, canon in known_regions.items():
        if key in low and canon not in regions:
            regions.append(canon)
    # NOTE: do NOT invent regions — a question that names no jurisdiction stays Global.

    topic = low
    for r in known_regions:
        topic = topic.replace(r, "")
    topic = topic.replace("compare", "").replace("regulation", "").replace("across", "")
    topic = topic.replace(",", " ").strip(" -")
    topic = " ".join(topic.split()[:4]) or "the subject"

    is_comparison = "compare" in low or " vs" in low or "versus" in low or len(regions) > 1
    audiences = [a for a in ("investors", "regulators", "consumers", "startups")
                 if a in low or a[:-1] in low]

    if is_comparison:
        concepts = ["Regulatory Framework", "Compliance Requirements", "Enforcement & Penalties"]
        fmt = "comparison"
    else:
        # A simple direct question -> ONE concept restating it, no region grid.
        concepts = [q.strip().rstrip("?") or topic]
        fmt = "direct"

    # Vague comparative/quality questions ("are X better/good/worth it?") lack a
    # baseline + metric + scope -> flag ambiguous and state the interpretation.
    vague_markers = ("better", "best", "good", "worth it", "should i", "which is")
    ambiguous = (not regions and not is_comparison
                 and any(mk in low for mk in vague_markers))
    assumptions = []
    if ambiguous:
        assumptions = [
            f"Interpreted '{topic}' against the most common alternative/baseline",
            "'Better' judged on the dimensions most relevant to the subject "
            "(e.g. performance, cost, safety, maturity)",
            "Global scope; no specific jurisdiction was named",
        ]
    return {"topic": topic, "regions": regions, "concepts": concepts,
            "audiences": audiences, "output_format": fmt,
            "ambiguous": ambiguous, "assumptions": assumptions,
            "scope_note": f"Answer the question about {topic}."}


def _off_planner(ctx: dict) -> dict:
    regions = ctx.get("regions") or ["Global"]
    concepts = ctx.get("concepts") or ["Overview"]
    nodes = []
    for c in concepts:
        for r in regions:
            nodes.append({
                "node_id": f"{_slug(c)}__{_slug(r)}",
                "concept": c,
                "region": r,
                "depends_on": [],
            })
    return {"nodes": nodes}


def _off_query_expansion(ctx: dict) -> dict:
    subject = (ctx.get("subject") or "the subject").strip()
    c = (ctx.get("concept") or "").strip()
    r = (ctx.get("region") or "").strip()
    # Keep queries SHORT — over-specified queries return zero real results. Lead
    # with the region and the core subject; layer the concept only lightly.
    return {"queries": [
        f"{r} {subject}".strip(),
        f"{subject} {r}".strip(),
        f"{r} {subject} {c}".strip(),
        f"{r} {c}".strip(),
        f"{subject} {c}".strip(),
        f"{r} {subject} rules".strip(),
    ]}


def _off_query_pruning(ctx: dict) -> dict:
    cands = ctx.get("candidates", [])
    # keep the first ~2 distinct-looking queries, drop the rest with a reason
    kept = cands[:2]
    dropped = [{"query": q, "reason": "redundant with a kept query (same source population)"}
               for q in cands[2:]]
    return {"kept": kept, "dropped": dropped}


def _off_validation(ctx: dict) -> dict:
    claims = ctx.get("claims", [])  # list of {evidence_id, claim, source_url, base_confidence}
    out = []
    for item in claims:
        eid = item.get("evidence_id", "")
        text = item.get("claim", "")
        base = float(item.get("base_confidence", 0.6))
        # Offline validation trusts the source-count+rank base confidence as-is.
        status = "confirmed" if base >= CONFIDENCE_THRESHOLD else "insufficient_evidence"
        out.append({"claim": text, "confidence": round(base, 2),
                    "supporting_evidence_ids": [eid] if status == "confirmed" else [],
                    "contradicting_evidence_ids": [] if status == "confirmed" else [eid],
                    "status": status})
    return {"results": out}


def _off_organizer(ctx: dict) -> dict:
    c = ctx.get("concept", "Topic")
    r = ctx.get("region", "Region")
    items = ctx.get("validated", [])  # [{claim, evidence_id}]
    defs, regs, effects = [], [], []
    eids = [it["evidence_id"] for it in items]
    for it in items:
        t = it["claim"].lower()
        if "authority" in t or "regulat" in t or "statutory" in t:
            regs.append(it["claim"])
        elif "penalt" in t or "fine" in t or "enforce" in t:
            effects.append(it["claim"])
        else:
            defs.append(it["claim"])
    return {"definitions": defs, "regulations": regs, "timelines": [],
            "market_effects": effects, "risks": [], "evidence_ids": eids}


def _off_synthesis(ctx: dict) -> dict:
    concept = ctx.get("concept", "Topic")
    # region -> list of {"claim":..., "evidence_id":...}
    by_region = ctx.get("by_region", {})
    regions = list(by_region.keys())
    parts = [f"Across {', '.join(regions) or 'the studied regions'}, {concept} shows both "
             f"convergence and divergence in regulatory design."]
    for reg, items in by_region.items():
        if items:
            it = items[0]
            parts.append(f"In {reg}, {it['claim']} [{it['evidence_id']}]")
    return {"synthesis": " ".join(parts), "regions": regions, "concept": concept}


def _off_comparison(ctx: dict) -> dict:
    concepts = ctx.get("concepts", [])
    regions = ctx.get("regions", [])
    cells = ctx.get("cells", {})  # f"{concept}||{region}" -> {"text":..., "evidence_id":...}
    matrix = []
    contrast_eid = None
    for c in concepts:
        row = {"concept": c, "by_region": {}}
        for r in regions:
            cell = cells.get(f"{c}||{r}")
            if cell:
                contrast_eid = contrast_eid or cell.get("evidence_id")
                row["by_region"][r] = f"{cell['text']} [{cell['evidence_id']}]"
            else:
                row["by_region"][r] = "no confirmed evidence"
        matrix.append(row)
    contrast = f"The sharpest contrast is in enforcement intensity across {', '.join(regions)}."
    if contrast_eid:
        contrast += f" [{contrast_eid}]"
    return {"matrix": matrix, "concepts": concepts, "regions": regions,
            "key_contrast": contrast}


def _off_report_section(ctx: dict) -> str:
    section = ctx.get("section", "Section")
    facts = ctx.get("facts", [])  # list of {"text":..., "eid":...}
    lines = [f"## {section}", ""]
    if not facts:
        lines.append("_No confirmed evidence was available for this section._")
        return "\n".join(lines)
    for f in facts:
        eid = f.get("eid")
        text = f["text"].rstrip(". ")
        cite = f" [{eid}]" if eid else ""
        # Citation goes BEFORE the terminal period so sentence-splitting keeps it
        # attached to its sentence.
        lines.append(f"{text}{cite}.")
        lines.append("")
    return "\n".join(lines).strip()


def _off_report_polish(ctx: dict) -> str:
    # Offline: editorial pass is a no-op — return the section unchanged.
    return ctx.get("text", "")


_OFFLINE_HANDLERS = {
    "query_understanding": _off_query_understanding,
    "planner": _off_planner,
    "report_polish": _off_report_polish,
    "query_expansion": _off_query_expansion,
    "query_pruning": _off_query_pruning,
    "validation": _off_validation,
    "organizer": _off_organizer,
    "synthesis": _off_synthesis,
    "comparison": _off_comparison,
    "report_section": _off_report_section,
}


async def offline_jitter() -> None:
    """Tiny randomized await so concurrent offline pods produce overlapping timestamps."""
    if OFFLINE:
        await asyncio.sleep(0.15 + random.random() * 0.5)

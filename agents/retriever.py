"""Retrieval agent — real-results-only pipeline.

Per node, in this exact order (gather everything, decide, THEN read):
  1. Query Expansion  (sonnet)   — over-generate query variants
  2. Query Pruning    (opus)     — minimal distinct-source subset  [query_pruner.py]
  3. GoogleSearchAgent (real)    — top-K organic results per kept query
  4. Filter dead sources + dedupe by URL (keep best rank)
  5. Fetch real page text (capped) + title-match check
  6. ONE batched extraction call (sonnet, force_live) over the fetched texts

Evidence is NEVER synthetic: every claim must trace to a real source URL fetched
successfully this run. Confidence is derived from the number of supporting sources
and their Google rank (see config.confidence_from_sources).
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import time

import httpx

import config
from agents import google_search, query_pruner
from core.dead_sources import REGISTRY, EMPTY_CLAIM, FETCH_ERROR, TITLE_MISMATCH
from core.message_bus import MessageBus
from core.models import DAGNode, Evidence, Message
from prompts.research_prompt import (
    BATCH_EXTRACT_SYSTEM, BATCH_EXTRACT_USER,
    QUERY_EXPANSION_SYSTEM, QUERY_EXPANSION_USER,
)

NAME = "RetrievalAgent"


async def retrieve(node: DAGNode, bus: MessageBus, subject: str) -> list[Evidence]:
    candidates = await _expand(node, bus, subject)
    kept_queries = await query_pruner.prune(node, candidates, bus, subject)

    # 3. real search across kept queries (capped for politeness + runtime)
    raw_results: list[dict] = []
    for q in kept_queries[: config.MAX_SEARCH_QUERIES_PER_NODE]:
        raw_results.extend(await google_search.search(
            q, node_id=node.node_id, label=node.label(), bus=bus))

    # Robustness: if specific queries surfaced nothing real, try one broad query.
    if not raw_results:
        broad = f"{_region_disp(node.region)} {subject}".strip()
        if broad not in kept_queries:
            raw_results.extend(await google_search.search(
                broad, node_id=node.node_id, label=node.label(), bus=bus))

    # 4. filter dead + dedupe by URL (keep best rank)
    sources = _filter_and_dedupe(node, raw_results, bus)

    # 5. fetch real page text (capped) + title-match
    fetched = await _fetch_sources(node, sources[: config.MAX_FETCH_PER_NODE], bus)
    if not fetched:
        bus.send(_control(bus, node, "no_sources_fetched",
                          {"kept_queries": len(kept_queries), "candidates": len(sources)}))
        bus.send(_evidence_msg(bus, node, [], kept_queries, len(sources)))
        return []

    # 6. one batched extraction over all fetched texts
    evidence = await _batch_extract(node, fetched, bus, subject)

    bus.send(_evidence_msg(bus, node, evidence, kept_queries, len(sources), fetched))
    return [ev for ev, _ in evidence]


# --------------------------------------------------------------------------- #
async def _expand(node: DAGNode, bus: MessageBus, subject: str) -> list[str]:
    raw = await config.call_claude(
        role="retrieval", system=QUERY_EXPANSION_SYSTEM,
        user=QUERY_EXPANSION_USER.format(subject=subject, concept=node.concept, region=node.region),
        purpose="query_expansion",
        offline_ctx={"subject": subject, "concept": node.concept, "region": node.region},
        tags={"agent": NAME, "node_id": node.node_id, "label": node.label()},
    )
    queries = [q for q in config.extract_json(raw).get("queries", []) if isinstance(q, str)]
    if not queries:
        queries = [f"{subject} {node.concept} {_region_disp(node.region)}".strip()]
    return queries[: config.MAX_CANDIDATE_QUERIES]


def _region_disp(region: str) -> str:
    """Empty string for the non-jurisdictional 'Global' bucket so queries don't get
    a meaningless geographic qualifier."""
    return "" if (region or "").strip().lower() in ("global", "overall", "") else region


def _filter_and_dedupe(node: DAGNode, results: list[dict], bus: MessageBus) -> list[dict]:
    """Keep best rank per URL, drop dead sources and near-duplicate titles."""
    best: dict[str, dict] = {}
    dropped_dead, dropped_dup = [], []
    seen_titles: set[str] = set()
    for r in results:
        url = r.get("url", "")
        if not url:
            continue
        if REGISTRY.contains(url):
            dropped_dead.append({"url": url, "reason": REGISTRY.reason(url)})
            continue
        tkey = _title_key(r.get("title", ""))
        if url in best:
            if r["rank"] < best[url]["rank"]:
                best[url]["rank"] = r["rank"]
            continue
        if tkey and tkey in seen_titles:
            dropped_dup.append(url)
            continue
        seen_titles.add(tkey)
        best[url] = dict(r)

    # Prefer better references: news / official / authoritative domains outrank
    # low-signal pages, then fall back to search rank. This biases which sources get
    # fetched (and therefore cited) toward real article/news links.
    surviving = sorted(best.values(), key=lambda x: (-_source_quality(x["url"]), x["rank"]))
    config.record_event(
        NAME, "source_filter",
        input_text="\n".join(f"#{r['rank']} {r['url']}" for r in results) or "(no results)",
        output_text=(f"surviving={len(surviving)} "
                     f"dropped_dead={len(dropped_dead)} dropped_dup={len(dropped_dup)}\n"
                     + "\n".join(f"KEEP #{r['rank']} {r['url']}" for r in surviving)
                     + ("\n" + "\n".join(f"DEAD {d['url']} ({d['reason']})" for d in dropped_dead)
                        if dropped_dead else "")),
        tags={"agent": NAME, "node_id": node.node_id, "label": node.label()})
    return surviving


_NEWS_DOMAINS = (
    "reuters.com", "apnews.com", "bbc.", "nytimes.com", "theguardian.com",
    "bloomberg.com", "ft.com", "cnbc.com", "wsj.com", "politico.", "axios.com",
    "forbes.com", "techcrunch.com", "wired.com", "economist.com", "npr.org",
    "aljazeera.com", "theverge.com", "sciencedaily.com", "spectrum.ieee.org",
    "nikkei.com", "scmp.com", "japantimes.co.jp", "euronews.com", "dw.com",
)
_LOW_SIGNAL = (".pdf", ".xml", ".csv", "doi.org", "researchgate.net",
               "scribd.com", "slideshare.net", "pinterest.", "facebook.com",
               "/login", "/signin")


def _source_quality(url: str) -> int:
    """Higher = better reference. News + official/government + reputable orgs are
    preferred; bare files / aggregators / social are penalized."""
    u = url.lower()
    score = 0
    if any(n in u for n in _NEWS_DOMAINS):
        score += 4
    if ".gov" in u or ".europa.eu" in u or ".gov." in u:
        score += 4
    if ".edu" in u or "wikipedia.org" in u:
        score += 2
    if u.rstrip("/").endswith(".org") or ".org/" in u:
        score += 1
    if any(b in u for b in _LOW_SIGNAL):
        score -= 3
    return score


async def _fetch_sources(node: DAGNode, sources: list[dict], bus: MessageBus) -> list[dict]:
    fetched: list[dict] = []
    for s in sources:
        url, claimed_title, rank = s["url"], s.get("title", ""), s["rank"]
        text, real_title, ok, reason = await _fetch(url)
        if not ok:
            REGISTRY.mark(url, reason)
            bus.send(_control(bus, node, "source_skipped", {"url": url, "reason": reason}))
            continue
        if claimed_title and real_title and not _title_matches(claimed_title, real_title):
            REGISTRY.mark(url, TITLE_MISMATCH)
            bus.send(_control(bus, node, "source_skipped",
                              {"url": url, "reason": TITLE_MISMATCH,
                               "claimed": claimed_title, "actual": real_title}))
            continue
        fetched.append({"url": url, "title": real_title or claimed_title, "rank": rank, "text": text})
    return fetched


async def _fetch(url: str) -> tuple[str, str, bool, str]:
    """Always real. Returns (text, page_title, ok, reason)."""
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT, follow_redirects=True,
                                     headers={"User-Agent": google_search._UA}) as client:
            resp = await client.get(url)
            if resp.status_code >= 400:
                return "", "", False, FETCH_ERROR
            ctype = resp.headers.get("content-type", "").lower()
            if "html" not in ctype and "text/plain" not in ctype:
                return "", "", False, FETCH_ERROR  # skip PDFs/binaries — not extractable text
            html = resp.text
    except Exception:
        return "", "", False, FETCH_ERROR
    title = _extract_title(html)
    text = _strip_html(html)
    if len(text) < 200:
        return "", title, False, EMPTY_CLAIM
    return text, title, True, "ok"


async def _batch_extract(node: DAGNode, fetched: list[dict], bus: MessageBus,
                         subject: str) -> list[tuple[Evidence, dict]]:
    sources_block = "\n\n".join(
        f"[{i + 1}] (rank {s['rank']}, {s['url']})\nTITLE: {s['title']}\nTEXT: {s['text'][:2500]}"
        for i, s in enumerate(fetched))
    try:
        raw = await config.call_claude(
            role="retrieval", system=BATCH_EXTRACT_SYSTEM,
            user=BATCH_EXTRACT_USER.format(subject=subject, concept=node.concept,
                                           region=node.region, sources=sources_block),
            purpose="batch_extract", force_live=True,  # evidence is NEVER synthetic
            tags={"agent": NAME, "node_id": node.node_id, "label": node.label()},
        )
    except Exception as exc:  # no creds / API error -> no evidence, never fabricate
        bus.send(_control(bus, node, "extraction_failed", {"error": type(exc).__name__}))
        return []

    claims = config.extract_json(raw).get("claims", [])
    out: list[tuple[Evidence, dict]] = []
    empty_used: set[str] = set()
    used_idx: set[int] = set()
    for c in claims:
        text = (c or {}).get("claim", "").strip()
        idxs = [i for i in (c or {}).get("source_indices", []) if isinstance(i, int)]
        supporting = [fetched[i - 1] for i in idxs if 1 <= i <= len(fetched)]
        if not text or not supporting:
            continue  # drop any claim without a real supporting source
        used_idx.update(i - 1 for i in idxs if 1 <= i <= len(fetched))
        ranks = [s["rank"] for s in supporting]
        best = min(supporting, key=lambda s: s["rank"])
        conf = config.confidence_from_sources(ranks)
        ev = Evidence.new(node_id=node.node_id, region=node.region, concept=node.concept,
                          claim=text, source_url=best["url"], source_title=best["title"])
        ev.confidence = conf
        out.append((ev, {"supporting": [{"url": s["url"], "rank": s["rank"]} for s in supporting],
                         "base_confidence": conf}))

    # any fetched source that produced no claim is logged as empty (won't be re-fetched)
    for i, s in enumerate(fetched):
        if i not in used_idx and s["url"] not in empty_used:
            REGISTRY.mark(s["url"], EMPTY_CLAIM)
            empty_used.add(s["url"])
    return _dedupe(out)


# --------------------------------------------------------------------------- #
def _evidence_msg(bus, node, evidence, kept_queries, n_sources, fetched=None) -> Message:
    return Message.make(
        conversation_id=bus.conversation_id, task_id=node.node_id, type="EVIDENCE",
        sender=NAME, receiver=f"Validation({node.label()})",
        payload={"node_id": node.node_id, "count": len(evidence),
                 "kept_queries": kept_queries, "candidate_sources": n_sources,
                 "fetched_sources": len(fetched) if fetched else 0,
                 "evidence": [{**ev.model_dump(), "supporting": meta["supporting"],
                               "base_confidence": meta["base_confidence"]}
                              for ev, meta in evidence]})


def _control(bus, node, event, extra=None) -> Message:
    return Message.make(
        conversation_id=bus.conversation_id, task_id=node.node_id, type="CONTROL",
        sender=NAME, receiver="bus", payload={"event": event, "node_id": node.node_id, **(extra or {})})


def _dedupe(evidence: list[tuple[Evidence, dict]]) -> list[tuple[Evidence, dict]]:
    seen, out = set(), []
    for ev, meta in evidence:
        key = (ev.source_url, ev.claim.strip().lower()[:80])
        if key not in seen:
            seen.add(key)
            out.append((ev, meta))
    return out


def _title_key(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", (title or "").lower())).strip()[:60]


def _title_matches(claimed: str, actual: str) -> bool:
    a = set(_title_key(claimed).split())
    b = set(_title_key(actual).split())
    if not a or not b:
        return True  # can't compare -> don't penalize
    overlap = len(a & b) / len(a)
    return overlap >= config.TITLE_MATCH_THRESHOLD


def _extract_title(html_text: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
    if not m:
        return ""
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1)))).strip()


def _strip_html(html: str) -> str:
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", text).strip()

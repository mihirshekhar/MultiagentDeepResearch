"""Report Generator + the citation linter.

Generates the report section-by-section, then runs a linter pass: every factual
sentence must carry an [E-xxxx] marker that resolves to a real evidence_id. A
failing section is regenerated once; sentences that still don't resolve are
dropped (and logged) rather than shipped unsupported.
"""
from __future__ import annotations

import re

import config
from core.evidence_store import EvidenceStore
from core.message_bus import MessageBus
from core.models import Evidence, Message
from prompts.report_prompt import (
    POLISH_SYSTEM, POLISH_USER, REPORT_SECTION_USER, REPORT_SYSTEM,
)

NAME = "ReportGenerator"

CITE_RE = re.compile(r"\[E-[0-9a-zA-Z]{3,}\]")


def _plan_sections(scope: dict, regions: list[str]) -> tuple[list[tuple[str, str]], bool]:
    """Choose the report's shape from the query's actual intent.

    - audiences named  -> direct answer + per-audience implications.
    - comparison across >=2 named regions -> summary + findings + comparison + bottom line (table).
    - everything else  -> a DIRECT answer, no per-stakeholder breakdown, no forced table.
    Returns (sections, want_comparison_table).
    """
    fmt = (scope.get("output_format") or "").lower()
    audiences = [a for a in (scope.get("audiences") or []) if a]
    real_regions = [r for r in (regions or []) if r and r.strip().lower() not in ("global", "overall")]
    is_comparison = fmt == "comparison" and len(real_regions) >= 2

    if audiences:
        secs = [
            ("Direct Answer",
             "Answer the question directly in 2-4 sentences, combining all the evidence into one clear verdict."),
            ("Key Evidence", "The strongest supporting facts, as concise bullet points."),
        ]
        for a in audiences:
            secs.append((f"What This Means for {a.title()}",
                         f"Concrete, actionable implications specifically for {a}, in 2-4 sentences."))
        return secs, is_comparison

    if is_comparison:
        return [
            ("Executive Summary",
             "2-4 sentences giving the overall comparative verdict and headline takeaway."),
            ("Key Findings", "The most important findings as bullet points, grouped logically."),
            ("Comparison Analysis",
             "Walk through the most important differences across the regions, drawing on the comparison table."),
            ("Bottom Line",
             "ONE combined, direct verdict that answers the question. Do NOT split this into separate "
             "per-stakeholder (investor/OEM/policymaker) views."),
        ], True

    return [
        ("Direct Answer",
         "Answer the question directly in 2-4 sentences, combining all the evidence into a single clear verdict."),
        ("Key Evidence", "The most important supporting facts, as concise bullet points."),
        ("Key Considerations & Caveats",
         "Important nuances, limitations, or contradictions, in 2-4 sentences."),
    ], False


def _prefix_sections(scope: dict, kept_evidence: list) -> list[tuple[str, str]]:
    """Meta sections shown ABOVE the analysis: scope-setting for ambiguous queries
    and a graceful-degradation note when no evidence was retrieved. Returned in the
    order they should appear."""
    out: list[tuple[str, str]] = []
    assumptions = [a for a in (scope.get("assumptions") or []) if a]
    if scope.get("ambiguous") or assumptions:
        lines = []
        if scope.get("ambiguous"):
            lines += ["_This question is open-ended, so rather than asking back, the "
                      "system set an explicit scope to answer it:_", ""]
        lines += [f"- {a}" for a in assumptions]
        if scope.get("scope_note"):
            lines += [f"- Goal: {scope['scope_note']}"]
        body = "\n".join(lines).strip()
        if body:
            out.append(("Scope & Assumptions", body))

    if not kept_evidence:
        out.append(("Note on Evidence",
                    "> **Limited evidence.** No external sources could be retrieved and "
                    "verified for this query in this run, so the system has deliberately "
                    "not fabricated findings. The analysis below is therefore limited — "
                    "re-running where the configured search engines are reachable will "
                    "ground it in cited sources."))
    return out


async def write_report(*, query: str, concepts: list[str], regions: list[str],
                       facts: list[dict], comparison: dict, kept_evidence: list[Evidence],
                       store: EvidenceStore, bus: MessageBus,
                       scope: dict | None = None) -> tuple[str, dict]:
    scope = scope or {}
    evidence_index = _evidence_index(kept_evidence)
    material = _material_blob(concepts, regions, facts, comparison)
    planned, want_table = _plan_sections(scope, regions)

    sections: dict[str, str] = {}
    section_order: list[str] = []
    dropped_all: list[str] = []

    for section, guidance in planned:
        section_order.append(section)
        section_facts = _facts_for_section(section, facts, comparison)
        text = await _generate_section(query, section, guidance, evidence_index, material, section_facts)
        clean, dropped, ok = _lint(text, store)
        if not ok:  # regenerate once
            text = await _generate_section(query, section, guidance, evidence_index, material, section_facts)
            clean, dropped, ok = _lint(text, store)

        # FINAL editorial pass: hand the linted section to Opus to be rewritten
        # for clarity/flow (fragments fixed) while every [E-xxxx] is preserved.
        polished = await _polish_section(query, section, clean, evidence_index, bus)
        pclean, pdropped, _ = _lint(polished, store)
        if pclean.strip():
            sections[section] = pclean
            dropped_all.extend(pdropped)
        else:  # polish nuked everything -> keep the pre-polish version
            sections[section] = clean
            dropped_all.extend(dropped)

    # Clarification / scope-setting + graceful degradation are NON-factual meta
    # sections, so they're built verbatim and inserted ahead of the linted prose
    # (they must not be dropped by the citation linter).
    prefix = _prefix_sections(scope, kept_evidence)
    for name, content in reversed(prefix):
        sections[name] = content
        section_order.insert(0, name)

    comparison_md = _comparison_table(comparison) if want_table else ""
    key_contrast = comparison.get("key_contrast", "") if want_table else ""
    lookup = _evidence_lookup(kept_evidence)

    report_md, references = _render_report(
        query, section_order, sections, comparison_md, key_contrast, want_table, lookup)
    report_json = {
        "query": query,
        "concepts": concepts,
        "regions": regions,
        "output_format": scope.get("output_format", ""),
        "audiences": scope.get("audiences", []),
        "section_order": section_order,
        "sections": sections,
        "comparison_table_markdown": comparison_md,
        "key_contrast": key_contrast,
        "references": references,
        "dropped_unsupported_sentences": dropped_all,
    }

    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id="global", type="REPORT",
        sender=NAME, receiver="bus",
        payload={"sections": section_order,
                 "reference_count": len(references),
                 "dropped_unsupported": len(dropped_all)},
    ))
    return report_md, report_json


# --------------------------------------------------------------------------- #
async def _polish_section(query, section, text, evidence_index, bus) -> str:
    """Final Opus rewrite of one section: better prose, citations untouched."""
    if not (text or "").strip():
        return text
    return await config.call_claude(
        role="reporter", system=POLISH_SYSTEM,
        user=POLISH_USER.format(query=query, section=section,
                                evidence_index=evidence_index, section_text=text),
        purpose="report_polish",
        offline_ctx={"section": section, "text": text},
        tags={"agent": NAME, "section": section, "stage": "polish"},
    )


class _SetStore:
    """Minimal store exposing .exists() for the linter, backed by a set of ids."""

    def __init__(self, ids):
        self._ids = set(ids)

    def exists(self, eid: str) -> bool:
        return eid in self._ids


async def repolish(report_json: dict, bus: MessageBus) -> tuple[str, dict]:
    """Rewrite an EXISTING report's prose with Opus, without re-running retrieval.

    Uses the report's own references as the valid-citation set, so the editorial
    pass can fix fragments/flow while the linter still guarantees every shipped
    factual sentence resolves to a real fetched source.
    """
    query = report_json.get("query", "")
    references = report_json.get("references", [])
    evidence_index = "\n".join(
        f"[{r['evidence_id']}] {r.get('claim', '')} — {r.get('title', '')} ({r.get('url', '')})"
        for r in references) or "(no evidence)"
    store = _SetStore(r["evidence_id"] for r in references)

    sections = dict(report_json.get("sections", {}))
    section_order = report_json.get("section_order") or list(sections.keys())
    dropped_all: list[str] = list(report_json.get("dropped_unsupported_sentences", []))
    for section in section_order:
        text = sections.get(section, "")
        if not text.strip():
            continue
        polished = await _polish_section(query, section, text, evidence_index, bus)
        pclean, pdropped, _ = _lint(polished, store)
        if pclean.strip():
            sections[section] = pclean
            dropped_all.extend(pdropped)

    comparison_md = report_json.get("comparison_table_markdown") or ""
    want_table = bool(comparison_md and "No comparison" not in comparison_md)
    key_contrast = report_json.get("key_contrast", "") if want_table else ""
    lookup = {
        r["evidence_id"]: {"title": r.get("title", ""), "url": r.get("url", ""),
                           "claim": r.get("claim", ""), "confidence": r.get("confidence", 0.0)}
        for r in references if r.get("evidence_id")}

    report_md, new_refs = _render_report(
        query, section_order, sections, comparison_md, key_contrast, want_table, lookup)
    new_json = dict(report_json)
    new_json["sections"] = sections
    new_json["references"] = new_refs
    new_json["dropped_unsupported_sentences"] = dropped_all
    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id="global", type="REPORT",
        sender=NAME, receiver="bus",
        payload={"event": "repolish_done", "sections": section_order,
                 "reference_count": len(new_refs)}))
    return report_md, new_json


# --------------------------------------------------------------------------- #
async def _generate_section(query, section, guidance, evidence_index, material, facts) -> str:
    return await config.call_claude(
        role="reporter", system=REPORT_SYSTEM,
        user=REPORT_SECTION_USER.format(
            query=query, section=section, guidance=guidance,
            evidence_index=evidence_index, material=material),
        purpose="report_section",
        offline_ctx={"section": section, "facts": facts},
        tags={"agent": NAME, "section": section},
    )


# --------------------------------------------------------------------------- #
# Linter
# --------------------------------------------------------------------------- #
def _lint(text: str, store: EvidenceStore) -> tuple[str, list[str], bool]:
    kept_lines, dropped = [], []
    ok = True
    for line in text.splitlines():
        stripped = line.strip()
        if _is_structural(stripped):
            kept_lines.append(line)
            continue
        rebuilt, line_dropped, line_ok = _lint_prose_line(line, store)
        ok = ok and line_ok
        dropped.extend(line_dropped)
        if rebuilt.strip():
            kept_lines.append(rebuilt)
    return "\n".join(kept_lines), dropped, ok


def _is_structural(stripped: str) -> bool:
    if not stripped:
        return True
    if stripped.startswith("#") or stripped.startswith("|") or stripped.startswith(">"):
        return True
    if set(stripped) <= set("-|: "):  # table separators / hrules
        return True
    # a bare bullet marker label with no sentence
    return False


def _lint_prose_line(line: str, store: EvidenceStore) -> tuple[str, list[str], bool]:
    """Split a prose line into sentences; keep only those that are non-factual or
    carry a resolvable citation. Returns (rebuilt_line, dropped, ok)."""
    bullet = ""
    body = line
    m = re.match(r"^(\s*[-*]\s+)(.*)$", line)
    if m:
        bullet, body = m.group(1), m.group(2)

    sentences = _merge_fragments(_split_sentences(body))
    kept, dropped = [], []
    ok = True
    for sent in sentences:
        if not _is_factual(sent):
            kept.append(sent)
            continue
        markers = CITE_RE.findall(sent)
        resolvable = [mk for mk in markers if store.exists(mk.strip("[]"))]
        if resolvable:
            kept.append(sent)
        else:
            ok = False
            dropped.append(sent.strip())
    rebuilt = (bullet + " ".join(kept)).rstrip() if kept else ""
    return rebuilt, dropped, ok


def _split_sentences(text: str) -> list[str]:
    """Split into sentences WITHOUT over-splitting on abbreviations, initials,
    decimals or currency amounts.

    We only break at a .!? that is followed by whitespace AND a real
    sentence-start token (capital letter, digit, or opening quote). The old naive
    ``(?<=[.!?])\\s+`` split turned things like "U.S. firm", "approx. 5 GWh" or
    "$3 million. spent" into pieces whose trailing half started lower-case; the
    linter then dropped the (uncited) leading half and shipped a dangling
    fragment. Requiring an upper-case/digit/quote start prevents that.
    """
    parts = re.split(r'(?<=[.!?])\s+(?=[A-Z0-9"\u201c\u2018\'(])', text.strip())
    return [p for p in parts if p.strip()]


def _merge_fragments(sentences: list[str]) -> list[str]:
    """Safety net: if any piece still begins with a lower-case letter or trailing
    punctuation, it is a continuation of the previous sentence (an over-split that
    slipped past the splitter). Re-attach it so the citation that lives on the
    full sentence is evaluated as one unit and we never emit a dangling fragment."""
    out: list[str] = []
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if out and (s[0].islower() or s[0] in ",;:%)]}\u2014\u2013-"):
            out[-1] = out[-1].rstrip() + " " + s
        else:
            out.append(s)
    return out


def _is_factual(sentence: str) -> bool:
    words = re.findall(r"[A-Za-z]+", sentence)
    return len(words) >= 5


# --------------------------------------------------------------------------- #
# Material / assembly helpers
# --------------------------------------------------------------------------- #
def _evidence_index(evidence: list[Evidence]) -> str:
    return "\n".join(
        f"[{e.evidence_id}] {e.claim} — {e.source_title} ({e.source_url})"
        for e in evidence) or "(no evidence)"


def _material_blob(concepts, regions, facts, comparison) -> str:
    lines = [f"Concepts: {', '.join(concepts)}", f"Regions: {', '.join(regions)}", "",
             "Facts (claim [evidence_id]):"]
    for f in facts:
        lines.append(f"- ({f['concept']} / {f['region']}) {f['claim']} [{f['evidence_id']}]")
    lines.append("")
    lines.append(f"Key contrast: {comparison.get('key_contrast', '')}")
    return "\n".join(lines)


def _facts_for_section(section: str, facts: list[dict], comparison: dict) -> list[dict]:
    """Offline-mode facts (text + eid) used to compose each section."""
    low = section.lower()
    if section in ("Direct Answer", "Bottom Line", "Executive Summary"):
        seen, picked = set(), []
        for f in facts:
            if f["concept"] not in seen:
                seen.add(f["concept"])
                picked.append({"text": f"On {f['concept'].lower()}, {f['region']} {f['claim'].lower()}",
                               "eid": f["evidence_id"]})
        return picked[:3]
    if section in ("Region-by-Region Analysis", "Comparison Analysis"):
        return [{"text": f"In {f['region']}, {f['claim']}", "eid": f["evidence_id"]} for f in facts]
    if low.startswith("what this means for") or section == "Strategic Implications":
        return [{"text": f"This affects decisions around {f['concept'].lower()}", "eid": f["evidence_id"]}
                for f in facts[:3]]
    if section == "Key Considerations & Caveats":
        return [{"text": f"{f['claim']}", "eid": f["evidence_id"]} for f in facts[:3]]
    # Key Findings / Key Evidence
    return [{"text": f"{f['concept']} in {f['region']}: {f['claim']}", "eid": f["evidence_id"]} for f in facts]


def _comparison_table(comparison: dict) -> str:
    regions = comparison.get("regions", [])
    matrix = comparison.get("matrix", [])
    if not regions or not matrix:
        return "_No comparison matrix available._"
    header = "| Concept | " + " | ".join(regions) + " |"
    sep = "|" + "---|" * (len(regions) + 1)
    rows = [header, sep]
    for row in matrix:
        cells = [row.get("by_region", {}).get(r, "—") for r in regions]
        rows.append(f"| {row.get('concept', '')} | " + " | ".join(cells) + " |")
    return "\n".join(rows)


def _ref_title(title: str, url: str) -> str:
    """A clean, human reference label. Falls back to a readable name derived from the
    URL (domain + last path segment) when the source title is missing/too short, so a
    reference is never just a bare code or empty string."""
    t = (title or "").strip()
    if len(t) >= 5:
        return t
    from urllib.parse import urlparse
    p = urlparse(url)
    domain = p.netloc.replace("www.", "")
    seg = [s for s in p.path.split("/") if s]
    tail = seg[-1].replace("-", " ").replace("_", " ").rsplit(".", 1)[0] if seg else ""
    return f"{domain} — {tail}".strip(" —") if tail else domain or url


def _evidence_lookup(evidence: list[Evidence]) -> dict[str, dict]:
    return {e.evidence_id: {"title": e.source_title, "url": e.source_url,
                            "claim": e.claim, "confidence": e.confidence}
            for e in evidence}


def _number_citations(body: str, lookup: dict[str, dict]) -> tuple[str, list[dict]]:
    """Replace every inline [E-xxxx] marker with a sequential [1]/[2]/... assigned
    in order of FIRST appearance, and return the ordered reference list. Markers
    whose evidence isn't in the lookup (shouldn't happen post-lint) are removed."""
    # Number by UNIQUE SOURCE (url): two claims from the same page share one [n].
    order: dict[str, int] = {}
    refs: list[dict] = []

    def repl(m: re.Match) -> str:
        eid = m.group(0).strip("[]")
        info = lookup.get(eid)
        if info is None:
            return ""
        key = info.get("url") or eid
        if key not in order:
            n = len(order) + 1
            order[key] = n
            refs.append({"n": n, "evidence_id": eid, "title": info.get("title", ""),
                         "url": info.get("url", ""), "claim": info.get("claim", ""),
                         "confidence": info.get("confidence", 0.0)})
        return f"[{order[key]}]"

    new = CITE_RE.sub(repl, body)
    new = re.sub(r"(\[\d+\])(?:\s*\1)+", r"\1", new)  # collapse repeated [n][n] -> [n]
    new = re.sub(r"[ \t]+([.,;:])", r"\1", new)  # tidy spaces left by removed markers
    new = re.sub(r"[ \t]{2,}", " ", new)
    return new, refs


def _fallback_refs(lookup: dict[str, dict]) -> list[dict]:
    refs, seen_urls = [], set()
    for eid, info in sorted(lookup.items()):
        url = info.get("url", "")
        if url and url in seen_urls:
            continue
        seen_urls.add(url)
        refs.append({"n": len(refs) + 1, "evidence_id": eid, "title": info.get("title", ""),
                     "url": url, "claim": info.get("claim", ""),
                     "confidence": info.get("confidence", 0.0)})
    return refs


def _render_report(query, section_order, sections, comparison_md, key_contrast,
                   want_table, lookup) -> tuple[str, list[dict]]:
    body = [f"# Research Report", "", f"**Question:** {query}", ""]
    for name in section_order:
        content = _strip_dupe_header(sections.get(name, ""), name)
        if not content.strip():  # don't emit an empty section header
            continue
        body += [f"## {name}", "", content, ""]
    if want_table and comparison_md and "No comparison" not in comparison_md:
        body += ["## Comparison Table", "", comparison_md, ""]
        if key_contrast:
            body += [f"**Key contrast:** {key_contrast}", ""]

    numbered_body, refs = _number_citations("\n".join(body), lookup)
    if not refs:  # nothing resolved inline -> still list the real sources we have
        refs = _fallback_refs(lookup)

    if refs:
        ref_lines = ["## References", "",
                     "_All references are real URLs fetched successfully during this run._", ""]
        for r in refs:
            ref_lines.append(f"[{r['n']}] {_ref_title(r.get('title', ''), r['url'])} — {r['url']}")
    else:
        ref_lines = ["## References", "",
                     "_No sources were retrieved and verified in this run._"]

    md = numbered_body.strip() + "\n\n" + "\n".join(ref_lines)
    return md.strip() + "\n", refs


def _strip_dupe_header(text: str, name: str) -> str:
    """Offline sections embed their own '## name' header; drop it to avoid doubling."""
    lines = text.splitlines()
    if lines and lines[0].strip().lstrip("#").strip().lower() == name.lower():
        lines = lines[1:]
    return "\n".join(lines).strip()

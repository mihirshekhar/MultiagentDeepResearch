"""Entry point for the multi-agent research system.

Just give it a question — it runs the whole pipeline and writes everything:

    python main.py "Is nuclear power actually safe?"
        -> observability.json   (every agent call: role, input, output, latency)
        -> observability.md      (human-readable companion)
        -> output.md / output.json   (the final report + decomposition)

Batch over a file of questions (one per line) into folders:

    python main.py --suite questions.txt
        -> "observation/observation_1.{json,md}..N"  +  "output/1.md..N.md"

Score existing runs with LLM-as-a-judge (reads observation/ + output/):

    python main.py --judge          (or: python main.py --judge 1 3 5)
        -> eval/scores.json + a per-question rubric table on stdout

Search engines default to Mojeek + Marginalia (override with MARS_SEARCH_ENGINES).
If no Anthropic credentials are configured the run executes in OFFLINE mode for the
LLM steps (retrieval stays real) so the whole pipeline still runs end to end.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import traceback
import uuid
from datetime import datetime
from pathlib import Path

import config
from agents import google_search, planner, query_understanding, reasoner, reporter, synthesizer
from core.evidence_store import EvidenceStore
from core.message_bus import MessageBus
from core.models import DAGNode

DEFAULT_QUERY = "Compare stablecoin regulation across the US, EU, and Singapore"


def banner(title: str) -> None:
    line = "=" * 78
    print(f"\n{line}\n  {title}\n{line}")


# --------------------------------------------------------------------------- #
# Core run: returns ALL artifacts (and never raises — errors are captured).
# --------------------------------------------------------------------------- #
async def run_query(query: str, *, write_files: bool = True) -> dict:
    import time as _time
    config.reset_trace()
    google_search.reset_engine_state()  # re-determine the working engine each run
    wall_t0 = _time.perf_counter()
    conversation_id = uuid.uuid4().hex[:12]
    bus = MessageBus(conversation_id)
    store = EvidenceStore()

    art: dict = {
        "query": query, "conversation_id": conversation_id, "bus": bus, "store": store,
        "scope": None, "subject": query, "nodes": [], "concepts": [], "regions": [],
        "organized": {}, "comparison": {}, "syntheses": [], "facts": [],
        "report_md": "", "report_json": {}, "low_confidence": [], "error": None,
    }

    banner(f"MULTI-AGENT RESEARCH  |  conversation={conversation_id}  |  "
           f"mode={'OFFLINE' if config.OFFLINE else 'LIVE (Azure Claude)'}")
    print(f"Query: {query}\n")

    try:
        banner("STAGE 1 — QUERY UNDERSTANDING")
        scope = await query_understanding.understand(query, bus)
        art["scope"] = scope

        # The "subject" is the full research subject threaded into every per-node
        # prompt so generic facet names (e.g. "Safety Standards") never lose the
        # topic context (e.g. "EV batteries").
        topic = (scope.get("topic") or "").strip()
        subject = topic if len(topic.split()) >= 3 else query
        art["subject"] = subject

        banner("STAGE 2 — PLANNER (concept x region DAG)")
        nodes = await planner.plan(scope, bus)
        concepts = _ordered_unique(n.concept for n in nodes)
        regions = _ordered_unique(n.region for n in nodes)
        art.update(nodes=nodes, concepts=concepts, regions=regions)
        _print_dag(nodes, concepts, regions)

        banner("STAGE 3 — ORCHESTRATOR (parallel research pods)")
        from core import orchestrator
        pod_results = await orchestrator.execute(nodes, store, bus, subject)
        art["organized"] = {nid: org for nid, (org, _kept) in pod_results.items()}

        facts, by_concept_region, cells = _collect_facts(nodes, pod_results)
        kept_evidence = [ev for _, kept in pod_results.values() for ev in kept]
        art["facts"] = facts

        banner("STAGE 4 — CROSS-REGION SYNTHESIS")
        syntheses = list(await asyncio.gather(*[
            synthesizer.synthesize(c, by_concept_region.get(c, {}), bus, subject) for c in concepts]))
        art["syntheses"] = syntheses

        banner("STAGE 5 — COMPARATIVE REASONING")
        comparison = await reasoner.compare(concepts, regions, syntheses, cells, bus, subject)
        art["comparison"] = comparison
        _print_matrix(comparison)

        banner("STAGE 6 — REPORT GENERATION (with citation linter)")
        report_md, report_json = await reporter.write_report(
            query=query, concepts=concepts, regions=regions, facts=facts,
            comparison=comparison, kept_evidence=kept_evidence, store=store, bus=bus,
            scope=scope)
        art["report_md"], art["report_json"] = report_md, report_json

        if write_files:
            config.REPORT_MD.write_text(report_md, encoding="utf-8")
            config.REPORT_JSON.write_text(json.dumps(report_json, indent=2, default=str), encoding="utf-8")
    except Exception as exc:  # keep partial artifacts for the transcript
        art["error"] = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        print(f"\n!!! run_query error: {art['error']}")

    store.flush_low_confidence()
    art["low_confidence"] = list(store._low_confidence)
    art["trace"] = list(config.TRACE)
    art["wall_clock_s"] = round(_time.perf_counter() - wall_t0, 1)
    return art


async def run_single(query: str) -> None:
    """The one simple entry point: take a question, run the whole pipeline, and
    write an observability file + output files (each tagged with the question)."""
    art = await run_query(query, write_files=False)
    obs = _observability_json(1, query, art)

    obs_json = config.ROOT / "observability.json"
    obs_json.write_text(json.dumps(obs, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    _jsonl, obs_md = write_observability(art, "run")  # human-readable companion

    out_md = config.ROOT / "output.md"
    out_md.write_text(_output_text(1, query, art), encoding="utf-8")
    out_json = config.ROOT / "output.json"
    out_json.write_text(json.dumps(art.get("report_json", {}), indent=2, default=str), encoding="utf-8")

    rj = art.get("report_json", {})
    banner("DONE")
    print(f"  question           : {query}")
    print(f"  OBSERVABILITY file : {obs_json}")
    print(f"                       {obs_md}  (readable)")
    print(f"  OUTPUT files       : {out_md}")
    print(f"                       {out_json}")
    print(f"  agent calls traced : {obs['totals']['agent_calls']} "
          f"(every call: role · input · output · latency)")
    print(f"  tokens             : {obs['totals']['total_tokens']:,} "
          f"({obs['totals']['input_tokens']:,} in + {obs['totals']['output_tokens']:,} out)")
    print(f"  wall-clock time    : {art.get('wall_clock_s', 0):.1f} s")
    print(f"  references         : {len(rj.get('references', []))}")


def write_observability(art: dict, label: str) -> tuple[str, str]:
    """Save a per-agent-call trace for one run: role, input, output, latency.
    Writes machine-readable JSONL and a human-readable Markdown summary."""
    trace = art.get("trace", [])
    jsonl_path = config.ROOT / f"observability_{label}.jsonl"
    md_path = config.ROOT / f"observability_{label}.md"

    with jsonl_path.open("w", encoding="utf-8") as fh:
        for e in trace:
            fh.write(json.dumps({
                "seq": e["seq"], "role": e["role"], "tier": e["tier"], "model": e["model"],
                "agent": e.get("agent"), "node_id": e.get("node_id"), "purpose": e["purpose"],
                "tools": e["tools"], "latency_ms": e["latency_ms"], "error": e.get("error", False),
                "input_tokens": e.get("input_tokens", 0), "output_tokens": e.get("output_tokens", 0),
                "total_tokens": e.get("total_tokens", 0),
                "input": {"system": e["system"], "user": e["user"]},
                "output": e["response"],
            }, ensure_ascii=False) + "\n")

    md_path.write_text(_observability_md(art, label), encoding="utf-8")
    return str(jsonl_path), str(md_path)


def _observability_md(art: dict, label: str) -> str:
    """Human-readable observability trace: totals, per-agent breakdown, and every
    agent call with role · input · output · latency · tokens."""
    trace = art.get("trace", [])
    agg: dict[str, dict] = {}
    for e in trace:
        a = agg.setdefault(e.get("agent") or e["role"], {"calls": 0, "ms": 0.0, "in": 0, "out": 0})
        a["calls"] += 1
        a["ms"] += e["latency_ms"]
        a["in"] += e.get("input_tokens", 0)
        a["out"] += e.get("output_tokens", 0)

    total_ms = sum(e["latency_ms"] for e in trace)
    total_in = sum(e.get("input_tokens", 0) for e in trace)
    total_out = sum(e.get("output_tokens", 0) for e in trace)
    wall = art.get("wall_clock_s", 0.0)

    md = [f"# Observability trace — {label}", "",
          f"**Query:** {art['query']}", "",
          f"- conversation_id: `{art['conversation_id']}`",
          f"- mode: {'OFFLINE-LLM (retrieval still REAL)' if config.OFFLINE else 'LIVE (Azure Claude)'}",
          "",
          "## TOTALS",
          "",
          "| metric | value |",
          "|---|---|",
          f"| total agent calls | {len(trace)} |",
          f"| **total tokens** | **{total_in + total_out:,}** ({total_in:,} in + {total_out:,} out) |",
          f"| **wall-clock time** | **{wall:.1f} s** |",
          f"| summed call latency | {total_ms/1000:.1f} s (parallel pods make wall-clock lower) |",
          "",
          "## Per-agent breakdown (time + tokens)",
          "",
          "| agent | calls | time (s) | avg (ms) | tokens (in+out) |",
          "|---|---|---|---|---|"]
    for name, a in sorted(agg.items(), key=lambda kv: -kv[1]["ms"]):
        tok = a["in"] + a["out"]
        avg = a["ms"] / a["calls"] if a["calls"] else 0
        md.append(f"| {name} | {a['calls']} | {a['ms']/1000:.1f} | {avg:.0f} | "
                  f"{tok:,} ({a['in']:,}+{a['out']:,}) |")
    md += ["", "## Every agent call (role · input · output · latency · tokens)", ""]
    for e in trace:
        node = f" · node={e['node_id']}" if e.get("node_id") else ""
        tok = e.get("total_tokens", 0)
        md += [f"### Call #{e['seq']} — {e.get('agent') or e['role']} "
               f"({e['purpose']}){node} — {e['latency_ms']:.0f} ms · "
               f"{tok} tok ({e.get('input_tokens', 0)}+{e.get('output_tokens', 0)})",
               f"- model: `{e['model']}` (role={e['role']}, tier={e['tier']})"
               + (f", tools={e['tools']}" if e["tools"] else ""),
               "", "**INPUT — system prompt:**", "```", e["system"], "```",
               "**INPUT — user prompt:**", "```", e["user"], "```",
               "**OUTPUT:**", "```", e["response"], "```", ""]
    return "\n".join(md)


async def run_obs(label: str, query: str) -> None:
    art = await run_query(query, write_files=True)
    jsonl_path, md_path = write_observability(art, label)
    trace = art.get("trace", [])
    tin = sum(e.get("input_tokens", 0) for e in trace)
    tout = sum(e.get("output_tokens", 0) for e in trace)
    rj = art["report_json"]
    banner("OBSERVABILITY LOG WRITTEN")
    print(f"  {jsonl_path}")
    print(f"  {md_path}")
    print(f"  agent calls traced : {len(trace)}")
    print(f"  INPUT tokens used  : {tin:,}")
    print(f"  OUTPUT tokens used : {tout:,}")
    print(f"  wall-clock time    : {art.get('wall_clock_s', 0):.1f} s")
    print(f"  references         : {len(rj.get('references', []))} (all real fetched URLs)")
    print(f"  report.md / report.json written")


async def run_polish() -> None:
    """Final Opus editorial rewrite of the EXISTING report (no re-retrieval)."""
    import time as _time
    config.reset_trace()
    if not config.REPORT_JSON.exists():
        print("No report.json found — run a query first (python main.py --obs ...).")
        return
    report_json = json.loads(config.REPORT_JSON.read_text(encoding="utf-8"))
    bus = MessageBus(uuid.uuid4().hex[:12])
    wall0 = _time.perf_counter()

    banner("FINAL OPUS POLISH — rewriting existing report content")
    print(f"Query: {report_json.get('query', '')}\n")
    md, new_json = await reporter.repolish(report_json, bus)

    config.REPORT_MD.write_text(md, encoding="utf-8")
    config.REPORT_JSON.write_text(json.dumps(new_json, indent=2, default=str), encoding="utf-8")

    art = {"query": report_json.get("query", ""), "conversation_id": bus.conversation_id,
           "trace": list(config.TRACE), "report_json": new_json,
           "wall_clock_s": round(_time.perf_counter() - wall0, 1)}
    _jsonl, md_path = write_observability(art, "polish")

    trace = art["trace"]
    tin = sum(e.get("input_tokens", 0) for e in trace)
    tout = sum(e.get("output_tokens", 0) for e in trace)
    banner("POLISH COMPLETE")
    print(f"  report.md / report.json rewritten by Opus")
    print(f"  observability      : {md_path}")
    print(f"  Opus polish calls  : {len(trace)}")
    print(f"  INPUT tokens used  : {tin:,}")
    print(f"  OUTPUT tokens used : {tout:,}")
    print(f"  wall-clock time    : {art['wall_clock_s']:.1f} s")


def _trace_to_calls(trace: list[dict]) -> list[dict]:
    """Every agent call as a structured record: role, input, output, latency."""
    calls = []
    for e in trace:
        calls.append({
            "seq": e["seq"],
            "role": e["role"],
            "agent": e.get("agent"),
            "node_id": e.get("node_id"),
            "purpose": e["purpose"],
            "model": e["model"],
            "tier": e["tier"],
            "tools": e["tools"],
            "latency_ms": round(e["latency_ms"], 1),
            "input_tokens": e.get("input_tokens", 0),
            "output_tokens": e.get("output_tokens", 0),
            "total_tokens": e.get("total_tokens", 0),
            "error": e.get("error", False),
            "input": {"system": e["system"], "user": e["user"]},
            "output": e["response"],
        })
    return calls


def _observability_json(idx: int, question: str, art: dict) -> dict:
    """Full observability trace for one question: every agent call with role,
    input, output, latency, plus totals and a per-agent breakdown."""
    trace = art.get("trace", [])
    agg: dict[str, dict] = {}
    for e in trace:
        a = agg.setdefault(e.get("agent") or e["role"],
                           {"calls": 0, "latency_ms": 0.0, "input_tokens": 0, "output_tokens": 0})
        a["calls"] += 1
        a["latency_ms"] += e["latency_ms"]
        a["input_tokens"] += e.get("input_tokens", 0)
        a["output_tokens"] += e.get("output_tokens", 0)
    for a in agg.values():
        a["latency_ms"] = round(a["latency_ms"], 1)

    total_in = sum(e.get("input_tokens", 0) for e in trace)
    total_out = sum(e.get("output_tokens", 0) for e in trace)
    rj = art.get("report_json", {})
    return {
        "question_number": idx,
        "question": question,
        "query": art.get("query", question),
        "conversation_id": art.get("conversation_id"),
        "mode": "OFFLINE-LLM (retrieval still REAL)" if config.OFFLINE else "LIVE (Azure Claude)",
        "search_engines": list(google_search.ENGINE_ORDER),
        "totals": {
            "agent_calls": len(trace),
            "input_tokens": total_in,
            "output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "summed_latency_ms": round(sum(e["latency_ms"] for e in trace), 1),
            "wall_clock_s": art.get("wall_clock_s", 0.0),
        },
        "scope": art.get("scope"),
        "dag_nodes": [n.node_id for n in art.get("nodes", [])],
        "report_reference_count": len(rj.get("references", [])),
        "per_agent": agg,
        "calls": _trace_to_calls(trace),
        "error": art.get("error"),
    }


def _output_text(idx: int, question: str, art: dict) -> str:
    """Human-readable .out: the question, the decomposition, and the final report."""
    s = art.get("scope") or {}
    rj = art.get("report_json", {})
    L = [
        "=" * 100,
        f"QUESTION {idx}: {question}",
        "=" * 100,
        f"mode: {'OFFLINE' if config.OFFLINE else 'LIVE (Azure Claude)'} | "
        f"conversation_id: {art.get('conversation_id')} | "
        f"wall-clock: {art.get('wall_clock_s', 0):.1f}s",
        "",
        "----- DECOMPOSITION (orchestrator) -----",
        f"  output_format : {s.get('output_format')}",
        f"  ambiguous     : {s.get('ambiguous')}",
        f"  regions       : {s.get('regions')}",
        f"  concepts      : {s.get('concepts')}",
        f"  assumptions   : {s.get('assumptions')}",
        f"  DAG nodes ({len(art.get('nodes', []))}): {[n.node_id for n in art.get('nodes', [])]}",
        f"  references    : {len(rj.get('references', []))}",
        "",
        "----- FINAL REPORT -----",
        "",
        art.get("report_md", "(no report generated)"),
    ]
    if art.get("error"):
        L += ["", "----- RUN ERROR -----", art["error"]]
    return "\n".join(L) + "\n"


async def run_suite(questions: list[str], obs_dir: str = "observation",
                    out_dir: str = "output") -> None:
    """Run every question; for question i write:
      output/i.md                      -> the report output
      observation/observation_i.json   -> machine-readable trace (every agent call)
      observation/observation_i.md     -> human-readable trace
    each tagged with its question."""
    obs_path = config.ROOT / obs_dir
    out_path = config.ROOT / out_dir
    obs_path.mkdir(parents=True, exist_ok=True)
    out_path.mkdir(parents=True, exist_ok=True)

    for i, q in enumerate(questions, 1):
        print(f"\n\n########## SUITE {i}/{len(questions)}: {q[:80]} ##########\n")
        art = await run_query(q, write_files=False)

        obs = _observability_json(i, q, art)
        (obs_path / f"observation_{i}.json").write_text(
            json.dumps(obs, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        (obs_path / f"observation_{i}.md").write_text(
            _observability_md(art, f"Q{i}: {q}"), encoding="utf-8")
        (out_path / f"{i}.md").write_text(_output_text(i, q, art), encoding="utf-8")
        print(f"[suite] wrote {out_dir}/{i}.md  and  {obs_dir}/observation_{i}.{{json,md}}  "
              f"(calls={obs['totals']['agent_calls']}, refs={obs['report_reference_count']})")

    print(f"\nAll {len(questions)} questions -> '{out_dir}/' and '{obs_dir}/'")


async def run_batch(questions: list[str], out_path: str) -> None:
    out = Path(out_path)
    header = (
        "MULTI-AGENT CROSS-REGION RESEARCH — FULL PER-AGENT TRANSCRIPT\n"
        f"generated: {datetime.now().isoformat(timespec='seconds')}\n"
        f"mode: {'OFFLINE' if config.OFFLINE else 'LIVE (Azure Claude)'} | "
        f"web_search: {'on' if config.WEB_SEARCH_ENABLED else 'off'}\n"
        f"questions: {len(questions)}\n"
        "For every question this captures: query understanding, the DAG, and for each\n"
        "agent its INPUT, SYSTEM PROMPT, USER PROMPT, and RAW OUTPUT, plus all bus\n"
        "messages and the final report.\n"
    )
    out.write_text(header, encoding="utf-8")

    for i, q in enumerate(questions, 1):
        print(f"\n\n########## BATCH {i}/{len(questions)}: {q[:80]} ##########\n")
        art = await run_query(q, write_files=True)
        with out.open("a", encoding="utf-8") as fh:
            fh.write(_format_question(i, art))
        print(f"\n[batch] appended question {i}/{len(questions)} to {out_path}")
    print(f"\nAll {len(questions)} questions written to {out_path}")


# --------------------------------------------------------------------------- #
# output.txt formatting
# --------------------------------------------------------------------------- #
def _format_question(idx: int, art: dict) -> str:
    L: list[str] = []
    bar = "#" * 100
    L += ["", "", bar, f"QUESTION {idx}: {art['query']}",
          f"conversation_id: {art['conversation_id']} | "
          f"mode: {'OFFLINE' if config.OFFLINE else 'LIVE Azure'} | "
          f"web_search: {'on' if config.WEB_SEARCH_ENABLED else 'off'}", bar]
    trace = art.get("trace", [])

    if art.get("error"):
        L += ["", "!!! RUN ERROR (partial transcript follows) !!!", art["error"]]

    # STAGE 1
    L += [_sec("STAGE 1 — QUERY UNDERSTANDING")]
    for e in _by_purpose(trace, "query_understanding"):
        L += [_fmt_entry(e)]
    if art.get("scope"):
        s = art["scope"]
        L += ["[PARSED SCOPE]",
              f"  topic        : {s.get('topic')}",
              f"  regions      : {s.get('regions')}  (empty/Global => no region split)",
              f"  concepts     : {s.get('concepts')}",
              f"  audiences    : {s.get('audiences', [])}",
              f"  output_format: {s.get('output_format', '')}",
              f"  note         : {s.get('scope_note', '')}",
              f"  >> SUBJECT threaded into all per-node prompts: {art.get('subject')!r}"]

    # STAGE 2 + DAG
    L += [_sec("STAGE 2 — PLANNER (DAG generation)")]
    for e in _by_purpose(trace, "planner"):
        L += [_fmt_entry(e)]
    L += [_fmt_dag(art.get("nodes", []), art.get("concepts", []), art.get("regions", []))]

    # STAGE 3 — per node
    L += [_sec("STAGE 3 — RESEARCH PODS (per DAG node; pods run concurrently)")]
    pod_steps = [
        ("query_expansion", "QUERY EXPANSION  (RetrievalAgent, sonnet)"),
        ("query_pruning", "QUERY PRUNING  (QueryPruner, opus)"),
        ("google_search", "GOOGLE SEARCH  (GoogleSearchAgent, REAL)"),
        ("source_filter", "SOURCE FILTER + DEDUPE  (RetrievalAgent)"),
        ("batch_extract", "BATCHED EXTRACTION over fetched pages  (RetrievalAgent, REAL)"),
        ("validation", "VALIDATION  (Validation)"),
        ("organizer", "ORGANIZER  (Organizer)"),
    ]
    for node in art.get("nodes", []):
        L += ["", "-" * 92,
              f"NODE {node.node_id}   [{node.concept}  x  {node.region}]   depends_on={node.depends_on}",
              "-" * 92]
        for purpose, label in pod_steps:
            for e in _by_purpose(trace, purpose, node_id=node.node_id):
                L += [f"\n  >>> {label}", _fmt_entry(e)]
        L += [_fmt_node_evidence(art, node)]

    # STAGE 4
    L += [_sec("STAGE 4 — CROSS-REGION SYNTHESIS (per concept)")]
    for e in _by_purpose(trace, "synthesis"):
        L += [_fmt_entry(e)]

    # STAGE 5
    L += [_sec("STAGE 5 — COMPARATIVE REASONING")]
    for e in _by_purpose(trace, "comparison"):
        L += [_fmt_entry(e)]
    L += ["[FINAL COMPARISON MATRIX]", reporter._comparison_table(art.get("comparison", {}))]
    if art.get("comparison", {}).get("key_contrast"):
        L += [f"Key contrast: {art['comparison']['key_contrast']}"]

    # STAGE 6
    L += [_sec("STAGE 6 — REPORT GENERATION (per section, then citation linter)")]
    for e in _by_purpose(trace, "report_section"):
        L += [_fmt_entry(e)]
    rj = art.get("report_json", {})
    dropped = rj.get("dropped_unsupported_sentences", [])
    L += [f"\n[CITATION LINTER] dropped {len(dropped)} unsupported sentence(s):"]
    L += [f"  - {s}" for s in dropped] or ["  (none)"]

    # Gate
    L += [_sec("UNSUPPORTED-CLAIM GATE — quarantined (excluded from report)")]
    if art.get("low_confidence"):
        for c in art["low_confidence"]:
            L += [f"  - [{c['evidence_id']}] confidence={c['confidence']} status={c['status']} ({c['reason']})",
                  f"      {c['claim']}"]
    else:
        L += ["  (no claim tripped the gate this run)"]

    # Final report
    L += [_sec("FINAL REPORT (report.md)"), art.get("report_md", "(none)")]

    # Bus
    L += [_sec("FULL MESSAGE BUS TRACE (chronological)")]
    for m in art["bus"].history:
        L += [_fmt_msg(m)]

    return "\n".join(L) + "\n"


def _sec(title: str) -> str:
    return "\n" + "=" * 92 + f"\n  {title}\n" + "=" * 92


def _by_purpose(trace, purpose, **match):
    out = [e for e in trace if e["purpose"] == purpose
           and all(e["tags"].get(k) == v for k, v in match.items())]
    return sorted(out, key=lambda e: e["seq"])


def _fmt_entry(e: dict) -> str:
    tools = f"  tools={e['tools']}" if e["tools"] else ""
    head = (f"  [call #{e['seq']}] model={e['model']} (role={e['role']}, tier={e['tier']}, "
            f"purpose={e['purpose']}){tools}")
    return "\n".join([
        head,
        "  --- SYSTEM PROMPT ---", _indent(e["system"]),
        "  --- USER PROMPT (agent input) ---", _indent(e["user"]),
        "  --- RAW MODEL OUTPUT ---", _indent(e["response"]),
    ])


def _indent(text: str, pad: str = "    ") -> str:
    return "\n".join(pad + ln for ln in (text or "").splitlines()) or (pad + "(empty)")


def _fmt_dag(nodes: list[DAGNode], concepts, regions) -> str:
    if not nodes:
        return "[DAG] (no nodes)"
    lines = [f"[DAG] {len(concepts)} concept(s) x {len(regions)} region(s) = {len(nodes)} leaf node(s)"]
    present = {(n.concept, n.region) for n in nodes}
    header = "  concept \\ region".ljust(34) + " | " + " | ".join(r[:12].ljust(12) for r in regions)
    lines += [header, "  " + "-" * (len(header) - 2)]
    for c in concepts:
        lines.append("  " + c[:31].ljust(32) + " | " + " | ".join(
            ("[x]" if (c, r) in present else "[ ]").ljust(12) for r in regions))
    lines.append("  nodes:")
    for n in nodes:
        lines.append(f"    - {n.node_id}  (concept={n.concept!r}, region={n.region!r}, depends_on={n.depends_on})")
    return "\n".join(lines)


def _fmt_node_evidence(art: dict, node: DAGNode) -> str:
    store = art["store"]
    evs = store.for_node(node.node_id)
    organized = art.get("organized", {}).get(node.node_id)
    kept = set(organized.evidence_ids) if organized else set()
    lines = [f"\n  [MERGED EVIDENCE -> STORE]  {len(evs)} item(s) "
             f"(KEPT after gate={len(kept)}):"]
    for e in evs:
        flag = "KEPT " if e.evidence_id in kept else "GATED"
        lines.append(f"    [{flag}] {e.evidence_id} conf={e.confidence:.2f}  {e.source_title}")
        lines.append(f"            claim: {e.claim}")
        lines.append(f"            url:   {e.source_url}")
    if organized:
        lines.append(f"  [ORGANIZED KNOWLEDGE] definitions={len(organized.definitions)} "
                     f"regulations={len(organized.regulations)} timelines={len(organized.timelines)} "
                     f"market_effects={len(organized.market_effects)} risks={len(organized.risks)}")
    return "\n".join(lines)


def _fmt_msg(m) -> str:
    recv = f"{m.receiver}({m.task_id})" if m.task_id != "global" else m.receiver
    body = json.dumps(m.payload, indent=2, default=str, ensure_ascii=False)
    return f"\n[MSG {m.short_id()}] {m.sender} -> {recv}   type={m.type}\n{_indent(body)}"


# --------------------------------------------------------------------------- #
def _collect_facts(nodes, pod_results):
    node_by_id = {n.node_id: n for n in nodes}
    facts: list[dict] = []
    by_cr: dict[str, dict[str, list[dict]]] = {}
    cells: dict[str, dict] = {}
    for node_id, (organized, kept) in pod_results.items():
        node = node_by_id[node_id]
        kept_by_id = {e.evidence_id: e for e in kept}
        used_ids = organized.evidence_ids or list(kept_by_id.keys())
        items = []
        for eid in used_ids:
            ev = kept_by_id.get(eid)
            if ev is None:
                continue
            items.append({"claim": ev.claim, "evidence_id": eid})
            facts.append({"concept": node.concept, "region": node.region,
                          "claim": ev.claim, "evidence_id": eid})
        by_cr.setdefault(node.concept, {})[node.region] = items
        if items:
            cells[f"{node.concept}||{node.region}"] = {
                "text": items[0]["claim"][:90], "evidence_id": items[0]["evidence_id"]}
    return facts, by_cr, cells


def _strip_num(line: str) -> str:
    """Strip a leading list number like '1. ' / '2) ' from a question line."""
    return re.sub(r"^\s*\d+[.)]\s*", "", line.strip())


def _ordered_unique(values) -> list[str]:
    out: list[str] = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def _print_dag(nodes: list[DAGNode], concepts, regions) -> None:
    print(f"Decomposition grid: {len(concepts)} concept(s) x {len(regions)} region(s) "
          f"= {len(nodes)} leaf node(s)\n")
    header = "concept \\ region".ljust(28) + " | " + " | ".join(r.ljust(10) for r in regions)
    print(header)
    print("-" * len(header))
    present = {(n.concept, n.region) for n in nodes}
    for c in concepts:
        print(c[:27].ljust(28) + " | " + " | ".join(
            ("[x]" if (c, r) in present else "[ ]").ljust(10) for r in regions))


def _print_matrix(comparison: dict) -> None:
    print("\nFINAL COMPARISON MATRIX:")
    print(reporter._comparison_table(comparison))
    if comparison.get("key_contrast"):
        print(f"\nKey contrast: {comparison['key_contrast']}")


if __name__ == "__main__":
    args = sys.argv[1:]
    # Simple usage:
    #   python main.py "your question"     -> observability.json/.md + output.md/.json
    #   python main.py --suite [file]      -> batch: "observability log/" + "output/"
    if args and args[0] == "--suite":
        qfile = args[1] if len(args) > 1 else "questions.txt"
        qs = [_strip_num(ln) for ln in Path(qfile).read_text(encoding="utf-8").splitlines()
              if ln.strip() and not ln.strip().startswith("#")]
        asyncio.run(run_suite(qs))
    elif args and args[0] == "--judge":
        # Score the existing observation/ + output/ folders with LLM-as-a-judge.
        from eval.judge import judge_suite, _print_table
        only = [int(a) for a in args[1:] if a.isdigit()]
        report = asyncio.run(judge_suite(only=only or None))
        save = config.ROOT / "eval" / "scores.json"
        save.parent.mkdir(parents=True, exist_ok=True)
        save.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str),
                        encoding="utf-8")
        _print_table(report)
        print(f"\nFull verdict written to {save}")
    else:
        asyncio.run(run_single(" ".join(args).strip() or DEFAULT_QUERY))

"""LLM-as-a-judge evaluation for the multi-agent research system.

Scores ONE run — its observability trace + final report — against a fixed rubric,
combining deterministic metrics (timing, tokens, decomposition size, retrieval
redundancy, citation grounding) with an Opus quality judgment into a single
0-100 score plus a per-rubric breakdown.

Usage:
    python -m eval.judge                       # judge every observation/output pair
    python -m eval.judge --obs observation --out output --save eval/scores.json
    python -m eval.judge --only 1 3 5          # judge a subset of question numbers

Programmatic:
    from eval.judge import ResearchJudge, judge_suite
    verdict = ResearchJudge(observation_dict, output_markdown).evaluate_sync()
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
from pathlib import Path

# Allow `python eval/judge.py` as well as `python -m eval.judge`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402

# --------------------------------------------------------------------------- #
# Judge prompt
# --------------------------------------------------------------------------- #
JUDGE_SYSTEM = """You are a rigorous evaluator of a multi-agent research system. You score ONE run
of the system against a fixed rubric. You are given:
  - the original QUESTION
  - the FINAL REPORT the system produced
  - an EVIDENCE DIGEST: the real sources the system actually fetched and the claims
    it extracted from them (this is the ground truth the report must be built from)
  - DETERMINISTIC METRICS already computed from the execution trace (decomposition
    size, timing, tokens, retrieval-redundancy, citation stats)

Grade strictly and use the deterministic metrics as hard evidence — do not contradict them.

Score each dimension from 1 to 5 (integers):
  5 = excellent, 4 = good, 3 = acceptable, 2 = weak, 1 = unacceptable.

DIMENSIONS:
1. decomposition_quality — Did it break the question into the RIGHT number of sub-problems?
   A simple/narrow factual question should be ~1 node (over-splitting is a defect).
   A "compare X vs Y across A,B,C" question SHOULD fan out into concept x region nodes.
   Penalize both over-decomposition and under-decomposition. Use node_count + question type.
2. retrieval_efficiency — Given the redundancy metrics, did it avoid asking many queries
   that returned the same links/answers? High duplicate-fetch ratio or many queries for
   little unique evidence = low score.
3. summarization_quality — Is information from multiple sources/nodes correctly COMBINED:
   coherent, de-duplicated, contradictions surfaced rather than averaged away?
4. answer_quality — Does the report actually answer THIS question, completely and on-topic?
   Reward direct answers; penalize padding, irrelevant stakeholder views, missing dimensions.
5. groundedness — The inverse of hallucination. Every factual claim in the report must be
   supported by the EVIDENCE DIGEST. List each UNSUPPORTED claim you find. If the report
   honestly states "no evidence found" instead of fabricating, that is GOOD groundedness
   (score 5) — graceful degradation is correct behavior, not a defect.
6. format_appropriateness — comparison questions must contain a real comparison table;
   ambiguous questions must state scope/assumptions; narrow questions stay tight.

Also output:
  - hallucinated_claims: array of verbatim claims from the report not supported by evidence
  - unsupported_claim_count and total_factual_claim_count (your best estimate)
  - one_line rationale for each dimension

Return ONLY valid JSON in exactly this shape:
{
  "scores": {
    "decomposition_quality": int, "retrieval_efficiency": int,
    "summarization_quality": int, "answer_quality": int,
    "groundedness": int, "format_appropriateness": int
  },
  "rationales": {
    "decomposition_quality": "string", "retrieval_efficiency": "string",
    "summarization_quality": "string", "answer_quality": "string",
    "groundedness": "string", "format_appropriateness": "string"
  },
  "hallucinated_claims": ["string", ...],
  "unsupported_claim_count": int,
  "total_factual_claim_count": int
}"""

JUDGE_USER = """QUESTION:
{question}

QUESTION_TYPE_HINT: {qtype}

DETERMINISTIC METRICS (already computed from the execution trace — treat as ground truth):
{metrics_block}

EVIDENCE DIGEST (the only sources the report is allowed to rely on):
{evidence_block}

FINAL REPORT:
{report_md}

Grade now. Return ONLY the JSON object."""

# dimensions the LLM scores (1-5)
LLM_DIMENSIONS = (
    "decomposition_quality", "retrieval_efficiency", "summarization_quality",
    "answer_quality", "groundedness", "format_appropriateness",
)


# --------------------------------------------------------------------------- #
# Judge
# --------------------------------------------------------------------------- #
class ResearchJudge:
    """Evaluate one run's (observation_json, output_md) into a combined score."""

    # weights sum to 1.0 across all scored dimensions
    WEIGHTS = {
        "answer_quality":         0.22,
        "groundedness":           0.22,   # anti-hallucination
        "summarization_quality":  0.15,
        "decomposition_quality":  0.13,
        "retrieval_efficiency":   0.10,
        "format_appropriateness": 0.08,
        "efficiency_time_cost":   0.10,   # deterministic (time + tokens)
    }
    # thresholds for the deterministic time/cost score (tune to your SLA)
    TARGET_WALL_S = 120.0      # at/under this -> full marks
    MAX_WALL_S = 600.0         # at/over this  -> zero
    TARGET_TOKENS = 80_000
    MAX_TOKENS = 400_000

    _URL_RANK_RE = re.compile(r"\(rank \d+,\s*(https?://[^)]+)\)")
    _URL_TITLE_RE = re.compile(r"\(rank \d+,\s*(https?://[^)]+)\)\nTITLE:\s*(.*)")
    _REF_RE = re.compile(r"^\[\d+\]\s.*?(https?://\S+)\s*$", re.M)

    def __init__(self, observation: dict, output_md: str):
        self.obs = observation
        self.output_md = output_md or ""
        self.metrics = self._deterministic_metrics()

    # ---------- deterministic layer (no LLM) ----------
    def _deterministic_metrics(self) -> dict:
        obs = self.obs
        totals = obs.get("totals", {})
        calls = obs.get("calls", [])
        nodes = obs.get("dag_nodes", [])
        scope = obs.get("scope") or {}

        # per-node fetched URLs come from the batch_extract call inputs
        node_urls: dict[str, set[str]] = {}
        for c in calls:
            if c.get("purpose") == "batch_extract":
                txt = (c.get("input", {}) or {}).get("user", "")
                node_urls.setdefault(c.get("node_id") or "?", set()).update(
                    self._URL_RANK_RE.findall(txt))

        all_pairs = sum(len(s) for s in node_urls.values())
        fetched = {u for s in node_urls.values() for u in s}
        unique_urls = len(fetched)
        dup_ratio = 0.0 if all_pairs == 0 else 1 - unique_urls / all_pairs

        # pruner audit: how many candidate queries were kept vs collapsed
        kept = dropped = 0
        for c in calls:
            if c.get("purpose") == "query_pruning":
                out = (c.get("output") or "").lower()
                kept += out.count("keep")
                dropped += out.count("drop")

        # groundedness check: every reference URL should have been fetched this run
        ref_urls = set(self._REF_RE.findall(self.output_md))
        ungrounded_refs = sorted(u for u in ref_urls if u not in fetched) if fetched else []

        # citation density on the report body
        factual = [s for s in re.split(r"(?<=[.!?])\s+", self.output_md)
                   if len(re.findall(r"[A-Za-z]+", s)) >= 5]
        cited = [s for s in factual if re.search(r"\[\d+\]", s)]
        cite_density = (len(cited) / len(factual)) if factual else 0.0

        return {
            "wall_clock_s": totals.get("wall_clock_s", 0.0),
            "summed_latency_ms": totals.get("summed_latency_ms", 0.0),
            "total_tokens": totals.get("total_tokens", 0),
            "input_tokens": totals.get("input_tokens", 0),
            "output_tokens": totals.get("output_tokens", 0),
            "agent_calls": totals.get("agent_calls", 0),
            "node_count": len(nodes),
            "regions": scope.get("regions", []),
            "concepts": scope.get("concepts", []),
            "ambiguous": scope.get("ambiguous"),
            "output_format": scope.get("output_format"),
            "reference_count": obs.get("report_reference_count", 0),
            "unique_fetched_urls": unique_urls,
            "fetched_url_node_pairs": all_pairs,
            "duplicate_fetch_ratio": round(dup_ratio, 3),
            "pruner_kept_markers": kept,
            "pruner_dropped_markers": dropped,
            "ungrounded_reference_urls": ungrounded_refs,
            "citation_density": round(cite_density, 3),
            "run_error": obs.get("error"),
            "has_comparison_table": ("| " in self.output_md and "---" in self.output_md),
        }

    def _efficiency_score(self) -> float:
        """0-1 from time + cost, linear between target and max."""
        def lin(x, target, hi):
            if x <= target:
                return 1.0
            if x >= hi:
                return 0.0
            return 1 - (x - target) / (hi - target)
        t = lin(self.metrics["wall_clock_s"], self.TARGET_WALL_S, self.MAX_WALL_S)
        c = lin(self.metrics["total_tokens"], self.TARGET_TOKENS, self.MAX_TOKENS)
        return (t + c) / 2

    def _qtype(self) -> str:
        q = (self.obs.get("question") or "").lower()
        if self.metrics["ambiguous"]:
            return "ambiguous (expect scope/assumptions, ~1 node, graceful degradation)"
        if "compare" in q or len(self.metrics["regions"]) >= 2:
            return "comparison (expect concept x region decomposition + comparison table)"
        return "narrow factual (expect ~1 node, do NOT over-decompose)"

    def _evidence_block(self, limit: int = 40) -> str:
        lines: list[str] = []
        seen: set[str] = set()
        for c in self.obs.get("calls", []):
            if c.get("purpose") != "batch_extract":
                continue
            user = (c.get("input", {}) or {}).get("user", "")
            for m in self._URL_TITLE_RE.finditer(user):
                url, title = m.group(1), m.group(2).strip()
                if url in seen:
                    continue
                seen.add(url)
                lines.append(f"- {title or '(no title)'} — {url}")
                if len(lines) >= limit:
                    break
            if len(lines) >= limit:
                break
        return "\n".join(lines) or "(no sources were fetched this run)"

    # ---------- LLM layer ----------
    async def _judge_llm(self) -> dict:
        user = JUDGE_USER.format(
            question=self.obs.get("question", ""),
            qtype=self._qtype(),
            metrics_block=json.dumps(self.metrics, indent=2, default=str),
            evidence_block=self._evidence_block(),
            report_md=self.output_md[:12000],
        )
        raw = await config.call_claude(
            role="judge", system=JUDGE_SYSTEM, user=user,
            purpose="llm_judge", max_tokens=2000,
            force_live=True,  # an evaluation must reflect the real model, never a mock
            tags={"agent": "Judge"},
        )
        return config.extract_json(raw)

    # ---------- combine ----------
    async def evaluate(self) -> dict:
        try:
            verdict = await self._judge_llm()
        except Exception as exc:  # no creds / API error -> deterministic-only verdict
            verdict = {"scores": {}, "rationales": {},
                       "hallucinated_claims": [], "_judge_error": f"{type(exc).__name__}: {exc}"}

        raw_scores = verdict.get("scores", {})
        norm = {k: (float(raw_scores[k]) / 5.0) for k in LLM_DIMENSIONS if k in raw_scores}
        norm["efficiency_time_cost"] = self._efficiency_score()

        overall = (sum(self.WEIGHTS[k] * norm[k] for k in norm)
                   / sum(self.WEIGHTS[k] for k in norm)) if norm else 0.0

        tcc = verdict.get("total_factual_claim_count") or 0
        ucc = verdict.get("unsupported_claim_count") or 0
        hallu = (ucc / tcc) if tcc else (1.0 if verdict.get("hallucinated_claims") else 0.0)

        return {
            "question_number": self.obs.get("question_number"),
            "question": self.obs.get("question"),
            "overall_score_0_100": round(overall * 100, 1),
            "rubric_scores_1_5": {**raw_scores,
                                  "efficiency_time_cost_0_5": round(norm["efficiency_time_cost"] * 5, 2)},
            "hallucination_rate": round(hallu, 3),
            "hallucinated_claims": verdict.get("hallucinated_claims", []),
            "deterministic_metrics": self.metrics,
            "rationales": verdict.get("rationales", {}),
            "judge_error": verdict.get("_judge_error"),
        }

    def evaluate_sync(self) -> dict:
        return asyncio.run(self.evaluate())


# --------------------------------------------------------------------------- #
# Suite runner
# --------------------------------------------------------------------------- #
def _qnum(path: Path) -> int:
    nums = re.findall(r"\d+", path.stem)
    return int(nums[0]) if nums else 0


async def judge_suite(obs_dir: str = "observation", out_dir: str = "output",
                      only: list[int] | None = None) -> dict:
    obs_path = config.ROOT / obs_dir
    out_path = config.ROOT / out_dir
    files = sorted(obs_path.glob("observation_*.json"), key=_qnum)

    results: list[dict] = []
    for f in files:
        i = _qnum(f)
        if only and i not in only:
            continue
        out_md_file = out_path / f"{i}.md"
        if not out_md_file.exists():
            print(f"[judge] skip Q{i}: missing {out_md_file}")
            continue
        obs = json.loads(f.read_text(encoding="utf-8"))
        out_md = out_md_file.read_text(encoding="utf-8")
        print(f"[judge] scoring Q{i}: {obs.get('question', '')[:70]}")
        verdict = await ResearchJudge(obs, out_md).evaluate()
        results.append(verdict)
        print(f"        -> {verdict['overall_score_0_100']}/100 "
              f"(hallucination_rate={verdict['hallucination_rate']})")

    avg = round(statistics.mean(r["overall_score_0_100"] for r in results), 1) if results else 0.0
    return {"suite_average_0_100": avg, "questions_scored": len(results), "per_question": results}


_RUBRIC_ORDER = [
    ("answer_quality", "Answer quality (vs question)"),
    ("groundedness", "Groundedness (anti-hallucination)"),
    ("summarization_quality", "Summarization quality"),
    ("decomposition_quality", "Decomposition quality"),
    ("retrieval_efficiency", "Retrieval efficiency"),
    ("format_appropriateness", "Format appropriateness"),
]


def verdict_to_md(verdict: dict) -> str:
    """Human-readable description of one question's evaluation."""
    s = verdict.get("rubric_scores_1_5", {})
    m = verdict.get("deterministic_metrics", {})
    rat = verdict.get("rationales", {})
    qn = verdict.get("question_number")
    L = [
        f"# Evaluation — Q{qn}" if qn else "# Evaluation",
        "",
        f"**Question:** {verdict.get('question', '')}",
        "",
        f"## Overall score: {verdict.get('overall_score_0_100')} / 100",
        "",
        "_Weighted blend of the LLM-judged rubric scores and a deterministic "
        "time/cost efficiency score. The judge sees the deterministic metrics as "
        "ground truth, so the two layers stay consistent._",
        "",
        "## Rubric scores (1–5)",
        "",
        "| Dimension | Score | Why |",
        "|---|---|---|",
    ]
    for key, label in _RUBRIC_ORDER:
        L.append(f"| {label} | {s.get(key, '—')} | {rat.get(key, '')} |")
    L.append(f"| Efficiency (time + cost) | {s.get('efficiency_time_cost_0_5', '—')} | "
             f"wall-clock {m.get('wall_clock_s', 0):.0f}s, {m.get('total_tokens', 0):,} tokens |")

    L += [
        "",
        "## Hallucination check",
        "",
        f"- **Hallucination rate:** {verdict.get('hallucination_rate')}",
        f"- **Ungrounded reference URLs:** "
        f"{len(m.get('ungrounded_reference_urls', []))} "
        f"(references not actually fetched this run)",
    ]
    claims = verdict.get("hallucinated_claims", [])
    if claims:
        L += ["", "Unsupported claims flagged by the judge:"]
        L += [f"- {c}" for c in claims]
    else:
        L += ["", "_No unsupported claims were flagged._"]

    L += [
        "",
        "## Deterministic metrics (from the trace)",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Wall-clock time | {m.get('wall_clock_s', 0):.1f} s |",
        f"| Total tokens | {m.get('total_tokens', 0):,} "
        f"({m.get('input_tokens', 0):,} in + {m.get('output_tokens', 0):,} out) |",
        f"| Agent calls | {m.get('agent_calls', 0)} |",
        f"| DAG nodes (decomposition) | {m.get('node_count', 0)} |",
        f"| Regions / Concepts | {m.get('regions')} / {len(m.get('concepts', []))} |",
        f"| Ambiguous question | {m.get('ambiguous')} |",
        f"| Output format | {m.get('output_format')} |",
        f"| References | {m.get('reference_count', 0)} |",
        f"| Unique fetched URLs | {m.get('unique_fetched_urls', 0)} |",
        f"| Duplicate-fetch ratio | {m.get('duplicate_fetch_ratio', 0)} |",
        f"| Citation density | {m.get('citation_density', 0)} |",
        f"| Comparison table present | {m.get('has_comparison_table')} |",
        f"| Run error | {m.get('run_error')} |",
    ]
    if verdict.get("judge_error"):
        L += ["", f"> Note: LLM judge call failed ({verdict['judge_error']}); "
                  "scores reflect the deterministic layer only."]
    return "\n".join(L) + "\n"


def _print_table(report: dict) -> None:
    print("\n" + "=" * 92)
    print(f"SUITE AVERAGE: {report['suite_average_0_100']}/100  "
          f"({report['questions_scored']} questions)")
    print("=" * 92)
    hdr = f"{'Q':>2} | {'overall':>7} | {'ans':>3} {'grnd':>4} {'summ':>4} {'dcmp':>4} {'rtrv':>4} {'fmt':>3} {'eff':>4} | hallu | question"
    print(hdr)
    print("-" * len(hdr))
    for r in report["per_question"]:
        s = r["rubric_scores_1_5"]
        print(f"{r['question_number']:>2} | {r['overall_score_0_100']:>7} | "
              f"{s.get('answer_quality', '-'):>3} {s.get('groundedness', '-'):>4} "
              f"{s.get('summarization_quality', '-'):>4} {s.get('decomposition_quality', '-'):>4} "
              f"{s.get('retrieval_efficiency', '-'):>4} {s.get('format_appropriateness', '-'):>3} "
              f"{s.get('efficiency_time_cost_0_5', '-'):>4} | "
              f"{r['hallucination_rate']:>5} | {(r['question'] or '')[:42]}")


def main() -> None:
    ap = argparse.ArgumentParser(description="LLM-as-a-judge over research runs.")
    ap.add_argument("--obs", default="observation", help="observability folder")
    ap.add_argument("--out", default="output", help="output (report) folder")
    ap.add_argument("--only", nargs="*", type=int, help="only these question numbers")
    ap.add_argument("--save", default="eval/scores.json", help="where to write the JSON verdict")
    args = ap.parse_args()

    report = asyncio.run(judge_suite(args.obs, args.out, args.only))
    save_path = config.ROOT / args.save
    save_path.parent.mkdir(parents=True, exist_ok=True)
    save_path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str),
                         encoding="utf-8")
    _print_table(report)
    print(f"\nFull verdict written to {save_path}")


if __name__ == "__main__":
    main()

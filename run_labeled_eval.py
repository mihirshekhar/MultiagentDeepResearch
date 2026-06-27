"""Run a labeled set of questions and, for each, produce a self-contained folder:

    <LABEL>/
      observation.json   - full per-agent trace (role, input, output, latency, tokens)
      observation.md     - human-readable trace
      output.md          - the final report (with the question + decomposition)
      eval.json          - LLM-as-a-judge verdict (rubric scores + combined score)
      eval.md            - human-readable description of the evaluation

Usage:  python run_labeled_eval.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import config
import main
from eval.judge import ResearchJudge, verdict_to_md

# (folder label, question)
QUESTIONS: list[tuple[str, str]] = [
    ("Q1", "Compare the environmental impact and regulatory landscape of lithium-ion vs. "
           "solid-state batteries for EVs across the US, EU, and China."),
    ("Q2", "What is the EU's current battery recycling regulation and when does it take effect?"),
    ("Q3", "Are solid-state batteries actually better?"),
]


async def run_one(label: str, idx: int, question: str) -> dict:
    folder = config.ROOT / label
    folder.mkdir(parents=True, exist_ok=True)
    print(f"\n\n########## {label}: {question[:80]} ##########\n")

    art = await main.run_query(question, write_files=False)

    obs = main._observability_json(idx, question, art)
    (folder / "observation.json").write_text(
        json.dumps(obs, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    (folder / "observation.md").write_text(
        main._observability_md(art, f"{label}: {question}"), encoding="utf-8")

    output_text = main._output_text(idx, question, art)
    (folder / "output.md").write_text(output_text, encoding="utf-8")

    # Evaluate the run. Judge reads the report body for reference grounding.
    report_md = art.get("report_md") or output_text
    verdict = await ResearchJudge(obs, report_md).evaluate()
    verdict.setdefault("question_number", idx)
    (folder / "eval.json").write_text(
        json.dumps(verdict, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    (folder / "eval.md").write_text(verdict_to_md(verdict), encoding="utf-8")

    print(f"[{label}] wrote {folder}/ (obs+output+eval)  "
          f"score={verdict.get('overall_score_0_100')}/100  "
          f"nodes={obs['totals']['agent_calls']} calls, refs={obs['report_reference_count']}, "
          f"hallu={verdict.get('hallucination_rate')}")
    return verdict


async def main_run() -> None:
    # Optional: restrict to specific labels, e.g. `python run_labeled_eval.py Q2 Q3`.
    only = {a for a in sys.argv[1:]}
    summary = []
    for idx, (label, q) in enumerate(QUESTIONS, 1):
        if only and label not in only:
            continue
        try:
            v = await run_one(label, idx, q)
            summary.append((label, q, v.get("overall_score_0_100"), v.get("hallucination_rate")))
        except Exception as exc:
            import traceback
            traceback.print_exc()
            print(f"[{label}] FAILED: {type(exc).__name__}: {exc}")
            summary.append((label, q, "ERROR", "-"))

    print("\n" + "=" * 90)
    print("DONE — labeled evaluation suite")
    print("=" * 90)
    for label, q, score, hallu in summary:
        print(f"  {label}: {score}/100  hallu={hallu}  | {q[:60]}")


if __name__ == "__main__":
    asyncio.run(main_run())

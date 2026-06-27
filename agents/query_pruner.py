"""Query Pruner — collapses an over-generated candidate query list down to the
minimal subset that targets *different source populations* (Opus call).

Two queries that would surface the same regulator page from different angles get
collapsed to one; queries hitting genuinely different source populations (a
government domain vs. recent industry analysis) are kept. Every dropped query is
returned with a one-line reason — the audit trail for "why did we run 3 of 11".
"""
from __future__ import annotations

import json

import config
from core.message_bus import MessageBus
from core.models import DAGNode, Message
from prompts.research_prompt import QUERY_PRUNE_SYSTEM, QUERY_PRUNE_USER

NAME = "QueryPruner"


async def prune(node: DAGNode, candidates: list[str], bus: MessageBus, subject: str) -> list[str]:
    if len(candidates) <= 1:
        return candidates

    raw = await config.call_claude(
        role="query_pruner", system=QUERY_PRUNE_SYSTEM,
        user=QUERY_PRUNE_USER.format(
            subject=subject, concept=node.concept, region=node.region,
            candidates=json.dumps(candidates, indent=2)),
        purpose="query_pruning",
        offline_ctx={"candidates": candidates},
        tags={"agent": NAME, "node_id": node.node_id, "label": node.label()},
    )
    data = config.extract_json(raw)
    kept = [q for q in data.get("kept", []) if isinstance(q, str)]
    dropped = data.get("dropped", [])
    if not kept:  # defensive: never prune everything away
        kept = candidates[:3]

    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id=node.node_id, type="SEARCH_PLAN",
        sender=NAME, receiver=f"GoogleSearchAgent({node.label()})",
        payload={"node_id": node.node_id, "candidates": len(candidates),
                 "kept_queries": kept,
                 "dropped": [{"query": d.get("query"), "reason": d.get("reason")}
                             for d in dropped if isinstance(d, dict)]}))
    return kept

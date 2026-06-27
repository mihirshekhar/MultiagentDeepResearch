"""Planner agent: build the concept x region DAG."""
from __future__ import annotations

import config
from core.message_bus import MessageBus
from core.models import DAGNode
from prompts.planner_prompt import PLANNER_SYSTEM, PLANNER_USER

NAME = "Planner"


async def plan(scope: dict, bus: MessageBus) -> list[DAGNode]:
    # Regions ONLY if the query named them; otherwise a single "Global" bucket so a
    # simple question does not explode into a region grid it never asked for.
    regions = scope.get("regions") or ["Global"]
    concepts = scope.get("concepts") or [scope.get("topic") or "Overview"]

    raw = await config.call_claude(
        role="planner",
        system=PLANNER_SYSTEM,
        user=PLANNER_USER.format(regions=", ".join(regions), concepts=", ".join(concepts)),
        purpose="planner",
        offline_ctx={"regions": regions, "concepts": concepts},
        tags={"agent": NAME},
    )
    data = config.extract_json(raw)
    nodes: list[DAGNode] = []
    seen: set[str] = set()
    for n in data.get("nodes", []):
        try:
            node = DAGNode(
                node_id=n["node_id"], concept=n["concept"], region=n["region"],
                depends_on=n.get("depends_on", []),
            )
        except (KeyError, TypeError):
            continue
        if node.node_id in seen:
            continue
        seen.add(node.node_id)
        nodes.append(node)

    if not nodes:  # defensive fallback: synthesize the full grid ourselves
        for c in concepts:
            for r in regions:
                nid = f"{_slug(c)}__{_slug(r)}"
                nodes.append(DAGNode(node_id=nid, concept=c, region=r))
    return nodes


def _slug(s: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "-" for ch in s).strip("-")

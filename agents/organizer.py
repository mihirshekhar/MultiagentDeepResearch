"""Organizer agent: turn gated, validated claims into structured OrganizedKnowledge.

Only claims that passed the confidence gate reach this agent. Every structured
item must trace back to a real evidence_id; empty categories are expected.
"""
from __future__ import annotations

import json

import config
from core.message_bus import MessageBus
from core.models import DAGNode, Evidence, Message, OrganizedKnowledge
from prompts.research_prompt import ORGANIZER_SYSTEM, ORGANIZER_USER

NAME = "Organizer"


async def organize(node: DAGNode, kept: list[Evidence], bus: MessageBus,
                   subject: str) -> OrganizedKnowledge:
    claims_payload = [{"evidence_id": e.evidence_id, "claim": e.claim} for e in kept]
    valid_ids = {e.evidence_id for e in kept}

    raw = await config.call_claude(
        role="validation",  # organizing is a cheap, high-volume per-node step
        system=ORGANIZER_SYSTEM,
        user=ORGANIZER_USER.format(
            subject=subject, concept=node.concept, region=node.region,
            claims_json=json.dumps(claims_payload, indent=2)),
        purpose="organizer",
        offline_ctx={"node_id": node.node_id, "concept": node.concept,
                     "region": node.region, "validated": claims_payload},
        tags={"agent": NAME, "node_id": node.node_id, "label": node.label()},
    )
    data = config.extract_json(raw)
    harvested: list[str] = []
    ok = OrganizedKnowledge(
        node_id=node.node_id,
        definitions=_norm_list(data.get("definitions"), harvested),
        regulations=_norm_list(data.get("regulations"), harvested),
        timelines=_norm_list(data.get("timelines"), harvested),
        market_effects=_norm_list(data.get("market_effects"), harvested),
        risks=_norm_list(data.get("risks"), harvested),
        evidence_ids=_dedupe([eid for eid in (list(data.get("evidence_ids", [])) + harvested)
                              if eid in valid_ids]),
    )

    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id=node.node_id, type="ORGANIZED",
        sender=NAME, receiver="Synthesizer",
        payload=ok.model_dump(),
    ))
    return ok


# Real models sometimes return category items as objects ({"rule": ...,
# "evidence_id": ...}) instead of plain strings. Coerce to list[str] and harvest
# any embedded evidence_ids so the contract holds without dropping data.
_TEXT_KEYS = ("rule", "definition", "timeline", "effect", "market_effect",
              "risk", "text", "claim", "value", "statement", "description", "item")


def _norm_list(raw, eid_sink: list[str]) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            eid = item.get("evidence_id") or item.get("evidence_ids")
            if isinstance(eid, str):
                eid_sink.append(eid)
            elif isinstance(eid, list):
                eid_sink.extend(e for e in eid if isinstance(e, str))
            picked = next((item[k] for k in _TEXT_KEYS if isinstance(item.get(k), str)), None)
            if picked is None:
                picked = "; ".join(str(v) for k, v in item.items()
                                   if k not in ("evidence_id", "evidence_ids") and isinstance(v, str))
            if picked:
                out.append(picked)
    return out


def _dedupe(seq: list[str]) -> list[str]:
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out

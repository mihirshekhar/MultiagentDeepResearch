"""Validation agent: assign confidence + status to every claim.

This agent powers the unsupported-claim gate. It writes confidence back onto the
Evidence objects in the store and returns the per-claim results so the pod can
exclude anything below threshold or flagged as insufficient.
"""
from __future__ import annotations

import json

import config
from core.evidence_store import EvidenceStore
from core.message_bus import MessageBus
from core.models import DAGNode, Evidence, Message, ValidationResult
from prompts.research_prompt import VALIDATION_SYSTEM, VALIDATION_USER

NAME = "Validation"


async def validate(node: DAGNode, evidence: list[Evidence], store: EvidenceStore,
                   bus: MessageBus, subject: str) -> list[ValidationResult]:
    claims_payload = [
        {"evidence_id": e.evidence_id, "claim": e.claim, "source_url": e.source_url,
         "base_confidence": e.confidence}
        for e in evidence
    ]
    raw = await config.call_claude(
        role="validation", system=VALIDATION_SYSTEM,
        user=VALIDATION_USER.format(
            subject=subject, concept=node.concept, region=node.region,
            claims_json=json.dumps(claims_payload, indent=2)),
        purpose="validation",
        offline_ctx={"subject": subject, "concept": node.concept, "region": node.region,
                     "claims": claims_payload},
        tags={"agent": NAME, "node_id": node.node_id, "label": node.label()},
    )
    results_raw = config.extract_json(raw).get("results", [])

    # Map results back to evidence by position (the model preserves order/ids).
    results: list[ValidationResult] = []
    by_claim = {e.claim: e for e in evidence}
    for i, r in enumerate(results_raw):
        try:
            vr = ValidationResult(
                claim=r["claim"], confidence=float(r["confidence"]),
                supporting_evidence_ids=r.get("supporting_evidence_ids", []),
                contradicting_evidence_ids=r.get("contradicting_evidence_ids", []),
                status=r.get("status", "confirmed"),
            )
        except (KeyError, TypeError, ValueError):
            continue
        # write confidence back onto the matching Evidence in the store
        ev = by_claim.get(vr.claim) or (evidence[i] if i < len(evidence) else None)
        if ev is not None:
            ev.confidence = vr.confidence
            store.add(ev)
        results.append(vr)

    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id=node.node_id, type="VALIDATION",
        sender=NAME, receiver=f"Organizer({node.label()})",
        payload={"node_id": node.node_id,
                 "results": [r.model_dump() for r in results]},
    ))
    return results

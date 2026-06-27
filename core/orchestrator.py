"""Orchestrator: topological, concurrent execution of the DAG.

Nodes whose dependencies are satisfied run together via asyncio.gather. Each pod
is a plain async function (retrieve -> validate -> gate -> organize), not a class
hierarchy. Submitted/running/completed events are pushed as CONTROL messages so
real wall-clock parallelism is visible in the logs.
"""
from __future__ import annotations

import asyncio
import time

import config
from agents import organizer, retriever, validator
from core.evidence_store import EvidenceStore
from core.message_bus import MessageBus
from core.models import DAGNode, Evidence, Message, OrganizedKnowledge, ValidationResult


async def execute(nodes: list[DAGNode], store: EvidenceStore, bus: MessageBus,
                  subject: str) -> dict[str, tuple[OrganizedKnowledge, list[Evidence]]]:
    by_id = {n.node_id: n for n in nodes}
    done: set[str] = set()
    results: dict[str, tuple[OrganizedKnowledge, list[Evidence]]] = {}
    pending = dict(by_id)

    wave = 0
    while pending:
        ready = [n for n in pending.values() if all(d in done for d in n.depends_on)]
        if not ready:  # unsatisfiable deps / cycle -> run the rest anyway
            ready = list(pending.values())
        wave += 1
        print(f"\n=== EXECUTION WAVE {wave}: {len(ready)} pod(s) running concurrently ===")

        coros = [_dispatch(n, store, bus, subject) for n in ready]
        for node, res in zip(ready, await asyncio.gather(*coros)):
            results[node.node_id] = res
            node.status = "done"
            done.add(node.node_id)
            pending.pop(node.node_id, None)
    return results


async def _dispatch(node: DAGNode, store: EvidenceStore, bus: MessageBus,
                    subject: str) -> tuple[OrganizedKnowledge, list[Evidence]]:
    node.status = "running"
    t0 = time.monotonic()
    # Planner -> Pod handoff
    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id=node.node_id, type="TASK",
        sender="Planner", receiver=f"Pod({node.label()})",
        payload={"node_id": node.node_id, "concept": node.concept, "region": node.region,
                 "instruction": f"Research {node.concept} in {node.region}."},
    ))
    bus.send(_control(bus, node, "started"))

    if config.OFFLINE:
        await config.offline_jitter()

    result = await _run_pod(node, store, bus, subject)

    bus.send(_control(bus, node, "completed", extra={"elapsed_s": round(time.monotonic() - t0, 3)}))
    return result


async def _run_pod(node: DAGNode, store: EvidenceStore, bus: MessageBus,
                   subject: str) -> tuple[OrganizedKnowledge, list[Evidence]]:
    evidence = await retriever.retrieve(node, bus, subject)
    store.add_many(evidence)

    results = await validator.validate(node, evidence, store, bus, subject)
    kept = _apply_gate(node, evidence, results, store)

    organized = await organizer.organize(node, kept, bus, subject)
    return organized, kept


def _apply_gate(node: DAGNode, evidence: list[Evidence],
                results: list[ValidationResult], store: EvidenceStore) -> list[Evidence]:
    """The unsupported-claim gate: drop low-confidence / insufficient claims into
    the quarantine instead of letting them flow downstream."""
    status_by_claim = {r.claim: r for r in results}
    kept: list[Evidence] = []
    for ev in evidence:
        vr = status_by_claim.get(ev.claim)
        status = vr.status if vr else "insufficient_evidence"
        confidence = ev.confidence
        if status == "insufficient_evidence" or confidence < config.CONFIDENCE_THRESHOLD:
            reason = (f"status={status}" if status == "insufficient_evidence"
                      else f"confidence {confidence:.2f} < {config.CONFIDENCE_THRESHOLD}")
            store.quarantine(evidence_id=ev.evidence_id, claim=ev.claim,
                             confidence=confidence, status=status, reason=reason)
        else:
            kept.append(ev)
    return kept


def _control(bus: MessageBus, node: DAGNode, event: str, extra: dict | None = None) -> Message:
    payload = {"event": event, "node_id": node.node_id, "status": node.status}
    if extra:
        payload.update(extra)
    return Message.make(
        conversation_id=bus.conversation_id, task_id=node.node_id, type="CONTROL",
        sender="Orchestrator", receiver="bus", payload=payload,
    )

"""Cross-Region Synthesizer: for one concept, reconcile findings across regions."""
from __future__ import annotations

import json

import config
from core.message_bus import MessageBus
from core.models import Message
from prompts.synthesis_prompt import SYNTHESIS_SYSTEM, SYNTHESIS_USER

NAME = "Synthesizer"


async def synthesize(concept: str, by_region: dict[str, list[dict]], bus: MessageBus,
                     subject: str) -> dict:
    """``by_region`` maps region -> [{"claim":..., "evidence_id":...}]."""
    raw = await config.call_claude(
        role="synthesizer", system=SYNTHESIS_SYSTEM,
        user=SYNTHESIS_USER.format(
            subject=subject, concept=concept, regions_json=json.dumps(by_region, indent=2)),
        purpose="synthesis",
        offline_ctx={"concept": concept, "by_region": by_region},
        tags={"agent": NAME, "concept": concept},
    )
    data = config.extract_json(raw)
    result = {
        "concept": concept,
        "regions": data.get("regions", list(by_region.keys())),
        "synthesis": data.get("synthesis", ""),
    }

    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id="global", type="SYNTHESIS",
        sender=NAME, receiver="ComparativeReasoner",
        payload={"concept": concept, **result},
    ))
    return result

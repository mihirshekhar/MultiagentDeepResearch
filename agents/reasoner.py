"""Comparative Reasoning agent: build the concept x region comparison matrix."""
from __future__ import annotations

import json

import config
from core.message_bus import MessageBus
from core.models import Message
from prompts.synthesis_prompt import COMPARISON_SYSTEM, COMPARISON_USER

NAME = "ComparativeReasoner"


async def compare(concepts: list[str], regions: list[str], syntheses: list[dict],
                  cells: dict[str, dict], bus: MessageBus, subject: str) -> dict:
    """``cells`` maps ``f"{concept}||{region}"`` -> {"text":..., "evidence_id":...}
    and seeds the offline matrix; online, the model rebuilds cells from syntheses."""
    raw = await config.call_claude(
        role="reasoner", system=COMPARISON_SYSTEM,
        user=COMPARISON_USER.format(
            subject=subject, concepts=", ".join(concepts), regions=", ".join(regions),
            syntheses_json=json.dumps(syntheses, indent=2)),
        purpose="comparison",
        offline_ctx={"concepts": concepts, "regions": regions, "cells": cells},
        tags={"agent": NAME},
    )
    data = config.extract_json(raw)
    result = {
        "concepts": data.get("concepts", concepts),
        "regions": data.get("regions", regions),
        "matrix": data.get("matrix", []),
        "key_contrast": data.get("key_contrast", ""),
    }

    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id="global", type="COMPARISON",
        sender=NAME, receiver="ReportGenerator",
        payload=result,
    ))
    return result

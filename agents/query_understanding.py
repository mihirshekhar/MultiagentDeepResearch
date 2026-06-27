"""Query Understanding agent: clarify scope, extract regions + concepts."""
from __future__ import annotations

import config
from core.message_bus import MessageBus
from core.models import Message
from prompts.planner_prompt import QUERY_UNDERSTANDING_SYSTEM, QUERY_UNDERSTANDING_USER

NAME = "QueryUnderstanding"


async def understand(query: str, bus: MessageBus) -> dict:
    raw = await config.call_claude(
        role="query_understanding",
        system=QUERY_UNDERSTANDING_SYSTEM,
        user=QUERY_UNDERSTANDING_USER.format(query=query),
        purpose="query_understanding",
        offline_ctx={"query": query},
        tags={"agent": NAME},
    )
    scope = config.extract_json(raw)
    scope.setdefault("regions", [])
    scope.setdefault("concepts", [])
    scope.setdefault("audiences", [])
    scope.setdefault("output_format", "narrative")
    scope.setdefault("ambiguous", False)
    scope.setdefault("assumptions", [])
    scope.setdefault("topic", query)

    bus.send(Message.make(
        conversation_id=bus.conversation_id, task_id="global", type="CONTROL",
        sender=NAME, receiver="Planner",
        payload={"event": "scope_extracted", "topic": scope.get("topic"),
                 "regions": scope["regions"], "concepts": scope["concepts"],
                 "audiences": scope["audiences"],
                 "output_format": scope["output_format"],
                 "ambiguous": scope["ambiguous"],
                 "assumptions": scope["assumptions"],
                 "scope_note": scope.get("scope_note", "")},
    ))
    return scope

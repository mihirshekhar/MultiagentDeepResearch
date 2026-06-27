"""All data contracts for the system, enforced with pydantic.

The exact fields prescribed by the spec are implemented verbatim; only helper
methods (constructors, id generators) are added on top.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field


def _uuid() -> str:
    return uuid.uuid4().hex


def now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# DAG / planning
# --------------------------------------------------------------------------- #
class DAGNode(BaseModel):
    node_id: str
    concept: str
    region: str
    depends_on: list[str] = []
    status: Literal["pending", "running", "done", "failed"] = "pending"

    def label(self) -> str:
        """Short human label used in message receiver fields, e.g. EU_Recycling."""
        return f"{self.region}_{self.concept}".replace(" ", "")


class SearchPlan(BaseModel):
    node_id: str
    queries: list[str]
    source_bias: list[Literal["government", "academic", "industry", "news"]]


# --------------------------------------------------------------------------- #
# Evidence / validation
# --------------------------------------------------------------------------- #
class Evidence(BaseModel):
    evidence_id: str
    node_id: str
    region: str
    concept: str
    claim: str
    source_url: str
    source_title: str
    confidence: float = 0.0  # set by the Validation Agent
    retrieved_at: datetime = Field(default_factory=now)

    @classmethod
    def new(cls, *, node_id: str, region: str, concept: str, claim: str,
            source_url: str, source_title: str) -> "Evidence":
        return cls(
            evidence_id="E-" + _uuid()[:6],
            node_id=node_id, region=region, concept=concept,
            claim=claim, source_url=source_url, source_title=source_title,
        )


class ValidationResult(BaseModel):
    claim: str
    confidence: float
    supporting_evidence_ids: list[str]
    contradicting_evidence_ids: list[str] = []
    status: Literal["confirmed", "contested", "insufficient_evidence"]


class OrganizedKnowledge(BaseModel):
    node_id: str
    definitions: list[str] = []
    regulations: list[str] = []
    timelines: list[str] = []
    market_effects: list[str] = []
    risks: list[str] = []
    evidence_ids: list[str] = []  # every item above must trace to one of these

    def is_empty(self) -> bool:
        return not any([self.definitions, self.regulations, self.timelines,
                        self.market_effects, self.risks])


# --------------------------------------------------------------------------- #
# The one universal envelope. Every agent-to-agent handoff is one of these.
# --------------------------------------------------------------------------- #
MessageType = Literal[
    "TASK", "SEARCH_PLAN", "EVIDENCE", "VALIDATION", "ORGANIZED",
    "SYNTHESIS", "COMPARISON", "REPORT", "CONTROL",
]


class Message(BaseModel):
    message_id: str = Field(default_factory=_uuid)
    conversation_id: str
    task_id: str               # DAG node id, or "global" for cross-cutting messages
    type: MessageType
    sender: str
    receiver: str
    in_reply_to: str | None = None
    timestamp: datetime = Field(default_factory=now)
    payload: dict = {}

    @classmethod
    def make(cls, *, conversation_id: str, task_id: str, type: MessageType,
             sender: str, receiver: str, payload: dict | None = None,
             in_reply_to: str | None = None) -> "Message":
        return cls(
            conversation_id=conversation_id, task_id=task_id, type=type,
            sender=sender, receiver=receiver, payload=payload or {},
            in_reply_to=in_reply_to,
        )

    def short_id(self) -> str:
        return self.message_id[:4]

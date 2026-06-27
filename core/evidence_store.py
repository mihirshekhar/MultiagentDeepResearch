"""Central store for Evidence objects plus the low-confidence quarantine.

The store is the single source of truth for citation resolution: the report
linter asks it whether an ``[E-xxxx]`` marker resolves to a real evidence_id.
"""
from __future__ import annotations

import json
from threading import Lock

from config import LOW_CONFIDENCE_FILE
from core.models import Evidence


class EvidenceStore:
    def __init__(self):
        self._by_id: dict[str, Evidence] = {}
        self._low_confidence: list[dict] = []
        self._lock = Lock()

    def add(self, ev: Evidence) -> None:
        with self._lock:
            self._by_id[ev.evidence_id] = ev

    def add_many(self, evs: list[Evidence]) -> None:
        for ev in evs:
            self.add(ev)

    def get(self, evidence_id: str) -> Evidence | None:
        return self._by_id.get(evidence_id)

    def exists(self, evidence_id: str) -> bool:
        return evidence_id in self._by_id

    def for_node(self, node_id: str) -> list[Evidence]:
        return [e for e in self._by_id.values() if e.node_id == node_id]

    def all(self) -> list[Evidence]:
        return list(self._by_id.values())

    # ----------------------------------------------------------------- #
    # Low-confidence quarantine: visible, but never reaches the report.
    # ----------------------------------------------------------------- #
    def quarantine(self, *, evidence_id: str, claim: str, confidence: float,
                   status: str, reason: str) -> None:
        with self._lock:
            self._low_confidence.append({
                "evidence_id": evidence_id, "claim": claim,
                "confidence": confidence, "status": status, "reason": reason,
            })

    def flush_low_confidence(self) -> int:
        LOW_CONFIDENCE_FILE.write_text(
            json.dumps(self._low_confidence, indent=2, default=str),
            encoding="utf-8",
        )
        return len(self._low_confidence)

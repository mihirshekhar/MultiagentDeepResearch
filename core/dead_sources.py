"""Persistent dead-source registry.

Keyed by URL, JSON-backed, and persisted across runs so the system never re-pays
to fetch a URL that already failed — whether it errored, yielded no usable claim,
or (the expensive case) turned out to be a wrong/hallucinated URL whose real page
title doesn't match what the search result advertised (`title_mismatch`).

A module-level singleton `REGISTRY` is shared by all concurrently-running pods.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from threading import Lock

from config import DEAD_SOURCES_FILE

# Reasons (kept explicit so the trace/audit is legible).
FETCH_ERROR = "fetch_error"          # network / HTTP error
EMPTY_CLAIM = "empty_claim"          # fetched fine but extraction found nothing usable
TITLE_MISMATCH = "title_mismatch"    # real page title != claimed title -> wrong/hallucinated URL


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DeadSources:
    def __init__(self, path=DEAD_SOURCES_FILE):
        self.path = path
        self._lock = Lock()
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8")) or {}
            except (json.JSONDecodeError, OSError):
                self._data = {}

    def _save(self) -> None:
        self.path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")

    def contains(self, url: str) -> bool:
        return url in self._data

    def reason(self, url: str) -> str | None:
        rec = self._data.get(url)
        return rec.get("reason") if rec else None

    def mark(self, url: str, reason: str) -> None:
        """Record a bad URL and persist immediately (survives across runs)."""
        if not url:
            return
        with self._lock:
            rec = self._data.get(url)
            if rec:
                rec["reason"] = reason
                rec["last_seen"] = _now()
                rec["hit_count"] = rec.get("hit_count", 1) + 1
            else:
                self._data[url] = {
                    "url": url, "reason": reason,
                    "first_seen": _now(), "last_seen": _now(), "hit_count": 1,
                }
            self._save()

    def count(self) -> int:
        return len(self._data)


# Shared singleton.
REGISTRY = DeadSources()

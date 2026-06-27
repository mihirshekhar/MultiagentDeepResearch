"""The shared MessageBus: the single backbone every handoff flows through.

Responsibilities, in order, on every send():
  1. append to in-memory history
  2. print the message immediately in the prescribed format
  3. append it as one JSON line to logs/run_<conversation_id>.jsonl
"""
from __future__ import annotations

import json

from config import LOGS_DIR
from core.models import Message

# ANSI colors per message type (purely cosmetic; safe to ignore in pipes).
_COLORS = {
    "TASK": "\033[94m", "SEARCH_PLAN": "\033[96m", "EVIDENCE": "\033[92m",
    "VALIDATION": "\033[93m", "ORGANIZED": "\033[95m", "SYNTHESIS": "\033[95m",
    "COMPARISON": "\033[91m", "REPORT": "\033[1m", "CONTROL": "\033[90m",
}
_RESET = "\033[0m"


class MessageBus:
    def __init__(self, conversation_id: str):
        self.conversation_id = conversation_id
        self.history: list[Message] = []
        self.log_path = LOGS_DIR / f"run_{conversation_id}.jsonl"
        # truncate any prior run file with this id
        self.log_path.write_text("", encoding="utf-8")

    def send(self, msg: Message) -> None:
        self.history.append(msg)
        self._print(msg)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(msg.model_dump_json() + "\n")

    def history_for(self, task_id: str) -> list[Message]:
        return [m for m in self.history if m.task_id == task_id]

    def of_type(self, type: str) -> list[Message]:
        return [m for m in self.history if m.type == type]

    # ----------------------------------------------------------------- #
    def _print(self, msg: Message) -> None:
        color = _COLORS.get(msg.type, "")
        recv = f"{msg.receiver}({msg.task_id})" if msg.task_id != "global" else msg.receiver
        header = f"[MSG {msg.short_id()}] {msg.sender} -> {recv}   type={msg.type}"
        body = json.dumps(_trim(msg.payload), indent=2, default=str, ensure_ascii=False)
        print(f"{color}{header}{_RESET}\n{body}")


def _trim(payload: dict, limit: int = 1200) -> dict:
    """Keep console output readable: truncate very long string fields."""
    out: dict = {}
    for k, v in payload.items():
        if isinstance(v, str) and len(v) > limit:
            out[k] = v[:limit] + f"... <+{len(v) - limit} chars>"
        else:
            out[k] = v
    return out

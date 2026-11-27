"""One event bus. The audit trail is written before any subscriber sees an event.

Subscribers (dashboard, cost meter, terminal view) are best-effort: a failing
subscriber is logged and skipped, it never stops the agent.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


class Actor:
    CODE = "code"
    INTAKE = "intake"
    EXTRACTOR = "extractor"
    PLANNER = "planner"
    POLICY = "policy"
    HUMAN = "human"


@dataclass(frozen=True)
class Event:
    run_id: str
    seq: int
    ts: str
    type: str
    actor: str
    data: dict[str, Any]
    hash: str

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Event:
        return cls(
            run_id=record["run_id"],
            seq=record["seq"],
            ts=record["ts"],
            type=record["type"],
            actor=record["actor"],
            data=record["data"],
            hash=record["hash"],
        )


Subscriber = Callable[[Event], None]


class EventBus:
    def __init__(self) -> None:
        self._subs: list[Subscriber] = []
        self._lock = threading.Lock()

    def subscribe(self, fn: Subscriber) -> Callable[[], None]:
        with self._lock:
            self._subs.append(fn)

        def unsubscribe() -> None:
            with self._lock:
                if fn in self._subs:
                    self._subs.remove(fn)

        return unsubscribe

    def publish(self, event: Event) -> None:
        with self._lock:
            subs = list(self._subs)
        for fn in subs:
            try:
                fn(event)
            except Exception:
                log.exception("event subscriber failed on %s", event.type)

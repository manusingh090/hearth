"""Kill switch: one action stops everything, mid-run.

Three ways to pull it, all equivalent: the dashboard button, `hearth kill`, or
creating a file named KILL in the Hearth home folder. The flag is a file so a
separate process (the CLI in another terminal) can stop a running agent.

When it trips, every in-flight guarded call is cancelled (not allowed to
finish), listeners run (for example: void pending approvals), and every later
check raises Killed until the flag is cleared with `hearth resume`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

from hearth.clock import iso, utcnow

log = logging.getLogger(__name__)
T = TypeVar("T")

FLAG_NAME = "KILL"


class Killed(BaseException):
    """Raised when the kill switch is engaged. Never caught to carry on.

    It derives from BaseException, like KeyboardInterrupt, so an ordinary
    `except Exception` (a retry loop, a model fallback, a "log it and carry on"
    handler) cannot swallow it. Only code that names Killed can stop it, and that
    code ends the run.
    """


class KillSwitch:
    def __init__(self, home: Path, poll_interval: float = 0.2):
        self.flag_path = Path(home) / FLAG_NAME
        self.poll_interval = poll_interval
        self._tripped = threading.Event()
        self._info: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._listeners: list[Callable[[dict[str, Any]], object]] = []
        self._tripped_at: float | None = None  # time.monotonic() when it tripped here
        self.last: dict[str, Any] | None = None  # the last kill, kept after resume

    # --- pulling and clearing -------------------------------------------------

    def engage(self, reason: str = "", by: str = "human") -> dict[str, Any]:
        info = {"ts": iso(utcnow()), "reason": reason or "kill switch engaged", "by": by}
        tmp = self.flag_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.replace(tmp, self.flag_path)
        self._trip(info)
        return info

    def clear(self) -> bool:
        existed = self.flag_path.exists()
        self.flag_path.unlink(missing_ok=True)
        self._reset()
        return existed

    def engaged(self) -> bool:
        """The KILL file decides, in every process. Tripped here but the file is gone means
        a person resumed elsewhere (`hearth resume` in a terminal): clear here too. If the
        Hearth folder itself can't be seen, stay stopped."""
        if self.flag_path.exists():
            if not self._tripped.is_set():
                self._trip(self._read_flag())
            return True
        if self._tripped.is_set():
            if not self.flag_path.parent.is_dir():
                return True  # can't tell: fail closed
            self._reset()
        return False

    def _reset(self) -> None:
        with self._lock:
            self._tripped.clear()
            self._info = None
            self._tripped_at = None

    def info(self) -> dict[str, Any] | None:
        if self.engaged():
            return self._info
        return None

    def ms_since_trip(self) -> float | None:
        if self._tripped_at is None:
            return None
        return round((time.monotonic() - self._tripped_at) * 1000, 1)

    def _note_stop(self) -> None:
        """A piece of in-flight work just stopped: record how long after the kill."""
        ms = self.ms_since_trip()
        with self._lock:
            if ms is None or self._info is None:
                return
            prev = self._info.get("stopped_in_ms")
            self._info["stopped_in_ms"] = ms if prev is None else max(prev, ms)
            self._info["stopped_tasks"] = self._info.get("stopped_tasks", 0) + 1

    def check(self) -> None:
        if self.engaged():
            raise Killed((self._info or {}).get("reason", "kill switch engaged"))

    def on_trip(self, fn: Callable[[dict[str, Any]], object]) -> None:
        self._listeners.append(fn)

    # --- guarding in-flight work ----------------------------------------------

    async def run_guarded(self, awaitable: Awaitable[T]) -> T:
        """Run awaitable as a task the kill switch can cancel. Raises Killed if it does."""
        if self.engaged():
            close = getattr(awaitable, "close", None)
            if close is not None:
                close()  # never started: do not leave it pending
            self.check()
        task = asyncio.ensure_future(awaitable)
        with self._lock:
            self._tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self.engaged():
                self._note_stop()
                raise Killed((self._info or {}).get("reason", "kill switch engaged")) from None
            raise
        finally:
            with self._lock:
                self._tasks.discard(task)

    async def watch(self) -> None:
        """Poll the flag file so a kill from another process cancels work here."""
        while not self.engaged():
            await asyncio.sleep(self.poll_interval)

    async def watch_forever(self) -> None:
        """For long-running processes (the dashboard): keep polling through kills and
        resumes, so a later kill from another terminal is noticed at once too."""
        while True:
            self.engaged()
            await asyncio.sleep(self.poll_interval)

    # --- internals ------------------------------------------------------------

    def _read_flag(self) -> dict[str, Any]:
        try:
            return json.loads(self.flag_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"ts": iso(utcnow()), "reason": "KILL file present", "by": "file"}

    def _trip(self, info: dict[str, Any]) -> None:
        with self._lock:
            if self._tripped.is_set():
                return
            info.setdefault("stopped_in_ms", None)
            self._info = info
            self.last = info
            self._tripped_at = time.monotonic()
            self._tripped.set()
            tasks = list(self._tasks)
        for task in tasks:
            if not task.done():
                task.get_loop().call_soon_threadsafe(task.cancel)
        for fn in self._listeners:
            try:
                fn(info)
            except Exception:
                log.exception("kill switch listener failed")

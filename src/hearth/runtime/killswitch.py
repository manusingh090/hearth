"""Kill switch: one action stops everything, mid-run.

Three ways to pull it, all equivalent: the dashboard button, `hearth kill`, or
creating a file named KILL in the Hearth home folder. The flag is a file so a
separate process (the CLI in another terminal) can stop a running agent.

When it trips, every in-flight guarded call is cancelled (not allowed to
finish), listeners run (for example: void pending approvals), and every later
check raises Killed until the flag is cleared with `hearth resume`.

Inside Hearth (runtime/services.py) the control log says what happened as well: a
KILL file made by hand is logged by the first process that notices it, and the file
going away counts as a resume only if a person's resume is in the log. Otherwise the
file is put back and everything stays stopped. A bare switch (no log) lets the file
decide.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from hearth.clock import iso, parse_iso, utcnow

log = logging.getLogger(__name__)
T = TypeVar("T")

FLAG_NAME = "KILL"


def _age_seconds(ts: Any) -> float | None:
    try:
        return max(0.0, (utcnow() - parse_iso(str(ts))).total_seconds())
    except (TypeError, ValueError):
        return None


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
        self._notice_listeners: list[Callable[[dict[str, Any]], object]] = []
        self._removed_listeners: list[Callable[[dict[str, Any]], object]] = []
        # Set by Services: has a person resumed since this kill (the control log says so)?
        # Without it, the KILL file going away is the resume.
        self.resume_logged: Callable[[], bool] | None = None

    # --- pulling and clearing -------------------------------------------------

    def engage(self, reason: str = "", by: str = "human") -> dict[str, Any]:
        # "via": pulled through Hearth, whose caller writes the control record.
        info = {
            "ts": iso(utcnow()),
            "reason": reason or "kill switch engaged",
            "by": by,
            "via": "hearth",
        }
        self._write_flag(info)
        self._trip(info)
        return info

    def hold(self, info: dict[str, Any]) -> None:
        """Stopped by the record although the KILL file is gone (it was deleted while no
        Hearth was running): stop here and put the file back."""
        self._trip(dict(info))
        self._put_back()

    def clear(self) -> bool:
        existed = self.flag_path.exists()
        self.flag_path.unlink(missing_ok=True)
        self._reset()
        return existed

    def engaged(self) -> bool:
        """The KILL file stops every process: one this process did not write is a kill too.
        Tripped here but the file is gone: a resume only if a person resumed (`hearth
        resume` in a terminal, which is logged first); a file that was just deleted is put
        back and this stays stopped. If the Hearth folder itself can't be seen, stay
        stopped."""
        if self.flag_path.exists():
            if not self._tripped.is_set():
                self._trip(self._read_flag(), noticed=True)
            return True
        if self._tripped.is_set():
            if not self.flag_path.parent.is_dir():
                return True  # can't tell: fail closed
            if not self._resume_confirmed():
                self._put_back()
                return True
            self._reset()
        return False

    def _resume_confirmed(self) -> bool:
        if self.resume_logged is None:
            return True
        try:
            return bool(self.resume_logged())
        except Exception:
            log.exception("could not read the control log: staying stopped")
            return False

    def _put_back(self) -> None:
        """The KILL file was deleted without a resume: write it back, so every Hearth
        process (and any started later) stays stopped. Listeners hear of it once per kill."""
        with self._lock:
            if self.flag_path.exists() or self._info is None:
                return
            first = "file_removed_at" not in self._info
            self._info.setdefault("file_removed_at", iso(utcnow()))
            info = dict(self._info)
            try:
                self._write_flag(info)
            except OSError:
                log.exception("could not put the KILL file back (still stopped here)")
        if first:
            for fn in self._removed_listeners:
                try:
                    fn(info)
                except Exception:
                    log.exception("kill switch listener failed")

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

    def on_notice(self, fn: Callable[[dict[str, Any]], object]) -> None:
        """A kill this process found in a KILL file made outside Hearth (by hand)."""
        self._notice_listeners.append(fn)

    def on_removed(self, fn: Callable[[dict[str, Any]], object]) -> None:
        """The KILL file was deleted with no resume logged; it was put back."""
        self._removed_listeners.append(fn)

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

    def _write_flag(self, info: dict[str, Any]) -> None:
        tmp = self.flag_path.with_name(f"{FLAG_NAME}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.replace(tmp, self.flag_path)

    def _read_flag(self) -> dict[str, Any]:
        try:
            info = json.loads(self.flag_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = None
        if not isinstance(info, dict):
            info = {}
        if "ts" not in info:  # made by hand: the file's own time is when the kill was pulled
            try:
                made = datetime.fromtimestamp(self.flag_path.stat().st_mtime, UTC)
            except OSError:
                made = utcnow()
            info["ts"] = iso(made)
        info["reason"] = str(info.get("reason") or "KILL file created")
        if info.get("via") != "hearth":
            info["by"] = "file"  # made outside Hearth, whatever it says
        return info

    def _trip(self, info: dict[str, Any], noticed: bool = False) -> None:
        with self._lock:
            if self._tripped.is_set():
                return
            info.setdefault("stopped_in_ms", None)
            self._info = info
            self.last = info
            self._tripped_at = time.monotonic()
            if noticed:
                # Pulled in another process: time the stop from the kill itself (the KILL
                # file's timestamp), not from when this process noticed it, so the polling
                # delay is counted too. A kill older than a minute was already in force.
                age = _age_seconds(info.get("ts"))
                if age is not None and age <= 60:
                    self._tripped_at -= age
                    info["noticed_after_ms"] = round(age * 1000, 1)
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
        if noticed and info.get("via") != "hearth" and self._notice_listeners:
            for fn in self._notice_listeners:
                try:
                    fn(info)
                except Exception:
                    log.exception("kill switch listener failed")
            # Logged now: mark the file, so other processes don't log it a second time.
            with self._lock:
                info["via"] = "hearth"
                if self.flag_path.exists():
                    try:
                        self._write_flag(info)
                    except OSError:
                        pass

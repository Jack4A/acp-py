"""Per-turn tool snapshots and bounded observation, independent of blocking decisions."""
from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
import sys
from time import monotonic
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from ._rpc import encode
from ._types import Json

Callback = Callable[[Json], Awaitable[Any]]


def valid_decision(value: Any, before: bool) -> bool:
    if not isinstance(value, dict):
        return False
    action = value.get("action")
    if action == "continue":
        return len(value) == 1
    if not before:
        return action == "replace_output" and set(value) == {"action", "output"}
    if action == "deny":
        return len(value) == 2 and isinstance(value.get("reason"), str)
    return action == "replace_input" and len(value) == 2 and isinstance(value.get("input"), dict)


async def bounded_hook(call: Awaitable[Any], timeout: float) -> Any:
    """A hook that suppresses cancellation must never supply a late decision."""
    task = asyncio.ensure_future(call)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done or task.cancelled():
            raise asyncio.TimeoutError()
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        task.add_done_callback(consume)


class Tracker:
    def __init__(self, session: str, turn: str, config: Json, observe: Callback | None, collect: bool):
        self.session, self.turn = session, turn
        self.config, self.observe, self.collect = config, observe, collect
        self.stats = dict(dropped=0, failed=0, timedOut=0, skippedUpdates=0)
        self.remaining = int(config["maxToolBytes"])
        self.records: dict[str, Json] = {}
        self.names: set[str] = set()
        self.started: dict[str, float] = {}
        self.finished: set[str] = set()
        self.queue: deque[Json] = deque()
        self.worker: asyncio.Task[None] | None = None
        self.deadline: float | None = None
        self.timeout = float(config["hookTimeoutMs"]) / 1000

    def update(self, data: Json) -> None:
        if not self.collect and self.observe is None:
            return
        key = data["toolCallId"]
        if key in self.finished:
            return
        if key not in self.records and len(self.records) >= self.config["maxToolCalls"]:
            self.stats["skippedUpdates"] += 1
            return
        now = monotonic()
        if key not in self.records:
            self.records[key] = dict(sessionId=self.session, turnId=self.turn, toolCallId=key, name=None,
                                     title=None, kind=None, status=None, input=None, output=None,
                                     content=[], truncated=False, durationMs=None)
        rec = self.records[key]
        if data.get("name") is not None:
            self.names.add(key)
        for source, dest in (("title", "title"), ("name", "name"), ("rawInput", "input"),
                             ("rawOutput", "output"), ("content", "content")):
            value = data.get(source)
            if value is None or (self.config["redactTools"] and dest != "name"):
                continue
            size = 0 if dest == "content" and value == [] else len(encode(value))
            if size <= self.remaining:
                self.remaining -= size
                rec[dest] = value
            else:
                rec["truncated"] = True
                rec[dest] = [] if dest == "content" else None
        if key not in self.names:
            rec["name"] = rec["title"]
        for field in ("kind", "status"):
            if data.get(field) is not None:
                rec[field] = data[field]
        terminal = rec["status"] in ("completed", "failed")
        if key not in self.started and (not terminal or data["sessionUpdate"] == "tool_call"):
            self.started[key] = now
            self.emit("started", rec)
        if terminal:
            self.finished.add(key)
            if key in self.started:
                rec["durationMs"] = int((now - self.started[key]) * 1000)
            self.emit("finished", rec)
            if not self.collect:
                self.records[key] = {}

    def emit(self, phase: str, record: Json) -> None:
        if not self.observe:
            return
        if len(self.queue) >= self.config["hookCapacity"]:
            self.stats["dropped"] += 1
            return
        self.queue.append({"phase": phase, "tool": deepcopy(record)})
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self._deliver())

    async def _deliver(self) -> None:
        assert self.observe
        while self.queue:
            budget = self.timeout if self.deadline is None else self.deadline - monotonic()
            if budget <= 0:
                self.stats["dropped"] += len(self.queue)
                self.queue.clear()
                return
            task = asyncio.ensure_future(self.observe(self.queue.popleft()))
            done, _ = await asyncio.wait({task}, timeout=budget)
            if not done:
                self.stats["timedOut"] += 1
                task.cancel()
                task.add_done_callback(consume)
            elif task.cancelled():
                self.stats["failed"] += 1
            elif (error := task.exception()) is not None:
                self.stats["failed"] += 1
                try:
                    sys.unraisablehook(SimpleNamespace(exc_value=error, exc_type=type(error),
                                                      exc_traceback=error.__traceback__, object=self.observe,
                                                      err_msg="tool observer failed"))
                except TypeError:
                    asyncio.get_running_loop().call_exception_handler(
                        {"message": "tool observer failed", "exception": error})

    async def drain(self) -> None:
        self.deadline = monotonic() + self.timeout
        if self.worker:
            await self.worker


def consume(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()

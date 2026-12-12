"""One process and one JSON-RPC reader per agent, with independent request futures."""
from __future__ import annotations

import asyncio
import json
import os
import signal
from typing import Any, Callable

from ._types import Json

FRAME_LIMIT = 16 * 1024 * 1024


class SdkError(Exception):
    def __init__(self, message: str, code: str, details: Any = None):
        super().__init__(message)
        self.code = code
        self.details: Any = details if details is not None else code


def encode(value: Any) -> bytes:
    try:
        return json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
    except (ValueError, RecursionError) as error:
        raise ValueError("invalid JSON (cyclic or non-finite value)") from error


def blocks(value: Any) -> list[Json]:
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    result: Any = json.loads(encode(value))
    if not isinstance(result, list) or any(
        not isinstance(b, dict) or not isinstance(b.get("type"), str) or
        b["type"] == "text" and not isinstance(b.get("text"), str) for b in result
    ):
        raise SdkError("expected a string or ACP content blocks", "InvalidConfig")
    return result


class Rpc:
    def __init__(self, child: asyncio.subprocess.Process, receive: Callable[[Json], None],
                 disconnected: Callable[[SdkError], None], codex: bool):
        self.child = child
        self.receive = receive
        self.disconnected = disconnected
        self.codex = codex
        self.closed = False
        self.closing = False
        self.pending: dict[int, asyncio.Future[Json]] = {}
        self.seq = 0
        self.tail = bytearray()
        self.lock = asyncio.Lock()
        self.reader = asyncio.create_task(self._read())
        self.logs = asyncio.create_task(self._logs())
        self.stopping: asyncio.Task[None] | None = None

    async def _logs(self) -> None:
        assert self.child.stderr
        while data := await self.child.stderr.read(8192):
            self.tail.extend(data)
            del self.tail[:-65536]

    def fail(self, error: SdkError) -> None:
        if self.closed:
            return
        self.closed = True
        for pending in self.pending.values():
            if not pending.done():
                pending.set_exception(error)
        self.pending.clear()
        self.disconnected(error)

    async def _read(self) -> None:
        assert self.child.stdout
        try:
            while line := await self.child.stdout.readline():
                if not line.strip():
                    continue
                if len(line) > FRAME_LIMIT:
                    raise SdkError("frame exceeds 16 MiB", "FrameTooLarge")
                frame = json.loads(line)
                if not isinstance(frame, dict) or (not self.codex and frame.get("jsonrpc") != "2.0"):
                    raise SdkError("invalid JSON-RPC frame", "Json")
                if "method" in frame:
                    self.receive(frame)
                    continue
                future = self.pending.pop(frame.get("id", -1), None)
                if future is None or future.done():
                    continue
                error = frame.get("error")
                if error is not None:
                    future.set_exception(SdkError(str(error.get("message") if isinstance(error, dict) else error),
                                                  "Rpc", {"Rpc": error}))
                elif isinstance(frame.get("result"), dict):
                    future.set_result(frame["result"])
                elif "result" in frame and frame["result"] is None:
                    future.set_result({})
                else:
                    future.set_exception(SdkError("expected a JSON-RPC result object", "Json"))
        except SdkError as exc:
            self.fail(exc)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            code = "FrameTooLarge" if "separator" in str(exc).lower() else "Json"
            self.fail(SdkError("invalid agent frame", code))
        finally:
            self.fail(SdkError("agent connection closed", "Closed"))
            if not self.closing:
                self.stop()

    async def send(self, frame: Json) -> None:
        data = encode(frame if self.codex else {"jsonrpc": "2.0", **frame})
        if len(data) > FRAME_LIMIT:
            raise SdkError("frame exceeds 16 MiB", "FrameTooLarge")
        async with self.lock:
            if self.closed or not self.child.stdin:
                raise SdkError("agent connection closed", "Closed")
            try:
                self.child.stdin.write(data + b"\n")
                await self.child.stdin.drain()
            except OSError as exc:
                raise SdkError("could not write to agent", "Closed") from exc

    async def request(self, method: str, params: Json) -> Json:
        self.seq += 1
        key = self.seq
        future: asyncio.Future[Json] = asyncio.get_running_loop().create_future()
        self.pending[key] = future
        try:
            await self.send(dict(id=key, method=method, params=params))
            return await future
        finally:
            self.pending.pop(key, None)
            if future.done() and not future.cancelled():
                future.exception()

    def stop(self) -> asyncio.Task[None]:
        if self.stopping is None:
            self.closing = True
            self.stopping = asyncio.create_task(self._reap())
        return self.stopping

    def _signal(self, force: bool) -> None:
        try:
            if os.name == "posix":
                os.killpg(self.child.pid, signal.SIGKILL if force else signal.SIGTERM)
            elif self.child.returncode is None:
                if force:
                    self.child.kill()
                else:
                    self.child.terminate()
        except ProcessLookupError:
            pass

    async def _reap(self) -> None:
        self.fail(SdkError("agent connection closed", "Closed"))
        if self.child.stdin:
            self.child.stdin.close()
        for timeout, force in [(1, False), (2, True)]:
            try:
                await asyncio.wait_for(self.child.wait(), timeout)
                break
            except asyncio.TimeoutError:
                self._signal(force)
        self._signal(False)
        await self.child.wait()
        for task in (self.reader, self.logs):
            task.cancel()
        await asyncio.gather(self.reader, self.logs, return_exceptions=True)

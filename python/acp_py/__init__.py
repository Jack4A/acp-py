"""Async local-agent SDK. Native execution is shared with the Rust and Node SDKs."""
from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import re
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from types import TracebackType
from typing import Any, TypeVar, cast

from . import _native
from ._types import (
    ToolRequest, BeforeToolDecision, AfterToolDecision, BeforeToolHandler, AfterToolHandler,
    Event, Hooks, HookStats, ToolRecord, Input, Interaction, InteractionEvent, InteractionHandler, Json,
    ModelDefinition, ModelInfo, ModelList, Outcome, PermissionDecision,
    PermissionHandler, ProviderOptions, QuestionHandler, Reply, SessionSettings,
    Setting, SpawnOptions, State,
)

__all__ = [
    "ToolRequest", "BeforeToolDecision", "AfterToolDecision", "BeforeToolHandler", "AfterToolHandler",
    "Agent", "Hooks", "HookStats", "ToolRecord", "Session", "Turn", "SdkError", "Event", "Reply", "Outcome", "State",
    "Interaction", "InteractionEvent", "Setting", "SessionSettings", "ModelInfo",
    "ModelList", "Input", "Json", "ModelDefinition", "ProviderOptions", "SpawnOptions",
    "PermissionDecision", "PermissionHandler", "QuestionHandler", "InteractionHandler",
]
__version__ = "0.2.0"
T = TypeVar("T")


class SdkError(Exception):
    def __init__(self, message: str, code: str, details: Any = None):
        super().__init__(message)
        self.code = code
        self.details = details


def _error(error: _native.NativeError) -> SdkError:
    payload = json.loads(str(error))
    native = payload["native"]
    code = native if isinstance(native, str) else next(iter(native))
    return SdkError(payload["message"], code, native)


async def _await(awaitable: Awaitable[T]) -> T:
    try:
        return await awaitable
    except _native.NativeError as error:
        raise _error(error) from error


def _sync(fn: Callable[[], T]) -> T:
    try:
        return fn()
    except _native.NativeError as error:
        raise _error(error) from error


async def _finish(awaitable: Awaitable[T]) -> T:
    """Finish cleanup even when the caller receives repeated task cancellations."""
    task = asyncio.ensure_future(awaitable)
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            continue
    return task.result()


async def _owned(awaitable: Awaitable[T], cleanup: Callable[[T], Awaitable[Any]],
                 cancel_pending: Callable[[], None] | None = None) -> T:
    task = asyncio.ensure_future(_await(awaitable))
    try:
        await asyncio.wait({task})  # Keep ownership of the result even on cancellation.
        return task.result()
    except asyncio.CancelledError:
        if cancel_pending is not None:
            cancel_pending()
        try:
            handle = await _finish(task)
            await _finish(cleanup(handle))
        except Exception:
            pass  # Preserve cancellation; the factory/cleanup error is secondary.
        raise


def _state(raw: Any) -> State:
    name = raw if isinstance(raw, str) else next(iter(raw))
    data = {} if isinstance(raw, str) else raw[name]
    return State(
        status=re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower(),
        turn_id=str(data["turn_id"]) if data.get("turn_id") is not None else None,
        interactions=data.get("interactions"), method_id=data.get("method_id"),
        error=data if name == "Failed" else None,
    )


def _interaction(raw: Json) -> Interaction:
    if "kind" in raw:
        permission = raw["kind"].get("Permission")
        return Interaction(str(raw["id"]), raw.get("session_id"),
                           str(raw["turn_id"]) if raw.get("turn_id") is not None else None,
                           raw["blocking"], "permission" if permission is not None else "question",
                           permission if permission is not None else raw["kind"]["Elicitation"])
    return Interaction(raw["id"], raw.get("sessionId"), raw.get("turnId"),
                       raw["blocking"], raw["type"], raw["request"])


def _outcome(raw: Json) -> Outcome:
    return Outcome(raw["status"], raw.get("stopReason"), raw.get("response"), raw.get("reason"))


def _event(raw: Json) -> Event:
    interaction = None
    if "interaction" in raw:
        item = raw["interaction"]
        if "Requested" in item:
            interaction = InteractionEvent("requested", _interaction(item["Requested"]))
        elif "Resolved" in item:
            resolved = item["Resolved"]
            interaction = InteractionEvent("resolved", _interaction(resolved["interaction"]), resolved["resolution"])
        else:
            interaction = InteractionEvent("complete", data=item.get("ElicitationComplete"))
    return Event(raw["sessionId"], raw["turnId"], raw["sequence"], raw["type"],
                 raw.get("text"), raw.get("thought"), raw.get("update"), interaction,
                 _outcome(raw["outcome"]) if "outcome" in raw else None,
                 raw.get("error"), raw.get("data"), raw)


# Only SDK options are renamed. Native ACP payloads and environment keys are untouched.
_OPTION_NAMES = {
    "max_tool_calls": "maxToolCalls", "max_tool_bytes": "maxToolBytes", "redact_tools": "redactTools",
    "hook_timeout_ms": "hookTimeoutMs", "hook_capacity": "hookCapacity",
    "thinking_effort": "thinkingEffort", "approval_mode": "approvalMode",
    "allow_url_elicitation": "allowUrlElicitation", "context_window": "contextWindow",
    "base_url": "baseUrl", "api_key_env": "apiKeyEnv", "api_key": "apiKey",
}


def _options(options: Json) -> Json:
    result = {_OPTION_NAMES.get(k, k): v for k, v in options.items()}
    if "models" in result:
        result["models"] = [_options(item) for item in result["models"]]
    if "provider" in result:
        result["provider"] = _options(result["provider"])
    return result


def _session_options(cwd: str | os.PathLike[str] | None, model: str | None,
                     queue_capacity: int | None, mcp_servers: list[Json] | None, meta: Json | None) -> Json:
    return {k: v for k, v in {"cwd": os.fspath(cwd) if cwd is not None else os.getcwd(),
            "model": model, "queueCapacity": queue_capacity, "mcpServers": mcp_servers,
            "meta": meta}.items() if v is not None}


class _Lifecycle(AsyncIterator[Json]):
    def __init__(self, stream: _native.NativeLifecycle):
        self._stream = stream

    async def __anext__(self) -> Json:
        event = await _await(self._stream.next())
        if event is None:
            raise StopAsyncIteration
        return event


class Agent:
    """One native agent connection; use an async context or call shutdown()."""
    def __init__(self, handle: _native.NativeAgent):
        self._native = handle

    @classmethod
    async def spawn(cls, *, agent: str | None = None, executable: str | None = None,
                    args: list[str] | None = None, env: dict[str, str] | None = None,
                    offline: bool = False, model: str | None = None,
                    models: list[ModelDefinition] | None = None, provider: ProviderOptions | None = None,
                    thinking_effort: str | None = None, mode: str | None = None,
                    approval_mode: str | None = None, allow_url_elicitation: bool = False,
                    max_tool_calls: int = 1024, max_tool_bytes: int = 4194304, redact_tools: bool = False,
                    hooks: Hooks | None = None, hook_timeout_ms: int = 5000, hook_capacity: int = 256,
                    on_interaction: InteractionHandler | None = None,
                    on_permission: PermissionHandler | None = None,
                    on_question: QuestionHandler | None = None) -> Agent:
        if hooks is not None and not isinstance(hooks, Hooks):
            raise TypeError("hooks must be a Hooks instance")

        async def observe(raw: Json) -> None:
            if hooks is None:
                return
            handlers = tuple(hooks._handlers[raw["phase"]])
            failure = None
            for name, observer in handlers:
                if name is not None and name != raw["tool"]["name"]:
                    continue
                tool = ToolRecord._from_native(copy.deepcopy(raw["tool"]) if len(handlers) > 1 else raw["tool"])
                try:
                    if hooks.run_sync_in_thread and not inspect.iscoroutinefunction(observer):
                        result = await asyncio.to_thread(observer, tool)
                    else:
                        result = observer(tool)
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:
                    failure = failure or exc
            if failure is not None:
                raise failure

        def decision(fn: BeforeToolHandler | AfterToolHandler | None) -> Callable[[Json], Awaitable[Any]] | None:
            if fn is None:
                return None

            async def run(raw: Json) -> Any:
                assert fn is not None and hooks is not None
                request = ToolRequest(raw["sessionId"], raw["turnId"], raw["toolCallId"],
                                      raw["name"], raw["input"], raw["output"])
                if hooks.run_sync_in_thread and not inspect.iscoroutinefunction(fn):
                    answer = await asyncio.to_thread(fn, request)
                else:
                    answer = fn(request)
                if inspect.isawaitable(answer):
                    return await answer
                return answer

            return run

        async def filter_prompt(blocks: list[Json]) -> Input | None:
            assert hooks is not None and hooks._prompt is not None
            if hooks.run_sync_in_thread and not inspect.iscoroutinefunction(hooks._prompt):
                answer = await asyncio.to_thread(hooks._prompt, blocks)
            else:
                answer = hooks._prompt(blocks)
            if inspect.isawaitable(answer):
                return await answer
            return answer

        for handler in (on_interaction, on_permission, on_question):
            if handler is not None and not callable(handler):
                raise TypeError("Interaction handlers must be callable")

        async def callback(raw: Json) -> Any:
            item = _interaction(raw)
            if on_interaction is not None:
                response = on_interaction(item)
            elif item.type == "permission":
                response = on_permission(item.request) if on_permission else False
            else:
                response = on_question(item.request) if on_question else {"action": "cancel"}
            if inspect.isawaitable(response):
                response = await response
            if item.type == "permission" and isinstance(response, dict) and "option_id" in response:
                return {"optionId": response["option_id"]}
            return response

        config = _options({k: v for k, v in {
            "agent": agent, "executable": executable, "args": args, "env": env,
            "offline": offline, "model": model, "models": models, "provider": provider,
            "thinking_effort": thinking_effort, "mode": mode, "approval_mode": approval_mode,
            "allow_url_elicitation": allow_url_elicitation,
            "max_tool_calls": max_tool_calls, "max_tool_bytes": max_tool_bytes, "redact_tools": redact_tools,
            "hook_timeout_ms": hook_timeout_ms, "hook_capacity": hook_capacity,
        }.items() if v is not None})
        handler = callback if any(h is not None for h in (on_interaction, on_permission, on_question)) else None
        tool_callback = observe if hooks is not None and any(hooks._handlers.values()) else None
        prompt_callback = filter_prompt if hooks is not None and hooks._prompt is not None else None
        before = decision(hooks._before) if hooks else None
        after = decision(hooks._after) if hooks else None
        handle = await _owned(
            _sync(lambda: _native.spawn_agent(config, handler, tool_callback, prompt_callback, before, after)),
            lambda h: asyncio.to_thread(h.shutdown_blocking),
        )
        return cls(handle)

    @classmethod
    async def codex(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="codex", **options)

    @classmethod
    async def claude(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="claude", **options)

    @classmethod
    async def opencode(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="opencode", **options)

    @classmethod
    async def gemini(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="gemini", **options)

    @classmethod
    async def qwen(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="qwen", **options)

    @classmethod
    async def kimi(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="kimi", **options)

    @classmethod
    async def copilot(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="copilot", **options)

    @classmethod
    async def cursor(cls, **options: Any) -> Agent:
        return await cls.spawn(agent="cursor", **options)

    @classmethod
    async def command(cls, executable: str, **options: Any) -> Agent:
        return await cls.spawn(executable=executable, **options)

    @staticmethod
    def available() -> list[dict[str, str]]:
        return _native.agents()

    @staticmethod
    async def install(agent: str, *, offline: bool = False) -> Json:
        return await _await(_sync(lambda: _native.install_agent(agent, offline)))

    @property
    def info(self) -> Json:
        return cast(Json, _sync(lambda: self._native.get("info")))

    @property
    def capabilities(self) -> dict[str, bool | None]:
        return cast(dict[str, bool | None], _sync(lambda: self._native.get("capabilities")))

    def lifecycle(self) -> AsyncIterator[Json]:
        """Subscribe immediately to this connection's session and turn events."""
        return _Lifecycle(self._native.lifecycle())

    @property
    def authentication(self) -> State:
        return _state(_sync(lambda: self._native.get("authentication")))

    @property
    def auth_methods(self) -> list[Json]:
        return cast(list[Json], _sync(lambda: self._native.get("authMethods")))

    @property
    def pending_interactions(self) -> list[Interaction]:
        return [_interaction(item) for item in _sync(lambda: self._native.get("pendingInteractions"))]

    @property
    def closed(self) -> bool:
        return bool(_sync(lambda: self._native.get("closed")))

    @property
    def stderr(self) -> str:
        return self._native.stderr()

    async def session(self, cwd: str | os.PathLike[str] | None = None, *, model: str | None = None,
                      queue_capacity: int | None = None, mcp_servers: list[Json] | None = None,
                      meta: Json | None = None) -> Session:
        options = _session_options(cwd, model, queue_capacity, mcp_servers, meta)
        handle = await _owned(_sync(lambda: self._native.session(options)), lambda h: h.control("close"))
        return Session(handle)

    async def resume(self, id: str, cwd: str | os.PathLike[str] | None = None, *, model: str | None = None,
                     queue_capacity: int | None = None, mcp_servers: list[Json] | None = None,
                     meta: Json | None = None) -> Session:
        if not isinstance(id, str) or not id:
            raise ValueError("resume requires the native session ID")
        options = _session_options(cwd, model, queue_capacity, mcp_servers, meta)
        handle = await _owned(_sync(lambda: self._native.resume(id, options)), lambda h: h.control("close"))
        return Session(handle)

    async def list_sessions(self, *, cwd: str | os.PathLike[str] | None = None, cursor: str | None = None) -> Json:
        return await _await(self._native.list_sessions(os.fspath(cwd) if cwd is not None else None, cursor))

    async def authenticate(self, method_id: str) -> Json:
        return await _await(self._native.authenticate(method_id))

    async def shutdown(self) -> None:
        await _await(asyncio.to_thread(self._native.shutdown_blocking))

    async def __aenter__(self) -> Agent:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await _exit(self.shutdown(), exc)


async def _exit(cleanup: Awaitable[Any], original: BaseException | None) -> None:
    # Shield cleanup, but preserve cancellation received during a normal __aexit__.
    task = asyncio.ensure_future(cleanup)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await _finish(task)
        except Exception:
            pass
        raise
    except Exception:
        if original is None:
            raise


class Session:
    def __init__(self, handle: _native.NativeSession):
        self._native = handle

    @property
    def id(self) -> str:
        return self._native.id()

    @property
    def state(self) -> State:
        return _state(_sync(lambda: self._native.get("state")))

    @property
    def settings(self) -> SessionSettings:
        data = _sync(lambda: self._native.get("settings"))
        return SessionSettings(**{key: Setting(**value) if value is not None else None for key, value in data.items()})

    @property
    def models(self) -> ModelList:
        data = _sync(self._native.models)
        return ModelList(data["current"], [ModelInfo(**item) for item in data["models"]])

    @property
    def usage(self) -> Json | None:
        return cast(Json | None, _sync(lambda: self._native.get("usage")))

    @property
    def plan(self) -> Json | None:
        return cast(Json | None, _sync(lambda: self._native.get("plan")))

    @property
    def commands(self) -> list[Json]:
        return cast(list[Json], _sync(lambda: self._native.get("commands")) or [])

    @property
    def queue(self) -> list[str]:
        return cast(list[str], _sync(lambda: self._native.get("queue")))

    @property
    def pending_interactions(self) -> list[Interaction]:
        return [_interaction(item) for item in _sync(lambda: self._native.get("pendingInteractions"))]

    async def _open_turn(self, create: Callable[[_native.PendingTurn], Awaitable[_native.NativeTurn]]) -> Turn:
        pending = _native.PendingTurn()
        return Turn(await _owned(_sync(lambda: create(pending)), _stop, pending.cancel))

    async def start(self, input: Input, *, collect_tools: bool = False) -> Turn:
        return await self._open_turn(lambda pending: self._native.start(input, False, collect_tools, pending))

    async def enqueue(self, input: Input, *, collect_tools: bool = False) -> Turn:
        return await self._open_turn(lambda pending: self._native.start(input, True, collect_tools, pending))

    async def prompt(self, input: Input, *, collect_tools: bool = False) -> Reply:
        """Collect tool snapshots in first-seen order when requested."""
        turn = await self.start(input, collect_tools=collect_tools)
        try:
            # This turn is private to prompt(), so no other reader needs buffered events.
            chunks: list[str] = []
            while batch := await _await(turn._native.next_events()):
                chunks.extend(item["text"] for item in batch if item.get("text"))
                if batch[-1]["type"] == "finished":
                    break
            result = await turn.result()
            if result.status == "not_started":
                raise SdkError(result.reason or "Turn did not start", "NotStarted")
            tools = turn.tool_calls if collect_tools else []
            return Reply("".join(chunks), result.stop_reason or "", result.response or {}, tools, turn.hook_stats)
        except BaseException:
            try:
                await _finish(_stop(turn._native))
            except Exception:
                pass
            raise

    async def compact(self) -> Turn:
        return await self._open_turn(self._native.compact)

    async def command(self, name: str, args: str = "") -> Turn:
        return await self._open_turn(lambda pending: self._native.command(name, args, pending))

    async def set_model(self, id: str) -> None:
        await _await(self._native.configure("model", "", id))

    async def set_mode(self, mode: str) -> Any:
        return await _await(self._native.configure("mode", "", mode))

    async def set_thinking_effort(self, effort: str) -> None:
        await _await(self._native.configure("thinking_effort", "", effort))

    async def set_approval_mode(self, mode: str) -> None:
        await _await(self._native.configure("approval_mode", "", mode))

    async def set_config(self, id: str, value: str) -> Any:
        return await _await(self._native.configure("config", id, value))

    async def cancel(self) -> None:
        await _await(self._native.control("cancel"))

    async def cancel_all(self) -> None:
        await _await(self._native.control("cancel_all"))

    async def clear_queue(self) -> None:
        await _await(self._native.control("clear_queue"))

    async def close(self) -> None:
        await _await(self._native.control("close"))

    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await _exit(self.close(), exc)


async def _stop(handle: _native.NativeTurn) -> None:
    await _await(handle.cancel())
    await _await(handle.result())


class Turn:
    """A turn's event stream and controls. Use async with for early-break cleanup."""
    def __init__(self, handle: _native.NativeTurn):
        self._native = handle
        self._events: deque[dict[str, Any]] = deque()
        self._ended = False
        self._reading = False
        self._read_task: asyncio.Task[None] | None = None

    @property
    def id(self) -> str:
        return self._native.id()

    @property
    def state(self) -> State:
        return _state(_sync(self._native.state))

    @property
    def tool_calls(self) -> list[ToolRecord]:
        """Current snapshot in first-seen order when collection was enabled."""
        return [ToolRecord._from_native(item) for item in _sync(self._native.tool_calls)]

    @property
    def hook_stats(self) -> HookStats:
        raw = self._native.hook_stats()
        return HookStats(raw["dropped"], raw["timedOut"], raw["failed"], raw.get("skippedUpdates", 0))

    async def result(self) -> Outcome:
        return _outcome(await _await(self._native.result()))

    async def steer(self, text: str) -> Json:
        return await _await(self._native.steer(text))

    async def cancel(self) -> None:
        await _await(self._native.cancel())

    async def _read_events(self) -> None:
        events = await _await(self._native.next_events())
        self._events.extend(events)
        if not events:
            self._ended = True

    async def next_event(self) -> Event | None:
        if self._reading:
            raise SdkError('event reader is busy', 'Busy', 'Busy')
        self._reading = True
        try:
            if self._read_task is not None and self._read_task.done():
                completed = self._read_task
                self._read_task = None
                completed.result()
            if not self._events:
                if self._ended:
                    return None
                if self._read_task is None:
                    self._read_task = asyncio.create_task(self._read_events())
                    # A cancelled observer may never resume. Retrieve failures to
                    # avoid an unobserved-task warning; awaiting still raises them.
                    self._read_task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
                try:
                    await asyncio.shield(self._read_task)
                except Exception:
                    self._read_task = None
                    raise
                self._read_task = None
                if not self._events:
                    self._ended = True
                    return None
            raw = self._events.popleft()
            if raw['type'] == 'finished':
                self._ended = True
            return _event(raw)
        finally:
            self._reading = False

    def __aiter__(self) -> Turn:
        return self

    async def __anext__(self) -> Event:
        event = await self.next_event()
        if event is None:
            raise StopAsyncIteration
        return event

    async def __aenter__(self) -> Turn:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await _exit(_stop(self._native), exc)

"""Async local-agent SDK. Native execution is shared with the Rust and Node SDKs."""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from types import TracebackType
from typing import Any, TypeVar, cast, Literal

from . import _native
from ._types import (
    Event, Input, Interaction, InteractionEvent, InteractionHandler, Json,
    ModelDefinition, ModelInfo, ModelList, Outcome, PermissionDecision,
    PermissionHandler, ProviderOptions, QuestionHandler, Reply, SessionSettings,
    Setting, SpawnOptions, State, Discovery, DiscoveryIssue, DesktopService, Runtime, Preference, ProbeLevel, ProbeReport,
    ConnectionRoute, Transport, WorkBuddyCommand,
)

__all__ = [
    "Runtime", "Discovery", "DiscoveryIssue", "DesktopService", "Preference", "ProbeLevel", "ProbeReport", "ConnectionRoute", "Transport", "WorkBuddyCommand",
    "Agent", "Session", "Turn", "SdkError", "Event", "Reply", "Outcome", "State",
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
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


async def _owned(awaitable: Awaitable[T], cleanup: Callable[[T], Awaitable[Any]]) -> T:
    # A cancelled factory must not lose a just-created process/session/turn.
    task = asyncio.ensure_future(_await(awaitable))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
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
        turn_id=str(data["turn_id"]) if "turn_id" in data else None,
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
    "thinking_effort": "thinkingEffort", "approval_mode": "approvalMode",
    "allow_url_elicitation": "allowUrlElicitation", "context_window": "contextWindow",
    "base_url": "baseUrl", "api_key_env": "apiKeyEnv", "api_key": "apiKey",
    "opencode_provider": "opencodeProvider", "opencode_config": "opencodeConfig",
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


def _require_discovery() -> None:
    if not hasattr(_native, "discover_agents") or not hasattr(_native, "probe_runtime"):
        raise RuntimeError("Native SDK version mismatch. Rebuild the extension to use runtime discovery.")


def _search(application_dirs: list[str] | None, path_dirs: list[str] | None) -> Json:
    return {"applicationDirs": application_dirs, "pathDirs": path_dirs}


class Agent:
    """One native agent connection; use an async context or call shutdown()."""
    def __init__(self, handle: _native.NativeAgent):
        self._native = handle

    @classmethod
    async def spawn(cls, *, runtime: Runtime | None = None, transport: Literal["stream-json"] | None = None,
                    _connect: Json | None = None,
                    kap: Json | None = None, doubao_work_model: str | None = None,
                    agent: str | None = None, executable: str | None = None,
                    args: list[str] | None = None, env: dict[str, str] | None = None,
                    offline: bool = False, model: str | None = None,
                    models: list[ModelDefinition] | None = None, provider: ProviderOptions | None = None,
                    opencode_provider: str | None = None, opencode_config: str | os.PathLike[str] | None = None,
                    thinking_effort: str | None = None, mode: str | None = None,
                    approval_mode: str | None = None, allow_url_elicitation: bool = False,
                    on_interaction: InteractionHandler | None = None,
                    on_permission: PermissionHandler | None = None,
                    on_question: QuestionHandler | None = None) -> Agent:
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

        if runtime is not None:
            _require_discovery()
        config = _options({k: v for k, v in {
            "connect": _connect,
            "runtime": runtime, "transport": transport, "kap": kap, "doubaoWorkModel": doubao_work_model,
            "agent": agent, "executable": executable, "args": args, "env": env,
            "offline": offline, "model": model, "models": models, "provider": provider,
            "opencode_provider": opencode_provider,
            "opencode_config": os.fspath(opencode_config) if opencode_config is not None else None,
            "thinking_effort": thinking_effort, "mode": mode, "approval_mode": approval_mode,
            "allow_url_elicitation": allow_url_elicitation,
        }.items() if v is not None})
        handler = callback if any(h is not None for h in (on_interaction, on_permission, on_question)) else None
        handle = await _owned(_sync(lambda: _native.spawn_agent(config, handler)), lambda h: h.shutdown())
        return cls(handle)

    @classmethod
    async def connect(cls, edition: str, *, preference: Preference = "preferDesktop",
                      transport: Transport = "auto", model_id: str | None = None,
                      auto_start: bool = False, server_port: int | None = None,
                      cwd: str | os.PathLike[str] | None = None,
                      application_dirs: list[str] | None = None,
                      path_dirs: list[str] | None = None, **options: Any) -> Agent:
        """Select one trusted native route. Never send a prompt or attempt login."""
        _require_discovery()
        request = {"edition": edition, "preference": preference, "transport": transport,
                   "autoStart": auto_start, "serverPort": server_port,
                   "cwd": os.fspath(cwd) if cwd is not None else None, "modelId": model_id,
                   "search": _search(application_dirs, path_dirs)}
        return await cls.spawn(_connect=request, **options)

    @property
    def route(self) -> ConnectionRoute | None:
        return cast(ConnectionRoute | None, _sync(lambda: self._native.get("route")))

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

    @classmethod
    async def doubao_work(cls, *, model_id: str, **options: Any) -> Agent:
        """Server-side OpenAPI with an explicitly supplied per-user environment."""
        _require_discovery()
        return await cls.spawn(doubao_work_model=model_id, **options)

    @classmethod
    async def doubao_desktop(cls, *, cwd: str | os.PathLike[str] | None = None,
                             auto_start: bool = False) -> Agent:
        """Use the signed Doubao Work macOS app and its existing desktop login."""
        return await cls.connect("doubao-work", transport="doubao-desktop", cwd=cwd, auto_start=auto_start)

    @classmethod
    async def kimi_desktop(cls, *, port: int, cwd: str | os.PathLike[str], **options: Any) -> Agent:
        """Connect to an explicitly supplied loopback KAP service."""
        _require_discovery()
        return await cls.spawn(kap={"port": port, "cwd": os.fspath(cwd)}, **options)

    @staticmethod
    async def discover(*, application_dirs: list[str] | None = None,
                       path_dirs: list[str] | None = None) -> Discovery:
        """Read local launcher metadata without running a program."""
        _require_discovery()
        search = _search(application_dirs, path_dirs)
        return cast(Discovery, await _await(_sync(lambda: _native.discover_agents(search))))

    @staticmethod
    async def resolve(edition: str, *, preference: Preference = "desktopOnly",
                      application_dirs: list[str] | None = None,
                      path_dirs: list[str] | None = None) -> Runtime:
        _require_discovery()
        search = _search(application_dirs, path_dirs)
        selection = {"edition": edition, "preference": preference}
        return cast(Runtime, await _await(_sync(lambda: _native.discover_agents(search, selection))))

    @staticmethod
    async def probe(runtime: Runtime, *, level: ProbeLevel, cwd: str | os.PathLike[str] | None = None,
                    timeout_ms: int = 30_000) -> ProbeReport:
        """Run an explicit check. A session check can create vendor history."""
        _require_discovery()
        options = {"level": level, "cwd": os.fspath(cwd) if cwd is not None else None,
                   "timeoutMs": timeout_ms}
        return cast(ProbeReport, await _await(_sync(lambda: _native.probe_runtime(runtime, options))))

    @classmethod
    async def from_runtime(cls, runtime: Runtime, **options: Any) -> Agent:
        return await cls.spawn(runtime=runtime, **options)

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
    def capabilities(self) -> dict[str, bool]:
        return cast(dict[str, bool], _sync(lambda: self._native.get("capabilities")))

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

    async def load_session(self, id: str, cwd: str | os.PathLike[str] | None = None) -> Session:
        """Open a session and retain the initial ordered ACP replay in session.history."""
        if not isinstance(id, str) or not id:
            raise ValueError("load_session requires the native session ID")
        directory = os.getcwd() if cwd is None else os.fspath(cwd)
        if not directory:
            raise ValueError("load_session requires a valid workspace")
        handle = await _owned(_sync(lambda: self._native.load_session(id, os.path.abspath(directory))),
                              lambda h: h.control("close"))
        return Session(handle)

    async def list_sessions(self, *, cwd: str | os.PathLike[str] | None = None, cursor: str | None = None) -> Json:
        return await _await(self._native.list_sessions(os.fspath(cwd) if cwd is not None else None, cursor))

    async def authenticate(self, method_id: str) -> Json:
        return await _await(self._native.authenticate(method_id))

    async def shutdown(self) -> None:
        await _await(self._native.shutdown())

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
    @property
    def history(self) -> list[Json]:
        """Ordered session notifications from load_session, excluding later turns."""
        return cast(list[Json], _sync(lambda: self._native.get("history")))

    async def workbuddy(self, command: WorkBuddyCommand) -> Json:
        """Execute an explicit command on an attached WorkBuddy desktop task."""
        return await _await(self._native.workbuddy(command))

    async def workbuddy_history(self) -> AsyncIterator[list[Json]]:
        """Yield chronological pages, starting with the most recent page."""
        seen: set[str] = set()
        command: WorkBuddyCommand = {"action": "history"}
        while True:
            page = await self.workbuddy(command)
            yield page["items"]
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise RuntimeError("Repeated WorkBuddy history cursor")
            seen.add(cursor)
            command = {"action": "history", "beforeRequestId": cursor}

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

    async def start(self, input: Input) -> Turn:
        return Turn(await _owned(_sync(lambda: self._native.start(input, False)), lambda h: _stop(h)))

    async def enqueue(self, input: Input) -> Turn:
        return Turn(await _owned(_sync(lambda: self._native.start(input, True)), lambda h: _stop(h)))

    async def prompt(self, input: Input) -> Reply:
        turn = await self.start(input)
        try:
            text = "".join([event.text or "" async for event in turn])
            result = await turn.result()
            if result.status == "not_started":
                raise SdkError(result.reason or "Turn did not start", "NotStarted")
            return Reply(text, result.stop_reason or "", result.response or {})
        except BaseException:
            try:
                await _finish(_stop(turn._native))
            except Exception:
                pass
            raise

    async def compact(self) -> Turn:
        return Turn(await _owned(_sync(self._native.compact), lambda h: _stop(h)))

    async def command(self, name: str, args: str = "") -> Turn:
        return Turn(await _owned(_sync(lambda: self._native.command(name, args)), lambda h: _stop(h)))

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

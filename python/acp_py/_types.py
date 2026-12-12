"""Small typed envelopes; raw ACP payloads retain their native field names."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, TypedDict, TypeVar, Union

Json = dict[str, Any]
Input = Union[str, list[Json]]
PermissionDecision = Union[bool, Literal["allow-once", "reject-once"], dict[str, str]]


class ModelDefinition(TypedDict, total=False):
    id: str
    name: str
    context_window: int


class ProviderOptions(TypedDict, total=False):
    protocol: Literal["responses", "messages", "chat-completions"]
    base_url: str
    api_key_env: str
    api_key: str


@dataclass(frozen=True)
class Interaction:
    id: str
    session_id: str | None
    turn_id: str | None
    blocking: bool
    type: str
    request: Json


PermissionHandler = Callable[[Json], Union[PermissionDecision, Awaitable[PermissionDecision]]]
QuestionHandler = Callable[[Json], Union[Json, Awaitable[Json]]]
InteractionHandler = Callable[[Interaction], Union[PermissionDecision, Json, Awaitable[Union[PermissionDecision, Json]]]]


@dataclass(frozen=True)
class HookStats:
    dropped: int = 0
    timed_out: int = 0
    failed: int = 0
    skipped_updates: int = 0


@dataclass(frozen=True)
class ToolRecord:
    session_id: str
    turn_id: str
    tool_call_id: str
    name: str | None
    kind: str | None
    status: str | None
    input: Any
    output: Any
    content: list[Json]
    duration_ms: int | None
    title: str | None = None
    truncated: bool = False

    @classmethod
    def _from_record(cls, raw: Json) -> ToolRecord:
        return cls(raw["sessionId"], raw["turnId"], raw["toolCallId"], raw["name"],
                   raw["kind"], raw["status"], raw["input"], raw["output"],
                   raw["content"], raw["durationMs"], raw.get("title"), raw["truncated"])


ToolHandler = Callable[[ToolRecord], Union[None, Awaitable[None]]]
_Handler = TypeVar("_Handler", bound=ToolHandler)


PromptHandler = Callable[[list[Json]], Union[Input, None, Awaitable[Input | None]]]
_Prompt = TypeVar("_Prompt", bound=PromptHandler)


@dataclass(frozen=True)
class ToolRequest:
    """Tool decisions receive raw values even when redact_tools is enabled."""
    session_id: str
    turn_id: str
    tool_call_id: str
    name: str
    input: Json
    output: Any


class _Continue(TypedDict):
    action: Literal["continue"]


class _Deny(TypedDict):
    action: Literal["deny"]
    reason: str


class _ReplaceInput(TypedDict):
    action: Literal["replace_input"]
    input: Json


class _ReplaceOutput(TypedDict):
    action: Literal["replace_output"]
    output: Any


BeforeToolDecision = Union[_Continue, _Deny, _ReplaceInput]
AfterToolDecision = Union[_Continue, _ReplaceOutput]
BeforeToolHandler = Callable[[ToolRequest], Union[BeforeToolDecision, Awaitable[BeforeToolDecision]]]
AfterToolHandler = Callable[[ToolRequest], Union[AfterToolDecision, Awaitable[AfterToolDecision]]]
_Before = TypeVar("_Before", bound=BeforeToolHandler)
_After = TypeVar("_After", bound=AfterToolHandler)


class Hooks:
    """Observers run in registration order. Each event uses a snapshot of the list."""
    def __init__(self, *, run_sync_in_thread: bool = False) -> None:
        self.run_sync_in_thread = run_sync_in_thread
        self._handlers: dict[str, list[tuple[str | None, ToolHandler]]] = {"started": [], "finished": []}
        self._prompt: PromptHandler | None = None
        self._before: BeforeToolHandler | None = None
        self._after: AfterToolHandler | None = None

    def before_tool(self, handler: _Before) -> _Before:
        if not callable(handler):
            raise TypeError("before_tool requires a callable")
        self._before = handler
        return handler

    def after_tool(self, handler: _After) -> _After:
        if not callable(handler):
            raise TypeError("after_tool requires a callable")
        self._after = handler
        return handler

    def before_prompt(self, handler: _Prompt) -> _Prompt:
        if not callable(handler):
            raise TypeError("before_prompt requires a callable")
        self._prompt = handler
        return handler

    def on(self, phase: Literal["started", "finished"], *, name: str | None = None) -> Callable[[_Handler], _Handler]:
        if phase not in self._handlers:
            raise ValueError("unknown tool phase")
        def register(handler: _Handler) -> _Handler:
            if not callable(handler):
                raise TypeError("tool handler must be callable")
            self._handlers[phase].append((name, handler))
            return handler
        return register

    def remove(self, handler: ToolHandler) -> None:
        for observers in self._handlers.values():
            observers[:] = [item for item in observers if item[1] is not handler]

    def tool_started(self, handler: _Handler) -> _Handler:
        if not callable(handler):
            raise TypeError("tool_started requires a callable")
        self._handlers["started"].append((None, handler))
        return handler

    def tool_finished(self, handler: _Handler) -> _Handler:
        if not callable(handler):
            raise TypeError("tool_finished requires a callable")
        self._handlers["finished"].append((None, handler))
        return handler


class SpawnOptions(TypedDict, total=False):
    hooks: Hooks
    hook_timeout_ms: int
    hook_capacity: int
    max_tool_calls: int
    max_tool_bytes: int
    redact_tools: bool
    agent: str
    executable: str
    args: list[str]
    env: dict[str, str]
    offline: bool
    model: str
    models: list[ModelDefinition]
    provider: ProviderOptions
    thinking_effort: str
    mode: str
    approval_mode: str
    allow_url_elicitation: bool
    on_permission: PermissionHandler
    on_question: QuestionHandler
    on_interaction: InteractionHandler


@dataclass(frozen=True)
class State:
    status: str
    turn_id: str | None = None
    interactions: int | None = None
    method_id: str | None = None
    error: Any = None


@dataclass(frozen=True)
class Setting:
    id: str
    current: str
    options: list[Json]


@dataclass(frozen=True)
class SessionSettings:
    model: Setting | None
    thinking_effort: Setting | None
    mode: Setting | None
    approval_mode: Setting | None


@dataclass(frozen=True)
class ModelInfo:
    id: str
    name: str
    description: str | None = None
    group: str | None = None


@dataclass(frozen=True)
class ModelList:
    current: str
    models: list[ModelInfo]


@dataclass(frozen=True)
class Reply:
    text: str
    stop_reason: str
    response: Json
    tool_calls: list[ToolRecord] = field(default_factory=list)
    hook_stats: HookStats = field(default_factory=HookStats)


@dataclass(frozen=True)
class Outcome:
    status: str
    stop_reason: str | None = None
    response: Json | None = None
    reason: str | None = None


@dataclass(frozen=True)
class InteractionEvent:
    type: str
    interaction: Interaction | None = None
    resolution: Any = None
    data: Any = None


@dataclass(frozen=True)
class Event:
    session_id: str
    turn_id: str
    sequence: int
    type: str
    text: str | None = None
    thought: str | None = None
    update: Json | None = None
    interaction: InteractionEvent | None = None
    outcome: Outcome | None = None
    error: Json | None = None
    data: Any = None
    raw: Json = field(default_factory=dict, repr=False)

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

    @classmethod
    def _from_native(cls, raw: Json) -> ToolRecord:
        return cls(raw["sessionId"], raw["turnId"], raw["toolCallId"], raw["name"],
                   raw["kind"], raw["status"], raw["input"], raw["output"],
                   raw["content"], raw["durationMs"], raw.get("title"))


ToolHandler = Callable[[ToolRecord], Union[None, Awaitable[None]]]
_Handler = TypeVar("_Handler", bound=ToolHandler)


class Hooks:
    """Per-agent tool observers. Register one sync or async handler per phase."""
    def __init__(self) -> None:
        self._handlers: dict[str, ToolHandler] = {}

    def tool_started(self, handler: _Handler) -> _Handler:
        if not callable(handler):
            raise TypeError("tool_started requires a callable")
        self._handlers["started"] = handler
        return handler

    def tool_finished(self, handler: _Handler) -> _Handler:
        if not callable(handler):
            raise TypeError("tool_finished requires a callable")
        self._handlers["finished"] = handler
        return handler


class SpawnOptions(TypedDict, total=False):
    hooks: Hooks
    hook_timeout_ms: int
    hook_capacity: int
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

"""Small typed envelopes; raw ACP payloads retain their native field names."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, TypedDict, Union

Json = dict[str, Any]
Input = Union[str, list[Json]]
PermissionDecision = Union[bool, Literal["allow-once", "reject-once"], dict[str, str]]


Preference = Literal["desktopOnly", "preferDesktop", "cliOnly"]
ProbeLevel = Literal["version", "initialize", "session"]

Transport = Literal["auto", "desktop", "native", "kap", "wbipc", "codex-ws", "opencode-server", "codebuddy-ide", "dsh-bridge", "stream-json", "workbuddy-assistant", "doubao-work", "doubao-desktop"]


class _HistoryCursor(TypedDict, total=False):
    beforeRequestId: str

class _History(_HistoryCursor):
    action: Literal["history"]

class _Manage(TypedDict):
    action: Literal["status", "fork", "delete", "archive", "unarchive", "markRead", "pin", "unpin", "queue"]

class _Rename(TypedDict):
    action: Literal["rename"]
    title: str

class _Enqueue(TypedDict):
    action: Literal["enqueue"]
    text: str

class _Queued(TypedDict):
    action: Literal["cancelQueued", "promoteQueued"]
    queueId: str

class _Document(TypedDict):
    action: Literal["document"]
    section: Literal["files", "changes"]
    id: str

class _Catalog(TypedDict):
    action: Literal["catalog"]
    section: Literal["models", "customs", "experts", "skills", "connectors", "files", "changes", "automations", "spaces"]

class _Select(TypedDict):
    action: Literal["select"]
    setting: Literal["mode", "model", "expert", "thoughtLevel"]
    value: str

WorkBuddyCommand = _Document | _Catalog | _Select | _History | _Manage | _Rename | _Enqueue | _Queued

class ConnectionRoute(TypedDict):
    edition: str
    source: Literal["desktop", "bundled", "cli", "service"]
    protocol: str
    runtimeId: str | None
    login: Literal["desktop", "native", "oauth"]


class Runtime(TypedDict):
    id: str
    agent: str
    edition: str
    source: Literal["desktop", "path"]
    protocol: Literal["app-server", "claude-sdk", "acp"]
    executable: str
    realPath: str
    bundle: str | None
    variant: Literal["standard", "lite", "legacy-python"] | None
    interpreter: str | None


class DiscoveryIssue(TypedDict):
    edition: str
    path: str
    reason: str


class DesktopService(TypedDict):
    edition: Literal["doubao-work"]
    protocol: Literal["doubao-desktop"]
    bundle: str


class Discovery(TypedDict):
    desktopServices: list[DesktopService]
    runtimes: list[Runtime]
    issues: list[DiscoveryIssue]


class ProbeReport(TypedDict):
    runtimeId: str
    level: ProbeLevel
    checkedAtMs: int
    status: Literal["ok", "timeout", "authRequired", "unsupported", "rpcError", "busy",
                    "incompatible", "exited", "invalidConfig", "failed"]
    version: str | None
    protocolVersion: int | None
    capabilities: dict[str, bool] | None
    authentication: Literal["required", "unverified", "authenticated"]
    session: Literal["unknown", "created", "failed"]
    rpcCode: int | None
    execution: Literal["unknown"]
    desktopSync: Literal["unknown"]


class ModelDefinition(TypedDict, total=False):
    id: str
    name: str
    context_window: int


class ProviderOptions(TypedDict, total=False):
    protocol: Literal["responses", "messages", "chat-completions", "google"]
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


class SpawnOptions(TypedDict, total=False):
    runtime: Runtime
    transport: Literal["stream-json"]
    agent: str
    executable: str
    args: list[str]
    env: dict[str, str]
    offline: bool
    model: str
    models: list[ModelDefinition]
    provider: ProviderOptions
    opencode_provider: str
    opencode_config: str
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

"""Async ACP connection, ordered turn admission and lifetime of host requests."""
from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine
from weakref import WeakSet

from . import _providers
from ._codex import Codex
from ._rpc import FRAME_LIMIT, Rpc, SdkError, blocks, encode
from ._tools import Callback, Tracker, bounded_hook, consume, valid_decision
from ._types import Json


class Stream:
    def __init__(self) -> None:
        self.events: deque[Json] = deque(maxlen=256)
        self.ready = asyncio.Event()
        self.closed = False
        self.missed = 0

    def emit(self, item: Json) -> None:
        if len(self.events) == self.events.maxlen:
            self.missed += 1
        self.events.append(item)
        self.ready.set()

    def close(self) -> None:
        self.closed = True
        self.ready.set()

    async def read(self, count: int) -> list[Json]:
        while not self.closed and not self.events:
            self.ready.clear()
            await self.ready.wait()
        if self.missed:
            missed, self.missed = self.missed, 0
            raise SdkError(f"missed {missed} events", "Lagged", {"Lagged": missed})
        return [self.events.popleft() for _ in range(min(len(self.events), count))]

    async def next(self) -> Json | None:
        items = await self.read(1)
        return deepcopy(items[0]) if items else None


class PendingTurn:
    def __init__(self) -> None:
        self.task: asyncio.Task[Any] | None = None
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        if self.task:
            self.task.cancel()


class Agent:
    def __init__(self, config: Json, callback: Callback | None, observe: Callback | None,
                 prompt: Callable[[list[Json]], Awaitable[Any]] | None, before: Callback | None, after: Callback | None):
        self.config, self.callback, self.observe, self.prompt = config, callback, observe, prompt
        self.decisions = {"_session/before_tool": before, "_session/after_tool": after}
        self.controls = bool(before or after)
        self.timeout = float(config["hookTimeoutMs"]) / 1000
        self.info: Json = {}
        self.caps: Json = dict(toolEvents=None, toolResults=None, usage=None)
        self.auth: Any = "Unverified"
        self.sessions: dict[str, Session] = {}
        self.early: deque[tuple[str, Json]] = deque(maxlen=256)
        self.live: WeakSet[Stream] = WeakSet()
        self.interactions: dict[Any, Json] = {}
        self.requests: dict[Any, tuple[Turn | None, asyncio.Task[None], bool]] = {}
        self.host_id = 0
        self.codex: Codex | None = None
        self.rpc: Rpc
        self.launch: _providers.Launch
        self.shutdown_task: asyncio.Task[None] | None = None
        self.jobs: set[asyncio.Task[None]] = set()

    def background(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coroutine)
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)
        task.add_done_callback(consume)
        return task

    async def start(self) -> Agent:
        if self.config["allowUrlElicitation"] and not self.callback:
            raise SdkError("URL elicitation requires a handler", "Unsupported")
        self.launch = await _providers.prepare(self.config, self.controls)
        try:
            child = await asyncio.create_subprocess_exec(
                *self.launch.argv, env=self.launch.env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=os.name == "posix", limit=FRAME_LIMIT + 1)
        except OSError as exc:
            self.launch.cleanup()
            raise SdkError(str(exc), "Io") from exc
        native = self.config.get("agent") == "codex"
        self.rpc = Rpc(child, self.receive, self.disconnected, native)
        if native:
            self.codex = Codex(self.rpc, self.update)
        caps: Json = {"session": {"compaction": {}, "notices": {}}}
        if self.callback:
            caps["elicitation"] = {"form": {}}
            if self.config.get("allowUrlElicitation"):
                caps["elicitation"]["url"] = {}
        params: Json = dict(protocolVersion=1, clientInfo={"name": "acp-local-py", "version": "0.2.0"},
                            clientCapabilities=caps)
        if self.controls:
            params["_meta"] = {"toolHooks": dict(version=1, before=bool(self.decisions["_session/before_tool"]),
                                                after=bool(self.decisions["_session/after_tool"]),
                                                timeoutMs=self.config["hookTimeoutMs"])}
        try:
            try:
                self.info = await asyncio.wait_for(self.call("initialize", params), 60)
            except asyncio.TimeoutError as exc:
                raise SdkError("agent initialization exceeded 60 seconds", "InitializeTimeout") from exc
            if self.info.get("protocolVersion") != 1:
                raise SdkError("unsupported ACP version", "Unsupported")
            meta = self.info.get("_meta") or {}
            hooks = meta.get("toolHooks") or {}
            for phase, field in [("before", "toolInterception"), ("after", "toolOutputReplacement")]:
                self.caps[field] = hooks.get("version") == 1 and hooks.get(phase) is True
                if self.decisions[f"_session/{phase}_tool"] and not self.caps[field]:
                    raise SdkError(f"{phase}_tool requires toolHooks v1", "Unsupported")
            agent = self.info.get("agentCapabilities", {})
            self.features = agent.get("sessionCapabilities", {})
            history = agent.get("loadSession", False)
            self.caps.update(history=history, resume=history or self.features.get("resume") is not None,
                             list=self.features.get("list") is not None, close=self.features.get("close") is not None,
                             steer=(meta.get("steering") or {}).get("supported") is True)
            return self
        except BaseException:
            await self.shutdown()
            raise

    async def call(self, method: str, params: Json) -> Json:
        try:
            if self.codex:
                return await self.codex.call(method, params)
            return await self.rpc.request(method, params)
        except SdkError as exc:
            if (exc.code == "Rpc" and isinstance(exc.details["Rpc"], dict)
                    and exc.details["Rpc"].get("code") == -32000 and self.auth == "Unverified"):
                self.auth = "Required"
            raise

    def lifecycle(self) -> Stream:
        stream = Stream()
        self.live.add(stream)
        stream.emit({"type": "agent_closed" if self.rpc.closed else "agent_ready"})
        if self.rpc.closed:
            stream.close()
        return stream

    def notify(self, kind: str, **data: Any) -> None:
        for stream in self.live:
            stream.emit(dict(type=kind, **data))
            if kind == "agent_closed":
                stream.close()

    def disconnected(self, error: SdkError) -> None:
        self.auth = "Closed"
        if self.codex:
            self.codex.disconnect(error)
        for session in self.sessions.values():
            session.changed.set()
        for key in list(self.requests):
            self.expire(key, "Disconnected")
        self.notify("agent_closed")
        self.launch.cleanup()

    async def shutdown(self) -> None:
        if not self.shutdown_task:
            self.shutdown_task = asyncio.create_task(self._shutdown())
        await asyncio.shield(self.shutdown_task)

    async def _shutdown(self) -> None:
        unexpected = self.rpc.closed
        if self.config.get("agent") == "claude" and not unexpected:
            try:
                await asyncio.wait_for(self.call("_agent/close", {}), 5)
            except (SdkError, asyncio.TimeoutError):
                pass
        await asyncio.shield(self.rpc.stop())
        if unexpected and self.rpc.child.returncode:
            raise SdkError(f"agent exited with {self.rpc.child.returncode}", "AgentExited")

    def get(self, field: str) -> Any:
        if field == "pendingInteractions":
            return deepcopy(list(self.interactions.values()))
        return deepcopy({"info": self.info, "capabilities": self.caps, "closed": self.rpc.closed,
                         "authMethods": self.info.get("authMethods", []), "authentication": self.auth}[field])

    def stderr(self) -> str:
        return self.rpc.tail.decode(errors="replace")

    async def authenticate(self, method: str) -> Json:
        if not any(m["id"] == method for m in self.info.get("authMethods", [])):
            raise SdkError("unknown authentication method", "Unsupported")
        if isinstance(self.auth, dict) and "Authenticating" in self.auth:
            raise SdkError("already authenticating", "Busy")
        self.auth = {"Authenticating": {"method_id": method}}
        try:
            response = await self.call("authenticate", {"methodId": method})
            self.auth = "Authenticated"
            return response
        except BaseException as exc:
            self.auth = "Closed" if self.rpc.closed else {"Failed": {"method_id": method, "error": str(exc)}}
            raise

    async def list_sessions(self, cwd: str | None, cursor: str | None) -> Json:
        if not self.caps["list"]:
            raise SdkError("session/list", "Unsupported")
        params: Json = {}
        if cwd is not None:
            params["cwd"] = os.path.abspath(cwd)
        if cursor is not None:
            params["cursor"] = cursor
        return await self.call("session/list", params)

    async def resume(self, sid: str, options: Json) -> Session:
        return await self.session(options, sid)

    async def session(self, options: Json, sid: str | None = None) -> Session:
        resume = sid is not None
        if resume and not self.caps["resume"]:
            raise SdkError("resume", "Unsupported")
        if sid in self.sessions:
            raise SdkError("session already attached", "Busy")
        capacity = options.get("queueCapacity", 32)
        if type(capacity) is not int or capacity < 0:
            raise SdkError("invalid queue capacity", "InvalidConfig")
        params: Json = dict(cwd=str(Path(options["cwd"]).absolute()), mcpServers=options.get("mcpServers", []))
        if "meta" in options:
            params["_meta"] = options["meta"]
        method = "session/new"
        if sid is not None:
            params["sessionId"] = sid
            method = "session/resume" if self.features.get("resume") is not None else "session/load"
        data = await self.call(method, params)
        sid = sid or data.get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise SdkError("missing session ID", "Json")
        if sid in self.sessions:
            raise SdkError("session already attached", "Busy")
        session = Session(self, sid, capacity, data)
        self.sessions[sid] = session
        for key, update in list(self.early):
            if key == sid:
                session.update(update)
        self.early = deque((item for item in self.early if item[0] != sid), maxlen=256)
        defaults = {} if resume else self.config
        try:
            for kind, value in [("model", options.get("model", defaults.get("model"))),
                                ("thinking_effort", defaults.get("thinkingEffort")),
                                ("approval_mode", defaults.get("approvalMode")), ("mode", defaults.get("mode"))]:
                if value and not (kind == "approval_mode" and defaults.get("agent") == "opencode"):
                    await session.configure(kind, "", value)
        except BaseException:
            try:
                await session.close()
            except SdkError:
                self.sessions.pop(sid, None)
            raise
        self.notify("session_started", sessionId=sid, resumed=resume)
        return session

    async def filter(self, value: Any) -> list[Json]:
        if self.rpc.closed:
            raise SdkError("agent is closed", "Closed")
        items = blocks(value)
        if self.prompt:
            try:
                result = await bounded_hook(self.prompt(items), self.timeout)
                if result is None:
                    raise ValueError()
                items = blocks(result)
            except Exception as exc:
                raise SdkError("prompt rejected by before_prompt", "PromptRejected") from exc
        return items

    def update(self, sid: str, update: Json) -> None:
        kind = update["sessionUpdate"]
        if kind in ("tool_call", "tool_call_update"):
            self.caps["toolEvents"] = True
            if update.get("rawOutput") is not None or update.get("content"):
                self.caps["toolResults"] = True
        if kind == "usage_update":
            self.caps["usage"] = True
        if sid in self.sessions:
            self.sessions[sid].update(update)
        else:
            self.early.append((sid, update))

    def receive(self, frame: Json) -> None:
        if self.codex:
            frame = self.codex.translate(frame)
            if not frame:
                return
        method, params = frame["method"], frame.get("params", {})
        if method == "session/update":
            self.update(params["sessionId"], params["update"])
        elif method == "$/cancel_request":
            self.expire(params.get("requestId"), "Cancelled")
        elif method == "elicitation/complete":
            for session in self.sessions.values():
                if session.current:
                    session.current.emit("interaction", interaction={"ElicitationComplete": params})
        elif "id" in frame:
            self.host(frame["id"], method, params)

    def host(self, key: Any, method: str, params: Json) -> None:
        sid = params.get("sessionId")
        session = self.sessions.get(sid or "")
        turn = session.current if session else None
        decision = method in self.decisions
        if key in self.requests or (decision and sum(req[2] for req in self.requests.values()) >= self.config["hookCapacity"]):
            self.background(self.rpc.send(dict(id=key, error=dict(code=-32603, message="busy"))))
            return
        if not decision and method in ("session/request_permission", "elicitation/create"):
            self.host_id += 1
            permission = method == "session/request_permission"
            delivery = ((params.get("_meta") or {}).get("codex") or {}).get("delivery")
            item = dict(id=str(self.host_id), session_id=sid, turn_id=turn.uid if turn else None,
                        blocking=permission or delivery != "async",
                        kind={"Permission" if permission else "Elicitation": params})
            self.interactions[key] = item
            if turn:
                turn.emit("interaction", interaction={"Requested": item})
        task = self.background(self.respond(key, method, params, turn))
        self.requests[key] = (turn, task, decision)

    def expire(self, key: Any, resolution: Any) -> None:
        entry = self.requests.pop(key, None)
        if not entry:
            return
        turn, task, _ = entry
        if task != asyncio.current_task():
            task.cancel()
        item = self.interactions.pop(key, None)
        if item and turn:
            turn.emit("interaction", interaction={"Resolved": dict(interaction=item, resolution=resolution)})

    def expire_turn(self, turn: Turn, cancelled: bool) -> None:
        for key, (owner, _, decision) in list(self.requests.items()):
            if owner is turn and (decision or cancelled or self.interactions.get(key, {}).get("blocking")):
                self.expire(key, "Cancelled" if cancelled else "Expired")

    async def respond(self, key: Any, method: str, params: Json, turn: Turn | None) -> None:
        resolution: Any = "Answered"
        try:
            if method in self.decisions:
                fn = self.decisions[method]
                before = method == "_session/before_tool"
                if (not fn or not turn or turn.cancelled or turn.finished or params.get("turnId") != turn.uid
                        or not isinstance(params.get("input"), dict) or not params.get("name")
                        or not params.get("toolCallId") or (not before and "output" not in params)):
                    raise ValueError()
                request = dict(params)
                if before:
                    request["output"] = None
                result = await bounded_hook(fn(request), self.timeout)
                if not valid_decision(result, before) or turn.cancelled or turn.finished:
                    raise ValueError()
            elif key in self.interactions:
                item = self.interactions[key]
                permission = method == "session/request_permission"
                if params.get("mode") == "url" and not self.config["allowUrlElicitation"]:
                    raise ValueError()
                answer: Any = False if permission else {"action": "cancel"}
                if self.callback:
                    answer = await self.callback(deepcopy(item))
                if permission:
                    kind = "allow_once" if answer is True or answer == "allow-once" else "reject_once"
                    selected = next((o["optionId"] for o in params["options"] if
                                     (o["optionId"] == answer.get("optionId") if isinstance(answer, dict)
                                      else o.get("kind") == kind)), None)
                    result = {"outcome": {"outcome": "selected", "optionId": selected} if selected is not None
                              else {"outcome": "cancelled"}}
                elif isinstance(answer, dict) and answer.get("action") in ("accept", "decline", "cancel"):
                    result = answer
                else:
                    raise ValueError()
            else:
                raise SdkError("unknown host request", "Unsupported")
            if self.codex:
                result = self.codex.answer(method, params, result)
            reply = dict(id=key, result=result)
            if len(encode(reply)) > FRAME_LIMIT - 64:
                raise ValueError()
        except Exception as exc:
            resolution = {"Failed": "host callback failed"}
            if method == "_session/before_tool":
                reply = dict(id=key, result=dict(action="deny", reason="Tool hook failed or was cancelled"))
            elif self.codex:
                reply = dict(id=key, result=self.codex.answer(method, params, {}))
            else:
                code = -32601 if isinstance(exc, SdkError) else -32603
                reply = dict(id=key, error=dict(code=code, message="host request failed"))
        if key in self.requests and self.requests[key][1] == asyncio.current_task():
            self.expire(key, resolution)
            await self.rpc.send(reply)


def choices(option: Json) -> list[Json]:
    return [dict(id=item["value"], name=item.get("name", item["value"]),
                 description=item.get("description"), group=group.get("group"))
            for group in option.get("options", []) for item in group.get("options", [group])]


class Session:
    def __init__(self, agent: Agent, sid: str, capacity: int, data: Json):
        self.agent, self.sid, self.capacity = agent, sid, capacity
        self.config = data.get("configOptions") or []
        self.modes = data.get("modes") or {}
        self.revision = 0
        self.changed = asyncio.Event()
        self.metadata: Json = dict(usage=None, plan=None, commands=[])
        self.sequence = self.counter = self.controls = 0
        self.current: Turn | None = None
        self.queue: deque[Turn] = deque()
        self.closed = False
        self.closing: asyncio.Task[None] | None = None

    def id(self) -> str:
        return self.sid

    def update(self, data: Json) -> None:
        kind = data["sessionUpdate"]
        turn = self.current
        if kind == "available_commands_update":
            self.metadata["commands"] = data["availableCommands"]
        elif kind == "config_option_update":
            self.config = data["configOptions"]
            self.revision += 1
            self.changed.set()
        elif kind == "current_mode_update":
            self.modes["currentModeId"] = data["currentModeId"]
            self.revision += 1
            self.changed.set()
        elif kind in ("usage_update", "plan"):
            value = {k: v for k, v in data.items() if k != "sessionUpdate"}
            self.metadata["plan" if kind == "plan" else "usage"] = value
            if kind == "usage_update" and turn:
                turn.notify("usage_updated", usage=value)
        if not turn or turn.finished:
            return
        if kind in ("tool_call", "tool_call_update"):
            turn.tracker.update(data)
        if kind == "compaction_update":
            turn.compactions[data.get("compactionId", "")] = data["status"]
        if kind in ("agent_message_chunk", "agent_thought_chunk") and data.get("content", {}).get("type") == "text":
            key = "text" if kind == "agent_message_chunk" else "thought"
            turn.emit(key, update=data, **{key: data["content"]["text"]})
        else:
            turn.emit("update", update=data)

    def pending(self) -> list[Json]:
        return [i for i in self.agent.interactions.values() if i["session_id"] == self.sid]

    def get(self, field: str) -> Any:
        if field == "settings":
            return deepcopy(self.settings())
        if field == "queue":
            return [t.uid for t in self.queue]
        if field == "pendingInteractions":
            return deepcopy(self.pending())
        if field == "state":
            if self.closed or self.agent.rpc.closed:
                return "Closed"
            if self.closing:
                return "Closing"
            if self.current:
                state = self.current.state()
                return {"Running": {"turn_id": self.current.uid}} if state in ("Submitted", "Finished") else state
            waiting = sum(1 for i in self.pending() if i["blocking"])
            if waiting:
                return {"Waiting": dict(interactions=waiting)}
            return "Updating" if self.controls else "Idle"
        return deepcopy(self.metadata[field])

    def settings(self) -> Json:
        def find(ids: list[str], category: str = "") -> Json | None:
            available = [o for o in self.config if o.get("type") == "select"]
            option = next((o for name in ids for o in available if o["id"] == name), None)
            if option is None and category:
                option = next((o for o in available if o.get("category") == category), None)
            if option is None:
                return None
            return dict(id=option["id"], current=option["currentValue"],
                        options=[{k: v for k, v in item.items() if k != "group"} for item in choices(option)])
        mode = find(["collaboration_mode", "mode"], "mode")
        if mode is None and "availableModes" in self.modes:
            mode = dict(id="mode", current=self.modes["currentModeId"], options=self.modes["availableModes"])
        approval = find(["approval_mode", "permission_mode", "mode"]) or mode
        if approval and approval["id"] not in ("approval_mode", "permission_mode") and not any(
                o["id"] in ("agent-full-access", "bypassPermissions", "workspace-write", "acceptEdits")
                for o in approval["options"]):
            approval = None
        return dict(model=find(["model"], "model"), mode=mode, approval_mode=approval,
                    thinking_effort=find(["reasoning_effort", "effort", "thinking_effort"], "thought_level"))

    def models(self) -> Json:
        selector = self.settings()["model"]
        if not selector:
            raise SdkError("agent has no model selector", "Unsupported")
        return deepcopy(dict(current=selector["current"], models=choices(next(
            option for option in self.config if option["id"] == selector["id"]))))

    def check(self) -> None:
        if self.closed or self.agent.rpc.closed:
            raise SdkError("session closed", "Closed")
        if self.closing or (self.controls and not self.current):
            raise SdkError("session busy", "Busy")

    async def configure(self, kind: str, key: str, value: str) -> Any:
        self.check()
        if self.current or self.controls:
            raise SdkError("session busy", "Busy")
        if kind != "config":
            settings = self.settings()
            aliases = {"ask": ["read-only", "default"], "auto": ["agent"],
                       "yolo": ["agent-full-access", "bypassPermissions"], "accept-edits": ["acceptEdits", "workspace-write"]}
            if kind == "mode" and value in aliases:
                kind = "approval_mode"
            setting = settings[kind]
            if not setting:
                raise SdkError(f"no {kind} selector", "Unsupported")
            ids = [item["id"] for item in setting["options"]]
            if kind == "model":
                value = _providers.model_id(self.agent.config, value)
            if kind == "approval_mode":
                value = next((v for v in aliases.get(value, []) if v in ids), value)
            if kind == "mode" and value not in ids:
                if value == "build" and "default" in ids:
                    value = setting["current"] if setting == settings["approval_mode"] and setting["current"] != "plan" else "default"
                elif settings["approval_mode"]:
                    return await self.configure("approval_mode", "", value)
            if value not in ids:
                raise SdkError(f"unknown {kind}: {value}", "UnknownModel" if kind == "model" else "Unsupported")
            key = setting["id"]
        self.controls += 1
        revision = self.revision
        legacy = key == "mode" and bool(self.modes) and not any(o["id"] == key for o in self.config)

        def matches() -> bool:
            if legacy:
                return bool(self.modes.get("currentModeId") == value)
            return any(o["id"] == key and o.get("currentValue") == value for o in self.config)

        async def confirm() -> None:
            while not matches():
                if self.agent.rpc.closed:
                    raise SdkError("agent disconnected", "Closed")
                self.changed.clear()
                await self.changed.wait()

        try:
            if legacy:
                result = await self.agent.call("session/set_mode", dict(sessionId=self.sid, modeId=value))
            else:
                result = await self.agent.call("session/set_config_option", dict(sessionId=self.sid, configId=key, value=value))
            # A notification may precede a stale response or arrive after it.
            if self.revision == revision or not matches():
                self.config = result.get("configOptions", self.config)
                self.modes = result.get("modes", self.modes)
            if kind != "config":
                try:
                    await asyncio.wait_for(confirm(), 5)
                except asyncio.TimeoutError as exc:
                    raise SdkError("agent did not confirm setting", "Unsupported") from exc
                if not legacy:
                    result["configOptions"] = self.config
            return deepcopy(result)
        finally:
            self.controls -= 1

    async def start(self, value: Any, queue: bool, collect: bool, pending: PendingTurn,
                    compact: bool = False) -> Turn:
        pending.task = asyncio.current_task()
        if pending.cancelled:
            raise asyncio.CancelledError()
        prompt = await self.agent.filter(value)
        if pending.cancelled:
            raise asyncio.CancelledError()
        self.check()
        if self.current and not queue:
            raise SdkError("session busy", "Busy")
        if self.current and len(self.queue) >= self.capacity:
            raise SdkError("input queue full", "QueueFull")
        self.counter += 1
        turn = Turn(self, str(self.counter), prompt, collect, compact)
        if self.current:
            self.queue.append(turn)
            turn.emit("queued")
            turn.notify("turn_queued")
        else:
            turn.launch()
        return turn

    async def command(self, name: str, args: str, pending: PendingTurn) -> Turn:
        if not any(c["name"] == name for c in self.metadata["commands"]):
            raise SdkError("unknown command", "Unsupported")
        return await self.start("/" + name + (" " + args if args else ""), False, False, pending, name == "compact")

    async def compact(self, pending: PendingTurn) -> Turn:
        return await self.command("compact", "", pending)

    def clear(self) -> None:
        while self.queue:
            self.queue.popleft().skip()

    def advance(self) -> None:
        if not self.current or not self.current.done.is_set() or self.controls:
            return
        turn, self.current = self.current, None
        if turn.cancelled or turn.error or self.closing or self.agent.rpc.closed:
            self.clear()
        elif self.queue:
            self.queue.popleft().launch()

    async def control(self, op: str) -> None:
        if op == "close":
            await self.close()
        if op in ("clear_queue", "cancel_all"):
            self.clear()
        if op in ("cancel", "cancel_all") and self.current:
            await self.current.cancel()

    async def close(self) -> None:
        if self.closed:
            return
        if not self.agent.caps["close"]:
            raise SdkError("session close unsupported", "Unsupported")
        if not self.closing:
            if self.controls:
                raise SdkError("session busy", "Busy")
            self.closing = asyncio.create_task(self._close())
        await asyncio.shield(self.closing)

    async def _close(self) -> None:
        try:
            self.clear()
            if self.current:
                turn = self.current
                await turn.cancel()
                await turn.done.wait()
            for key, item in list(self.agent.interactions.items()):
                if item["session_id"] == self.sid:
                    self.agent.expire(key, "Cancelled")
            await self.agent.call("session/close", dict(sessionId=self.sid))
            self.closed = True
            self.agent.sessions.pop(self.sid, None)
            self.agent.notify("session_closed", sessionId=self.sid)
        finally:
            self.closing = None


class Turn:
    def __init__(self, session: Session, uid: str, prompt: list[Json], collect: bool, compact: bool):
        self.session, self.uid, self.prompt = session, uid, prompt
        self.agent = session.agent
        self.tracker = Tracker(session.sid, uid, self.agent.config, self.agent.observe, collect)
        self.stream = Stream()
        self.done = asyncio.Event()
        self.submitted = asyncio.Event()
        self.cancelled = self.finished = False
        self.compact = compact
        self.compactions: dict[str, str] = {}
        self.error: SdkError | None = None
        self.outcome: Json = {}

    def id(self) -> str:
        return self.uid

    def emit(self, kind: str, **data: Any) -> None:
        if not self.stream.closed:
            self.session.sequence += 1
            self.stream.emit(dict(type=kind, sequence=self.session.sequence, sessionId=self.session.sid,
                                  turnId=self.uid, **data))

    def notify(self, kind: str, **data: Any) -> None:
        self.agent.notify(kind, sessionId=self.session.sid, turnId=self.uid, **data)

    def launch(self) -> None:
        self.session.current = self
        self.emit("submitted")
        self.notify("turn_started")
        self.agent.background(self.run())

    async def run(self) -> None:
        params: Json = dict(sessionId=self.session.sid, prompt=self.prompt)
        self.prompt = []
        if self.agent.controls:
            params["_meta"] = {"toolTurnId": self.uid}
        self.submitted.set()
        try:
            response = await self.agent.call("session/prompt", params)
            reason = response.get("stopReason")
            if not isinstance(reason, str):
                raise SdkError("missing stop reason", "Json")
            self.cancelled |= reason == "cancelled"
            self.outcome = dict(status="cancelled" if reason == "cancelled" else "completed",
                                stopReason=reason, response=response)
        except Exception as error:
            self.error = error if isinstance(error, SdkError) else SdkError(str(error), "Io")
        self.finished = True
        self.agent.expire_turn(self, self.cancelled)
        await self.tracker.drain()
        if self.error:
            self.notify("turn_error", error=self.error.details)
            self.emit("finished", error=dict(message=str(self.error), native=self.error.details))
        else:
            self.notify("turn_finished", stopReason=self.outcome["stopReason"])
            self.emit("finished", outcome=self.outcome)
        self.stream.close()
        self.done.set()
        self.session.advance()

    def skip(self) -> None:
        self.finished = True
        self.outcome = dict(status="not_started", reason="cancelled before submission")
        self.notify("turn_skipped", reason=self.outcome["reason"])
        self.emit("finished", outcome=self.outcome)
        self.stream.close()
        self.done.set()

    async def cancel(self) -> None:
        if self.finished or self.cancelled:
            return
        if self in self.session.queue:
            self.session.queue.remove(self)
            self.skip()
        elif self.session.current is self:
            self.cancelled = True
            self.agent.expire_turn(self, True)
            await asyncio.shield(self.agent.background(self._cancel()))

    async def _cancel(self) -> None:
        await self.submitted.wait()
        if self.session.current is self and not self.finished:
            if self.agent.codex:
                await self.agent.codex.cancel(self.session.sid)
            else:
                await self.agent.rpc.send(dict(method="session/cancel", params=dict(sessionId=self.session.sid)))

    async def steer(self, text: str) -> Json:
        if not self.agent.caps["steer"]:
            raise SdkError("steering unsupported", "Unsupported")
        prompt = await self.agent.filter(text)
        if self.session.current is not self or self.finished or self.cancelled:
            raise SdkError("no active turn", "NoActiveTurn")
        self.session.controls += 1
        try:
            await self.submitted.wait()
            result = await self.agent.call("_session/steering", dict(sessionId=self.session.sid, prompt=prompt,
                                                                      _meta={"steering": {"idleBehavior": "promptRequired"}}))
            if result.get("outcome") == "promptRequired":
                raise SdkError("no active turn", "NoActiveTurn")
            if result.get("outcome") != "injected":
                raise SdkError("steer rejected", "Rpc", {"Rpc": result})
            self.emit("steer", data=result)
            return result
        finally:
            self.session.controls -= 1
            self.session.advance()

    def state(self) -> Any:
        if self.finished:
            return "Finished"
        if self.agent.rpc.closed:
            return "Disconnected"
        if self.session.current is not self:
            return "Queued"
        if self.cancelled:
            return "Cancelling"
        waiting = sum(1 for i in self.session.pending() if i["turn_id"] == self.uid and i["blocking"])
        if waiting:
            return {"Waiting": {"turn_id": self.uid, "interactions": waiting}}
        if self.compact or "in_progress" in self.compactions.values():
            return "Compacting"
        return "Submitted"

    async def result(self) -> Json:
        await self.done.wait()
        if self.error:
            raise self.error
        return deepcopy(self.outcome)

    def next_events(self) -> asyncio.Task[list[Json]]:
        return asyncio.create_task(self._batch())

    async def _batch(self) -> list[Json]:
        return deepcopy(await self.stream.read(64))

    def tool_calls(self) -> list[Json]:
        return deepcopy(list(self.tracker.records.values())) if self.tracker.collect else []

    def hook_stats(self) -> Json:
        return self.tracker.stats.copy()

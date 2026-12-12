"""Translate the Codex app-server protocol into the same session and turn interface as ACP."""
from __future__ import annotations

import asyncio
from typing import Callable

from ._rpc import Rpc, SdkError
from ._types import Json


class Codex:
    def __init__(self, rpc: Rpc, update: Callable[[str, Json], None]):
        self.rpc, self.update = rpc, update
        self.models: list[Json] = []
        self.sessions: dict[str, Json] = {}
        self.active: dict[str, asyncio.Future[Json]] = {}
        self.ids: dict[str, str] = {}
        self.cancelling: set[str] = set()

    def disconnect(self, error: SdkError) -> None:
        for result in self.active.values():
            if not result.done():
                result.set_exception(error)

    def config(self, sid: str) -> Json:
        data = self.sessions[sid]
        models = {m["id"]: m.get("displayName", m["id"]) for m in self.models}
        models.setdefault(data["model"], data["model"])
        model = next((m for m in self.models if m["id"] == data["model"]), {})
        choices = dict(model=list(models), mode=["read-only", "workspace-write", "agent", "agent-full-access"],
                       collaboration_mode=["default", "plan"],
                       reasoning_effort=[e["reasoningEffort"] for e in model.get("supportedReasoningEfforts", [])])
        return dict(sessionId=sid, configOptions=[
            dict(id=k, type="select", name=k, currentValue=data[k], options=[
                dict(value=v, name=models[v] if k == "model" else v) for v in items])
            for k, items in choices.items() if items])

    async def call(self, method: str, p: Json) -> Json:
        request = self.rpc.request
        sid = p.get("sessionId", "")
        if method == "initialize":
            await request(method, dict(clientInfo=p["clientInfo"], capabilities=dict(experimentalApi=True)))
            await self.rpc.send(dict(method="initialized"))
            self.models = (await request("model/list", {}))["data"]
            return dict(protocolVersion=1, agentInfo=dict(name="codex-native", version="app-server"), authMethods=[],
                        agentCapabilities=dict(loadSession=True, sessionCapabilities=dict(resume={}, list={}, close={})),
                        _meta=dict(steering=dict(supported=True)))
        if method in ("session/new", "session/resume"):
            if p.get("mcpServers") or p.get("_meta"):
                raise SdkError("per-session Codex MCP or metadata unsupported", "Unsupported")
            args = dict(cwd=p["cwd"], approvalPolicy="on-request", sandbox="read-only")
            if sid:
                args.update(threadId=sid, excludeTurns=True)
            response = await request("thread/resume" if sid else "thread/start", args)
            sid = response["thread"]["id"]
            self.sessions[sid] = dict(cwd=p["cwd"], model=response["model"], mode="read-only",
                                      reasoning_effort=response.get("reasoningEffort") or "low",
                                      collaboration_mode=(response.get("collaborationMode") or {}).get("mode", "default"))
            self.update(sid, dict(sessionUpdate="available_commands_update", availableCommands=[
                dict(name="compact", description="Native Codex context compaction")]))
            return self.config(sid)
        if method == "session/set_config_option":
            data, key, value = self.sessions[sid], p["configId"], p["value"]
            args = {"threadId": sid}
            if key == "mode":
                if value not in ("read-only", "workspace-write", "agent", "agent-full-access"):
                    raise SdkError("unknown Codex approval mode", "Unsupported")
                full = value == "agent-full-access"
                args.update(sandboxPolicy=({"type": "dangerFullAccess"} if full else {"type": "readOnly"}
                                           if value == "read-only" else dict(type="workspaceWrite", writableRoots=[data["cwd"]], networkAccess=False)),
                            approvalPolicy="never" if full else "on-request", approvalsReviewer="auto_review" if value == "agent" else "user")
            elif key == "collaboration_mode":
                args["collaborationMode"] = dict(mode=value, settings=dict(model=data["model"], reasoning_effort=data["reasoning_effort"], developer_instructions=None))
            elif key in ("model", "reasoning_effort"):
                args["model" if key == "model" else "effort"] = value
            else:
                raise SdkError("unknown Codex setting", "Unsupported")
            await request("thread/settings/update", args)
            data[key] = value
            return self.config(sid)
        if method == "session/prompt":
            done: asyncio.Future[Json] = asyncio.get_running_loop().create_future()
            self.active[sid] = done
            try:
                if p["prompt"] and p["prompt"][0].get("text") == "/compact":
                    result = await request("thread/compact/start", dict(threadId=sid))
                else:
                    result = await request("turn/start", dict(threadId=sid, input=p["prompt"]))
                if result.get("turn"):
                    self.ids[sid] = result["turn"]["id"]
                if sid in self.cancelling and not done.done():
                    await self.cancel(sid)
                return await done
            finally:
                if done.done() and not done.cancelled():
                    done.exception()
                self.active.pop(sid, None)
                self.ids.pop(sid, None)
                self.cancelling.discard(sid)
        if method == "_session/steering":
            if sid not in self.ids:
                raise SdkError("no active turn", "NoActiveTurn")
            await request("turn/steer", dict(threadId=sid, expectedTurnId=self.ids[sid], input=p["prompt"]))
            return {"outcome": "injected"}
        if method == "session/list":
            result = await request("thread/list", dict(cursor=p.get("cursor")))
            return dict(sessions=[dict(sessionId=t["id"], cwd=t["cwd"], title=t.get("name")) for t in result["data"]],
                        nextCursor=result.get("nextCursor"))
        if method == "session/close":
            await request("thread/unsubscribe", dict(threadId=sid))
            self.sessions.pop(sid, None)
            return {}
        raise SdkError(method, "Unsupported")

    async def cancel(self, sid: str) -> None:
        if sid not in self.ids:
            self.cancelling.add(sid)
        else:
            self.cancelling.discard(sid)
            await self.rpc.request("turn/interrupt", dict(threadId=sid, turnId=self.ids[sid]))

    def translate(self, frame: Json) -> Json:
        method, p = frame["method"], frame.get("params", {})
        sid = p.get("threadId", "")
        if "id" in frame:
            if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                return dict(id=frame["id"], method="session/request_permission", params=dict(
                    sessionId=sid, toolCall=dict(toolCallId=p["itemId"], title=p.get("command") or p.get("reason") or "Codex approval",
                                                 status="pending", kind="execute", rawInput=p),
                    options=[dict(optionId="allow", name="Allow once", kind="allow_once"),
                             dict(optionId="reject", name="Reject once", kind="reject_once")]))
            if method == "item/tool/requestUserInput":
                props = {q["id"]: dict(type="string", title=q.get("header"), description=q.get("question"),
                                       **({"enum": [o["label"] for o in q["options"]]} if q.get("options") else {})) for q in p["questions"]}
                return dict(id=frame["id"], method="elicitation/create", params=dict(sessionId=sid, mode="form",
                            message="Codex requests input", requestedSchema=dict(type="object", properties=props),
                            _meta=dict(codex=dict(delivery="async" if p.get("isBlocking") is False else "blocking"))))
            return frame
        if not sid:
            return {}
        if method == "turn/started":
            self.ids[sid] = p["turn"]["id"]
        elif method in ("turn/completed", "thread/compacted"):
            if method == "thread/compacted":
                self.update(sid, dict(sessionUpdate="compaction_update", compactionId=p.get("turnId"), status="completed", native=p))
            done = self.active.get(sid)
            status = p.get("turn", {}).get("status")
            if done and not done.done():
                if status == "failed":
                    done.set_exception(SdkError(str(p["turn"].get("error")), "Io"))
                else:
                    done.set_result(dict(stopReason="cancelled" if status == "interrupted" else "end_turn"))
        elif method in ("item/agentMessage/delta", "item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
            self.update(sid, dict(sessionUpdate="agent_message_chunk" if "agentMessage" in method else "agent_thought_chunk",
                                  messageId=p.get("itemId"), content=dict(type="text", text=p["delta"])))
        elif method in ("item/started", "item/completed"):
            item, start = p["item"], method == "item/started"
            kind = item["type"]
            if kind in ("commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"):
                self.update(sid, dict(sessionUpdate="tool_call" if start else "tool_call_update", toolCallId=item["id"],
                                      kind="edit" if kind == "fileChange" else "execute",
                                      status="in_progress" if start else "failed" if item.get("status") == "failed" else "completed",
                                      title=item.get("command") or item.get("tool") or (kind if start else None),
                                      name=item.get("tool"), **({"rawInput": item.get("arguments", item)} if start else {"rawOutput": item})))
            if kind == "contextCompaction":
                self.update(sid, dict(sessionUpdate="compaction_update", compactionId=item["id"],
                                      status="in_progress" if start else "completed", native=p))
        elif method == "turn/plan/updated":
            self.update(sid, dict(sessionUpdate="plan", entries=[dict(content=i["step"], priority="medium",
                        status={"inProgress": "in_progress", "completed": "completed"}.get(i["status"], "pending")) for i in p["plan"]]))
        elif method == "thread/tokenUsage/updated":
            usage = p["tokenUsage"]
            if usage.get("modelContextWindow") is not None:
                self.update(sid, dict(sessionUpdate="usage_update", used=usage["last"]["totalTokens"], size=usage["modelContextWindow"], native=p))
        else:
            self.update(sid, dict(sessionUpdate="native_event", native=frame))
        return {}

    def answer(self, method: str, params: Json, result: Json) -> Json:
        if method == "elicitation/create":
            content = result.get("content") or {}
            return dict(answers={key: dict(answers=[content.get(key, "")]) for key in params["requestedSchema"]["properties"]})
        return dict(decision="accept" if result.get("outcome", {}).get("optionId") == "allow" else "decline")

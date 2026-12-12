"""A cooperating peer that waits for decisions before running a local echo tool."""
import json
import os
import sys

pending = {}
offers = {}
sessions = 0


def send(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)


def finish(tool, text):
    send(method="session/update", params={"sessionId": tool["sessionId"], "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}})
    send(id=tool["prompt"], result={"stopReason": "end_turn"})


def ask(tool, phase):
    key = phase + str(tool["prompt"])
    pending[key] = (tool, phase)
    send(id=key, method="_session/" + phase + "_tool",
         params={k: v for k, v in tool.items() if k != "prompt"})
    if phase == "before" and tool["input"]["text"] == "remote-cancel":
        send(method="$/cancel_request", params={"requestId": key})


def execute(tool):
    tool["output"] = "echo:" + tool["input"]["text"]
    if os.getenv("TOOL_LOG"):
        with open(os.environ["TOOL_LOG"], "a") as log:
            print(tool["output"], file=log)
    if offers["after"]:
        ask(tool, "after")
    else:
        finish(tool, tool["output"])


for line in sys.stdin:
    frame = json.loads(line)
    method, key, params = frame.get("method"), frame.get("id"), frame.get("params", {})
    if method == "initialize":
        offers = params["_meta"]["toolHooks"]
        if os.getenv("BEFORE_ONLY"):
            offers["after"] = False
        send(id=key, result={"protocolVersion": 1, "_meta": {"toolHooks": offers}})
    elif method == "session/new":
        sessions += 1
        send(id=key, result={"sessionId": "s" + str(sessions)})
    elif method == "session/prompt":
        text = params["prompt"][0]["text"]
        turn = params["_meta"]["toolTurnId"]
        tool = dict(prompt=key, sessionId=params["sessionId"], turnId="old" if text == "stale" else turn,
                    toolCallId="call", name="echo", input={"text": text})
        if offers["before"]:
            ask(tool, "before")
        else:
            execute(tool)
    elif method == "session/cancel":
        for pending_id, (tool, _) in list(pending.items()):
            if tool["sessionId"] == params["sessionId"]:
                del pending[pending_id]
                send(id=tool["prompt"], result={"stopReason": "cancelled"})
    elif key in pending:
        tool, phase = pending.pop(key)
        result = frame.get("result", {})
        action = result.get("action")
        if phase == "before":
            if action == "replace_input":
                tool["input"] = result["input"]
            if action in ("continue", "replace_input"):
                execute(tool)
            else:
                finish(tool, "denied:" + result.get("reason", "error"))
        elif action == "continue":
            finish(tool, tool["output"])
        elif action == "replace_output":
            finish(tool, result["output"])
        else:
            finish(tool, "stopped")
    elif key is not None:
        send(id=key, error={"code": -32601, "message": "unknown method"})

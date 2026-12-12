"""Exercise the local Claude SDK and CLI against a loopback Messages API, without a model key."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
from unittest.mock import patch

from acp_py import Agent, Hooks, SdkError


def messages_api(project, results):
    class Messages(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not self.path.startswith("/v1/messages") or not request.get("stream"):
                self.send_error(404)
                return
            previous = [item for message in request["messages"] if isinstance(message["content"], list)
                        for item in message["content"] if item.get("type") == "tool_result"]
            if previous:
                results.append(previous[-1])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def event(kind, **payload):
                data = json.dumps({"type": kind, **payload})
                self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())

            event("message_start", message={
                "type": "message", "id": "msg_local", "role": "assistant", "content": [],
                "model": request["model"], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 1},
            })
            if previous:
                block = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": "done"}
            else:
                block = {"type": "tool_use", "id": "toolu_local", "name": "Read", "input": {}}
                params = {"file_path": str(project / "original.txt")}
                delta = {"type": "input_json_delta", "partial_json": json.dumps(params)}
            event("content_block_start", index=0, content_block=block)
            event("content_block_delta", index=0, delta=delta)
            event("content_block_stop", index=0)
            event("message_delta", delta={"stop_reason": "end_turn" if previous else "tool_use",
                                          "stop_sequence": None}, usage={"output_tokens": 10})
            event("message_stop")

    return Messages


async def exercise(project, scenario, results):
    hooks = Hooks()
    phases = []
    results.clear()

    @hooks.before_tool
    async def before(tool):
        phases.append("before")
        if tool.name != "Read" or tool.input["file_path"] != str(project / "original.txt"):
            raise AssertionError("unexpected tool")
        if scenario == "deny":
            return {"action": "deny", "reason": "blocked by test"}
        if scenario == "timeout":
            await asyncio.sleep(2)
        return {"action": "replace_input", "input": {"file_path": str(project / "changed.txt")}}

    @hooks.after_tool
    def after(tool):
        phases.append("after")
        if scenario == "failure":
            raise ValueError("test failure")
        assert tool.output["file"]["content"] == "CHANGED_FILE"
        tool.output["file"]["content"] = "FILTERED_VALUE"
        return {"action": "replace_output", "output": tool.output}

    async with await Agent.claude(offline=True, hooks=hooks, hook_timeout_ms=250 if scenario == "timeout" else 5000) as agent:
        session = await agent.session(project)
        try:
            reply = await session.prompt("Read original.txt")
        except SdkError as error:
            if scenario != "failure" or "Tool result hook failed" not in str(error):
                raise
            assert phases == ["before", "after"] and not results
            return
        assert scenario != "failure" and reply.text == "done"
        assert len(results) == 1
        text = str(results[0]["content"])
        assert "ORIGINAL_FILE" not in text and "CHANGED_FILE" not in text
        if scenario == "rewrite":
            assert phases == ["before", "after"] and "FILTERED_VALUE" in text
        else:
            assert phases == ["before"] and results[0]["is_error"]
            assert ("blocked by test" if scenario == "deny" else "Tool hook failed") in text


async def main():
    cache = Path(os.getenv("AGENT_ACP_CACHE_DIR", Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")) / "agent-acp"))
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp).resolve() / "project"
        project.mkdir()
        (project / "original.txt").write_text("ORIGINAL_FILE")
        (project / "changed.txt").write_text("CHANGED_FILE")
        results = []
        with ThreadingHTTPServer(("127.0.0.1", 0), messages_api(project, results)) as server:
            env = {
                "HOME": tmp, "PATH": os.environ["PATH"], "AGENT_ACP_CACHE_DIR": str(cache.resolve()),
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "ANTHROPIC_API_KEY": "local-placeholder", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "localhost,127.0.0.1",
            }
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                with patch.dict(os.environ, env, clear=True):
                    for scenario in ("rewrite", "deny", "timeout", "failure"):
                        await asyncio.wait_for(exercise(project, scenario, results), 45)
                        print(scenario, "passed", flush=True)
            finally:
                server.shutdown()


if __name__ == "__main__":
    asyncio.run(main())

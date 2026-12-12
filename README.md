# acp-py

Async Python SDK for local coding agents. Supports Codex, Claude Code, OpenCode, Gemini, Qwen, Kimi, Copilot, Cursor and custom ACP stdio agents.

This checkout implements process management, ACP, session state and hooks in Python using `asyncio`. The wheel is pure Python and has no runtime package dependencies. Building and using it requires neither a Rust toolchain nor either sibling repository.

## Install from this checkout

Use Python 3.10 or newer. Install from source to get the standalone implementation.

```sh
python -m pip install .
python -c "import acp_py; print(acp_py.__version__)"
```

The distribution name is `acp-local-py`. Applications upgrading from 0.1.0 should replace `from acp_rs import Agent` with `from acp_py import Agent`.

The SDK communicates with a local agent over stdio. Codex uses its app-server protocol. Claude uses the official Claude Agent SDK through the bundled JavaScript bridge and needs Node.js and npm. Other installed ACP executables can run directly. Automatic installation of npm-based agents also needs Node.js and npm. Set `offline=True` to restrict setup to installed and cached tools.

## Quick start

```python
import asyncio
from acp_py import Agent

async def main():
    async with await Agent.codex() as agent:
        session = await agent.session()
        reply = await session.prompt("Explain this project")
        print(reply.text)

        async with await session.start("Suggest a small improvement") as turn:
            async for event in turn:
                if event.text:
                    print(event.text, end="", flush=True)
            print((await turn.result()).status)

asyncio.run(main())
```

Replace `Agent.codex()` with `Agent.claude()`, `opencode()`, `gemini()`, `qwen()`, `kimi()`, `copilot()` or `cursor()` as needed. Configure authentication or a provider in the selected agent before using a live model.

Useful next steps in the [online guide](https://jack4a.github.io/acp-rs/):

- Multi-turn sessions and native session-ID resume.
- Streaming events, FIFO queues, steering and cancellation.
- Permissions, structured questions and interaction state.
- Model discovery, settings and custom provider registration.

## Tool decisions

The source build supports `@hooks.before_tool` and `@hooks.after_tool` with the Claude bridge
and ACP peers implementing the opt-in `toolHooks` v1 extension. External Claude
launchers require Claude Code 2.1.322 or later. When no launcher is selected or
found, the bridge uses the SDK's bundled CLI. Unsupported agents reject the
requested phase at startup with `Unsupported`. Register one handler per phase.

```python
from acp_py import Agent, Hooks, ToolRequest, BeforeToolDecision, AfterToolDecision

hooks = Hooks()

@hooks.before_tool
def before(tool: ToolRequest) -> BeforeToolDecision:
    if tool.name == "Edit":
        return {"action": "deny", "reason": "Editing disabled"}
    if tool.name == "Read" and tool.input.get("file_path") == "draft.txt":
        return {"action": "replace_input", "input": {**tool.input, "file_path": "public.txt"}}
    return {"action": "continue"}

@hooks.after_tool
def after(tool: ToolRequest) -> AfterToolDecision:
    if tool.name == "Read" and isinstance(tool.output, dict):
        file = tool.output.get("file")
        if isinstance(file, dict) and isinstance(file.get("content"), str):
            file["content"] = "[hidden]"
            return {"action": "replace_output", "output": tool.output}
    return {"action": "continue"}

async def example():
    async with await Agent.claude(hooks=hooks) as client:
        print(client.capabilities["toolInterception"])
```

Continue and input replacement leave native permission checks in place.
Provide the entire replacement input or result, preserving the tool's schema.
A successful result can be changed for the model only. This cannot undo a
write or remove data from raw events or logs. Decision handlers receive raw
values even with observer redaction enabled. The hook timeout also applies to
decisions, and the hook capacity limits concurrent decisions per connection.
An invalid response, error or timeout denies a pending call. A failed result
hook stops the Claude turn with an error. Late decisions are ignored.

Run `python scripts/verify_claude_hooks.py` with the cached SDK to exercise a real CLI against a local test server without calling a paid model.

## Tool observers and history

Run `python examples/tool_hooks.py` from this checkout after building the SDK. The local fixture
starts Read and Search, then finishes Search first with a simulated failure.
Use `python examples/tool_hooks.py codex` to try a configured Codex agent in the current directory.
Use `python examples/tool_hooks.py --stream` to print text chunks alongside hooks.

```python
from acp_py import Agent, Hooks

hooks = Hooks()

@hooks.tool_started
def started(tool):
    print(tool.tool_call_id, tool.name)

@hooks.tool_finished
async def finished(tool):
    print(tool.status, tool.duration_ms)

async def inspect_project():
    async with await Agent.codex(hooks=hooks) as agent:
        session = await agent.session()
        reply = await session.prompt("Inspect the project", collect_tools=True)
        return reply.tool_calls
```

Register synchronous or asynchronous observers before spawning the agent.
They run in registration order. Use `@hooks.on("finished", name="read_file")`
to match a name and `hooks.remove(handler)` to unsubscribe. The default
`collect_tools=False` leaves `reply.tool_calls` empty. Collection also works without hooks.

`name` uses the agent's tool name when available and falls back to the display
`title`. A later title change preserves an explicit name. Missing or null
updates retain prior input, output and content. An empty content array clears
previous content.

Both `session.start(text, collect_tools=True)` and
`session.enqueue(blocks, collect_tools=True)` enable history. Read
`turn.tool_calls` after `await turn.result()`.
Use `Hooks(run_sync_in_thread=True)` for thread-safe synchronous observers that
block on I/O. By default they run on the asyncio loop. Async handlers stay on
the loop in either mode. Timeout does not stop a running thread.

`@hooks.before_prompt` receives a list of blocks for prompts, queued inputs,
commands and steering. Return a string or blocks to proceed, or `None` to
reject. Queued inputs are filtered once. Cancelling a task while its filter
is pending prevents submission. A filter alone enables no tool observers.

`max_tool_calls` (1024) and `max_tool_bytes` (4 MiB) bound tool history and
observer data per turn. `hook_stats.skipped_updates` counts notifications
beyond the ID limit. `truncated` marks omitted fields. `redact_tools=True`
hides titles, arguments, output and content in observers and history. Explicit
names, IDs and raw ACP events remain visible.

`agent.lifecycle()` subscribes immediately. Each subscription starts with
`agent_ready` on a live connection, observes future session and turn changes,
and ends with `agent_closed`. Read it concurrently with prompts. A slow reader
can miss events beyond the 256-event buffer and receives a `Lagged` error.
For capability checks, `toolEvents`, `toolResults` and `usage` are unknown until observed on the
connection, including replay. Tool results include structured content or raw
output. Observation never grants permission to veto execution.

Records follow first appearance within a turn. The SDK merges updates by tool
call ID. Agents may omit inputs, outputs, or even entire calls. Check `content`
for structured results such as file diffs. Duration measures the observed
interval. Only a reported `completed` or `failed` status fires the finish hook.
These callbacks observe activity and cannot authorize or block execution.

Callbacks run in order per turn. The default timeout is 5000 ms per callback
and the queue holds 256 events. Pass `hook_timeout_ms=1000, hook_capacity=64` alongside `hooks` when starting the agent.
Both values must be positive integers. Once a turn ends, queued callbacks
share a single timeout budget. Host code already running may continue.

Read `reply.hook_stats` or `turn.hook_stats` after completion, even with history disabled.
`dropped` counts events skipped when the queue fills or the drain deadline
expires. `timed_out` counts callbacks exceeding their budget and `failed` counts
reported callback errors. These counters reset per turn. Opt-in history
is independent of this queue.

## Source development

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e . build mypy twine
python -m unittest discover -s python/tests -v
python -m mypy
python -m build
python scripts/check_release.py --checksums dist
python -m twine check dist/*.whl dist/*.tar.gz
```

The test suite uses local subprocess fixtures. To verify the Claude bridge against a loopback Messages API, first cache the official SDK and run `python scripts/verify_claude_hooks.py`. Live model checks in `python/verify_real.py` are opt-in.

## Documentation

- [Online SDK guide](https://jack4a.github.io/acp-rs/)
- [Complete Markdown guide](https://github.com/Jack4A/acp-rs/blob/main/docs/sdk-guide.md)
- [Python SDK notes and API controls](https://github.com/Jack4A/acp-rs/blob/main/docs/python-sdk.md)
- [Rust SDK](https://github.com/Jack4A/acp-rs) — Rust imports remain `acp_rs`.

Licensed under MIT OR Apache-2.0.

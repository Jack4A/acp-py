# acp-py

Async Python SDK for local coding agents, powered by the shared [`acp-rs`](https://github.com/Jack4A/acp-rs) Rust core. Supports Codex, Claude Code, OpenCode, Gemini, Qwen, Kimi, Copilot, Cursor and custom ACP stdio agents.

- **Install from PyPI:** `acp-local-py`
- **Import in Python:** `acp_py`
- **Current version:** 0.2.0
- **Requires:** CPython 3.10+
- **Online guide:** <https://jack4a.github.io/acp-rs/>

## Install

```sh
python -m pip install acp-local-py==0.2.0
```

Verify the installation without starting an Agent:

```sh
python -c "import acp_py; print(acp_py.__version__)"
# 0.2.0
```

Prebuilt abi3 wheels cover macOS and glibc Linux on x64/arm64. Installing a matching wheel does not require Rust, maturin or compilation.

### Upgrading from 0.1.0 to 0.2.0

Python 0.2.0 intentionally **removes the old `acp_rs` import**. There is no compatibility alias. Update application code and type-check fixtures:

```python
# Before (0.1.0): from acp_rs import Agent
# Now (0.2.0):
from acp_py import Agent
```

Rust is unchanged and still uses `use acp_rs::Agent;`. To upgrade:

```sh
python -m pip install --upgrade acp-local-py
```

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

Replace `Agent.codex()` with `Agent.claude()`, `opencode()`, `gemini()`, `qwen()`, `kimi()`, `copilot()` or `cursor()` as needed. The selected native Agent must be installed and logged in or have a provider configured. Missing runtimes are prepared on first use unless `offline=True`; installing this Python package does not authenticate an Agent.

Useful next steps in the [online guide](https://jack4a.github.io/acp-rs/):

- Multi-turn sessions and native session-ID resume.
- Streaming events, FIFO queues, steering and cancellation.
- Permissions, structured questions and interaction state.
- Model discovery, settings and custom provider registration.

## Desktop launchers (source build)

```python
from acp_py import Agent

async def desktop():
    found = await Agent.discover(path_dirs=[])
    print([(r["edition"], r["executable"]) for r in found["runtimes"]])
    runtime = await Agent.resolve("chatgpt", preference="desktopOnly")
    report = await Agent.probe(runtime, level="initialize")
    if report["status"] == "ok":
        async with await Agent.from_runtime(runtime, offline=True) as agent:
            print(agent.capabilities)
```

Use `preference="preferDesktop"` for CLI fallback during selection. The optional
`application_dirs` and `path_dirs` lists replace the corresponding defaults.
Omit them for host defaults or pass empty lists to disable a source.
Build the native extension against the matching Rust source before using these methods.

Discovery reads launcher metadata only. The eight setup presets keep their existing
behavior. On macOS, the desktop editions are `chatgpt` (bundled Codex app-server),
`codex`, `qoder` and `qoder-work` (the latter two run their own `qodercli --acp`).
Use the returned runtime to pin one installation. Rediscover after an upgrade.
A desktop-only lookup fails when the edition is absent or ambiguous. Desktop
preference also permits the corresponding CLI on PATH. QoderWork never falls
back to standalone Qoder. Only select launchers from directories you trust.

Version and initialize checks start vendor programs. A session check also
requires an absolute working directory and can create vendor history. None of
these checks sends a prompt. The vendor may use the network even in SDK
offline mode. A successful handshake leaves authentication unverified. RPC
`-32000` maps to `authRequired`. Capability flags describe protocol support.
These launchers start fresh connections and provide no guarantee of access
to existing desktop conversations.

### Connect by installed edition

`connect` selects one route without installing software, submitting a prompt or
opening a login page. It uses the native program's normal login environment.
Only trust launchers, configuration and search directories you control.

```python
async with await Agent.connect("workbuddy") as agent:
    print(agent.route)
```

The route identifies a live desktop connection (`desktop`), an app-owned
command (`bundled`), a standalone command (`cli`) or an explicit OAuth
integration (`service`). Its login field indicates the mechanism only.
An initialized connection does not establish model entitlement. If a native
session requires authorization, inspect its advertised auth methods. Let the
user authorize one method and reuse the same connection for subsequent
sessions. Never infer a successful login from discovery or automatically
resend a prompt.

On macOS, connecting to Kimi checks the KAP registry of the current user.
A running process must match the selected desktop bundle. Only the active
connection uses the dedicated local KAP credential. Supply an absolute
`cwd` for this connection and use the same directory when creating sessions.
Use `native` to skip KAP, `kap` to require it, or `cliOnly` to require a CLI.
For Rust use `ConnectOptions::new(edition)`, set its fields, then call
`builder().await?.spawn().await?`. No fallback occurs after a launch fails.

On macOS, `dsh` prefers an installed, running
[DSH Agent Bridge](https://github.com/anywhere-labs/dsh-agent-bridge)
when exactly one private instance registration exists. The plugin's stdio
launcher handles authentication with `--protocol acp --no-start`. The SDK
does not read plugin tokens or launch another application. Use `dsh-bridge`
to require this mode, or `native` for the separate ACP profile. A bridge
can host a desktop or another DSH profile. A successful handshake does
not establish model access.

With a bundled Qoder or QoderWork runtime, an explicit initialize probe
also asks the bundled CLI for JSON login status. The report exposes only
`authenticated`, `required` or `unverified`. Passive discovery never runs it.

Codex and ChatGPT's bundled Codex use their native app-server. When the
server reports an account, `_meta.nativeAuth.signedIn` exposes only login
status. Missing metadata means unknown. This does not access ChatGPT chats.

For running WorkBuddy Desktop on macOS, `workbuddy` and `workbuddy-ai`
use separate local IPC registrations. The standard connection prefers the
desktop. Force `wbipc` for desktop only, or `native` for the bundled CLI.
Inspect `info._meta.desktop` for the initial signed-in and sync state. The
local IPC handshake needs no separate CLI login. Session operations require
the user's mobile access permission and use the vendor's encrypted relay for
this device. The sync status reports the service permission, which can differ
from the visible switch. When disabled, those calls return -32010. The SDK never changes
this setting. List and resume are limited to the supplied absolute `cwd`
(default current directory). Cancellation targets the confirmed native request
ID once. It never stops a whole conversation. Verify uncertain writes on the
desktop before resubmitting. Closing a session handle preserves the native task.
The embedded transport uses the Apache-2.0 Agents Anywhere WorkBuddy client.
A confirmed WorkBuddy or Codex login updates the SDK authentication status
to `authenticated` with method ID `workbuddy-desktop` or `codex-account`.
These labels describe an existing login and cannot start a login flow.

### Direct desktop sessions and shared services

The strict `desktop` transport accepts Doubao Work, WorkBuddy, WorkBuddy AI, Kimi Code
(including Preview and Canary) and DeepSeek Harness with the installed bridge
plugin. If the selected service is unavailable, the call fails before any
bundled CLI is launched. On macOS, startup is opt-in at connect time for
supported apps in standard folders. Discovery remains passive.

Use `await Agent.connect("workbuddy", cwd=cwd, transport="desktop", auto_start=True)`.
On an attached session, `await session.workbuddy({"action": "status"})` reads
fresh status. Iterate `session.workbuddy_history()` with `async for` for
chronological pages starting with the most recent page.

WorkBuddy commands include status, paged history, catalog, document preview,
model, mode, thought level and expert selection, rename, fork, pin, unpin,
mark read, archive, unarchive and delete. Delete changes the native task.
Native enqueue and steering require a running turn. Only queue IDs returned
to this handle can be promoted or removed. The normal interaction callbacks
handle approvals and questions. Connector authorization stays on the desktop.
Only text prompts are supported. Tool updates and incremental text come from
polling. Replay skips private reasoning and is limited to 256 pages or 32 MiB.
Use paged reads for larger histories. Document previews require a listed
artifact or change from this task and at most 512 KiB of text.

* `codex-ws` attaches to a user-selected Codex app-server on IPv4 loopback.
  Supply `serverPort` in TypeScript or `server_port` in Rust and Python.
  Use a trusted local server. This route never connects to ChatGPT chats.
* `opencode-server` uses the installed OpenCode 2 CLI and its shared service
  in the selected workspace. The CLI owns authentication and may start the
  service. Other clients must use the same service to see the same sessions.
  Cancellation stops the local waiter. Verify remote task status before retry.
* `codebuddy-ide` requests the CLI's optional IDE integration with `--ide`.
  Successful ACP initialization alone cannot confirm IDE attachment.

### Doubao Work on macOS

`doubao-work` now prefers the signed desktop app. Use `desktop` or
`doubao-desktop` to require that route. Discovery reports the installed
candidate in `desktopServices` (`desktop_services` in Rust). The desktop app
is separate from the `doubao` CLI and the explicit `doubao-work` OpenAPI
transport. Discovery never starts the app or checks the account.

```python
async with await Agent.doubao_desktop() as app:
    page = await app.list_sessions()
```

The desktop bridge requires Node 22+, an existing login in the official app,
and Accessibility access for the host process. Keep one chat window open
with the sidebar visible. Startup is opt-in with `autoStart` or `auto_start`.
The bridge checks the app publisher before connecting and reads the visible
account menu. A positive status describes the local UI. It does not check
cloud access, quota or server-side validity. Sign in within Doubao Work and
reconnect after a login change.

List returns identifiers for visible conversations without titles or messages.
The desktop controls its selected project. The SDK's `cwd` scopes the handle
and cannot filter the account sidebar or select a native project. An explicit
resume may navigate the app. Close releases only the local handle.

For an ordered text replay, use `await app.load_session(id, cwd)` and read
`session.history`. Ordinary resume skips replay. Loading scrolls the selected
conversation and returns to its latest message. The snapshot contains ACP
user and assistant text notifications, including partial text left after a
stop. No content is fabricated for empty interrupted turns. It excludes
attachments, tool internals and other conversations. A missing page or
ambiguous join returns an error before any partial history is emitted.
Desktop replay has limits of 4,096 messages, 8 MiB of text and 120 seconds.

Prompts use the desktop model and can consume quota. Cancellation checks
the current task and latest user message, presses the native stop control
at most once, and waits for two idle observations. Inspect the turn result
after cancelling. A confirmed native stop includes
`response._meta.desktop.interrupted = true`. The app may keep partial
text and use earlier prompts as context for the next turn. If the result
is uncertain, inspect the app before trying again. The SDK never changes
permissions, approves tools or automatically retries a submission.

The opt-in live example is `examples/doubao_live.py`. Select a disposable
test chat and set `DOUBAO_TEST_SESSION` to its listed `doubao-work:` ID.
The `replay` action prints only message roles and sizes. The `send` and
`stop` actions each submit one real request and require an explicit
`--checked-gift-quota` flag. Verify the account's allowance and billing
before using them. The `trialLabel` field only reflects the menu label.

Explicit transports include `stream-json` for `qwenwork-cn`,
`workbuddy-assistant` for `workbuddy` (China) and `doubao-work` for
`doubao-work`. The latter two use vendor services. Supply an authorized user
token in the individual connection's `env` as
`ACP_WORKBUDDY_USER_ACCESS_TOKEN` or `ACP_DOUBAO_USER_ACCESS_TOKEN`.
Doubao also requires a model ID. WorkBuddy's Local Assistant uses the PC
account's shared conversation. The local cwd cannot select a remote workspace.
Use an exclusive conversation. Ambiguous replies and permission requests stop
the turn. Cancellation detaches locally and remote work can continue.

### Additional desktop integrations (experimental)

`desktopOnly` and `preferDesktop` search for app-owned entry points. Use
`cliOnly` to select a standalone program. Additional edition IDs include
`dsh`, `workbuddy`, `workbuddy-ai`, `codebuddy`, `qoder-cn`, `qwenwork-cn`,
`doubao` and `doubao-work`. Cursor uses `cursor-agent`. The Kimi Python
launcher has variant `legacy-python`. GUI-only installs can appear in
`issues`. A WorkBuddy script needs an available Node executable.
Doubao CLI requires 2.38+ and uses one session per connection.

The optional Kimi KAP, QwenWork CN stream-json and server-side Doubao Work
transports require Node.js 22+ and support text prompts. KAP connects only to
a local loopback port. Use a trusted, authorized endpoint. Its workspace
is checked on resume. Cancellation detaches without stopping a shared Kimi
task. Native QwenWork checks the CLI session ID and workspace before each turn.
Doubao Work OpenAPI creates visible cloud conversations. Only use it on
an authorized backend. Supply a user access token per invocation and an
explicit model ID. The host is responsible for OAuth and renewal. No discovery
operation connects to those services or obtains credentials.

```python
# Call in an async function. Use each connection as an async context.
dsh = await Agent.resolve("dsh", preference="preferDesktop")
cn = await Agent.from_runtime(await Agent.resolve("qwenwork-cn"), transport="stream-json")
kimi = await Agent.kimi_desktop(port=port, cwd=cwd)
doubao = await Agent.doubao_work(model_id=model_id, env={"ACP_DOUBAO_USER_ACCESS_TOKEN": user_token})
```

## Source development

Requirements: Rust 1.88+, CPython 3.10+ and maturin 1.16+. Building from source fetches the pinned Rust core and common binding crate from `Jack4A/acp-rs`.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install 'maturin>=1.16,<2' mypy
maturin develop --release --locked
python -m unittest discover -s python/tests -v
python -m mypy
```

Build standalone artifacts with:

```sh
maturin build --release --locked --out dist
maturin sdist --out dist
```

Source builds require network access to Cargo dependencies and the pinned GitHub core. The deterministic tests use `tests/support/agent.py` and do not call real models. Opt-in real-agent checks are in `python/verify_real.py` and `python/verify_controls.py` and require separately configured credentials.

## Documentation

- [Online SDK guide](https://jack4a.github.io/acp-rs/)
- [Complete Markdown guide](https://github.com/Jack4A/acp-rs/blob/main/docs/sdk-guide.md)
- [Python SDK notes and API controls](https://github.com/Jack4A/acp-rs/blob/main/docs/python-sdk.md)
- [Rust core](https://github.com/Jack4A/acp-rs) — Rust imports remain `acp_rs`.

Licensed under MIT OR Apache-2.0.


## Use an existing OpenCode provider

```python
async with await Agent.qwen(opencode_provider="my-provider/small", offline=True) as agent:
    print(agent.info["protocolVersion"])
```

Set `opencode_config` to an absolute, trusted JSON path to override user config.
The selection is process-local. Use one provider/model from an OpenCode v1
or v2 JSON config with an explicit base URL. Literal keys and `{env:NAME}`
references are supported. Native login may still be required. Qwen uses Chat
Completions, Claude uses Messages, Codex uses Responses and Gemini uses Google.
OpenCode, Kimi Code v2 and Copilot support multiple protocols. DeepSeek Harness
requires a native model. WorkBuddy and CodeBuddy routing is experimental.
Unsupported routes fail before launch. There is no automatic switch to a
paid provider or another agent. An agent may issue multiple requests per turn.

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

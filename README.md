# acp-py

Async Python SDK for local coding agents, powered by the shared [`acp-rs`](https://github.com/Jack4A/acp-rs) Rust core. Supports Codex, Claude Code, OpenCode, Gemini, Qwen, Kimi, Copilot, Cursor and custom ACP stdio agents.

The Python distribution is **`acp-py`** and its import package is **`acp_rs`**. It requires CPython 3.10+. The Rust core is pinned to an explicit commit in `Cargo.toml`; this repository contains only the Python and PyO3 layers.

## Usage

```python
import asyncio
from acp_rs import Agent

async def main():
    async with await Agent.codex() as agent:
        session = await agent.session()
        print((await session.prompt("Explain this project")).text)
        async with await session.start("Suggest a small improvement") as turn:
            async for event in turn:
                if event.text:
                    print(event.text, end="", flush=True)

asyncio.run(main())
```

PyPI publication is pending. After publication, install with:

```sh
python -m pip install acp-py
```

Installing the SDK does not authenticate agents. Agent runtimes use their existing native login and provider configuration; missing runtimes are prepared on first use unless `offline=True` is set.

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

Build a standalone wheel with `maturin build --release --locked --out dist`. Matching wheels do not require Rust or maturin at install time. Source builds do require network access to Cargo dependencies and the pinned GitHub core.

The deterministic tests use `tests/support/agent.py`; they do not call real models. Opt-in real-agent checks are in `python/verify_real.py` and `python/verify_controls.py` and require separately configured agent credentials.

See the [complete SDK guide](https://github.com/Jack4A/acp-rs/blob/main/docs/sdk-guide.md) and [Python SDK notes](https://github.com/Jack4A/acp-rs/blob/main/docs/python-sdk.md). Licensed under MIT OR Apache-2.0.

# acp-local-py

An async Python SDK sharing the acp-rs Rust core with Rust and Node.js. Supports
Codex app-server, the official Claude Agent SDK, and native ACP agents including
OpenCode. No Python ACP dependency, CLI wrapper, or extra HTTP service.

## Install CPython 3.10+

```sh
python -m pip install acp-local-py==0.2.0
```

**0.2.0 uses only `acp_py`.** The previous Python `acp_rs` import was removed;
replace it with `from acp_py import Agent`. Rust still uses `acp_rs`.

## Quick start

```python
import asyncio
from acp_py import Agent

async def main():
    async with await Agent.codex() as agent:
        session = await agent.session()
        print((await session.prompt("Explain this repository")).text)
        async with await session.start("Suggest a small improvement") as turn:
            async for event in turn:
                if event.text:
                    print(event.text, end="", flush=True)

asyncio.run(main())
```

Requires CPython 3.10+ and agent authentication. Agent runtimes are resolved and
installed on first use unless `offline=True`. The distribution is `acp-local-py`,
imported as `acp_py`. See [the Python guide](https://github.com/Jack4A/acp-rs/blob/main/docs/python-sdk.md)
for source installation, resume, permissions, queue, cancellation and platform coverage.

Online guide: <https://jack4a.github.io/acp-rs/>

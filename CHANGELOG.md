# Changelog

## Unreleased

- Implement the stdio transport, sessions, presets and hooks in Python with asyncio.
- Build one `py3-none-any` wheel and a source archive with setuptools. The public import remains `acp_py`.

## 0.2.0

Breaking API change: the Python import package is now exclusively `acp_py`.
Replace `from acp_rs import ...` with `from acp_py import ...`; the old Python
import is removed and no compatibility alias is installed. The Rust crate keeps
its `acp_rs` import name. Wheels and source distributions remain CPython 3.10+
stable-ABI packages for macOS and glibc Linux on x64 and arm64.

## 0.1.0

Initial public preview of the `acp-local-py` async Python SDK, imported as `acp_rs`.

- Agent, Session and Turn APIs with streaming events, native session-ID resume,
  bounded queues, cancellation, compaction and capability-gated steering.
- Typed asyncio events and async context cleanup through PyO3 and Tokio.
- Permission/question callbacks, model discovery and supported native settings.
- Stable-ABI wheels target CPython 3.10+ on macOS and glibc Linux, x64 and arm64.

The binding is powered by the shared `acp-rs` Rust core. Agent login and provider access remain with each native CLI. PyPI publication is separate from GitHub source and releases.

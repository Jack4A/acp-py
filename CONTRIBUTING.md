# Contributing

Keep the Python binding thin: asynchronous resource ownership, typed values and conversion to the shared `acp-rs` API belong here. Agent behavior and protocol logic belong in the [Rust core](https://github.com/Jack4A/acp-rs).

Requirements: Rust 1.88+, CPython 3.10+ and maturin 1.16+.

```sh
cargo fmt --check
cargo fetch --locked
maturin develop --release --locked
python -m unittest discover -s python/tests -v
python -m mypy
```

When changing the pinned core revision, update both `acp-rs` and `acp-rs-bindings` entries in `Cargo.toml` to the same full commit and regenerate `Cargo.lock`.

Tests do not call real models by default. Real-agent checks require separately configured credentials. Never commit credentials, native profiles, caches or raw model transcripts; `test-results` and local virtual environments are ignored.

Changes are licensed under MIT OR Apache-2.0. Dependency licenses remain with their respective owners.

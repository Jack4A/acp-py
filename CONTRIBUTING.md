# Contributing

The Python implementation lives in `python/acp_py`. Use Python 3.10 or newer. The public types and callback adapters wrap a local asyncio runtime. Keep agent-specific wire translation in the provider modules.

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

Tests use deterministic local agents. Keep each checkout self-contained and cover protocol changes with local fixtures. Run the Claude loopback test described in the README for changes to the Claude bridge. Keep credentials, agent profiles and test output out of Git.

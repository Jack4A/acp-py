"""Check synchronized Python release versions and optional artifact checksums."""
import argparse
import hashlib
from pathlib import Path
import os
import re
import zipfile

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--checksums', type=Path)
args = parser.parse_args()
python = re.search(r'^version = "([^"]+)"', (root / 'pyproject.toml').read_text(), re.M).group(1)
api = re.search(r'^__version__ = "([^"]+)"', (root / 'python/acp_py/__init__.py').read_text(), re.M).group(1)
name = re.search(r'^name = "([^"]+)"', (root / 'pyproject.toml').read_text(), re.M).group(1)
tag = os.environ.get('RELEASE_TAG') or f'v{python}'
if name != 'acp-local-py' or not re.fullmatch(r'v\d+\.\d+\.\d+', tag) or tag != f'v{python}' or len({python, api}) != 1:
    raise SystemExit('Release tag, Python package and Python API must have the same X.Y.Z version')
if args.checksums:
    actual = {p.name for p in args.checksums.iterdir() if p.is_file() and p.name != 'SHA256SUMS'}
    wheel = f'acp_local_py-{python}-py3-none-any.whl'
    expected = {f'acp_local_py-{python}.tar.gz', wheel}
    with zipfile.ZipFile(args.checksums / wheel) as package:
        names = set(package.namelist())
        required = {'acp_py/' + file for file in (
            '__init__.py', 'py.typed', '_runtime.py', '_rpc.py', '_providers.py', '_tools.py', '_codex.py',
            'agents.json', 'bridge/claude.mjs', 'bridge/package.json', 'bridge/package-lock.json')}
        if not required <= names or any(n.endswith(('.so', '.pyd', '.dll', '.node', '.dylib')) for n in names):
            raise SystemExit(f'Invalid pure Python wheel, missing files {sorted(required - names)}')
    if actual != expected:
        raise SystemExit(f'Unexpected release assets: {sorted(actual ^ expected)}')
    lines = [f'{hashlib.sha256((args.checksums / name).read_bytes()).hexdigest()}  {name}\n' for name in sorted(expected)]
    (args.checksums / 'SHA256SUMS').write_text(''.join(lines))
print(f'Release version verified: {tag}')

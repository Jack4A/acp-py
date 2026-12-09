"""Check synchronized Python release versions and optional artifact checksums."""
import argparse
import hashlib
from pathlib import Path
import os
import re

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--checksums', type=Path)
args = parser.parse_args()
rust = re.search(r'^version = "([^"]+)"', (root / 'Cargo.toml').read_text(), re.M).group(1)
python = re.search(r'^version = "([^"]+)"', (root / 'pyproject.toml').read_text(), re.M).group(1)
api = re.search(r'^__version__ = "([^"]+)"', (root / 'python/acp_rs/__init__.py').read_text(), re.M).group(1)
name = re.search(r'^name = "([^"]+)"', (root / 'pyproject.toml').read_text(), re.M).group(1)
tag = os.environ.get('RELEASE_TAG') or f'v{python}'
if name != 'acp-local-py' or not re.fullmatch(r'v\d+\.\d+\.\d+', tag) or tag != f'v{python}' or len({rust, python, api}) != 1:
    raise SystemExit('Release tag, native crate, Python package and Python API must have the same X.Y.Z version')
if args.checksums:
    actual = {p.name for p in args.checksums.iterdir() if p.is_file() and p.name != 'SHA256SUMS'}
    wheels = {name for name in actual if name.endswith('.whl')}
    expected = {f'acp_local_py-{python}.tar.gz'} | wheels
    for platform, arch in [('macosx', 'arm64'), ('macosx', 'x86_64'), ('manylinux', 'x86_64'), ('manylinux', 'aarch64')]:
        if sum(platform in name and name.endswith(f'_{arch}.whl') for name in wheels) != 1:
            raise SystemExit(f'Expected exactly one {platform}/{arch} wheel')
    if len(wheels) != 4 or not all(name.startswith(f'acp_local_py-{python}-cp310-abi3-') for name in wheels):
        raise SystemExit('Expected four cp310-abi3 acp-local-py wheels for the release version')
    if actual != expected:
        raise SystemExit(f'Unexpected release assets: {sorted(actual ^ expected)}')
    lines = [f'{hashlib.sha256((args.checksums / name).read_bytes()).hexdigest()}  {name}\n' for name in sorted(expected)]
    (args.checksums / 'SHA256SUMS').write_text(''.join(lines))
print(f'Release version verified: {tag}')

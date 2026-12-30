"""Collect license texts for crates reachable from a native binding's Cargo graph."""
import argparse
import json
from pathlib import Path
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('package', choices=['acp-rs-python', 'acp-rs-node'])
parser.add_argument('output', type=Path)
args = parser.parse_args()
root = Path(__file__).resolve().parents[1]
host = next(line.split(': ', 1)[1] for line in subprocess.check_output(['rustc', '-vV'], text=True).splitlines() if line.startswith('host: '))
meta = json.loads(subprocess.check_output(['cargo', 'metadata', '--locked', '--offline', '--format-version', '1', '--filter-platform', host], cwd=root))
packages = {p['id']: p for p in meta['packages']}
nodes = {n['id']: n for n in meta['resolve']['nodes']}
start = next(p['id'] for p in packages.values() if p['name'] == args.package)
seen, stack = set(), [start]
while stack:
    id = stack.pop()
    if id in seen:
        continue
    seen.add(id)
    stack.extend(nodes[id]['dependencies'])
parts = ['Third-party notices for native acp-rs bindings.\nThe SDK itself is MIT OR Apache-2.0.\n']
for p in sorted((packages[id] for id in seen if packages[id]['source']
                and packages[id]['name'] not in {'acp-rs', 'acp-rs-bindings'}),
                key=lambda p: (p['name'], p['version'])):
    directory = Path(p['manifest_path']).parent
    licenses = sorted(f for f in directory.iterdir() if f.is_file()
                      and f.name.upper().startswith(('LICENSE', 'LICENCE', 'COPYING')))
    if not licenses:
        raise SystemExit(f'Missing license text for {p["name"]}')
    parts.append(f'\n{"=" * 72}\n{p["name"]} {p["version"]} — {p["license"]}\n')
    for file in licenses:
        parts.append(f'\n--- {file.name} ---\n{file.read_text()}\n')
for package_id in seen:
    p = packages[package_id]
    if p["name"] == "acp-rs":
        notice = Path(p["manifest_path"]).parent / "bridge/NOTICE-workbuddy.txt"
        if notice.is_file():
            parts.append("\n=== Agents Anywhere desktop connector ===\n" + notice.read_text())
        break
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text(''.join(parts).rstrip() + '\n')
print(f'Wrote {args.output} ({len(seen)} reachable Cargo packages)')

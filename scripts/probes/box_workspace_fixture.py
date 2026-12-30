"""Assemble a public LocalAgent fixture using the versions installed in the current checkout's environment."""

import argparse
from importlib import metadata
from pathlib import Path
import shutil
import subprocess
import tomllib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--with-checkout', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    output = args.output.resolve()
    if output.is_relative_to(root):
        parser.error('choose an output outside the checkout')
    output.mkdir(parents=True, exist_ok=False)
    ignore = shutil.ignore_patterns(
        '__pycache__', '*.pyc', '.venv*', '.pytest_cache', '.ruff_cache', '.env', '.env.local'
    )
    shutil.copytree(root / 'plugins/Runner/LocalAgent', output / 'LocalAgent', symlinks=True, ignore=ignore)
    deps = output / 'deps'
    shutil.copytree(root / 'sdk/src/langbot_plugin', deps / 'langbot_plugin', symlinks=True, ignore=ignore)
    todo = list(tomllib.loads((root / 'sdk/pyproject.toml').read_text())['project']['dependencies'])
    versions = {}
    while todo:
        req = Requirement(todo.pop())
        name = canonicalize_name(req.name)
        if name in versions or (req.marker and not req.marker.evaluate({'extra': ''})):
            continue
        dist = metadata.distribution(req.name)
        versions[name] = dist.version
        for file in dist.files or ():
            if file.is_absolute() or '..' in file.parts or file.suffix == '.pyc' or file.name == 'direct_url.json':
                continue
            src = Path(dist.locate_file(file))
            if src.is_file():
                dst = deps / file
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        todo.extend(dist.requires or ())
    if args.with_checkout:
        paths = subprocess.check_output(['git', '-C', str(root), 'ls-files', '-z']).split(b'\0')
        for raw in filter(None, paths):
            rel = Path(raw.decode())
            dest = output / 'LangBot' / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / rel, dest, follow_symlinks=False)
    print(' '.join(f'{name}=={version}' for name, version in sorted(versions.items())))


if __name__ == '__main__':
    main()

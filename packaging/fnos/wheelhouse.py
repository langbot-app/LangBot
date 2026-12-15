"""Collect locked Linux distributions for a single fnOS architecture."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import subprocess
import sys
import tomllib
from urllib.parse import unquote, urlsplit
import urllib.request

from packaging import tags
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename


def select_packages(lock, lines, arch):
    if arch not in ('aarch64', 'x86_64'):
        raise ValueError(arch)
    platforms = [f'manylinux_2_{minor}_{arch}' for minor in range(34, 16, -1)]
    platforms.append(f'manylinux2014_{arch}')
    if arch == 'x86_64':
        platforms.extend(['manylinux2010_x86_64', 'manylinux1_x86_64'])
    supported = list(tags.cpython_tags((3, 12), abis=['cp312'], platforms=platforms))
    supported.extend(tags.compatible_tags((3, 12), interpreter='cp312', platforms=platforms))
    ranks = {tag: i for i, tag in enumerate(supported)}
    env = dict(sys_platform='linux', platform_machine=arch, platform_system='Linux', os_name='posix',
               python_version='3.12', python_full_version='3.12.0', implementation_name='cpython',
               platform_python_implementation='CPython')
    for line in lines:
        req = Requirement(line)
        if req.marker and not req.marker.evaluate(env):
            continue
        name = canonicalize_name(req.name)
        # A universal lock can contain different versions for different Pythons.
        package, = [p for p in lock['package'] if p['name'] == name and p['version'] in req.specifier]
        choices = []
        for wheel in package.get('wheels', []):
            filename = unquote(urlsplit(wheel['url']).path.split('/')[-1])
            compatible = parse_wheel_filename(filename)[-1] & ranks.keys()
            if compatible:
                choices.append((min(ranks[t] for t in compatible), wheel))
        if choices:
            yield min(choices, key=lambda pair: pair[0])[1]
        elif name == 'aiocqhttp':
            yield package['sdist']  # Pure Python, setuptools is included locally.
        else:
            raise ValueError(f'No compatible CPython 3.12 wheel for {req} on {arch}')


def collect(core, dest, arch, uv, cache=None):
    lock = tomllib.loads((core / 'uv.lock').read_text('utf8'))
    lines = subprocess.check_output([
        uv, 'export', '--frozen', '--offline', '--no-dev', '--extra', 'seekdb', '--extra', 'milvus',
        '--extra', 'valkey', '--no-emit-project', '--no-emit-package', 'langbot-plugin',
        '--no-hashes', '--no-annotate', '--no-header', '--quiet',
    ], cwd=core, text=True).splitlines()
    files = list(select_packages(lock, lines, arch))
    dest.mkdir()

    def fetch(item):
        url = urlsplit(item['url'])
        name = unquote(url.path.split('/')[-1])
        if url.scheme != 'https' or url.netloc != 'files.pythonhosted.org' or Path(name).name != name or '\\' in name:
            raise ValueError(item['url'])
        local = cache / name if cache else None
        if local and local.is_file():
            data = local.read_bytes()
        else:
            with urllib.request.urlopen(item['url'], timeout=180) as response:
                data = response.read()
        if 'sha256:' + hashlib.sha256(data).hexdigest() != item['hash']:
            raise ValueError(f'Invalid digest for {name}')
        (dest / name).write_bytes(data)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, files))
    subprocess.run([sys.executable, '-m', 'pip', 'download', '--only-binary=:all:', '--no-deps',
                    '--require-hashes', '--dest', dest, '-r', Path(__file__).with_name('build-tools.txt')], check=True)
    print(f'{arch}: {len(files)} runtime distributions plus build tools')

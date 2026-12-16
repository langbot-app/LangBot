"""Build unsigned fnOS packages from a clean Core snapshot on Linux."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ARCH = {'x86': 'x86_64', 'arm': 'aarch64'}
FNPACK = {
    'x86_64': ('amd64', 'f1c8579c161b4dea79cbe193343a32a52b238a77312c73ade7672880408a0269'),
    'aarch64': ('arm', '443a8020576e415f753f1e9ef672ab168b00c9de8530f50d25fd8707797190ce'),
}
CORE = ['main.py', 'pyproject.toml', 'uv.lock', 'LICENSE', 'README.md', 'src/langbot',
        'sdk/pyproject.toml', 'sdk/README.md', 'sdk/LICENSE', 'sdk/src/langbot_plugin']
WEB = ['web/' + name for name in ('src', 'public', 'package.json', 'pnpm-lock.yaml', 'tsconfig.json',
                                  'index.html', 'vite.config.ts', 'postcss.config.mjs', 'components.json')]
HOOKS = ['main'] + [f'{op}_{stage}' for op in ('install', 'upgrade', 'uninstall', 'config')
                    for stage in ('init', 'callback')]
TEMPLATES = ['LICENSE', 'config/privilege', 'config/resource', 'wizard/install', 'wizard/upgrade',
             'wizard/uninstall', 'app/ui/config', 'app/desktop/langbot.main.url', 'app/setup.sh',
             'app/configure.py', *('cmd/' + h for h in HOOKS)]


def check_name(name):
    path = PurePosixPath(name.lower())
    if (path.is_absolute() or '\\' in name or '..' in path.parts or 'meta-inf' in path.parts
            or path.name in {'.npmrc', '.netrc', '.env', 'id_rsa', 'id_ed25519'}
            or (path.name.startswith('.env.') and path.name != '.env.example.example')
            or path.suffix in {'.key', '.pem', '.csr', '.crt', '.p12', '.pfx', '.fpk', '.lbpkg'}):
        raise ValueError(f'Unexpected package path: {name}')


def download(url, digest):
    with urllib.request.urlopen(url, timeout=90) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f'Checksum mismatch: {url}')
    return data


def snapshot(work):
    # Export only committed inputs. Local environment files and node_modules stay outside.
    archive = work / 'source.tar'
    subprocess.run(['git', 'archive', '--format=tar', '-o', archive, 'HEAD', '--', *CORE, *WEB,
                    'res/logo-blue.png', 'scripts/build/check_core_artifacts.py'], cwd=ROOT, check=True)
    with tarfile.open(archive) as source:
        for item in source:
            check_name(item.name)
            if not (item.isfile() or item.isdir()):
                raise ValueError(item.name)
            source.extract(item, work, filter='data')


def frontend(work):
    web = work / 'web'
    manager = json.loads((web / 'package.json').read_bytes())['packageManager'].split('+')[0]
    if not re.fullmatch(r'pnpm@\d+\.\d+\.\d+', manager):
        raise ValueError(manager)
    env = {k: v for k, v in os.environ.items() if not k.startswith('VITE_')}
    for args in (['install', '--frozen-lockfile'], ['exec', 'vite', 'build']):
        subprocess.run([shutil.which('npm.cmd' if os.name == 'nt' else 'npm') or 'npm',
                        'exec', '--yes', '--package=' + manager, '--', 'pnpm', *args], cwd=web, env=env, check=True)
    if not (web / 'dist/index.html').is_file():
        raise ValueError('Missing frontend')


PLUGIN_MANAGER = 'sdk/src/langbot_plugin/runtime/plugin/mgr.py'


def fnos_plugin_manager(source):
    # Resolve only the known fnOS share alias. Keep SDK checks on every child
    # component of the per-installation RPC path, including rpc-transfer itself.
    original = b'self.artifact_store = PluginArtifactStore()'
    replacement = b'self.artifact_store = PluginArtifactStore(pathlib.Path("data").resolve(strict=True) / "plugin-runtime")'
    if source.count(original) != 1 or b'import pathlib' not in source:
        raise ValueError('Review fnOS plugin storage paths after SDK changes')
    return source.replace(original, replacement)


def stage(work):
    # Snapshot checks run without the image tools used to build package icons.
    from PIL import Image

    pkg = work / 'package'
    for name in TEMPLATES:
        dest = pkg / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = HERE / name
        if src.resolve() != src:
            raise ValueError(name)
        data = src.read_bytes().replace(b'\r\n', b'\n')
        if name.startswith('cmd/'):
            dest.write_bytes(data)
            dest.chmod(0o755)
        else:
            if name not in {'LICENSE', 'app/setup.sh', 'app/configure.py'}:
                json.loads(data)
            dest.write_bytes(data)
    with Image.open(work / 'res/logo-blue.png') as logo:
        for size, name in [(64, 'ICON.PNG'), (256, 'ICON_256.PNG')]:
            logo.convert('RGBA').resize((size, size), Image.Resampling.LANCZOS).save(pkg / name)
            for folder in ('ui', 'desktop'):
                images = pkg / 'app' / folder / 'images'
                images.mkdir(exist_ok=True)
                shutil.copyfile(pkg / name, images / f'icon-{size}.png')
    core = pkg / 'app/langbot'
    for name in [*CORE, 'web/dist']:
        dest = core / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        (work / name).rename(dest)
    manager = core / PLUGIN_MANAGER
    manager.write_bytes(fnos_plugin_manager(manager.read_bytes()))
    subprocess.run([sys.executable, work / 'scripts/build/check_core_artifacts.py', '--source', core], check=True)
    return pkg


def uv_binary(lock, arch):
    uv, = [p for p in lock['package'] if p['name'] == 'uv']
    wheel, = [w for w in uv['wheels'] if f'manylinux_2_17_{arch}.' in w['url']]
    with zipfile.ZipFile(io.BytesIO(download(wheel['url'], wheel['hash'].removeprefix('sha256:')))) as whl:
        script, = [n for n in whl.namelist() if n.endswith('.data/scripts/uv')]
        return whl.read(script)


def verify(fpk, pkg, version, target):
    # Compare the actual archives with the staging tree, including hidden SDK templates.
    def inspect(archive, root, expected):
        seen = set()
        for item in archive:
            name = PurePosixPath(item.name).as_posix()
            check_name(name)
            if item.isdir():
                continue
            if not item.isfile() or name in seen or name not in expected:
                raise ValueError(f'Unexpected archive member: {name}')
            seen.add(name)
            if name.startswith(('cmd/', 'bin/')) and not item.mode & 0o100:
                raise ValueError(f'Not executable: {name}')
            if name == 'manifest' and root == pkg:
                fields = dict(line.split('=', 1) for line in archive.extractfile(item).read().decode().splitlines() if '=' in line)
                fields = {k.strip(): v.strip() for k, v in fields.items()}
                if (fields.get('appname'), fields.get('version'), fields.get('platform')) != ('langbot', version, target):
                    raise ValueError('Manifest mismatch')
            elif name != 'app.tgz' and archive.extractfile(item).read() != (
                (pkg if name.startswith('config/') else root) / name
            ).read_bytes():
                raise ValueError(f'Content mismatch: {name}')
        if expected != seen:
            raise ValueError(f'Missing files: {sorted(expected - seen)[:10]}')

    outer = {'manifest', 'app.tgz', 'ICON.PNG', 'ICON_256.PNG', *(n for n in TEMPLATES if not n.startswith('app/'))}
    app = pkg / 'app'
    inner = {p.relative_to(app).as_posix() for p in app.rglob('*') if p.is_file()}
    if {n for n in inner if n.startswith('bin/')} != {f'bin/uv-{ARCH[target]}'}:
        raise ValueError('Wrong bundled uv architecture')
    # fnpack also copies config into app.tgz.
    with tarfile.open(fpk) as archive:
        inspect(archive, pkg, outer)
        with tarfile.open(fileobj=archive.extractfile('app.tgz')) as payload:
            inspect(payload, app, inner | {'config/privilege', 'config/resource'})


# Packaging-only revisions for released Core versions. Explicit revisions win.
FPK_REVISIONS = {'4.12.2': 5}


def version_for(work, override):
    value = (override or tomllib.loads((work / 'pyproject.toml').read_text('utf8'))['project']['version'])
    value = value.removeprefix('v').removesuffix('-fnos')
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:(?:-|\.dev)[0-9]+)?', value):
        raise ValueError(f'Invalid FPK version: {value}')
    if value in FPK_REVISIONS:
        return f'{value}-{FPK_REVISIONS[value]}'
    return value


def offline_wizard():
    steps = json.loads((HERE / 'wizard/install').read_bytes())
    steps[0]['items'][0]['helpText'] = '需要 Python 3.12 和 Node.js v22。安装包已包含 LangBot 所需的 Python 依赖。'
    steps[1]['items'][0]['helpText'] = (
        '安装后，LangBot 首次配置预计需要 5–10 分钟，实际用时取决于设备性能。'
        '期间 Web 页面可能暂时无法打开，请等待配置完成，避免重复安装或重启应用。'
    )
    return json.dumps(steps, ensure_ascii=False, indent=2) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--platform', choices=[*ARCH, 'both'], default='both')
    parser.add_argument('--bundle-deps', action='store_true', help='Bundle locked Python dependencies for offline setup')
    args = parser.parse_args()
    if sys.platform != 'linux' or platform.machine() not in FNPACK:
        parser.error('Use Linux x86_64/aarch64 or GitHub Actions to preserve executable modes')
    with tempfile.TemporaryDirectory(prefix='langbot-fnos-') as tmp:
        work = Path(tmp)
        snapshot(work)
        label = version_for(work, os.getenv('FPK_VERSION'))
        version = label.replace('.dev', '-')
        host, digest = FNPACK[platform.machine()]
        tool = work / 'fnpack'
        tool.write_bytes(download(f'https://static2.fnnas.com/fnpack/fnpack-1.3.4-linux-{host}', digest))
        tool.chmod(0o755)
        frontend(work)
        pkg = stage(work)
        lock = tomllib.loads((pkg / 'app/langbot/uv.lock').read_text('utf8'))
        (pkg / 'app/bin').mkdir()
        if args.bundle_deps:
            from wheelhouse import collect

            host_uv = work / 'uv'
            host_uv.write_bytes(uv_binary(lock, platform.machine()))
            host_uv.chmod(0o755)
            (pkg / 'wizard/install').write_text(offline_wizard(), 'utf8')
        targets = list(ARCH) if args.platform == 'both' else [args.platform]
        results = []
        for target in targets:
            arch = ARCH[target]
            wheels = pkg / 'app/wheelhouse'
            if args.bundle_deps:
                collect(pkg / 'app/langbot', wheels, arch, host_uv)
            uv = pkg / 'app/bin' / f'uv-{arch}'
            uv.write_bytes(uv_binary(lock, arch))
            uv.chmod(0o755)
            template = (HERE / 'manifest').read_text('utf8')
            (pkg / 'manifest').write_text(template.replace('@VERSION@', version).replace('@PLATFORM@', target), 'utf8')
            subprocess.run([tool, 'build', '--nosign'], cwd=pkg, check=True)
            fpk = pkg / 'langbot.fpk'
            verify(fpk, pkg, version, target)
            suffix = '-offline' if args.bundle_deps else ''
            name = f'langbot-{label}-fnos-{target}{suffix}.fpk'
            fpk.rename(work / name)
            results.append(work / name)
            uv.unlink()
            if args.bundle_deps:
                shutil.rmtree(wheels)
        out = HERE / 'dist'
        out.mkdir(exist_ok=True)
        for result in results:
            checksum = hashlib.sha256(result.read_bytes()).hexdigest()
            shutil.copyfile(result, out / result.name)
            (out / (result.name + '.sha256')).write_text(f'{checksum}  {result.name}\n', 'ascii')
            print(f'Unsigned package verified: {out / result.name}')


if __name__ == '__main__':
    main()

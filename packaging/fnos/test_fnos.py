import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

import yaml

import build
import wheelhouse
from app.configure import configure


class PackagingTests(unittest.TestCase):
    def test_offline_architecture_and_version(self):
        lock = {'package': [
            {'name': 'sample', 'version': '2', 'wheels': []},
            {'name': 'sample', 'version': '1', 'wheels': [
                {'url': f'https://files.pythonhosted.org/sample-1-cp312-cp312-manylinux_2_28_{arch}.whl'}
                for arch in build.ARCH.values()
            ]},
        ]}
        lines = ['sample==1; python_version < "3.13"', 'sample==2; python_version >= "3.13"']
        for arch in build.ARCH.values():
            wheel, = wheelhouse.select_packages(lock, lines, arch)
            self.assertTrue(wheel['url'].endswith(arch + '.whl'))
        with self.assertRaises(ValueError):
            list(wheelhouse.select_packages(lock, ['sample==2'], 'aarch64'))
        self.assertIn('已包含', build.offline_wizard())
        self.assertNotIn('需联网', build.offline_wizard())

    @unittest.skipUnless(shutil.which('bash'), 'requires Bash')
    def test_mirror_fallback_and_offline_failure(self):
        script = (build.HERE / 'app/setup.sh').read_text('utf8')
        functions = script[script.index('install_dependencies()'):script.index('install_dependencies >>')]
        probe = '''
HOME=$(mktemp -d)
trap 'rm -f "$HOME/trace"; rmdir "$HOME"' EXIT
UV=simulate_uv VENV_PY=/bin/bash PYTHON=python WHEELS="$HOME/no-wheels"
simulate_uv() {
    echo "$*" >> "$HOME/trace"
    if [[ $1 == export ]]; then echo 'sample==1'; return 0; fi
    [[ $* != *tuna* && $* != *--no-index* ]]
}
install_dependencies
cat "$HOME/trace"
WHEELS=$HOME
if install_dependencies; then exit 1; fi
tail -1 "$HOME/trace"
'''
        output = subprocess.check_output(['bash', '-ec', functions + probe], text=True)
        self.assertIn('tuna.tsinghua.edu.cn', output)
        self.assertIn('mirrors.aliyun.com', output)
        self.assertNotIn('https://pypi.org', output)
        self.assertIn('--require-hashes', output)
        self.assertIn('--offline --no-index', output.splitlines()[-1])

    @unittest.skipUnless(shutil.which('bash'), 'requires Bash')
    def test_deployment_attribution(self):
        main = (build.HERE / 'cmd/main').read_text('utf8')
        setup = main[main.index('ARCH=$(uname -m)'):main.index('    # --- Locate Python')]
        probe = 'uname() { echo "$machine"; }\n' + setup
        probe += '''\nbash -ec 'printf "%s\\n" "$LANGBOT_DEPLOY_SOURCE" "$LANGBOT_DEPLOY_TOOL_VERSION"' '''
        for machine, source in [('x86_64', 'fnos_x86_64'), ('aarch64', 'fnos_arm64')]:
            for version in ('4.12.2-5', ''):
                with self.subTest(machine=machine, version=version):
                    output = subprocess.check_output(
                        ['bash', '-ec', 'machine=$1; TRIM_APPVER=$2; ' + probe, 'test', machine, version],
                        text=True,
                    )
                    self.assertEqual(output.splitlines(), [source, version])

    def test_worker_transfer_root(self):
        source = (build.HERE.parents[1] / build.PLUGIN_MANAGER).read_bytes()
        staged = build.fnos_plugin_manager(source)
        compile(staged, build.PLUGIN_MANAGER, 'exec')
        self.assertIn(b'pathlib.Path("data").resolve(strict=True) / "plugin-runtime"', staged)
        with self.assertRaises(ValueError):
            build.fnos_plugin_manager(staged)

    @unittest.skipUnless(sys.platform == 'linux', 'fnOS runs on Linux')
    def test_transfer_root_avoids_data_symlink(self):
        main = (build.HERE / 'cmd/main').read_text('utf8')
        setup = main.split('  start)', 1)[1].split('    # --- Writable HOME', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            share = root / 'data share'
            share.mkdir()
            alias = root / 'data'
            alias.symlink_to(share, target_is_directory=True)
            result = subprocess.check_output(
                ['bash', '-ec', setup + '\nprintenv LANGBOT_PLUGIN_FILE_STORAGE_DIR'],
                cwd=root,
                env={'TRIM_DATA_SHARE_PATHS': str(alias), 'PID_FILE': str(root / 'pid')},
                text=True,
            )
            self.assertEqual(result.strip(), str(share / 'temp/lbp'))

    def test_web_entry(self):
        app = build.HERE / 'app'
        ui = json.loads((app / 'ui/config').read_bytes())['.url']['langbot.main']
        desktop = json.loads((app / 'desktop/langbot.main.url').read_bytes())
        for entry in (ui, desktop):
            self.assertEqual(entry['type'], 'url')
            self.assertEqual(entry['port'], '${wizard_port}')
            self.assertEqual(entry['url'], '/')

    def test_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / 'pyproject.toml').write_text('[project]\nversion = "4.12.2"\n', encoding='utf8')
            self.assertEqual(build.version_for(work, ''), '4.12.2-5')
        self.assertEqual(build.version_for(None, 'v4.12.2'), '4.12.2-5')
        self.assertEqual(build.version_for(None, 'v4.12.2-2-fnos'), '4.12.2-2')
        self.assertEqual(build.version_for(None, '4.12.2-3'), '4.12.2-3')
        self.assertEqual(build.version_for(None, 'v4.10.10-2'), '4.10.10-2')
        self.assertEqual(build.version_for(None, 'v4.10.9-fnos'), '4.10.9')
        self.assertEqual(build.version_for(None, '4.12.3.dev0'), '4.12.3.dev0')
        for value in ('sdk/v1.2.3', 'v1.2.3\nappname=other', '1.0.0-rc.1', '../1.2.3'):
            with self.assertRaises(ValueError):
                build.version_for(None, value)

    def test_sensitive_paths(self):
        for path in ('META-INF/signature.json', 'app/.env', 'app/.env.local', 'abc/developer.key',
                     'a/developer.CRT', 'a/dev.csr', '../escape', 'a/.npmrc', 'old.fpk', 'p.lbpkg'):
            with self.assertRaises(ValueError):
                build.check_name(path)
        build.check_name('sdk/src/langbot_plugin/assets/templates/.env.example.example')

    def test_wizard(self):
        for op in ('install', 'upgrade'):
            form = json.loads((build.HERE / 'wizard' / op).read_bytes())
            field, = [f for f in form[0]['items'] if f.get('field') == 'wizard_port']
            self.assertEqual(field.get('initValue'), '5300' if op == 'install' else None)
            pattern = re.compile(field['rules'][1]['pattern'])
            for n in range(65537):
                self.assertEqual(bool(pattern.fullmatch(str(n))), 1 <= n <= 65535)

    def test_first_setup_acknowledgement(self):
        port, reminder = json.loads((build.HERE / 'wizard/install').read_bytes())
        self.assertTrue(any(item.get('field') == 'wizard_port' for item in port['items']))
        tip, ack = reminder['items']
        self.assertEqual(tip['type'], 'tips')
        self.assertIn('5–10 分钟', tip['helpText'])
        self.assertEqual(ack['type'], 'checkbox')
        self.assertEqual(ack['field'], 'wizard_setup_ack')
        self.assertFalse(ack.get('initValue'))
        self.assertEqual(len(ack['options']), 1)
        self.assertTrue(any(rule.get('required') is True for rule in ack['rules']))
        self.assertNotIn(ack['field'], (build.HERE / 'wizard/upgrade').read_text('utf8'))

    def test_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            dest = data / 'config.yaml'
            dest.write_bytes((build.ROOT / 'src/langbot/templates/config.yaml').read_bytes())
            configure(data, 5303)
            config = yaml.safe_load(dest.read_bytes())
            self.assertEqual(config['api']['port'], 5303)
            self.assertEqual(config['api']['webhook_prefix'], 'http://127.0.0.1:5303')
            self.assertEqual(config['email']['smtp']['port'], 587)
            original = 'api:\n  port: 5303 # custom\n  webhook_prefix: https://example.org\n'
            dest.write_text(original)
            configure(data, 6000)
            self.assertEqual(dest.read_text(), original.replace('5303', '6000'))
            with self.assertRaises(ValueError):
                configure(data, 65536)
            self.assertEqual(dest.read_text(), original.replace('5303', '6000'))

    def test_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            build.snapshot(work)
            (work / 'web/dist').mkdir()
            (work / 'web/dist/index.html').write_text('test')
            pkg = build.stage(work)
            core = pkg / 'app/langbot'
            self.assertTrue((core / 'sdk/src/langbot_plugin/runtime/app.py').is_file())
            self.assertEqual({p.name for p in (core / 'web').iterdir()}, {'dist'})
            for folder in ('skills', 'plugins', 'tools', 'desktop', 'data', '.git'):
                self.assertFalse((core / folder).exists())
            for hook in build.HOOKS:
                self.assertNotIn(b'\r', (pkg / 'cmd' / hook).read_bytes())

    def test_archive_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp)
            (pkg / 'app/bin').mkdir(parents=True)
            (pkg / 'app/bin/uv-x86_64').touch()
            fpk = pkg / 'langbot.fpk'
            for name, reason in [('META-INF/signature.json', 'Unexpected package path'),
                                 ('cmd/main', 'Not executable'), ('other', 'Unexpected archive member')]:
                with tarfile.open(fpk, 'w:gz') as archive:
                    archive.addfile(tarfile.TarInfo(name), io.BytesIO())
                with self.assertRaisesRegex(ValueError, reason):
                    build.verify(fpk, pkg, '1.0.0', 'x86')
            with self.assertRaisesRegex(ValueError, 'architecture'):
                build.verify(fpk, pkg, '1.0.0', 'arm')

"""Daily negative controls. Only the original assertion failing counts as detection."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = 'tests/unit_tests/platform/'
RUNNERS = 'plugins/Runner/'
pytestmark = pytest.mark.historical_escapes


@dataclass(frozen=True)
class Replay:
    source: str
    original: str
    regression: str
    test_id: str
    symptom: str
    workdir: str = '.'


def inline_image(provider):
    # The ref-only placeholder used to reach the upload client before the inline image.
    return Replay(
        'sdk/src/langbot_plugin/api/agent_tools/upload_inputs.py',
        'if value or url:',
        'if True:',
        f'tests/test_input_attachment_refs.py::test_host_image_upload[inline-{provider}]',
        'has no uploadable content',
        workdir=RUNNERS,
    )


CONTROLS = {
    '3517': Replay(
        'src/langbot/pkg/platform/telegram_topics.py',
        "if getattr(message, 'is_topic_message', None) is True:",
        'if thread_id:',
        PLATFORM + 'test_telegram_eba_adapter.py::test_telegram_group_reply_session_and_access[omni-ordinary-implicit]',
        'Telegram reply selected the wrong group session',
    ),
    '3728': Replay(
        RUNNERS + 'dify-agent/components/runner/default.py',
        'text = ctx.get_provider_input().text',
        'text = ctx.input.to_text()',
        'tests/test_external_schedule.py::test_provider_input[scheduled-dify-chat]',
        'literal provider input differs from the assignment',
        workdir=RUNNERS,
    ),
    **{f'2850_{p}': inline_image(p) for p in ('dify', 'coze', 'tbox')},
    '2720': Replay(
        'src/langbot/pkg/platform/adapters/line/adapter.py',
        """task = asyncio.create_task(self._dispatch_native_event(event))
            self.background_tasks.add(task)
            task.add_done_callback(self.background_tasks.discard)""",
        'await self._dispatch_native_event(event)',
        PLATFORM + 'test_line_eba_adapter.py::test_line_webhook_ack_does_not_wait_for_listener[omni]',
        'webhook waited for the listener to finish',
    ),
    '2890': Replay(
        'src/langbot/libs/openclaw_weixin_api/client.py',
        "upload_full_url=data.get('upload_full_url'),",
        'upload_full_url=None,',
        PLATFORM + 'test_openclaw_weixin_client.py::test_upload_media_preserves_server_url_across_retry',
        'assert [str(call',
    ),
}


@pytest.fixture(scope='module')
def isolated_source(tmp_path_factory):
    # Each worker gets a private copy. Never import modified code in the supervising process.
    root = tmp_path_factory.mktemp('escape-replay')
    for folder in ('src', 'sdk/src', 'tests', 'tools', RUNNERS):
        shutil.copytree(
            ROOT / folder,
            root / folder,
            ignore=shutil.ignore_patterns('.venv', '.qa', '.pytest_cache', '__pycache__', '*.pyc'),
        )
    # Adding the repository root to PYTHONPATH would hide the Runner's own tests package.
    shutil.copyfile(root / 'tools/capabilities/mutation_probe.py', root / 'src/_replay_probe.py')
    shutil.copyfile(ROOT / 'pytest.ini', root / 'pytest.ini')
    return root


def run_case(root, replay, report, *, faulty):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (root / 'src', root / 'sdk/src'))))
    command = [sys.executable, '-B', '-m', 'pytest']
    # Verify each Runner actually imports the isolated SDK at every stage.
    sdk_control = replay.source.startswith('sdk/src/')
    if sdk_control:
        target = root / replay.source
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        receipt = report.with_suffix('.json')
        env.update(LANGBOT_MUTATION_TARGET=str(target), LANGBOT_MUTATION_RECEIPT=str(receipt))
        command.extend(['-p', '_replay_probe'])
    result = subprocess.run(
        [*command, replay.test_id, '-q', '--tb=short', f'--junitxml={report}'],
        cwd=root / replay.workdir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == int(faulty), (result.stdout + result.stderr)[-2000:]
    evidence = {}
    if sdk_control:
        loaded = json.loads(receipt.read_text(encoding='utf-8'))
        assert loaded['modules'] and loaded['source'] == str(target) and loaded['sha256'] == digest, loaded
        assert loaded['tests'] == loaded['executed'] == [replay.test_id] and not loaded['incomplete'], loaded
        evidence = {'source': replay.source, 'sha256': digest, 'modules': loaded['modules']}
    (case,) = ElementTree.parse(report).iter('testcase')
    assert case.get('name') == replay.test_id.split('::')[-1]
    assert case.find('error') is None and case.find('skipped') is None
    failure = case.find('failure')
    if faulty:
        assert failure is not None and replay.symptom in (failure.text or ''), result.stdout[-2000:]
        if sdk_control:
            assert replay.symptom in failure.get('message', ''), result.stdout[-2000:]
    else:
        assert failure is None
    # Keep the expected red evidence separate from the all-green supervising JUnit.
    if output := os.getenv('LANGBOT_REPLAY_EVIDENCE'):
        issue = next(key for key, control in CONTROLS.items() if control == replay)
        path = Path(output) / issue / report.with_suffix('.json').name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    **evidence,
                    'case': replay.test_id,
                    'exit_code': result.returncode,
                    'confirmed_symptom': replay.symptom if faulty else None,
                },
                indent=2,
            )
            + '\n',
            encoding='utf-8',
        )


@pytest.mark.parametrize(
    'replay', [pytest.param(c, id=k, marks=pytest.mark.contract('escape_' + k)) for k, c in CONTROLS.items()]
)
def test_historical_defect_is_detected(isolated_source, tmp_path, replay):
    target = isolated_source / replay.source
    original = target.read_text(encoding='utf-8')
    assert original.count(replay.original) == 1, f'Update the replay anchor for {replay.source}'
    run_case(isolated_source, replay, tmp_path / 'clean.xml', faulty=False)
    try:
        target.write_text(original.replace(replay.original, replay.regression), encoding='utf-8')
        run_case(isolated_source, replay, tmp_path / 'fault.xml', faulty=True)
    finally:
        target.write_text(original, encoding='utf-8')
    run_case(isolated_source, replay, tmp_path / 'restored.xml', faulty=False)

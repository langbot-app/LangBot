"""Check a known bad behavior in a private copy of Core or one official plugin."""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from xml.etree import ElementTree

from tools.capabilities.mutation import generate_mutants

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ('plugins/Runner/LocalAgent/', 'plugins/KnowledgeEngine/LangRAG/')


def _locate(control, root):
    """Reject stale or ambiguous anchors before starting any test process."""
    source, test = control['source'], control['test']
    package = next((p for p in PACKAGES if source.startswith(p)), '')
    for path, prefix in ((source, package or 'src/'), (test.split('::')[0], package + 'tests/')):
        file = (root / path).resolve()
        if (
            not path.startswith(prefix)
            or '..' in Path(path).parts
            or not file.is_relative_to(root)
            or not file.is_file()
        ):
            raise ValueError(f'Invalid control path: {path}')
    if '::' not in test or not control['symptom'].strip():
        raise ValueError('A specific test and expected failure are required')
    text = (root / source).read_text(encoding='utf-8')
    tree = ast.parse(text)
    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == control['function']
    ]
    if len(functions) != 1:
        raise ValueError(f'Expected one function {control["function"]} in {source}')
    return package, text, tree, functions[0]


def prepare(control, root=ROOT):
    package, text, tree, fn = _locate(control, root)
    source = control['source']
    lines = text.splitlines(keepends=True)
    locations = [i for i in range(fn.lineno - 1, fn.end_lineno) if lines[i].strip() == control['original']]
    if len(locations) != 1:
        raise ValueError(f'Expected one anchor for {control["id"]}, found {len(locations)}')
    i = locations[0]
    lines[i] = lines[i].replace(control['original'], control['fault'])
    changed = ''.join(lines)
    compile(changed, source, 'exec')
    if ast.dump(ast.parse(changed)) == ast.dump(tree):
        raise ValueError(f'No change for {control["id"]}')
    return package, text, changed


def explore(controls, group, seed, limit):
    """Sample other sites in the guarded functions, once per line and without editing the checkout."""
    pool = {}
    seen = set()
    for control in controls:
        if control['invariant'].split('-')[0] != group:
            continue
        source = control['source']
        key = (source, control['function'])
        if key in seen:
            continue
        seen.add(key)
        package, text, _, fn = _locate(control, ROOT)
        lines = text.splitlines(keepends=True)
        start, end = fn.lineno - 1, fn.end_lineno
        # A large entry point can cover unrelated responsibilities before delivery.
        floor = start + 1
        if marker := control.get('explore_from'):
            matches = [i + 1 for i in range(start, end) if lines[i].strip() == marker]
            if len(matches) != 1:
                raise ValueError(f'Expected one exploration boundary for {control["id"]}')
            floor = matches[0]
        segment = textwrap.dedent(''.join(lines[start:end]))
        nearby = {}
        for c in controls:
            if (c['source'], c['function']) == key:
                prepare(c, ROOT)
                position = next(i + 1 for i in range(start, end) if lines[i].strip() == c['original'])
                nearby[position] = c
        for candidate in generate_mutants(segment, operators={'bool', 'if', 'cmp', 'const', 'bin'}):
            line = start + candidate.line
            if line < floor or line in nearby:
                continue
            fingerprint = hashlib.sha256(f'{seed}:{source}:{line}:{candidate.diff}'.encode()).hexdigest()
            # Keep the original context, including decorators and class indentation.
            mutated = textwrap.indent(candidate.source, ' ' * fn.col_offset) + '\n'
            changed = ''.join([*lines[:start], mutated, *lines[end:]])
            chosen = nearby[min(nearby, key=lambda pos: abs(pos - line))]
            entry = dict(
                source=source,
                function=chosen['function'],
                test=chosen['test'],
                invariant=chosen['invariant'],
                id='X-' + fingerprint[:12],
                symptom=None,
                operator=candidate.operator,
                line=line,
                diff=candidate.diff,
                variant=(package, text, changed),
            )
            if (source, line) not in pool or entry['id'] < pool[source, line]['id']:
                pool[source, line] = entry
    return sorted(pool.values(), key=lambda c: c['id'])[:limit]


def verdict(report, receipt, *, target, digest, test, symptom, code):
    """A failure outside the expected assertion must never earn detection credit."""
    if code not in (0, 1) or not receipt.is_file() or not report.is_file():
        return 'INCOMPLETE'
    data = json.loads(receipt.read_text(encoding='utf-8'))
    if (
        data['incomplete']
        or not data['modules']
        or data['source'] != str(target)
        or data['sha256'] != digest
        or data['tests'] != [test]
        or data['executed'] != [test]
    ):
        return 'INCOMPLETE'
    cases = ElementTree.parse(report).findall('.//testcase')
    if len(cases) != 1 or cases[0].get('name') != test.split('::')[-1]:
        return 'INCOMPLETE'
    case = cases[0]
    if case.find('error') is not None or case.find('skipped') is not None:
        return 'INCOMPLETE'
    failure = case.find('failure')
    if code == 0 and failure is None:
        return 'PASS'
    if code == 1 and failure is not None:
        message = failure.get('message', '')
        if symptom is None:
            return 'TEST_FAILURE'
        if message.startswith('AssertionError:') and symptom in message:
            return 'EXPECTED_FAILURE'
    return 'UNEXPECTED_FAILURE'


def _stage(work, target, test, symptom, output, stage, timeout):
    dest = output / stage
    dest.mkdir()
    report, receipt = dest / 'pytest.xml', dest / 'loaded.json'
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    runtime_log = dest / f'{output.name}-{stage}.log'
    command = [
        sys.executable,
        '-B',
        '-m',
        'pytest',
        '-p',
        'tools.capabilities.mutation_probe',
        '-q',
        '--tb=short',
        '--disable-warnings',
        '-o',
        'addopts=',
        '-o',
        'xfail_strict=true',
        f'--junitxml={report}',
        f'--log-file={runtime_log}',
        '--log-file-level=INFO',
        '--log-file-format=[%(asctime)s] [%(process)d] [%(levelname)s] %(name)s %(message)s',
        '--log-file-date-format=%Y-%m-%d %H:%M:%S',
        test,
    ]
    env = dict(
        os.environ,
        LANGBOT_MUTATION_TARGET=str(target),
        LANGBOT_MUTATION_RECEIPT=str(receipt),
        PYTHONPATH=os.pathsep.join(map(str, (work, work / 'src', ROOT / 'sdk/src', ROOT))),
        PYTEST_ADDOPTS='',
        PYTHONDONTWRITEBYTECODE='1',
        SPACE__DISABLE_TELEMETRY='true',
        ANONYMIZED_TELEMETRY='False',
    )
    start = time.monotonic()
    with (dest / 'pytest.log').open('wb') as log:
        try:
            result = subprocess.run(command, cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
            code = result.returncode
            status = verdict(report, receipt, target=target, digest=digest, test=test, symptom=symptom, code=code)
        except subprocess.TimeoutExpired:
            code, status = None, 'TIMEOUT'
    return dict(
        stage=stage,
        status=status,
        code=code,
        sha256=digest,
        command=command,
        cwd=str(work),
        seconds=round(time.monotonic() - start, 3),
    )


def replay(control, directory, timeout):
    out = directory / control['id']
    out.mkdir()
    row = {k: v for k, v in control.items() if k not in ('variant', 'diff')}
    row.update(status='INCOMPLETE', runs=[])
    try:
        package, original, changed = control.get('variant') or prepare(control, ROOT)
        compile(changed, control['source'], 'exec')
        source = control['source']
        diff = difflib.unified_diff(original.splitlines(True), changed.splitlines(True), 'a/' + source, 'b/' + source)
        (out / 'change.diff').write_text(''.join(diff), encoding='utf-8')
        if 'diff' in control:
            (out / 'operator.diff').write_text(control['diff'], encoding='utf-8')
        test = control['test'].removeprefix(package)
        with tempfile.TemporaryDirectory(prefix='langbot-control-') as tmp:
            work = Path(tmp).resolve() / 'copy'
            ignore = shutil.ignore_patterns(
                '.venv', '__pycache__', '*.pyc', '.pytest_cache', '.ruff_cache', '.hypothesis', '.qa'
            )
            if package:
                shutil.copytree(ROOT / package, work, ignore=ignore)
            else:
                for folder in ('src', 'tests'):
                    shutil.copytree(ROOT / folder, work / folder, ignore=ignore)
                shutil.copyfile(ROOT / 'pytest.ini', work / 'pytest.ini')
            target = work / source.removeprefix(package)

            def run(stage):
                expected = changed if stage == 'fault' else original
                if target.read_text(encoding='utf-8') != expected:
                    raise ValueError(f'Unexpected source for {stage}')
                record = _stage(work, target, test, control['symptom'], out, stage, timeout)
                row['runs'].append(record)
                return record['status']

            baseline = run('baseline')
            if baseline != 'PASS':
                row['status'] = (
                    'BASELINE_FAILED' if baseline in ('EXPECTED_FAILURE', 'UNEXPECTED_FAILURE') else baseline
                )
                return row
            try:
                target.write_text(changed, encoding='utf-8')
                fault = run('fault')
            finally:
                target.write_text(original, encoding='utf-8')
                restored = run('restored')
            if restored != 'PASS':
                row['status'] = 'RESTORE_FAILED'
            else:
                row['status'] = {'EXPECTED_FAILURE': 'KILLED', 'PASS': 'SURVIVED'}.get(fault, fault)
    except (OSError, ValueError, SyntaxError, ElementTree.ParseError, KeyError) as exc:
        row['error'] = str(exc)
    return row

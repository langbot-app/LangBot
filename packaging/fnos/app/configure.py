"""Apply the wizard port without rewriting unrelated YAML or custom webhook URLs."""

import os
from pathlib import Path
import re
import sys
import tempfile

import yaml


def configure(data, port):
    if not 1 <= port <= 65535:
        raise ValueError('Invalid port')
    dest = data / 'config.yaml'
    source = dest if dest.exists() else Path('src/langbot/templates/config.yaml')
    text = source.read_text('utf8')
    api = next(v for k, v in yaml.compose(text).value if k.value == 'api')
    changes = []
    for key, value in api.value:
        if not isinstance(value, yaml.ScalarNode):
            continue
        if key.value == 'port':
            replacement = str(port)
        elif key.value == 'webhook_prefix' and re.fullmatch(r'http://127\.0\.0\.1:\d+', value.value):
            replacement = f"'http://127.0.0.1:{port}'"
        else:
            continue
        changes.append((value.start_mark.index, value.end_mark.index, replacement))
    for start, end, replacement in sorted(changes, reverse=True):
        text = text[:start] + replacement + text[end:]
    if yaml.safe_load(text)['api']['port'] != port:
        raise ValueError('Cannot update api.port')
    with tempfile.NamedTemporaryFile(dir=data, delete=False, mode='w', encoding='utf8') as tmp:
        tmp.write(text)
    os.replace(tmp.name, dest)


if __name__ == '__main__':
    configure(Path(sys.argv[1]), int(sys.argv[2]))

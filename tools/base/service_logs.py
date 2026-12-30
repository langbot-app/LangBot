"""Parse service output, keeping multiline records together within each file."""

import re
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path


ANSI = re.compile(r'\x1b\[[\d;]*m')
OLD = re.compile(
    r'(?:\([^)]*\) )?\[(?P<ts>\d\d-\d\d [\d:.]+)\] (?:\([^)]*\) )?(?P<file>\S+) \((?P<line>\d+)\) - \[(?P<level>\w+)\] : (?P<msg>.*)'
)
NEW = re.compile(
    r'\[(?P<ts>\d{4}-[\d: .+T-]+)\] (?P<level>\w+) +\[(?P<module>[^\]]+)\] (?P<func>\S+) \((?P<file>.+?):(?P<line>\d+)\) \[\d+\]\[[^\]]*\]\[[^\]]*\]\[(?P<trace>[^\]]*)\] (?P<msg>.*)'
)
HYPER = re.compile(r'\[(?P<ts>\d{4}-[^\]]+)\] \[\d+\] \[(?P<level>\w+)\] (?P<msg>.*)')
ACCESS = re.compile(r'\S+ ([A-Z]+) (\S+) (?:HTTP/)?[\d.]+ (\d{3})(?: |$)')
WARNING = re.compile(r'(?:(?P<file>.+?):(?P<line>\d+): )?(?P<exc_type>\w*Warning):\s*(?P<msg>.*)')
EXCEPTION = re.compile(r'([\w.]+(?:Error|Exception|Interrupt|Exit))(?::\s*(.*)|$)')
TRACE = 'Traceback (most recent call last):'


# Core writes these startup messages before the structured logger is attached.
CORE_BANNER = (
    '',
    ' _                   ___      _',
    '| |   __ _ _ _  __ _| _ ) ___| |_',
    "| |__/ _` | ' \\/ _` | _ \\/ _ \\  _|",
    '|____\\__,_|_||_\\__, |___/\\___/\\__|',
    '               |___/',
    '',
    '⭐️ Open Source 开源地址: https://github.com/langbot-app/LangBot',
    '📖 Documentation 文档地址: https://langbot.app/docs',
    '',
)
LITELLM_HELP = (
    '',
    'Give Feedback / Get Help: https://github.com/BerriAI/litellm/issues/new',
    "LiteLLM.Info: If you need to debug this error, use `litellm.turn_on_debug()'.",
    '',
)
CORE_STARTUP = re.compile(
    r'Migrated workspace\.invitations\.email to the top-level email section'
    r'|apply env override to config: env_key: [A-Z][A-Z0-9_]*'
    r'|LangBot instance id: instance_[a-f0-9-]{36}'
    r'|LangBot edition: (?:community|enterprise|cloud)'
)
LITELLM = re.compile(
    r'\d{2}:\d{2}:\d{2} - LiteLLM:(?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL): '
    r'(?P<file>[^:]+):(?P<line>\d+) - (?P<msg>.*)'
)


@dataclass(slots=True)
class Record:
    service: str
    msg: str
    level: str = ''
    ts: str | None = None
    module: str = ''
    func: str = ''
    file: str = ''
    line: int | None = None
    trace: str = ''
    exc_type: str = ''
    continuation: list[str] = field(default_factory=list)
    access: tuple = ()
    sample: str = ''
    log_line: int | None = None


def parse(text, service):
    if CORE_STARTUP.fullmatch(text):
        return Record('core', text, 'INFO', module='CORE.STARTUP', sample=text)
    if text.startswith(('[', '(')):
        match = OLD.match(text) or NEW.match(text) or HYPER.match(text)
    else:
        match = LITELLM.match(text)
        if not match and 'Warning:' in text:
            match = WARNING.match(text)
    if not match:
        return Record(service, text, 'ERROR' if text == TRACE else '', sample=text)
    fields = {key: value for key, value in match.groupdict().items() if value is not None}
    if 'line' in fields:
        fields['line'] = int(fields['line'])
    if match.re is LITELLM:
        fields.update(module='LiteLLM')
    if match.re is WARNING:
        fields.update(level='WARN', file=Path(fields.get('file', '')).name)
    record = Record(service, **fields, sample=text)
    if match.re is NEW:
        prefix, _, suffix = record.module.partition('.')
        if prefix in ('CORE', 'RUNTIME', 'BOX', 'PLUGIN'):
            record.service = 'plugin:' + suffix if prefix == 'PLUGIN' else prefix.lower()
    if match.re in (NEW, HYPER) and (access := ACCESS.match(record.msg)):
        method, path, status = access.groups()
        record.access = method, path.partition('?')[0], int(status)
        record.level = 'ERROR' if status.startswith('5') else 'WARN' if status.startswith('4') else 'INFO'
    record.level = {'WARNING': 'WARN', 'CRITICAL': 'FATAL'}.get(record.level, record.level)
    if record.level in ('ERROR', 'FATAL', 'WARN') and (exc := EXCEPTION.match(record.msg)):
        record.exc_type = exc[1]
    return record


def _console_lines(lines):
    """Only consume complete known blocks. Replay mismatches with their original line numbers."""
    stream = iter(enumerate((ANSI.sub('', raw.rstrip('\r\n')) for raw in lines), 1))
    for number, text in stream:
        if text:
            yield number, text, ''
            continue
        # Both blocks start with a blank line. Only the banner can start the file.
        pending = [(number, text), *islice(stream, 1)]
        block = CORE_BANNER if number == 1 and pending[-1][1].rstrip() == CORE_BANNER[1] else LITELLM_HELP
        if pending[-1][1].rstrip() == block[1]:
            pending.extend(islice(stream, len(block) - 2))
        module = ''
        if tuple(value.rstrip() for _, value in pending) == block:
            module = 'CORE.STARTUP' if block is CORE_BANNER else 'LiteLLM'
        for line_no, value in pending:
            yield line_no, value, module


def records(lines, service):
    previous = None
    last_timestamp = None
    in_trace = False
    for line_no, text, console in _console_lines(lines):
        if previous and previous.level:
            if (
                text.startswith('\t')
                or (in_trace and text.startswith(' '))
                or (previous.exc_type.endswith('Warning') and text.startswith('  '))
            ):
                previous.continuation.append(text)
                continue
            if in_trace and re.fullmatch(r'[\w.]+(?::.*)?', text):
                previous.continuation.append(text)
                previous.exc_type = text.partition(':')[0]
                previous.sample += '\n' + text
                in_trace = False
                continue
        if previous is not None:
            yield previous
        if console:
            previous = Record(
                'core' if console == 'CORE.STARTUP' else service, text, 'INFO', module=console, sample=text
            )
        else:
            previous = parse(text, service)
        previous.log_line = line_no
        in_trace = text == TRACE
        if in_trace:
            previous.ts = last_timestamp
        elif previous.ts:
            last_timestamp = previous.ts
    if previous is not None:
        yield previous

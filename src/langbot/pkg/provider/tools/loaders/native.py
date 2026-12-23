from __future__ import annotations

import fnmatch
import json
import posixpath

import langbot_plugin.api.entities.builtin.resource.tool as resource_tool
from langbot_plugin.api.entities.events import pipeline_query
import regex

from .. import loader
from ..errors import ToolNotFoundError
from .availability import is_box_backend_available
from . import skill as skill_loader
from ....api.http.context import ExecutionContext

EXEC_TOOL_NAME = 'exec'
READ_TOOL_NAME = 'read'
WRITE_TOOL_NAME = 'write'
EDIT_TOOL_NAME = 'edit'
GLOB_TOOL_NAME = 'glob'
GREP_TOOL_NAME = 'grep'

SANDBOX_TOOL_NAMES = {EXEC_TOOL_NAME, READ_TOOL_NAME, WRITE_TOOL_NAME, EDIT_TOOL_NAME, GLOB_TOOL_NAME, GREP_TOOL_NAME}

# Skip these dirs during grep walk to avoid noise
_SKIP_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', '.tox', 'dist', 'build'}

_DEFAULT_READ_MAX_LINES = 2000
_MAX_READ_MAX_LINES = 10000
_DEFAULT_TOOL_RESULT_MAX_BYTES = 50 * 1024
_BOX_FILE_SCRIPT_MAX_BYTES = 2048
_MAX_HOST_EDIT_FILE_BYTES = 1024 * 1024
_GLOB_MAX_MATCHES = 100
_FILE_WALK_MAX_ENTRIES = 100_000
_DIRECTORY_MAX_ENTRIES = 10_000
_GREP_MAX_MATCHES = 200
_GREP_MAX_FILES = 5000
_GREP_MAX_LINE_CHARS = 500
_GREP_MAX_SCAN_LINE_CHARS = 1024 * 1024
_GREP_MAX_FILE_SCAN_CHARS = 10 * 1024 * 1024
_GREP_MAX_TOTAL_SCAN_CHARS = 50 * 1024 * 1024
_GREP_MAX_PATTERN_CHARS = 1024
_GREP_REGEX_TIMEOUT_SECONDS = 0.25


def _script_string(value: str) -> str:
    # These literals are parsed by the guest Python interpreter. JSON's ASCII
    # surrogate pairs would become two unencodable code points in Python.
    return json.dumps(value, ensure_ascii=False)


def _relative_workspace_parts(path: str) -> tuple[str, ...]:
    normalized = posixpath.normpath(str(path or '/workspace').strip() or '/workspace')
    if normalized == '/workspace':
        return ()
    if not normalized.startswith('/workspace/'):
        raise ValueError('Path escapes the workspace boundary.')

    parts = tuple(part for part in normalized.removeprefix('/workspace/').split('/') if part)
    if any(part in {'.', '..'} or '\x00' in part for part in parts):
        raise ValueError('Path escapes the workspace boundary.')
    return parts


class NativeToolLoader(loader.ToolLoader):
    def __init__(self, ap):
        super().__init__(ap)
        self._tools: list[resource_tool.LLMTool] | None = None
        self._backend_available: bool | None = None

    async def initialize(self):
        """Check if backend is truly available at startup."""
        self._backend_available = await self._check_backend_available()
        if self._backend_available:
            self.ap.logger.info('Native sandbox tools (exec/read/write/edit/glob/grep) are available.')
        else:
            self.ap.logger.warning(
                'Native sandbox tools (exec/read/write/edit/glob/grep) are NOT available. '
                'No sandbox backend (Docker/nsjail/E2B) is ready. '
                'Trusted local development may explicitly select box.backend=host. '
                'The LLM will not have access to code execution or file operation tools.'
            )

    async def _check_backend_available(self) -> bool:
        """Check if the box backend is truly available (not just the runtime)."""
        return await is_box_backend_available(self.ap)

    @staticmethod
    def _execution_context(query: pipeline_query.Query) -> ExecutionContext:
        attached_context = getattr(query, '_execution_context', None)
        if isinstance(attached_context, ExecutionContext):
            return attached_context
        return ExecutionContext(
            instance_uuid=str(getattr(query, 'instance_uuid', '') or ''),
            workspace_uuid=str(getattr(query, 'workspace_uuid', '') or ''),
            placement_generation=getattr(query, 'placement_generation', 0) or 0,
            bot_uuid=getattr(query, 'bot_uuid', None),
            pipeline_uuid=getattr(query, 'pipeline_uuid', None),
            query_uuid=getattr(query, 'query_uuid', None),
            entitlement_revision=getattr(query, 'entitlement_revision', 0),
        )

    async def get_tools(self, bound_plugins: list[str] | None = None) -> list[resource_tool.LLMTool]:
        if not await self._is_sandbox_available():
            return []
        if self._tools is None:
            self._tools = [
                self._build_exec_tool(),
                self._build_read_tool(),
                self._build_write_tool(),
                self._build_edit_tool(),
                self._build_glob_tool(),
                self._build_grep_tool(),
            ]
        return list(self._tools)

    async def has_tool(self, name: str) -> bool:
        return name in SANDBOX_TOOL_NAMES and await self._is_sandbox_available()

    @staticmethod
    def recognizes_tool(name: str) -> bool:
        return name in SANDBOX_TOOL_NAMES

    async def invoke_tool(self, name: str, parameters: dict, query: pipeline_query.Query):
        from ....box.runner import binding_for

        binding_for(query)
        require_sandbox = getattr(
            getattr(self.ap, 'box_service', None),
            'require_workspace_sandbox',
            None,
        )
        if callable(require_sandbox):
            await require_sandbox(self._execution_context(query))
        if name == EXEC_TOOL_NAME:
            return await self._invoke_exec(parameters, query)
        if name == READ_TOOL_NAME:
            return await self._invoke_read(parameters, query)
        if name == WRITE_TOOL_NAME:
            return await self._invoke_write(parameters, query)
        if name == EDIT_TOOL_NAME:
            return await self._invoke_edit(parameters, query)
        if name == GLOB_TOOL_NAME:
            return await self._invoke_glob(parameters, query)
        if name == GREP_TOOL_NAME:
            return await self._invoke_grep(parameters, query)
        raise ToolNotFoundError(name)

    async def shutdown(self):
        pass

    async def _invoke_exec(self, parameters: dict, query: pipeline_query.Query) -> dict:
        command = str(parameters['command'])
        workdir = str(parameters.get('workdir', '/workspace') or '/workspace')
        selected_skill_name: str | None = None

        # Validate that skill references target activated skills.
        selected_skill, _ = skill_loader.resolve_virtual_skill_path(
            self.ap,
            query,
            workdir,
            include_visible=False,
            include_activated=True,
        )
        referenced_skill_names = skill_loader.find_referenced_skill_names(command, query)

        if selected_skill is None and referenced_skill_names:
            if len(referenced_skill_names) > 1:
                raise ValueError('exec can target at most one activated skill package per call.')
            selected_skill = skill_loader.get_activated_skill(query, referenced_skill_names[0])
            if selected_skill is None:
                raise ValueError(
                    f'Skill "{referenced_skill_names[0]}" must be activated before exec can run in its package.'
                )

        if selected_skill is not None:
            selected_skill_name = str(selected_skill.get('name', '') or '')
            if referenced_skill_names and any(name != selected_skill_name for name in referenced_skill_names):
                raise ValueError('exec can reference files from only one activated skill package per call.')

            # Wrap command with Python venv bootstrap if the skill has a Python project.
            # Dependency state stays writable and separate from the published package.
            skill_mount = skill_loader.get_virtual_skill_mount_path(selected_skill_name, selected_skill['revision'])
            legacy_mount = skill_loader.get_virtual_skill_mount_path(selected_skill_name)
            command = regex.sub(regex.escape(legacy_mount) + r'(?![A-Za-z0-9_-])', skill_mount, command)
            if workdir == legacy_mount or workdir.startswith(legacy_mount + '/'):
                workdir = skill_mount + workdir[len(legacy_mount) :]
            parameters = {**parameters, 'command': command, 'workdir': workdir}
            if selected_skill.get('python_project') is True:
                revision_key = str(selected_skill.get('revision', '') or '').removeprefix('sha256:')
                if not revision_key:
                    raise ValueError(f'Activated skill "{selected_skill_name}" has no pinned revision.')
                parameters = dict(parameters)
                parameters['command'] = skill_loader.wrap_skill_command_with_python_env(
                    command,
                    mount_path=skill_mount,
                    state_path=f'/workspace/.skill-envs/{selected_skill_name}/{revision_key}',
                )

        # Package paths contain the pinned digest, so no shared alias changes underneath another run.
        result = await self.ap.box_service.execute_tool(parameters, query)
        result = self._normalize_exec_result(result)
        return result

    def _validate_workspace_path(
        self,
        query: pipeline_query.Query,
        sandbox_path: str,
        *,
        include_visible: bool,
        include_activated: bool,
    ) -> None:
        _, rewritten_path = skill_loader.resolve_virtual_skill_path(
            self.ap,
            query,
            sandbox_path,
            include_visible=include_visible,
            include_activated=include_activated,
        )
        _relative_workspace_parts(rewritten_path)

    def _resolve_skill_relative_path(
        self,
        query: pipeline_query.Query,
        sandbox_path: str,
        *,
        include_visible: bool,
        include_activated: bool,
    ) -> tuple[dict, str] | None:
        selected_skill, rewritten_path = skill_loader.resolve_virtual_skill_path(
            self.ap,
            query,
            sandbox_path,
            include_visible=include_visible,
            include_activated=include_activated,
        )
        if selected_skill is None:
            return None

        relative = '/'.join(_relative_workspace_parts(rewritten_path)) or '.'
        return selected_skill, relative

    def _box_file_path(self, path: str, query: pipeline_query.Query) -> tuple[str, str]:
        request = self._resolve_skill_relative_path(query, path, include_visible=False, include_activated=True)
        if request is None:
            return path, '/workspace'
        skill, relative = request
        root = skill_loader.get_virtual_skill_mount_path(skill['name'], skill['revision'])
        return (root if relative == '.' else f'{root}/{relative}'), root

    async def _run_workspace_file_script(self, script: str, query: pipeline_query.Query) -> dict:
        # Box file tools need Python 3 (f-strings, etc.). Prefer `python3` and
        # never fall back to unversioned `python`, which may still be Python 2
        # on host-rootfs nsjail mounts (LangBot #2603). Missing python3 yields a
        # clear JSON error instead of a SyntaxError tool result.
        command = (
            'PYTHON_BIN=$(command -v python3 || true); '
            'if [ -z "$PYTHON_BIN" ]; then '
            'printf \'%s\\n\' \'{"ok": false, "error": "Python 3 interpreter not found in Box (python3 required for native file tools)"}\'; '
            'exit 0; '
            'fi; '
            f'"$PYTHON_BIN" - <<\'PY\'\n{script}\nPY'
        )
        service = self.ap.box_service
        if callable(getattr(type(service), 'execute_file_operation', None)):
            return await service.execute_file_operation(command, query)
        # Legacy embedders only expose the exec API.
        result = await service.execute_tool(
            {
                'command': command,
                'timeout_sec': 30,
            },
            query,
        )
        if not result.get('ok'):
            return {
                'ok': False,
                'error': result.get('stderr') or result.get('stdout') or 'Box execution failed',
                'status': result.get('status'),
                'exit_code': result.get('exit_code'),
            }
        stdout = str(result.get('stdout') or '').strip()
        try:
            return json.loads(stdout.splitlines()[-1])
        except Exception:
            return {'ok': False, 'error': stdout or 'Box file operation returned no result'}

    async def _read_workspace_via_box(self, path: str, parameters: dict, query: pipeline_query.Query) -> dict:
        path, allowed_root = self._box_file_path(path, query)
        offset = self._positive_int(parameters.get('offset'), default=1)
        byte_offset = self._non_negative_int(parameters.get('byte_offset'), default=0)
        max_lines = self._positive_int(
            parameters.get('limit'),
            default=_DEFAULT_READ_MAX_LINES,
            max_value=_MAX_READ_MAX_LINES,
        )
        # Keep the existing read page size independent of the exec display budget.
        max_bytes = min(
            self._positive_int(parameters.get('max_bytes'), default=_DEFAULT_TOOL_RESULT_MAX_BYTES),
            _BOX_FILE_SCRIPT_MAX_BYTES,
        )
        encoding = self._read_encoding(parameters)
        script = f"""
import base64, json, os
path = {_script_string(path)}
allowed_root = {_script_string(allowed_root)}
offset = {offset}
byte_offset = {byte_offset}
max_lines = {max_lines}
max_bytes = {max_bytes}
encoding = {json.dumps(encoding)}
if path != allowed_root and not path.startswith(allowed_root + '/'):
    print(json.dumps({{'ok': False, 'error': 'Path is outside the authorized package or Workspace.'}}))
elif not os.path.exists(path):
    print(json.dumps({{'ok': False, 'error': f'File not found: {{path}}'}}))
elif os.path.isdir(path):
    entries = []
    directory_truncated = False
    directory_bytes = 0
    with os.scandir(path) as iterator:
        for entry in iterator:
            entry_bytes = len(entry.name.encode('utf-8', errors='replace')) + 1
            if len(entries) >= {_DIRECTORY_MAX_ENTRIES} or directory_bytes + entry_bytes > {_DEFAULT_TOOL_RESULT_MAX_BYTES}:
                directory_truncated = True
                break
            directory_bytes += entry_bytes
            entries.append(entry.name)
    entries.sort()
    content = '\\n'.join(entries)
    print(json.dumps({{
        'ok': True,
        'content': content,
        'is_directory': True,
        'total': len(entries) + int(directory_truncated),
        'truncated': directory_truncated,
        'truncated_by': ('entries' if len(entries) >= {_DIRECTORY_MAX_ENTRIES} else 'bytes') if directory_truncated else None,
    }}))
elif encoding == 'base64':
    size_bytes = os.path.getsize(path)
    with open(path, 'rb') as f:
        f.seek(byte_offset)
        data = f.read(max_bytes + 1)
    chunk = data[:max_bytes]
    has_more = len(data) > max_bytes
    print(json.dumps({{
        'ok': True,
        'content': base64.b64encode(chunk).decode('ascii'),
        'encoding': 'base64',
        'byte_offset': byte_offset,
        'length': len(chunk),
        'size_bytes': size_bytes,
        'has_more': has_more,
        'next_byte_offset': byte_offset + len(chunk) if has_more else None,
        'max_bytes': max_bytes,
    }}))
else:
    lines = []
    output_bytes = 0
    end_line = offset - 1
    truncated = False
    truncated_by = None
    next_offset = None
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        for line_number, line in enumerate(f, 1):
            if line_number < offset:
                continue
            if len(lines) >= max_lines:
                truncated = True
                truncated_by = 'lines'
                next_offset = line_number
                break
            text_line = line.rstrip('\\n')
            line_bytes = len(text_line.encode('utf-8')) + (1 if lines else 0)
            if output_bytes + line_bytes > max_bytes:
                truncated = True
                truncated_by = 'bytes'
                next_offset = line_number
                if not lines:
                    lines.append(f'[Line {{line_number}} exceeds the {{max_bytes}}B read limit]')
                break
            lines.append(text_line)
            output_bytes += line_bytes
            end_line = line_number
    print(json.dumps({{
        'ok': True,
        'content': '\\n'.join(lines),
        'truncated': truncated,
        'truncated_by': truncated_by,
        'start_line': offset,
        'end_line': end_line,
        'next_offset': next_offset,
        'max_lines': max_lines,
        'max_bytes': max_bytes,
    }}))
""".strip()
        return await self._run_workspace_file_script(script, query)

    async def _write_workspace_via_box(
        self,
        path: str,
        content: str,
        parameters: dict,
        query: pipeline_query.Query,
    ) -> dict:
        encoding, mode = self._write_options(parameters)
        script = f"""
import base64, json, os
path = {_script_string(path)}
content = {_script_string(content)}
encoding = {json.dumps(encoding)}
mode = {json.dumps(mode)}
if not path.startswith('/workspace'):
    print(json.dumps({{'ok': False, 'error': 'Path must be under /workspace.'}}))
else:
    os.makedirs(os.path.dirname(path) or '/workspace', exist_ok=True)
    if encoding == 'base64':
        try:
            data = base64.b64decode(content, validate=True)
        except Exception as exc:
            print(json.dumps({{'ok': False, 'error': f'invalid base64 content: {{exc}}'}}))
        else:
            with open(path, 'ab' if mode == 'append' else 'wb') as f:
                f.write(data)
            print(json.dumps({{'ok': True, 'path': path}}))
    else:
        with open(path, 'a' if mode == 'append' else 'w', encoding='utf-8') as f:
            f.write(content)
        print(json.dumps({{'ok': True, 'path': path}}))
""".strip()
        return await self._run_workspace_file_script(script, query)

    async def _edit_workspace_via_box(
        self,
        path: str,
        old_string: str,
        new_string: str,
        query: pipeline_query.Query,
    ) -> dict:
        script = f"""
import json, os
path = {_script_string(path)}
old_string = {_script_string(old_string)}
new_string = {_script_string(new_string)}
if not path.startswith('/workspace'):
    print(json.dumps({{'ok': False, 'error': 'Path must be under /workspace.'}}))
elif not os.path.isfile(path):
    print(json.dumps({{'ok': False, 'error': f'File not found: {{path}}'}}))
elif os.path.getsize(path) > {_MAX_HOST_EDIT_FILE_BYTES}:
    print(json.dumps({{'ok': False, 'error': 'File exceeds the {_MAX_HOST_EDIT_FILE_BYTES}-byte edit limit.'}}))
else:
    with open(path, 'rb') as f:
        raw_content = f.read({_MAX_HOST_EDIT_FILE_BYTES + 1})
    if len(raw_content) > {_MAX_HOST_EDIT_FILE_BYTES}:
        print(json.dumps({{'ok': False, 'error': 'File exceeds the {_MAX_HOST_EDIT_FILE_BYTES}-byte edit limit.'}}))
        raise SystemExit(0)
    try:
        content = raw_content.decode('utf-8')
    except UnicodeDecodeError:
        print(json.dumps({{'ok': False, 'error': 'Cannot edit file: expected UTF-8 text.'}}))
        raise SystemExit(0)
    count = content.count(old_string)
    if count == 0:
        print(json.dumps({{'ok': False, 'error': 'old_string not found in file.'}}))
    elif count > 1:
        print(json.dumps({{'ok': False, 'error': f'old_string matches {{count}} locations; provide a more unique string.'}}))
    else:
        new_content = content.replace(old_string, new_string, 1)
        if len(new_content.encode('utf-8')) > {_MAX_HOST_EDIT_FILE_BYTES}:
            print(json.dumps({{'ok': False, 'error': 'Edited file exceeds the {_MAX_HOST_EDIT_FILE_BYTES}-byte limit.'}}))
            raise SystemExit(0)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(new_content)
        print(json.dumps({{'ok': True, 'path': path}}))
""".strip()
        return await self._run_workspace_file_script(script, query)

    async def _glob_workspace_via_box(self, path: str, pattern: str, query: pipeline_query.Query) -> dict:
        path, allowed_root = self._box_file_path(path, query)
        script = f"""
import heapq, json, os
from pathlib import Path
path = {_script_string(path)}
pattern = {_script_string(pattern)}
skip_dirs = {json.dumps(sorted(_SKIP_DIRS))}
allowed_root = {_script_string(allowed_root)}
if path != allowed_root and not path.startswith(allowed_root + '/'):
    print(json.dumps({{'ok': False, 'error': 'Path is outside the authorized package or Workspace.'}}))
elif not os.path.isdir(path):
    print(json.dumps({{'ok': False, 'error': f'Path is not a directory: {{path}}'}}))
else:
    base = Path(path)
    newest_hits = []
    total = 0
    entries_seen = 0
    scan_truncated = False
    for item in base.rglob(pattern):
        entries_seen += 1
        if entries_seen > {_FILE_WALK_MAX_ENTRIES}:
            scan_truncated = True
            break
        if any(part in skip_dirs for part in item.parts):
            continue
        total += 1
        try:
            mtime = item.stat().st_mtime
        except OSError:
            mtime = 0
        candidate = (mtime, str(item))
        if len(newest_hits) < {_GLOB_MAX_MATCHES}:
            heapq.heappush(newest_hits, candidate)
        elif candidate > newest_hits[0]:
            heapq.heapreplace(newest_hits, candidate)
    shown = [Path(item_path) for _mtime, item_path in sorted(newest_hits, reverse=True)]
    matches = []
    output_bytes = 0
    truncated_by_bytes = False
    for item in shown:
        rel = os.path.relpath(str(item), path)
        sandbox_path = os.path.join(path, rel).replace(os.sep, '/')
        entry_bytes = len(sandbox_path.encode('utf-8')) + (1 if matches else 0)
        if output_bytes + entry_bytes > {_DEFAULT_TOOL_RESULT_MAX_BYTES}:
            truncated_by_bytes = True
            break
        matches.append(sandbox_path)
        output_bytes += entry_bytes
    print(json.dumps({{
        'ok': True,
        'matches': matches,
        'preview': '\\n'.join(matches),
        'total': total,
        'truncated': scan_truncated or total > len(matches) or truncated_by_bytes,
        'truncated_by': (
            'scan' if scan_truncated
            else ('bytes' if truncated_by_bytes else ('matches' if total > len(matches) else None))
        ),
    }}))
""".strip()
        return await self._run_workspace_file_script(script, query)

    async def _grep_workspace_via_box(
        self,
        path: str,
        pattern: str,
        include: str | None,
        query: pipeline_query.Query,
    ) -> dict:
        path, allowed_root = self._box_file_path(path, query)
        script = f"""
import json, os, re, signal, time
from pathlib import Path
path = {_script_string(path)}
pattern = {_script_string(pattern)}
include = {include!r}
skip_dirs = {json.dumps(sorted(_SKIP_DIRS))}
allowed_root = {_script_string(allowed_root)}
def regex_timeout(_signum, _frame):
    raise TimeoutError
has_timer = hasattr(signal, 'setitimer')
if has_timer:
    signal.signal(signal.SIGALRM, regex_timeout)
try:
    regex = re.compile(pattern)
except re.error as exc:
    print(json.dumps({{'ok': False, 'error': f'Invalid regex: {{exc}}'}}))
else:
    if path != allowed_root and not path.startswith(allowed_root + '/'):
        print(json.dumps({{'ok': False, 'error': 'Path is outside the authorized package or Workspace.'}}))
    elif not os.path.exists(path):
        print(json.dumps({{'ok': False, 'error': f'Path not found: {{path}}'}}))
    else:
        regex_deadline = time.monotonic() + {_GREP_REGEX_TIMEOUT_SECONDS}
        def bounded_search(value):
            if not has_timer:
                return regex.search(value)
            remaining = regex_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            signal.setitimer(signal.ITIMER_REAL, remaining)
            try:
                return regex.search(value)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)

        base = Path(path)
        if base.is_file():
            files = [base]
        else:
            files = []
            for item in base.rglob(include or '*'):
                if any(part in skip_dirs for part in item.parts):
                    continue
                if item.is_file():
                    files.append(item)
                if len(files) >= {_GREP_MAX_FILES}:
                    break

        matches = []
        output_bytes = 0
        truncated_by = None
        total_chars_seen = 0
        for fp in files:
            try:
                handle = fp.open('r', encoding='utf-8', errors='ignore')
            except OSError:
                continue
            file_chars_seen = 0
            with handle:
                lineno = 0
                while True:
                    line = handle.readline({_GREP_MAX_SCAN_LINE_CHARS + 1})
                    if not line:
                        break
                    lineno += 1
                    file_chars_seen += len(line)
                    total_chars_seen += len(line)
                    if (
                        file_chars_seen > {_GREP_MAX_FILE_SCAN_CHARS}
                        or total_chars_seen > {_GREP_MAX_TOTAL_SCAN_CHARS}
                    ):
                        truncated_by = 'scan'
                        break
                    if len(line) > {_GREP_MAX_SCAN_LINE_CHARS} and not line.endswith('\\n'):
                        truncated_by = truncated_by or 'line'
                        break
                    try:
                        matched = bounded_search(line)
                    except TimeoutError:
                        print(json.dumps({{'ok': False, 'error': 'Regex search timed out'}}))
                        raise SystemExit(0)
                    if matched:
                        if base.is_file():
                            file_path = path
                        else:
                            rel = os.path.relpath(str(fp), path)
                            file_path = os.path.join(path, rel).replace(os.sep, '/')
                        content = line.rstrip()
                        line_truncated = False
                        if len(content) > {_GREP_MAX_LINE_CHARS}:
                            content = content[:{_GREP_MAX_LINE_CHARS}] + '... [truncated]'
                            line_truncated = True
                        entry = {{'file': file_path, 'line': lineno, 'content': content}}
                        entry_bytes = len(json.dumps(entry, ensure_ascii=False).encode('utf-8')) + 1
                        if output_bytes + entry_bytes > {_DEFAULT_TOOL_RESULT_MAX_BYTES}:
                            truncated_by = 'bytes'
                            break
                        if line_truncated and truncated_by is None:
                            truncated_by = 'line'
                        matches.append(entry)
                        output_bytes += entry_bytes
                        if len(matches) >= {_GREP_MAX_MATCHES}:
                            truncated_by = truncated_by or 'matches'
                            break
                if truncated_by in ('bytes', 'scan') or len(matches) >= {_GREP_MAX_MATCHES}:
                    break
            if truncated_by in ('bytes', 'scan') or len(matches) >= {_GREP_MAX_MATCHES}:
                break

        print(json.dumps({{
            'ok': True,
            'matches': matches,
            'total': len(matches),
            'truncated': truncated_by is not None,
            'truncated_by': truncated_by,
        }}))
""".strip()
        return await self._run_workspace_file_script(script, query)

    async def _invoke_read(self, parameters: dict, query: pipeline_query.Query) -> dict:
        path = parameters['path']
        self.ap.logger.info(f'read tool invoked: query_id={query.query_id} path={path}')
        skill_request = self._resolve_skill_relative_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        skill_repository = getattr(self.ap, 'skill_repository', None)
        if skill_request is not None and skill_repository is not None:
            selected_skill, relative = skill_request
            try:
                result = await skill_repository.read_skill_resource(
                    self._execution_context(query),
                    selected_skill['name'],
                    relative,
                    expected_revision=selected_skill.get('revision'),
                )
                return self._build_read_result_from_text(str(result.get('content', '')), parameters)
            except Exception:
                try:
                    result = await skill_repository.list_skill_resources(
                        self._execution_context(query),
                        selected_skill['name'],
                        relative,
                        expected_revision=selected_skill.get('revision'),
                    )
                    entries = [entry['name'] for entry in result.get('entries', [])]
                    return self._build_directory_result(entries)
                except Exception as exc:
                    return {'ok': False, 'error': str(exc)}

        self._validate_workspace_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        return await self._read_workspace_via_box(path, parameters, query)

    async def _invoke_write(self, parameters: dict, query: pipeline_query.Query) -> dict:
        path = parameters['path']
        content = parameters['content']
        self.ap.logger.info(f'write tool invoked: query_id={query.query_id} path={path} length={len(content)}')
        skill_request = self._resolve_skill_relative_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        if skill_request is not None:
            selected_skill, relative = skill_request
            encoding, mode = self._write_options(parameters)
            return {
                'ok': False,
                'error': (
                    f'"{path}" resolves to activated skill "{selected_skill.get("name", "")}" '
                    f'(package path "{relative}"). Activated skills are immutable published revisions, '
                    f'so "{encoding}" encoding and "{mode}" mode do not apply: copy the package to a '
                    'writable directory under /workspace/skill-drafts, edit it there, then call '
                    'register_skill with the activated revision as base_revision.'
                ),
            }

        self._validate_workspace_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        return await self._write_workspace_via_box(path, content, parameters, query)

    async def _invoke_edit(self, parameters: dict, query: pipeline_query.Query) -> dict:
        path = parameters['path']
        old_string = parameters['old_string']
        new_string = parameters['new_string']
        self.ap.logger.info(
            f'edit tool invoked: query_id={query.query_id} path={path} '
            f'old_len={len(old_string)} new_len={len(new_string)}'
        )
        skill_request = self._resolve_skill_relative_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        if skill_request is not None:
            return {
                'ok': False,
                'error': (
                    'Published Skill revisions are immutable. Copy the package to a writable '
                    'directory under /workspace/skill-drafts, edit it there, then call register_skill '
                    'with the activated revision as base_revision.'
                ),
            }

        self._validate_workspace_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        return await self._edit_workspace_via_box(path, old_string, new_string, query)

    async def _is_sandbox_available(self) -> bool:
        """Refresh backend availability so Box reconnects restore tool exposure."""
        self._backend_available = await self._check_backend_available()
        return bool(self._backend_available)

    def _build_exec_tool(self) -> resource_tool.LLMTool:
        return resource_tool.LLMTool(
            name=EXEC_TOOL_NAME,
            human_desc='Execute a command in an isolated environment',
            description=(
                'Run shell commands in an isolated execution environment. '
                'Use this tool for bash commands, Python execution, and exact calculations over '
                'user-provided data. Activated skill packages are addressable under '
                '/workspace/.skills/<skill-name>; when running inside one, set workdir to that path. '
                'To create a new skill package, prepare it under /workspace first, then use register_skill.'
            ),
            parameters={
                'type': 'object',
                'properties': {
                    'command': {
                        'type': 'string',
                        'description': 'Shell command to execute.',
                    },
                    'workdir': {
                        'type': 'string',
                        'description': 'Working directory for the command. Defaults to /workspace.',
                        'default': '/workspace',
                    },
                    'timeout_sec': {
                        'type': 'integer',
                        'description': 'Command timeout in seconds. Omit to inherit the workspace default. '
                        'The workspace and deployment ceilings always apply.',
                        'minimum': 1,
                    },
                    'env': {
                        'type': 'object',
                        'description': 'Optional environment variables for the execution.',
                        'additionalProperties': {'type': 'string'},
                        'default': {},
                    },
                    'description': {
                        'type': 'string',
                        'description': 'Brief description of what this command does, for logging and audit.',
                    },
                },
                'required': ['command'],
                'additionalProperties': False,
            },
            func=lambda parameters: parameters,
        )

    def _build_read_tool(self) -> resource_tool.LLMTool:
        return resource_tool.LLMTool(
            name=READ_TOOL_NAME,
            human_desc='Read a file from the workspace',
            description=(
                'Read the contents of a file at the given path under /workspace. '
                'Visible skill packages can be inspected through /workspace/.skills/<skill-name>/... .'
            ),
            parameters={
                'type': 'object',
                'properties': {
                    'path': {
                        'type': 'string',
                        'description': 'Absolute path to the file (must be under /workspace).',
                    },
                    'offset': {
                        'type': 'integer',
                        'description': '1-indexed line number to start reading from. Defaults to 1.',
                        'default': 1,
                        'minimum': 1,
                    },
                    'limit': {
                        'type': 'integer',
                        'description': f'Maximum number of lines to return. Defaults to {_DEFAULT_READ_MAX_LINES}.',
                        'default': _DEFAULT_READ_MAX_LINES,
                        'minimum': 1,
                        'maximum': _MAX_READ_MAX_LINES,
                    },
                    'max_bytes': {
                        'type': 'integer',
                        'description': (
                            f'Maximum bytes of file content to return. Defaults to {_DEFAULT_TOOL_RESULT_MAX_BYTES}.'
                        ),
                        'default': _DEFAULT_TOOL_RESULT_MAX_BYTES,
                        'minimum': 1,
                        'maximum': _DEFAULT_TOOL_RESULT_MAX_BYTES,
                    },
                    'encoding': {
                        'type': 'string',
                        'description': 'Return text by default, or base64 for binary byte-range reads.',
                        'enum': ['text', 'base64'],
                        'default': 'text',
                    },
                    'byte_offset': {
                        'type': 'integer',
                        'description': '0-indexed byte offset used when encoding is base64. Defaults to 0.',
                        'default': 0,
                        'minimum': 0,
                    },
                },
                'required': ['path'],
                'additionalProperties': False,
            },
            func=lambda parameters: parameters,
        )

    def _build_write_tool(self) -> resource_tool.LLMTool:
        return resource_tool.LLMTool(
            name=WRITE_TOOL_NAME,
            human_desc='Write a file to the workspace',
            description=(
                'Create or overwrite a file at the given path under /workspace with the provided content. '
                'Paths under /workspace/.skills/<skill-name>/... resolve to an activated skill package, '
                'which is an immutable published revision: writes there are rejected, so copy the package '
                'to /workspace/skill-drafts instead, edit it there, and call register_skill with the activated '
                'revision as base_revision. For new skills, write files under /workspace and then call register_skill.'
            ),
            parameters={
                'type': 'object',
                'properties': {
                    'path': {
                        'type': 'string',
                        'description': 'Absolute path to the file (must be under /workspace).',
                    },
                    'content': {
                        'type': 'string',
                        'description': 'Text content, or base64 content when encoding is base64.',
                    },
                    'encoding': {
                        'type': 'string',
                        'description': (
                            'Write content as text by default, or decode it from base64 for binary files. '
                            'Only applies outside /workspace/.skills/<skill-name>/... .'
                        ),
                        'enum': ['text', 'base64'],
                        'default': 'text',
                    },
                    'mode': {
                        'type': 'string',
                        'description': (
                            'Overwrite the file by default, or append to it. '
                            'Only applies outside /workspace/.skills/<skill-name>/... .'
                        ),
                        'enum': ['overwrite', 'append'],
                        'default': 'overwrite',
                    },
                },
                'required': ['path', 'content'],
                'additionalProperties': False,
            },
            func=lambda parameters: parameters,
        )

    def _build_edit_tool(self) -> resource_tool.LLMTool:
        return resource_tool.LLMTool(
            name=EDIT_TOOL_NAME,
            human_desc='Edit a file in the workspace',
            description=(
                'Perform an exact string replacement in a file under /workspace. '
                'The old_string must appear exactly once in the file. Paths under '
                '/workspace/.skills/<skill-name>/... resolve to an immutable published skill revision, '
                'so edit the copy under /workspace/skill-drafts instead and call register_skill. '
                'For new skills, edit files under /workspace and then call register_skill.'
            ),
            parameters={
                'type': 'object',
                'properties': {
                    'path': {
                        'type': 'string',
                        'description': 'Absolute path to the file (must be under /workspace).',
                    },
                    'old_string': {
                        'type': 'string',
                        'description': 'The exact string to find and replace.',
                    },
                    'new_string': {
                        'type': 'string',
                        'description': 'The replacement string.',
                    },
                },
                'required': ['path', 'old_string', 'new_string'],
                'additionalProperties': False,
            },
            func=lambda parameters: parameters,
        )

    def _build_glob_tool(self) -> resource_tool.LLMTool:
        return resource_tool.LLMTool(
            name=GLOB_TOOL_NAME,
            human_desc='Find files matching a glob pattern',
            description=(
                'Find files matching a glob pattern under /workspace. '
                'Supports ** for recursive matching (e.g. **/*.py). '
                'Results are sorted by modification time (newest first). '
                'Visible and activated skill packages can be searched through /workspace/.skills/<skill-name>/...'
            ),
            parameters={
                'type': 'object',
                'properties': {
                    'pattern': {
                        'type': 'string',
                        'description': 'Glob pattern, e.g. **/*.py or src/**/*.ts',
                    },
                    'path': {
                        'type': 'string',
                        'description': 'Directory to search in (must be under /workspace, default: /workspace)',
                        'default': '/workspace',
                    },
                },
                'required': ['pattern'],
                'additionalProperties': False,
            },
            func=lambda parameters: parameters,
        )

    def _build_grep_tool(self) -> resource_tool.LLMTool:
        return resource_tool.LLMTool(
            name=GREP_TOOL_NAME,
            human_desc='Search file contents with regex',
            description=(
                'Search file contents with regex pattern under /workspace. '
                'Returns matching lines with file path and line number. '
                'Visible and activated skill packages can be searched through /workspace/.skills/<skill-name>/...'
            ),
            parameters={
                'type': 'object',
                'properties': {
                    'pattern': {
                        'type': 'string',
                        'description': 'Regex pattern to search for',
                    },
                    'path': {
                        'type': 'string',
                        'description': 'File or directory to search (must be under /workspace, default: /workspace)',
                        'default': '/workspace',
                    },
                    'include': {
                        'type': 'string',
                        'description': 'Only search files matching this glob (e.g. *.py)',
                    },
                },
                'required': ['pattern'],
                'additionalProperties': False,
            },
            func=lambda parameters: parameters,
        )

    async def _invoke_glob(self, parameters: dict, query: pipeline_query.Query) -> dict:
        pattern = parameters['pattern']
        path = str(parameters.get('path', '/workspace') or '/workspace')
        self.ap.logger.info(f'glob tool invoked: query_id={query.query_id} pattern={pattern} path={path}')

        if path.rstrip('/') == skill_loader.SKILL_MOUNT_PREFIX:
            skill_names = set(skill_loader.get_visible_skills(self.ap, query))
            skill_names.update(skill_loader.get_activated_skills(query))
            matches = [
                skill_loader.get_virtual_skill_mount_path(skill_name)
                for skill_name in sorted(skill_names)
                if fnmatch.fnmatchcase(skill_name, pattern)
            ]
            return {
                'ok': True,
                'matches': matches,
                'preview': '\n'.join(matches),
                'total': len(matches),
                'truncated': False,
                'truncated_by': None,
            }

        self._validate_workspace_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        return await self._glob_workspace_via_box(path, pattern, query)

    async def _invoke_grep(self, parameters: dict, query: pipeline_query.Query) -> dict:
        pattern = parameters['pattern']
        path = str(parameters.get('path', '/workspace') or '/workspace')
        include = parameters.get('include')
        self.ap.logger.info(f'grep tool invoked: query_id={query.query_id} pattern={pattern} path={path}')

        if not isinstance(pattern, str) or len(pattern) > _GREP_MAX_PATTERN_CHARS:
            return {'ok': False, 'error': f'Regex patterns may contain at most {_GREP_MAX_PATTERN_CHARS} characters'}

        self._validate_workspace_path(
            query,
            path,
            include_visible=False,
            include_activated=True,
        )
        return await self._grep_workspace_via_box(path, pattern, include, query)

    def _normalize_exec_result(self, result: dict) -> dict:
        normalized = dict(result)
        stdout = str(normalized.get('stdout') or '')
        stderr = str(normalized.get('stderr') or '')
        stdout, stdout_capped = self._truncate_text_to_bytes_with_flag(stdout, _DEFAULT_TOOL_RESULT_MAX_BYTES)
        stderr, stderr_capped = self._truncate_text_to_bytes_with_flag(stderr, _DEFAULT_TOOL_RESULT_MAX_BYTES)
        normalized['stdout'] = stdout
        normalized['stderr'] = stderr
        normalized['stdout_truncated'] = bool(normalized.get('stdout_truncated') or stdout_capped)
        normalized['stderr_truncated'] = bool(normalized.get('stderr_truncated') or stderr_capped)

        if stdout and stderr:
            preview_raw = f'stdout:\n{stdout}\n\nstderr:\n{stderr}'
        else:
            preview_raw = stdout or stderr
        preview, preview_capped = self._truncate_text_to_bytes_with_flag(preview_raw, _DEFAULT_TOOL_RESULT_MAX_BYTES)
        normalized['preview'] = preview
        normalized['truncated'] = bool(
            normalized['stdout_truncated'] or normalized['stderr_truncated'] or preview_capped
        )
        if preview_capped and not normalized.get('truncated_by'):
            normalized['truncated_by'] = 'bytes'
        return normalized

    def _build_directory_result(
        self,
        entries: list[str],
        *,
        total: int | None = None,
        force_truncated_by: str | None = None,
    ) -> dict:
        sorted_entries = sorted(str(entry) for entry in entries)
        content = '\n'.join(sorted_entries)
        preview = self._truncate_text_to_bytes(content, _DEFAULT_TOOL_RESULT_MAX_BYTES)
        truncated_by = force_truncated_by or ('bytes' if preview != content else None)
        return {
            'ok': True,
            'content': preview,
            'is_directory': True,
            'total': len(sorted_entries) if total is None else total,
            'truncated': truncated_by is not None,
            'truncated_by': truncated_by,
        }

    @staticmethod
    def _read_encoding(parameters: dict) -> str:
        return 'base64' if parameters.get('encoding') == 'base64' else 'text'

    @staticmethod
    def _write_options(parameters: dict) -> tuple[str, str]:
        encoding = 'base64' if parameters.get('encoding') == 'base64' else 'text'
        mode = 'append' if parameters.get('mode') == 'append' else 'overwrite'
        return encoding, mode

    def _build_read_result_from_text(self, content: str, parameters: dict) -> dict:
        offset = self._positive_int(parameters.get('offset'), default=1)
        max_lines = self._positive_int(
            parameters.get('limit'),
            default=_DEFAULT_READ_MAX_LINES,
            max_value=_MAX_READ_MAX_LINES,
        )
        max_bytes = self._positive_int(
            parameters.get('max_bytes'),
            default=_DEFAULT_TOOL_RESULT_MAX_BYTES,
            max_value=_DEFAULT_TOOL_RESULT_MAX_BYTES,
        )
        all_lines = content.splitlines()
        start_index = offset - 1
        if start_index >= len(all_lines) and all_lines:
            return {'ok': False, 'error': f'Offset {offset} is beyond end of file ({len(all_lines)} lines total)'}
        output_lines: list[str] = []
        output_bytes = 0
        truncated = False
        truncated_by: str | None = None
        next_offset: int | None = None
        for index, line in enumerate(all_lines[start_index:], start_index + 1):
            if len(output_lines) >= max_lines:
                truncated = True
                truncated_by = 'lines'
                next_offset = index
                break
            line_bytes = len(line.encode('utf-8')) + (1 if output_lines else 0)
            if output_bytes + line_bytes > max_bytes:
                truncated = True
                truncated_by = 'bytes'
                next_offset = index
                break
            output_lines.append(line)
            output_bytes += line_bytes

        end_line = offset + len(output_lines) - 1
        return {
            'ok': True,
            'content': '\n'.join(output_lines),
            'truncated': truncated,
            'truncated_by': truncated_by,
            'start_line': offset,
            'end_line': end_line,
            'next_offset': next_offset,
            'max_lines': max_lines,
            'max_bytes': max_bytes,
        }

    @staticmethod
    def _positive_int(value, *, default: int, max_value: int | None = None) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        if parsed <= 0:
            parsed = default
        if max_value is not None:
            parsed = min(parsed, max_value)
        return parsed

    @staticmethod
    def _non_negative_int(value, *, default: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return parsed if parsed >= 0 else default

    @staticmethod
    def _truncate_text_to_bytes(text: str, max_bytes: int) -> str:
        return NativeToolLoader._truncate_text_to_bytes_with_flag(text, max_bytes)[0]

    @staticmethod
    def _truncate_text_to_bytes_with_flag(text: str, max_bytes: int) -> tuple[str, bool]:
        data = text.encode('utf-8')
        if len(data) <= max_bytes:
            return text, False
        truncated = data[:max_bytes]
        while truncated and (truncated[-1] & 0xC0) == 0x80:
            truncated = truncated[:-1]
        return truncated.decode('utf-8', errors='ignore'), True

"""Standard-library guest adapter for Box file operations.

The Runtime sends this module and one validated request to the sandbox.
Do not import the SDK or read any Runtime host paths here.
"""

import base64
import fnmatch
import heapq
import json
import os
import re
import signal
import stat
import sys
import time
from pathlib import Path, PureWindowsPath


def _is_link_or_reparse(path):
    if path.is_symlink():
        return True
    if os.name == "nt":
        try:
            info = os.lstat(path)
        except OSError:
            return False
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse and (getattr(info, "st_file_attributes", 0) & reparse))
    return False


def _entry_is_link_or_reparse(entry):
    if entry.is_symlink():
        return True
    if os.name == "nt":
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            return True
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse and (getattr(info, "st_file_attributes", 0) & reparse))
    return False


def _directory(path, req, max_entries, budget):
    if req["op"] == "list":
        # Sort a bounded scan before slicing. Returning a partial scan with
        # a continuation would silently drop names from subsequent pages.
        names = []
        with os.scandir(path) as iterator:
            for item in iterator:
                if len(names) == max_entries:
                    raise ValueError("Directory exceeds the file scan limit")
                names.append(item.name)
        names.sort()
        offset = req["offset"]
        entries = []
        for name in names[offset : offset + req["limit"]]:
            budget -= len(name.encode()) + 1
            if budget < 0:
                break
            entries.append(name)
        end = offset + len(entries)
        more = end < len(names)
        return dict(
            entries=entries,
            offset=offset,
            has_more=more,
            next_offset=end if more else None,
        )

    entries = []
    reason = None
    with os.scandir(path) as iterator:
        for item in iterator:
            budget -= len(item.name.encode()) + 1
            if len(entries) == 10_000 or budget < 0:
                reason = "entries" if len(entries) == 10_000 else "bytes"
                break
            entries.append(item.name)
    return dict(
        content="\n".join(sorted(entries)),
        is_directory=True,
        total=len(entries) + int(reason is not None),
        truncated=reason is not None,
        truncated_by=reason,
    )


def _read(path, req):
    limit = req["max_bytes"]
    if req["encoding"] == "base64":
        start = req["byte_offset"]
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            handle.seek(start)
            raw = handle.read(limit + 1)
        chunk, more = raw[:limit], len(raw) > limit
        return dict(
            content=base64.b64encode(chunk).decode("ascii"),
            encoding="base64",
            byte_offset=start,
            length=len(chunk),
            size_bytes=size,
            has_more=more,
            next_byte_offset=start + len(chunk) if more else None,
            max_bytes=limit,
        )

    offset, max_lines = req["offset"], req["max_lines"]
    lines = []
    budget = limit
    reason = None
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for _ in range(offset - 1):
            # Avoid retaining an entire skipped line.
            line = handle.readline(8192)
            while line and not line.endswith("\n"):
                line = handle.readline(8192)
            if not line:
                break
        while True:
            line = handle.readline(limit + 1)
            if not line:
                break
            if len(lines) == max_lines:
                reason = "lines"
                break
            text = line.rstrip("\n")
            budget -= len(text.encode()) + int(bool(lines))
            if budget < 0:
                reason = "bytes"
                break
            lines.append(text)
    end = offset + len(lines) - 1
    if reason == "bytes" and not lines:
        lines.append(f"[Line {offset} exceeds the {limit}B read limit]")
    return dict(
        content="\n".join(lines),
        truncated=reason is not None,
        truncated_by=reason,
        start_line=offset,
        end_line=end,
        next_offset=end + 1 if reason else None,
        max_lines=max_lines,
        max_bytes=limit,
    )


def _write(path, req):
    content = req["content"]
    if req["encoding"] == "base64":
        try:
            data = base64.b64decode(content, validate=True)
        except ValueError as exc:
            raise ValueError(f"invalid base64 content: {exc}") from None
    else:
        data = content.encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab" if req["mode"] == "append" else "wb") as handle:
        handle.write(data)
    return dict(path=req["path"])


def _edit(path, req, limit):
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"File exceeds the {limit}-byte edit limit.")
    try:
        content = raw.decode()
    except UnicodeDecodeError:
        raise ValueError("Cannot edit file: expected UTF-8 text.") from None
    old = req["old_string"]
    count = content.count(old)
    if not count:
        raise ValueError("old_string not found in file.")
    if count != 1:
        raise ValueError(
            f"old_string matches {count} locations; provide a more unique string."
        )
    data = content.replace(old, req["new_string"], 1).encode()
    if len(data) > limit:
        raise ValueError(f"Edited file exceeds the {limit}-byte limit.")
    path.write_bytes(data)
    return dict(path=req["path"])


_SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    "dist",
    "build",
}


def _matches(parts, pattern):
    # Like Path.rglob, a pattern can begin at any depth. Path.match alone
    # treats ** as a single component, which drops top-level files.
    positions = {0}
    for name in parts:
        following = {0}
        for index in positions:
            while index < len(pattern) and pattern[index] == "**":
                following.add(index)
                index += 1
            if index < len(pattern) and fnmatch.fnmatchcase(name, pattern[index]):
                following.add(index + 1)
        positions = following
    return len(pattern) in positions


def _walk(root, pattern, max_entries):
    """Count every visited entry, including names that don't match the glob."""
    components = Path(pattern).parts
    if components and components[-1] == "**":
        components += ("*",)
    pending = [root]
    seen = 0
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as iterator:
            for item in iterator:
                seen += 1
                if seen > max_entries:
                    yield None
                    return
                if item.name in _SKIP_DIRS or _entry_is_link_or_reparse(item):
                    continue
                path = Path(item.path)
                if item.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif pattern.endswith("/"):
                    continue
                if _matches(path.relative_to(root).parts, components):
                    yield path


def _glob(path, req, max_entries, budget):
    newest = []
    total = 0
    reason = None
    for item in _walk(path, req["pattern"], max_entries):
        if item is None:
            reason = "scan"
            break
        total += 1
        try:
            mtime = item.stat().st_mtime
        except OSError:
            mtime = 0
        candidate = (mtime, item.relative_to(path).as_posix())
        if len(newest) < 100:
            heapq.heappush(newest, candidate)
        else:
            heapq.heappushpop(newest, candidate)
    matches = []
    for _, relative in sorted(newest, reverse=True):
        name = req["path"] + "/" + relative
        budget -= len(name.encode()) + int(bool(matches))
        if budget < 0:
            reason = reason or "bytes"
            break
        matches.append(name)
    if len(matches) < total:
        reason = reason or "matches"
    return dict(
        matches=matches,
        preview="\n".join(matches),
        total=total,
        truncated=bool(reason),
        truncated_by=reason,
    )


def _grep(path, req, max_entries, timeout, budget):
    try:
        regex = re.compile(req["pattern"])
    except re.error as exc:
        raise ValueError(f"Invalid regex: {exc}") from None

    def expire(_signum, _frame):
        raise TimeoutError

    has_timer = hasattr(signal, "setitimer")
    if has_timer:
        signal.signal(signal.SIGALRM, expire)
    deadline = time.monotonic() + timeout

    def search(line):
        if time.monotonic() >= deadline:
            raise TimeoutError
        if not has_timer:
            return regex.search(line)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        signal.setitimer(signal.ITIMER_REAL, remaining)
        try:
            return regex.search(line)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    matches = []
    reason = None
    total_chars = 0
    files = 0
    candidates = (
        [path] if path.is_file() else _walk(path, req["include"] or "*", max_entries)
    )
    for candidate in candidates:
        if candidate is None or files == 5000:
            reason = "scan"
            break
        if not candidate.is_file():
            continue
        files += 1
        name = req["path"]
        if candidate != path:
            name += "/" + candidate.relative_to(path).as_posix()
        try:
            handle = candidate.open("r", encoding="utf-8", errors="ignore")
        except OSError:
            continue
        file_chars = 0
        with handle:
            lineno = 0
            while True:
                line = handle.readline(1_048_577)
                if not line:
                    break
                lineno += 1
                file_chars += len(line)
                total_chars += len(line)
                if file_chars > 10_485_760 or total_chars > 52_428_800:
                    reason = "scan"
                    break
                if len(line) > 1_048_576 and not line.endswith("\n"):
                    reason = reason or "line"
                    break
                if not search(line):
                    continue
                text = line.rstrip()
                if len(text) > 500:
                    text = text[:500] + "... [truncated]"
                    reason = reason or "line"
                hit = dict(file=name, line=lineno, content=text)
                budget -= len(json.dumps(hit, ensure_ascii=False).encode()) + 1
                if budget < 0:
                    reason = "bytes"
                    break
                matches.append(hit)
                if len(matches) == 200:
                    reason = reason or "matches"
                    break
        if reason in ("scan", "bytes") or len(matches) >= 200:
            break
    return dict(
        matches=matches, total=len(matches), truncated=bool(reason), truncated_by=reason
    )


def operate(req, root, max_entries, timeout, edit_limit, budget):
    relative = req["path"][len(req["allowed_root"]) :].lstrip("/")
    path = Path(root)
    for part in relative.split("/") if relative else ():
        if os.name == "nt" and (
            part.endswith((".", " "))
            or any(c in part for c in '\\:<>"|?*')
            or PureWindowsPath(part).is_reserved()
        ):
            raise ValueError("Invalid Windows file path")
        path = path / part
        if _is_link_or_reparse(path):
            raise ValueError("Box file operations require a non-symlink path")
    op = req["op"]
    if op == "stat":
        info = path.stat()
        kind = (
            "directory"
            if stat.S_ISDIR(info.st_mode)
            else "file"
            if stat.S_ISREG(info.st_mode)
            else "other"
        )
        return dict(
            path=req["path"],
            kind=kind,
            size_bytes=info.st_size,
            mtime_ns=info.st_mtime_ns,
        )
    if op in ("glob", "list") or (op == "read" and path.is_dir()):
        if not path.is_dir():
            raise ValueError(f"Path is not a directory: {req['path']}")
        if op == "glob":
            return _glob(path, req, max_entries, budget)
        return _directory(path, req, max_entries, budget)
    if op == "grep" and (path.is_dir() or path.is_file()):
        return _grep(path, req, max_entries, timeout, budget)
    if op == "write" and (not path.exists() or path.is_file()):
        return _write(path, req)
    if not path.is_file():
        raise ValueError(f"File not found: {req['path']}")
    if op == "read":
        return _read(path, req)
    if op == "edit":
        return _edit(path, req, edit_limit)
    raise ValueError("Unknown Box file operation")


def run(req, root, max_entries, timeout, edit_limit, budget):
    try:
        result = operate(req, root, max_entries, timeout, edit_limit, budget)
        print(json.dumps(dict(ok=True, **result)))
    except TimeoutError:
        print(json.dumps(dict(ok=False, error="Regex search timed out")))
    except OSError as exc:
        print(
            json.dumps(
                dict(ok=False, error=exc.strerror or "Box file operation failed")
            )
        )
    except (ValueError, OverflowError) as exc:
        print(json.dumps(dict(ok=False, error=str(exc)[:8192])))


if __name__ == "__main__":
    run(*json.load(sys.stdin.buffer))

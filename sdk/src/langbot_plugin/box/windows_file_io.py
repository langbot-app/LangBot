"""Bounded local transfers for Windows host workspaces."""

import io
import os
import stat
import tempfile
import zipfile
from pathlib import Path, PureWindowsPath


def _info(path):
    info = os.lstat(path)
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Workspace contains a link or reparse point")
    return info


def _path(root, relative="", *, parents=False, missing=False):
    root = Path(root)
    for ancestor in (*reversed(root.parents), root):
        _info(ancestor)
    path = root
    parts = relative.split("/") if relative else []
    for index, part in enumerate(parts):
        if (
            not part
            or part.endswith((".", " "))
            or any(c in part for c in '\\:<>"|?*')
            or PureWindowsPath(part).is_reserved()
        ):
            raise ValueError("Invalid Windows workspace path")
        path = path / part
        try:
            _info(path)
        except FileNotFoundError:
            if parents and index < len(parts) - 1:
                path.mkdir()
                _info(path)
            elif not (missing and index == len(parts) - 1):
                raise
        if os.path.commonpath(
            [os.path.realpath(path), os.path.realpath(root)]
        ) != os.path.realpath(root):
            raise ValueError("Path escapes workspace")
    return path


def _regular(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Workspace transfer requires a regular file with one link")


def read(root, relative, max_bytes):
    if max_bytes < 0:
        raise ValueError("Invalid transfer size limit")
    path = _path(root, relative)
    expected = _info(path)
    _regular(expected)
    with path.open("rb") as source:
        info = os.fstat(source.fileno())
        _regular(info)
        if not os.path.samestat(expected, info) or info.st_size > max_bytes:
            raise ValueError(
                "Workspace file changed or exceeds the transfer size limit"
            )
        data = source.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Workspace file exceeds the transfer size limit")
        return data


def write(root, relative, content):
    path = _path(root, relative, parents=True, missing=True)
    try:
        _regular(_info(path))
    except FileNotFoundError:
        pass
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".langbot-transfer-")
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        os.replace(temp, _path(root, relative, missing=True))
    finally:
        Path(temp).unlink(missing_ok=True)


def _walk(root, relative=""):
    with os.scandir(_path(root, relative)) as children:
        for child in children:
            name = relative + "/" + child.name if relative else child.name
            info = _info(_path(root, name))
            yield name, info
            if stat.S_ISDIR(info.st_mode):
                yield from _walk(root, name)


def usage(root, stop_after_bytes, max_entries):
    total = count = 0
    for _, info in _walk(root):
        count += 1
        if count > max_entries:
            return total, count, True
        if not stat.S_ISDIR(info.st_mode):
            total += info.st_size
        if total > stop_after_bytes:
            break
    return total, count, False


def _unlink(path):
    try:
        path.unlink()
    except PermissionError:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink()


def _rmdir_empty(path):
    try:
        path.rmdir()
    except PermissionError:
        with os.scandir(path) as children:
            if any(True for _ in children):
                raise
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.rmdir()


def archive_directory(root, relative, limit):
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    class BoundedArchive(io.BytesIO):
        def write(self, data):
            if self.tell() + len(data) > limit:
                raise ValueError("Directory archive exceeds the transfer size limit")
            return super().write(data)

    directory = _path(root, relative)
    entries = []
    directories = []
    total = 0

    def scan(rel, depth):
        nonlocal total
        if depth > 16:
            raise ValueError("Directory archive exceeds the entry or depth limit")
        current_path = _path(directory, rel)
        dir_info = _info(current_path)
        names = set()
        with os.scandir(current_path) as children:
            for child in children:
                name = rel + "/" + child.name if rel else child.name
                names.add(child.name)
                if len(entries) >= 512:
                    raise ValueError(
                        "Directory archive exceeds the entry or depth limit"
                    )
                child_path = _path(directory, name)
                info = _info(child_path)
                is_dir = stat.S_ISDIR(info.st_mode)
                if not is_dir:
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError(
                            "Directory contains a link or special file: " + name
                        )
                    if info.st_size > 16 * 1024 * 1024:
                        raise ValueError(
                            "Directory archive exceeds the file size limit"
                        )
                    total += info.st_size
                    if total > 64 * 1024 * 1024:
                        raise ValueError(
                            "Directory archive exceeds the expanded size limit"
                        )
                entries.append((name, info, is_dir))
                if is_dir:
                    scan(name, depth + 1)
        directories.append((rel, identity(dir_info), names))

    scan("", 0)
    with BoundedArchive() as output:
        with zipfile.ZipFile(output, "w", allowZip64=False) as archive:
            for name, expected, is_dir in entries:
                member = zipfile.ZipInfo(name + "/" if is_dir else name)
                member.create_system = 3
                mode = (
                    stat.S_IFDIR | 0o755
                    if is_dir
                    else stat.S_IFREG | (0o755 if expected.st_mode & 0o111 else 0o644)
                )
                member.external_attr = mode << 16
                if is_dir:
                    archive.writestr(member, b"")
                    continue
                file_path = _path(directory, name)
                with file_path.open("rb") as source:
                    before = os.fstat(source.fileno())
                    if (
                        not stat.S_ISREG(before.st_mode)
                        or before.st_nlink != 1
                        or identity(before) != identity(expected)
                    ):
                        raise ValueError("Directory file changed: " + name)
                    copied = 0
                    with archive.open(member, "w") as target:
                        while True:
                            chunk = source.read(65536)
                            if not chunk:
                                break
                            copied += len(chunk)
                            if copied > expected.st_size:
                                raise ValueError("Directory file changed: " + name)
                            target.write(chunk)
                    if copied != expected.st_size or identity(
                        os.fstat(source.fileno())
                    ) != identity(expected):
                        raise ValueError("Directory file changed: " + name)
        for rel, expected_id, names in directories:
            current_path = _path(directory, rel)
            if identity(_info(current_path)) != expected_id:
                raise ValueError("Directory changed: " + rel)
            remaining = set(names)
            with os.scandir(current_path) as children:
                for child in children:
                    if child.name not in remaining:
                        raise ValueError("Directory changed: " + rel)
                    remaining.remove(child.name)
            if remaining:
                raise ValueError("Directory changed: " + rel)
        for name, expected, is_dir in entries:
            if is_dir:
                continue
            current = _info(_path(directory, name))
            if (
                not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
                or identity(current) != identity(expected)
            ):
                raise ValueError("Directory file changed: " + name)
        return output.getvalue()


def _owned(owner):
    root, dev, ino = owner
    path = _path(root)
    info = _info(path)
    if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != (dev, ino):
        raise ValueError("Runtime workspace ownership changed during cleanup")
    return path


def _clear_tree(root, relative, count, expected_dev):
    path = _path(root, relative)
    with os.scandir(path) as children:
        for child in children:
            count += 1
            if count > 100_000:
                raise ValueError("Workspace cleanup exceeds the entry limit")
            name = relative + "/" + child.name if relative else child.name
            child_info = child.stat(follow_symlinks=False)
            # On Windows, DirEntry.stat().st_dev is 0; os.lstat(target) below
            # always returns the real volume serial number.
            if child_info.st_dev and child_info.st_dev != expected_dev:
                raise ValueError("Workspace cleanup cannot cross a filesystem boundary")
            target = _path(root, name)
            target_info = _info(target)
            if target_info.st_dev != expected_dev:
                raise ValueError("Workspace cleanup cannot cross a filesystem boundary")
            if stat.S_ISDIR(target_info.st_mode):
                count = _clear_tree(root, name, count, expected_dev)
                _rmdir_empty(_path(root, name))
            else:
                _unlink(target)
    return count


def clear(owner):
    root = _owned(owner)
    _clear_tree(root, "", 0, owner[1])


def remove_owned(owner, empty_only):
    try:
        root = _owned(owner)
    except FileNotFoundError:
        return
    if not empty_only:
        clear(owner)
    _rmdir_empty(root)


def run_files(owner, scope, remove=False):
    if not remove:
        try:
            root = _owned(owner)
            for prefix in ("inbox", "outbox", ".langbot-snapshots"):
                relative = prefix + "/" + scope
                try:
                    _path(root, relative)
                except FileNotFoundError:
                    continue
                return True
            return False
        except (OSError, ValueError):
            return True
    root = _owned(owner)
    count = 0
    for prefix in ("inbox", "outbox", ".langbot-snapshots"):
        relative = prefix + "/" + scope
        try:
            path = _path(root, relative)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(_info(path).st_mode):
            count = _clear_tree(root, relative, count, owner[1])
            _rmdir_empty(_path(root, relative))
        else:
            _unlink(path)
    return False

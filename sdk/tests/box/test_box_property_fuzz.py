"""Properties at the Runtime transfer, request and error boundaries."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import example, given, settings, strategies as st
from pydantic import ValidationError

from langbot_plugin.box import errors, timeout_retirement
from langbot_plugin.box.client import _translate_action_error
from langbot_plugin.box.error_codec import _CODES, decode_box_error, encode_box_error
from langbot_plugin.box.models import BoxSpec
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.entities.io.errors import ActionCallError

from .lifecycle_model import LOG, close_runtime, inline_io
from .test_network_workspace import _CONTEXT, _spec
from .test_runtime import FakeBackend

fuzz = settings(
    max_examples=int(os.getenv("LANGBOT_HYPOTHESIS_EXAMPLES", "50")), deadline=None
)
component = st.one_of(
    st.text(max_size=24),
    st.sampled_from(
        ["", ".", "..", "link", "a\\b", "\x00", "é", "e\u0301", "x" * 4097]
    ),
)


@fuzz
@given(
    st.sampled_from(["/workspace/", "/", "C:\\", "/workspace2/"]),
    st.lists(component, min_size=1, max_size=5),
)
@example("/workspace/", ["link", "target"])
@example("/workspace/", ["..", "target"])
@example("/workspace/", ["a\x00b"])
@example("/workspace/", ["x" * 4097])
@example("/workspace/", ["é", "e\u0301"])
@example("/workspace/", ["..\\target"])
async def test_transfer_path(prefix, parts):
    with TemporaryDirectory() as tmp, inline_io(asyncio.get_running_loop()):
        rt = BoxRuntime(LOG, backends=[FakeBackend(LOG, "docker")], data_dir=Path(tmp))
        await rt.initialize()
        try:
            sid = _spec().session_id
            await rt.create_session(_spec(), _CONTEXT)
            root = Path(rt._sessions[sid].info.host_path)
            outside = root.parent / "target"
            outside.write_bytes(b"original")
            (root / "link").symlink_to(root.parent, target_is_directory=True)
            path = prefix + "/".join(parts)
            try:
                await rt.upload_file(sid, path, b"inside", _CONTEXT)
            except errors.BoxValidationError:
                assert path != "/workspace/é/e\u0301"
            else:
                assert (
                    path.startswith("/workspace/")
                    and "\\" not in path
                    and "\x00" not in path
                )
                relative = path[len("/workspace/") :]
                assert not {"", ".", ".."}.intersection(relative.split("/"))
                target = root / relative
                assert target.resolve().is_relative_to(root)
                assert target.read_bytes() == b"inside"
                assert await rt.download_file(sid, path, _CONTEXT) == b"inside"
            assert outside.read_bytes() == b"original"
            outside.unlink()
        finally:
            await close_runtime(rt)


@fuzz
@given(
    st.integers(-1, 2**32),
    st.floats(-1, 1024),
    st.integers(0, 65536),
    st.one_of(st.text(), st.just("/workspace")),
    st.dictionaries(st.text(), st.text() | st.none(), max_size=4),
)
@example(0, 1.0, 32, "/", {})
@example(1, 0.0, 32, "/", {})
@example(1, 1.0, 31, "/", {})
@example(1, 1.0, 32, "/workspace", {"K": "值"})
@example(1, 1.0, 32, "relative", {})
@example(1, 1.0, 32, "/", {"K": None})
def test_box_spec(timeout, cpu, memory, workdir, env):
    valid = (
        timeout > 0
        and cpu > 0
        and memory >= 32
        and workdir.strip().startswith("/")
        and None not in env.values()
    )
    try:
        spec = BoxSpec(
            session_id="box",
            timeout_sec=timeout,
            cpus=cpu,
            memory_mb=memory,
            workdir=workdir,
            env=env,
        )
    except ValidationError:
        assert not valid
    else:
        assert valid
        assert (
            spec.timeout_sec,
            spec.cpus,
            spec.memory_mb,
            spec.workdir,
            spec.env,
        ) == (timeout, cpu, memory, workdir.strip(), env)


@fuzz
@given(st.text(), st.text())
def test_guest_stderr(left, right):
    for name in _CODES:
        for message in (f"{name}: {right}", f"{left}\n{name}: {right}"):
            wire = encode_box_error(RuntimeError(message))
            translated = _translate_action_error(
                ActionCallError(message, {"box_error": wire})
            )
            assert type(translated) is errors.BoxError
            assert type(decode_box_error(None, message)) is errors.BoxError


@fuzz
@given(
    st.sampled_from(list(_CODES.values())),
    st.text(),
    st.text(min_size=1).filter(str.strip),
)
def test_codec_roundtrip(cls, message, generation):
    exc = cls(message)
    if cls is errors.BoxSessionRetiredByTimeoutError:
        exc.retired_generation = generation
    decoded = decode_box_error(encode_box_error(exc), message)
    assert type(decoded) is cls and str(decoded) == message
    if cls is errors.BoxSessionRetiredByTimeoutError:
        assert decoded.retired_generation == generation


@fuzz
@given(
    st.integers(1, 4),
    st.lists(
        st.tuples(st.integers(0, 5), st.integers(0, 4), st.booleans()), min_size=1
    ),
)
def test_timeout_registry(limit, operations):
    owner = ("instance", "workspace")
    registry = timeout_retirement.TimeoutRetirementRegistry(limit, 4)
    model = {}
    now = 0
    with patch.object(
        timeout_retirement, "time", SimpleNamespace(monotonic=lambda: now)
    ):
        for i, (key, advance, discard) in enumerate(operations):
            sid, generation = str(key), str(i)
            model.pop(sid, None)
            if discard:
                registry.discard(sid)
            else:
                registry.record(owner, 1, sid, generation)
                model[sid] = (generation, now + 4)
                if len(model) > limit:
                    del model[next(iter(model))]
            now += advance
            for name, (gen, expiry) in list(model.items()):
                assert registry.match(("other", "workspace"), 1, name, gen) is None
                assert registry.match(owner, 1, name, "wrong") is None
                record = registry.match(owner, 1, name, gen)
                assert (record is not None) == (now < expiry)
                if now >= expiry:
                    del model[name]
            assert list(registry._records) == list(model)
        for name, (gen, _) in model.items():
            assert registry.match(owner, 2, name, gen) is None
            assert registry.match(owner, 1, name, gen) is None

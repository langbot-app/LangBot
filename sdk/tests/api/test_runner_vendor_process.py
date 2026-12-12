import asyncio
from pathlib import Path

import pytest

from langbot_plugin.api.agent_tools.vendor_process import vendor_stream


@pytest.fixture
def worker(tmp_path):
    script = tmp_path / "worker.py"
    script.write_text(
        """import json, os, sys, time
request = json.loads(sys.stdin.readline())
for item in request["items"]:
    print(json.dumps({"item": item}))
if request.get("hang"):
    print(json.dumps({"item": os.getcwd()}))
    time.sleep(30)
if request.get("error"):
    print(json.dumps({"error": request["error"]}))
""",
        encoding="utf-8",
    )
    return script


async def test_vendor_stream_uses_plugin_worker_and_preserves_frames(worker):
    items = ["hello", {"雪": 1}]
    stream = vendor_stream({"items": items}, timeout=5, worker=worker)
    assert [row async for row in stream] == items


@pytest.mark.parametrize(
    "error, expected", [("timeout", TimeoutError), ("vendor", RuntimeError)]
)
async def test_vendor_errors(worker, error, expected):
    stream = vendor_stream({"items": [], "error": error}, timeout=5, worker=worker)
    with pytest.raises(expected):
        await anext(stream)


@pytest.mark.parametrize("end", ["close", "cancel", "timeout"])
async def test_vendor_stream_releases_private_directory(worker, end):
    stream = vendor_stream(
        {"items": [], "hang": True}, timeout=1 if end == "timeout" else 5, worker=worker
    )
    directory = Path(await anext(stream))
    assert directory.is_dir()
    if end == "close":
        await stream.aclose()
    elif end == "cancel":
        read = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
    else:
        with pytest.raises(TimeoutError):
            await anext(stream)
    assert not directory.exists()

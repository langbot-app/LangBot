"""Run native file requests through the SDK worker with an explicit temporary mount."""

import asyncio
import logging
import sys
from types import SimpleNamespace

from langbot_plugin.box import file_operations
from langbot_plugin.box.file_rpc import operation_result
from langbot_plugin.box.models import BoxExecutionResult, BoxExecutionStatus

from langbot.pkg.provider.tools.loaders.native import NativeToolLoader


def mounted_loader(root):
    async def execute_file_operation(request, query):
        payload = file_operations.worker_input(request, mount=('/workspace', str(root)))
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            '-I',
            '-S',
            '-c',
            file_operations.guest_source(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(payload), timeout=10)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, stderr
        result = BoxExecutionResult(
            session_id='box',
            backend_name='test',
            status=BoxExecutionStatus.COMPLETED,
            exit_code=process.returncode,
            stdout=stdout.decode(),
            stderr=stderr.decode(),
            duration_ms=1,
        )
        return operation_result(request, result).file_result

    async def status():
        return {'backend': {'available': True}}

    service = SimpleNamespace(available=True, execute_file_operation=execute_file_operation, get_backend_status=status)
    return NativeToolLoader(SimpleNamespace(box_service=service, logger=logging.getLogger(__name__)))

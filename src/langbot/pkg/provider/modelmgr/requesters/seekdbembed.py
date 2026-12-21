from __future__ import annotations

import threading
import typing

from ....utils.bounded_executor import BlockingWorkCapacityError
from .. import requester
from .local_embedding import run_local_embedding

REQUESTER_NAME: str = 'seekdb-embedding'

# pyseekdb lazily constructs a process-wide singleton without its own lock.
_default_embedding_lock = threading.Lock()


class SeekDBEmbedding(requester.LocalEmbeddingRequester):
    """SeekDB built-in embedding requester.

    Uses pyseekdb's local embedding function (all-MiniLM-L6-v2).
    The base_url config is reserved for future remote embedding support.
    """

    default_config: dict[str, typing.Any] = {
        'base_url': '',
    }

    required_modules = ('pyseekdb',)

    @staticmethod
    def _create_embedding_function():
        try:
            import pyseekdb
        except ImportError:
            raise ImportError(
                "SeekDB support is not installed. Install LangBot with the 'seekdb' extra: "
                "uv sync --extra seekdb (source), uvx --from 'langbot[seekdb]@latest' langbot (PyPI), "
                'or use the rockchin/langbot:<tag>-seekdb Docker image.'
            )

        with _default_embedding_lock:
            return pyseekdb.get_default_embedding_function()

    async def invoke_llm(
        self,
        query,
        model: requester.RuntimeLLMModel,
        messages: typing.List,
        funcs: typing.List = None,
        extra_args: dict[str, typing.Any] = {},
        remove_think: bool = False,
    ):
        raise NotImplementedError('SeekDB embedding does not support LLM inference')

    async def invoke_embedding(
        self,
        model: requester.RuntimeEmbeddingModel,
        input_text: typing.List[str],
        extra_args: dict[str, typing.Any] = {},
    ) -> typing.List[typing.List[float]]:
        """Generate embeddings using SeekDB's built-in embedding function."""
        if self._embedding_function is None:
            await self.initialize()

        try:
            return await run_local_embedding(
                self._embedding_function, input_text, model.execution_context.workspace_uuid
            )
        except BlockingWorkCapacityError:
            raise
        except Exception as e:
            from .. import errors

            raise errors.RequesterError(f'SeekDB embedding failed: {str(e)}')

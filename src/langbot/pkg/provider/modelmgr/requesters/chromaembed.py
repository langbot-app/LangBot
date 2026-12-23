from __future__ import annotations

import typing

from ....utils.bounded_executor import BlockingWorkCapacityError
from .. import requester
from .local_embedding import run_local_embedding

REQUESTER_NAME: str = 'chroma-embedding'


class ChromaEmbedding(requester.LocalEmbeddingRequester):
    """Chroma built-in embedding requester.

    Uses chromadb's DefaultEmbeddingFunction (all-MiniLM-L6-v2).
    The embedding function runs locally using ONNX Runtime.
    """

    default_config: dict[str, typing.Any] = {
        'base_url': '',
    }

    required_modules = ('chromadb', 'onnxruntime')

    @staticmethod
    def _create_embedding_function():
        try:
            from chromadb.utils import embedding_functions
        except ImportError:
            raise ImportError('chromadb is not installed. Install it with: pip install chromadb')

        return embedding_functions.DefaultEmbeddingFunction()

    async def invoke_llm(
        self,
        query,
        model: requester.RuntimeLLMModel,
        messages: typing.List,
        funcs: typing.List = None,
        extra_args: dict[str, typing.Any] = {},
        remove_think: bool = False,
    ):
        raise NotImplementedError('Chroma embedding does not support LLM inference')

    async def invoke_embedding(
        self,
        model: requester.RuntimeEmbeddingModel,
        input_text: typing.List[str],
        extra_args: dict[str, typing.Any] = {},
    ) -> typing.List[typing.List[float]]:
        """Generate embeddings using Chroma's DefaultEmbeddingFunction."""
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

            raise errors.RequesterError(f'Chroma embedding failed: {str(e)}')

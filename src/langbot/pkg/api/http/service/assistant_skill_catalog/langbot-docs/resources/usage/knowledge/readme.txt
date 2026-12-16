# Knowledge Base

> Build RAG knowledge bases in LangBot. Give your AI bot document retrieval and grounded answers across messaging platforms.

LangBot natively supports RAG (Retrieval-Augmented Generation). You can create a knowledge base and bind it to a Chat, allowing the Chat to answer questions based on the contents of the knowledge base.
Knowledge bases are powered by Knowledge Engine plugins, with different Knowledge Engines providing different indexing and retrieval strategies. You can find available Knowledge Engine plugins in the Plugin Marketplace (https://space.langbot.app/market). Besides the built-in LangRAG, connector plugins let you use existing knowledge bases on RAGFlow, Dify, FastGPT and WeKnora; for WeKnora setup, see Using WeKnora with LangBot.

## Creating a Knowledge Base
On the knowledge base page, click the `Create Knowledge Base` button:
1. Enter a name, choose the installed LangRAG engine and save.
2. In the engine settings, leave **Embedding Model** at **None** and save. You can now upload documents and search by text. Answering questions still requires a chat model.
3. For vector retrieval, enable a vector database on the instance and select an embedding model before saving the engine settings for the first time. Existing knowledge bases keep their indexes.
Expand **Advanced Settings** below **Chunking Strategy** to adjust chunk size and overlap. By default, chunks contain up to 512 characters and overlap by up to 50 characters. Both full-text and vector retrieval use these settings.
If the embedding model is still required, check that both Core and the LangRAG plugin support text-only knowledge bases.
Different Knowledge Engines have different configuration parameters, depending on the engine's `creation_schema` definition. Some engines may require configuring an embedding model first. Please read Configure Models.
If the selected Knowledge Engine supports document upload (declares `DOC_INGESTION` capability), after creation go to the "Documents" tab of your knowledge base and upload documents. LangBot will automatically parse and index these in the background.
LangRAG's internal text parser recognizes UTF-8 and Unicode byte-order marks before using legacy encoding detection. This preserves punctuation and accented characters in UTF-8 files. Corrected decoding applies during ingestion, so affected documents already in an index require re-ingestion.

## Using the Knowledge Base
Go to your Chat configuration, under the "AI" tab, choose `Local Agent` as the runner, then select the knowledge base you just created.
Enable **Agent knowledge lookup** in LocalAgent’s advanced settings to let the model list and search the selected knowledge bases it can access. This option defaults to off. Automatic retrieval stays on when you enable it. If `query_knowledge` is already available, LocalAgent skips the duplicate tool.

### Configure Reranking (Optional)
After selecting a knowledge base, you can configure a **Rerank Model** below to improve retrieval quality:
- **Rerank Model**: Select a configured rerank model (if none available, add one in Model Configuration first)
- **Rerank Top-K**: Number of most relevant results to keep after reranking, default is 5
Rerank models are optional. When configured, candidate documents from knowledge base retrieval are re-scored by the rerank model, keeping only the top-K most relevant results before passing them to the LLM, significantly reducing noise from irrelevant content.
LangBot's built-in knowledge base can be used only when the runner is set to `Local Agent`. For other runners, refer to their documentation.
Now you can use the knowledge base in `Chat Debug`, or through the bot linked to this Chat:

## Developing Custom Knowledge Engines
If existing Knowledge engine plugins don't meet your needs, you can develop your own Knowledge engine plugin. See Component: Knowledge Engine for development details.

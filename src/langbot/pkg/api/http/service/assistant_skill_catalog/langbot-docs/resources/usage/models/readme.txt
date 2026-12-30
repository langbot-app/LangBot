# Models

> Configure LLM providers in LangBot: OpenAI GPT, Anthropic Claude, Google Gemini, DeepSeek, Qwen, Ollama and OpenAI-compatible models.

## LangBot Models
LangBot Models is an official model service provided by LangBot. When you initialize a local instance with your LangBot Space account, available models will be automatically added to your instance without any configuration. You will receive a certain amount of free quota to get started quickly.
For specific available models, please check LangBot Space (https://space.langbot.app/models).

## Custom Models
You can also add models from other sources.

### LLM Model
For the native **Anthropic** provider, you can discover available Claude model IDs with **Scan models**. Set the base URL to `https://api.anthropic.com` and use an API key scoped to a workspace.
Models will be used by Chats to process messages. The first model you configure will be set as the model for the default Chat.
You can add multiple models, and then select which model to use in the Chat.
Enter these four parameters: `Model Name`, `Model Provider`, `Request URL`, and `API Key`, then submit.
For model capabilities, enable the ones the underlying model actually supports:
- **Vision**: enable to recognize images
- **Tool Use** (function calling / tool use): enable so the LLM can call tools during a conversation
**Tool Use must be enabled on the model whenever you want to use tools from MCP servers, sandbox built-ins (`exec`/`read`/`write`/`edit`/`glob`/`grep`), or Skills.** Without it, even if the Chat binds those extensions, the Agent won't call any tools.
The underlying model has to actually support function calling for this checkbox to take effect — check the model provider's docs if unsure.

#### Google Search and URL context for Gemini
For a supported model on the native **Google Gemini** provider, open **Extra Parameters** and add either or both keys as booleans. Both are off by default.
- `url_context` set to `true` lets Gemini read URLs in the prompt. Try asking it to summarize a public page. Only share URLs that Google may retrieve.
- `google_search` set to `true` lets Gemini use Google Search to ground its answer.
Use a Chat without function tools for these options. If a request already supplies tools or forces a tool choice, those settings take precedence. A caller can set either flag to `false` for one request.
Enable Google Search only in a client that displays the accompanying search suggestions and meets Google's requirements (https://aistudio.google.com/docs/terms#grounding-with-google-search). Plain-text chat adapters do not display those suggestions. Integrations can read the metadata LiteLLM returns in `provider_specific_fields` under `vertex_ai_grounding_metadata` and `vertex_ai_url_context_metadata`. Use non-streaming requests when complete metadata is required.

### Embedding Model
Embedding models are used to compute vector representations of messages. If you need to use knowledge bases, please configure this model.
Enter these four parameters: `Model Name`, `Model Provider`, `Request URL`, and `API Key`, then submit. After that, please configure the knowledge base to use this model.
The built-in Chroma and SeekDB models share one worker per Core process. It runs one request at a time and queues up to 128 more. Each Workspace can occupy up to four slots, including the running request. If you receive HTTP 429 (`blocking_work_capacity_exceeded`), reduce concurrent embedding requests and try again later.

### Using the seekdb Built-in Embedding Model (Optional Dependency Required)
The model needs no request parameters. Use `lbctl install --extra seekdb` for the one-line (lbctl native) install, `uv sync --extra seekdb` for source deployments or `uvx --from 'langbot[seekdb]@latest' langbot` for package deployments. Docker/Kubernetes deployments need the official image with the `-seekdb` suffix (for example `rockchin/langbot:latest-seekdb`); the default image does not include SeekDB. Native deployment support depends on the available `pylibseekdb` wheel.
- On the "Embedding Model" page, select "seekdb-built-in";
- Click "Save" to use it immediately;
- Then select this model in your knowledge base to take effect.

### Using Chroma Built-in Embedding Model (Zero Configuration)
The system has integrated Chroma's built-in embedding model (all-MiniLM-L6-v2), no parameters required.
- On the "Embedding Model" page, select "chroma-built-in";
- Click "Save" to use it immediately;
- Then select this model in your knowledge base to take effect.

### Rerank Model
Rerank models re-score RAG retrieval results to significantly improve the precision of knowledge base answers. When a knowledge base returns multiple candidate documents, the rerank model uses a cross-encoder to precisely score each document's relevance to the query, selecting only the most relevant content.
Enter `Model Name` and select `Model Provider`, then submit. After that, select this model in your Chat's "AI" configuration.
Rerank models are optional. Without one, knowledge base results are used in their original retrieval order. With a rerank model configured, results are re-scored and only the top-K most relevant results are kept.

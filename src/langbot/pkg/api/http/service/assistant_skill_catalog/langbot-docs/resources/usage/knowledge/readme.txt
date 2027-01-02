# Knowledge Base

> Build RAG knowledge bases in LangBot. Give your AI bot document retrieval and grounded answers across messaging platforms.

LangBot natively supports RAG (Retrieval-Augmented Generation). You can create a knowledge base and bind it to a Chat, allowing the Chat to answer questions based on the contents of the knowledge base.
Knowledge bases are powered by Knowledge Engine plugins, with different Knowledge Engines providing different indexing and retrieval strategies. You can find available Knowledge Engine plugins in the Plugin Marketplace (https://space.langbot.app/market). Besides the built-in LangRAG, connector plugins let you use existing knowledge bases on RAGFlow, Dify, FastGPT and WeKnora; for WeKnora setup, see Using WeKnora with LangBot.

## Creating a Knowledge Base
On the knowledge base page, click the `Create Knowledge Base` button:
1. Enter a name, select **LangRAG** and leave **Enable vector search** off for full-text search.
2. Choose a **Chunking Strategy**. Expand **Advanced Settings** to adjust chunk size and overlap. Both full-text and vector searches use these settings. By default, chunks contain up to 512 characters and overlap by up to 50 characters. Set overlap to `0` to index adjacent chunks without repeating text. Click **Save** to open your documents. These indexing settings become read-only. If an older engine asks you to initialize the base, confirm its settings.
3. Upload a document. Once indexing finishes, you can search for keywords in the document. Chat still needs a language model.
Settings are grouped by basic information, knowledge engine, indexing and retrieval. The available controls depend on the engine. After initialization, open **Knowledge base settings** at the top right of the knowledge base page to adjust **Top K**, query rewriting and reranking under **Retrieval Settings**.
If the embedding model is still required, check that both Core and the LangRAG plugin support text-only knowledge bases.

### Enabling or disabling vectors for an existing knowledge base
In **Knowledge base settings**, turn on **Enable vector search**. Choose an embedding model from the list that appears below the switch and click **Save**. The instance needs a vector database. LangRAG builds vectors from existing passages in the background. The settings panel shows progress. Full-text search remains available during the build. When the build succeeds, hybrid search becomes the default. If it fails, check the status and retry.
To switch back to full-text search, turn vector search off and save. The background task removes this knowledge base’s vectors. Retained originals, document text and version history remain available. To switch embedding models, disable vectors and then enable them with the new model. Legacy LangRAG vector knowledge bases continue to use their existing index and retrieval settings.
In vector-only search, Multi-Query and Step-Back can find the same chunk more than once. LangRAG keeps the match with the shortest distance for each chunk before ranking the results. Ties keep the first match.
For hybrid search in a legacy LangRAG knowledge base using local Chroma, set **Vector Search Weight** to `0` for keyword matches only or `1` for vector matches only. At `0`, if no keywords match, the search returns no passages.
On single-workspace upgrades, if both the original and workspace-specific collections contain data for a legacy knowledge base, LangRAG continues using the workspace collection and preserves the original collection.

### Keeping originals and editing imported documents
When you upload a PDF or Word document (`.docx`) in the web interface, LangRAG automatically converts it to editable Markdown in full-text and hybrid knowledge bases. This also applies to PDF and DOCX files inside ZIP archives. Once indexing finishes, you can read and edit the text and view extracted images. External knowledge bases continue to use their own import process.
To keep embedded images in DOCX files, upgrade LangRAG to 0.3.0 or later before uploading. If an older Word upload has only the original file, users with edit access can choose **Convert to Markdown and edit** to create the first revision.
To keep the original too, enable **Knowledge base settings → Keep original uploads** before uploading. Otherwise LangBot schedules the temporary original for cleanup, but keeps the Word file if it cannot preserve all embedded images.
**Keep original uploads** is off by default and independent of vector search. Changes only affect future uploads. Existing originals remain available, and legacy LangRAG bases keep their retrieval settings.

### Supported upload formats
LangRAG 0.3.0 and later parse documents directly. Upgrade LangRAG first, then update Core and Plugin Runtime together. You can leave GeneralParsers installed. You do not need to install it, choose a parser or reimport existing documents and indexes.
New knowledge bases have vision recognition off by default. Existing bases without explicit vision settings can reuse an enabled vision configuration from the official GeneralParsers plugin in the same workspace if it has a model and permission to call it. If the plugin is absent or disabled, vision stays off. You can override these choices in **Knowledge base settings**.
Choose or drop files up to 10 MiB each and click **Upload**. LangRAG reads PDF, DOCX, TXT, Markdown, HTML/HTM and plain text such as CSV. You can also upload a ZIP archive of supported documents. Export Excel worksheets to CSV before uploading.
For scanned PDF pages and images (PNG, JPEG, WebP, GIF, BMP, TIFF), turn on **Enable Vision** and select a **Vision Model** in the LangRAG configuration before importing. Without vision recognition, text in images is not searchable. For PDF pages that contain both selectable text and scanned images, LangRAG keeps the extracted text alongside the OCR results.

### Troubleshooting uploads
When a knowledge engine is unavailable, a banner identifies the plugin. Install or enable it in this workspace and click **Refresh** in the banner. Uploads, editing, retrieval and engine configuration are disabled until it is available. You can still read retained originals and remove eligible failed LangRAG uploads.
If the upload dialog reports an error, check which step failed and why. If validation fails, choose a new file. If the file is still selected, use **Retry** to submit it again. If an internal server error persists, copy the request ID and ask your administrator to look it up in the server logs.
If you use LangRAG’s QA index strategy, it expects a JSON array with a text question and answer in each entry. Bracketed text in those fields is preserved, and entries without a valid text question and answer are skipped. This applies when generating the index, not to previously generated entries.

## Reading documents
Open an initialized LangRAG knowledge base and select a document from the list to read it. Markdown displays headings, lists, tables and code. Retained PDFs open in the browser’s PDF viewer.
On desktop, drag the divider between the document list and the reading pane to make the list wider or narrower. Double-click the divider to restore the default width. On narrow screens, select **Documents** to open the list in a side drawer.
On both desktop and mobile, open **Retrieve Test** or **Knowledge base settings** at the top right of the knowledge base page. Both actions apply to the entire knowledge base. Close the dialog to resume reading. Knowledge bases that only support retrieval open directly to **Retrieve Test**, with **Knowledge base settings** at the top right.
Managers can change the name, description and icon in **Knowledge base settings** and click **Save**. To remove the entire knowledge base, choose **Delete this knowledge base** in the settings and confirm. To rename or delete a single document, use the **…** menu on its row. Renaming keeps the file extension.
With **Keep original uploads** on, LangBot keeps each successfully imported file from a ZIP as a separate original. Workspace members with knowledge base read access can view retained originals. Deleting a document closes access to its original through that document. For older files with only an index, browse the available passages or use the retrieval test.
LangRAG's internal text parser recognizes UTF-8 and Unicode byte-order marks before using legacy encoding detection. This preserves punctuation and accented characters in UTF-8 files. Corrected decoding applies during ingestion, so affected documents already in an index require re-ingestion.

### Creating, editing and restoring documents
At the top of the document list, choose **+ (New document)**. Enter a title and save it immediately, or press Enter to start writing. If you write the body without a title, LangBot uses a default title.
Click the document title or the filename in the toolbar to rename it. Press Enter or click elsewhere to save, or press Esc to cancel. Renaming preserves the extension and creates no new content version. To edit the body, click the text or choose **Edit** in the toolbar.
Select text to open the floating toolbar, where you can apply bold formatting or add a link. Type `/` on a blank line to insert a heading, list or code block. To edit the Markdown directly, choose **Markdown source** in the toolbar. The editor opens in source mode when rich-text editing would change the document’s syntax.
Paste a screenshot at the cursor with Ctrl+V (⌘V on macOS) in either rich text or Markdown source mode. A selection copied from a web page may contain text without the image data. If an image is missing, copy the image itself or paste a screenshot.
Click **Save** or press Ctrl+S (⌘S on macOS). The editor saves the text as Markdown and LangRAG updates the index for that document only.
With default chunking, saving or restoring a document can keep unchanged chunks. Hybrid knowledge bases using Chroma or pgvector can also reuse stored vectors after a restart. Both Core and LangRAG must support incremental updates. An older document without model information, a change in embedding configuration or a different chunking strategy can require a full rebuild.
You can also correct the text extracted from an upload. After saving, full-text search and any enabled vector index use the revised text. If you kept the original PDF, you can still preview it to check your edits.
In LangRAG knowledge bases that store passages in Core, choose **Version history** in the toolbar to preview an earlier version. **Restore this version** saves the selected content as a new version.
After each successful save or restore, LangBot keeps up to **three versions per document, including the current one**. The remaining versions keep their numbers. If a document had more versions before the upgrade, viewing it leaves that history intact. A retained original file is stored separately and does not count toward the limit.

### Let a specific Agent edit documents
When you add an initialized LangRAG base with full-text or hybrid search in the WebUI chat Agent editor, **Document access** defaults to **Can edit**. To prevent writes, select **Read only** for that base and save. The change applies to subsequent calls.
Existing bindings keep their permissions. If you remove and re-add a base in the same editing session, it returns to **Read only**. Enabling all tools or omitting `editable_knowledge_base_uuids` from an API request grants no new write access.
Keep editing enabled only in trusted chats. Anyone who can message that Agent may trigger a write, and changes publish without individual approval. For example, ask it to change “ships Friday” to “ships Thursday” in the shipping guide and report the new version. The Agent can list files, read a document in pages, create a document or replace one exact passage. A stale version or an ambiguous passage requires another read. You can review and restore revisions in the web editor.
Use the Workspace assistant to review each proposed write. External agents can use MCP or `lbctl kb document` with the permissions of their account or API key. Per-base Agent grants apply only to the built-in chat tool.

### Failed or interrupted uploads
If a LangRAG document shows **Failed**, open its **…** menu, select **Delete**, confirm, and upload the file again. You can remove the failed entry and any partial index even when the LangRAG plugin is offline.
Current LangRAG knowledge bases publish documents only after indexing succeeds. Remove **Interrupted** entries before uploading again or changing the vector index. For interrupted uploads in legacy vector bases or problems with external engines, ask an administrator to check the upstream task first.
In a current LangRAG knowledge base, a single hybrid search returns passages from only one revision of each document, even if an edit goes live during the search.

### How agents read illustrations
Full-text search locates passages by text or caption. A vision model can then receive nearby local images. The agent shares the budget across matching documents, up to three images per request, each limited to 1,600 pixels on the longest edge and 512 KiB. Include keywords near each figure. Text inside the image is not indexed automatically.
When converting to Markdown, LangBot can extract embedded raster images from PDF pages (up to 100 pages) and DOCX body text and tables. Supported formats are PNG, JPEG, WebP and single-frame GIF. Each document allows up to 32 images and 40 MiB in total. Each image is limited to 10 MiB, 25 million pixels and 32,768 pixels per side. Some illustrations may be missing if they exceed these limits, use vector graphics or link to external files.
Identical images uploaded within a workspace share the same stored data. Each document keeps its own access permissions. When an older version is removed, its images become eligible for scheduled cleanup only if no retained version or other document uses them.

### Keyword expansion and follow-up reads
With LangRAG’s parent-child index, **Context Window** counts parent chunks on each side of a hit. Set it to `1` to include the previous and next parents when available, regardless of how many children each contains.
If users describe a problem in different words than your documents, open **Knowledge base settings → Retrieval Settings → Query Rewriting → LLM keyword expansion** and select a rewrite model. LangRAG appends a short list of terms to the original full-text query. Hybrid search still embeds the original question. If the rewrite model is unavailable or returns no usable terms, LangRAG searches with the original question.
With LocalAgent lookup enabled, the model can read nearby passages or page through a document in supported full-text bases.

## Using the Knowledge Base
Go to your Chat configuration, under the "AI" tab, choose `Local Agent` as the runner, then select the knowledge base you just created.
Core supplies the read-only `knowledge` tool to Runners. Document editing requires separate authorization. LocalAgent 0.2.24 no longer registers the tool locally. Deploy it with a Core version that provides the tool before resuming traffic.

With a knowledge base selected, LocalAgent 0.2.24 defaults both **Agent knowledge lookup** (`knowledge-tool-enabled`) and **Automatic knowledge retrieval** (`knowledge-auto-retrieve`) to on. Saved settings take precedence, including an explicit `false`. For on-demand search only, turn off automatic retrieval and leave lookup on. If the model does not search, there are zero searches. Turn both off to disable both paths. Other plugins may recall memories independently.
Use `knowledge` with `list`, `search` or `read`. Search only selected, authorized bases. Pass one `kb_id` or a non-empty array of distinct `kb_ids`. Check `failed_kb_ids` before treating an empty result as a miss.
For illustrations, the model first receives captions and temporary references. It can request a preview with `knowledge` using `action=read_figure` and the offered `figure_ref`. The reference expires when the passage leaves the context, the document changes, or the run ends.
If a `knowledge` search exceeds `max-tool-result-chars`, Core shortens snippets and marks the result as `truncated`. It can omit document names and then lower-ranked hits to make room for source IDs and the list of knowledge bases that failed. Reduce `top_k` or raise the character limit to see more of each hit. If even one source cannot fit, the tool reports a budget error. Below 19 characters, only a generic preview of the error fits the configured preview limit.

### Configure Reranking (Optional)
After selecting a knowledge base, you can configure a **Rerank Model** below to improve retrieval quality:
- **Rerank Model**: Select a configured rerank model (if none available, add one in Model Configuration first)
- **Rerank Top-K**: Number of most relevant results to keep after reranking, default is 5
Rerank models are optional. When configured, candidate documents from knowledge base retrieval are re-scored by the rerank model, keeping only the top-K most relevant results before passing them to the LLM, significantly reducing noise from irrelevant content.
If the reranker scores the same candidate more than once, only its highest score counts toward Top-K. LangBot ignores results without a valid candidate index.
When LangRAG uses an LLM to rerank passages, numbers inside `<think>` blocks do not affect the ranking. If the model returns only reasoning, LangRAG keeps the original retrieval order.
LangBot's built-in knowledge base can be used only when the runner is set to `Local Agent`. For other runners, refer to their documentation.
Now you can use the knowledge base in `Chat Debug`, or through the bot linked to this Chat:

### Reviewing retrieval history
LangRAG’s **Observability** page shows current knowledge bases by default. Select one with recorded activity or choose **All records** to include retained events from deleted bases. Each retrieval shows the search mode LangRAG called (full-text, vector, or hybrid), how many results it returned, and how long it took. Failed requests include the reason. Embedding time appears only when the embedding step ran.
If automatic search falls back from hybrid to vector, the two attempts have separate timings. The zero-result rate covers completed searches only. The time selector applies to the window table. Clearing history requires confirmation under **All records** and clears all retained events.
You can also inspect legacy vector knowledge bases. Switching knowledge bases on this page leaves retrieval settings unchanged.

## Developing Custom Knowledge Engines
If existing Knowledge engine plugins don't meet your needs, you can develop your own Knowledge engine plugin. See Component: Knowledge Engine for development details.

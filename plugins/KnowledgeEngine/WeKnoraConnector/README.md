# WeKnora Knowledge Base

Search, upload and remove documents in a WeKnora knowledge base.

Generate an API key in WeKnora Settings → API Keys. Open the existing knowledge base and copy its ID from the detail page URL. In LangBot, create a knowledge base with this engine, enter the API URL, key and ID, then select it in your chat pipeline. Uploaded files become searchable after WeKnora finishes parsing.

On a shared Docker network use the WeKnora service name, not localhost: `http://weknora-app:8080/api/v1`.

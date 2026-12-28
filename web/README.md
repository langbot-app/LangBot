# Debug LangBot Frontend

Please refer to the [Development Guide](https://langbot.app/docs/en/develop/dev-config) for more information.

## Tests

Run the frontend smoke tests without a backend process:

```bash
pnpm test:e2e
```

The Playwright suite starts Vite and mocks the LangBot backend and Space APIs.

For browser checks against Core and the installed Plugin Runtime, follow
[the Linux setup](../tests/README.md#running-frontend-e2e-tests). The
[feature matrix](../tools/docs/regression.md#installed-browser-acceptance)
maps each journey to PR or Daily. These tests use local model responses and
verify the real prompts, persistence and HTTP or WebSocket results.

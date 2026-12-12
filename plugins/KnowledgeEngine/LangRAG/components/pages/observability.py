from __future__ import annotations

import json
from pathlib import Path

from langbot_plugin.api.definition.components.page import (
    Page,
    PageRequest,
    PageResponse,
)


class LangRAGObservabilityPage(Page):
    """Static Page backend exposing LangRAG telemetry."""

    async def handle_api(self, request: PageRequest) -> PageResponse:
        telemetry = self.plugin.telemetry
        endpoint = (request.endpoint or "").rstrip("/") or "/"
        method = (request.method or "GET").upper()

        body = request.body if isinstance(request.body, dict) else {}
        scope = body.get("scope")
        if scope is not None and not isinstance(scope, str):
            return PageResponse.fail("Invalid knowledge base filter.")
        try:
            if endpoint == "/translations" and method == "GET":
                # Authenticated blob pages have no relative URL for SDK locale files.
                locale = "zh_Hans" if body.get("language") in ("zh-Hans", "zh-CN") else "en_US"
                path = Path(__file__).parent / "i18n" / f"{locale}.json"
                return PageResponse.ok(json.loads(path.read_text(encoding="utf-8")))

            if endpoint in ("/", "/snapshot", "/export") and method == "GET":
                return PageResponse.ok(await telemetry.snapshot(scope))

            if endpoint == "/metrics" and method == "GET":
                return PageResponse.ok(
                    {
                        "content_type": "text/plain; version=0.0.4",
                        "body": await telemetry.prometheus(scope),
                    }
                )

            if endpoint == "/clear" and method in ("POST", "DELETE"):
                if scope not in (None, "all"):
                    return PageResponse.fail("Only the full installation history can be cleared.")
                await telemetry.clear()
                return PageResponse.ok(await telemetry.snapshot(scope))
        except Exception as exc:
            # Telemetry is readable, never load bearing: a fenced or unreachable
            # state answers with an error the console can display, so the Page
            # never turns a diagnostic into an unhandled plugin failure.
            return PageResponse.fail(f"Telemetry unavailable: {exc}")

        return PageResponse.fail(f"Unknown endpoint: {method} {endpoint}")

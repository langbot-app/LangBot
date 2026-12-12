import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from benchmarks.sdk_stubs import install_stubs

install_stubs()

from benchmarks.state_fixture import attach_installation_state
from components.observability.installation import KEY
from components.observability.telemetry import LangRAGTelemetry, hash_text
from components.pages.observability import LangRAGObservabilityPage
from langbot_plugin.api.definition.components.page import PageRequest


class TelemetryTests(unittest.TestCase):
    def test_ring_buffer_and_query_redaction(self):
        store = LangRAGTelemetry(max_events=2, persist_path=None)

        store.record_retrieval(
            query="full user query should not be stored",
            collection_id="kb1",
            status="completed",
            duration_ms=4.2,
            index_type="chunk",
            search_type="vector",
            top_k=3,
            raw_count=5,
            result_count=2,
            reference_count=1,
            stage_durations_ms={"query_embedding": 1.2, "vector_search": 2.4},
            retrieval_settings={"top_k": 3, "search_type": "vector"},
        )
        store.record_ingest(
            document_id="doc1",
            filename="a.txt",
            collection_id="kb1",
            status="completed",
            duration_ms=1.0,
            chunks_created=1,
        )
        store.record_ingest(
            document_id="doc2",
            filename="b.txt",
            collection_id="kb1",
            status="failed",
            duration_ms=2.0,
            error="boom",
        )
        store.record_ingest(
            document_id="doc3",
            filename="c.txt",
            collection_id="kb1",
            status="completed",
            duration_ms=3.0,
            chunks_created=2,
        )

        snapshot = store.snapshot()

        self.assertEqual(
            [
                (entry["document_id"], entry["status"])
                for entry in snapshot["recent"]["ingest"]
            ],
            [("doc3", "completed"), ("doc2", "failed")],
        )
        self.assertEqual(snapshot["counters"]["ingest.total"], 3)
        self.assertEqual(snapshot["counters"]["retrieval.total"], 1)
        self.assertNotIn("full user query should not be stored", repr(snapshot))
        retrieval = snapshot["recent"]["retrieval"][0]
        self.assertEqual(retrieval["query_length"], 36)
        self.assertIsNotNone(retrieval["query_hash"])
        self.assertIn("1m", snapshot["windows"])
        self.assertEqual(snapshot["latency"]["retrieval"]["p95"], 4.2)
        self.assertIn("query_embedding", snapshot["latency"]["retrieval"]["stages_ms"])
        self.assertEqual(snapshot["quality"]["retrieval"]["zero_result_rate"], 0)

    def test_windows_percentiles_alerts_and_prometheus(self):
        store = LangRAGTelemetry(max_events=10, persist_path=None)

        for i in range(5):
            store.record_retrieval(
                query=f"q{i}",
                collection_id="kb1",
                status="completed",
                duration_ms=10 + i,
                top_k=3,
                raw_count=0,
                result_count=0,
                retrieval_settings={"top_k": 3},
            )

        snapshot = store.snapshot()

        self.assertEqual(snapshot["windows"]["5m"]["retrieval"]["events"], 5)
        self.assertEqual(snapshot["windows"]["5m"]["retrieval"]["zero_result_rate"], 1)
        self.assertTrue(
            any(alert["code"] == "retrieval_zero_results" for alert in snapshot["alerts"])
        )
        self.assertIn("p99", snapshot["latency"]["retrieval"])
        prometheus = store.prometheus()
        self.assertIn('langrag_retrieval_zero_result_rate{instance="', prometheus)
        self.assertIn("} 1.0", prometheus)
        self.assertIn("langrag_operation_events_total", prometheus)
        self.assertIn("langrag_window_error_rate", prometheus)
        self.assertIn("langrag_persistence_enabled", prometheus)

    def test_failed_searches_do_not_dilute_misses_or_trigger_low_sample_alerts(self):
        store = LangRAGTelemetry()
        for status in ("completed", "failed", "error", "failed", "failed"):
            store.record_retrieval(
                query="q", collection_id="kb", status=status, duration_ms=5, result_count=0
            )
        store.record_ingest(
            document_id="document", filename="manual.md", collection_id="kb",
            status="completed", duration_ms=3,
        )
        snapshot = store.snapshot()
        self.assertEqual(snapshot["quality"]["retrieval"]["zero_result_rate"], 1)
        for window in snapshot["windows"].values():
            self.assertEqual(window["retrieval"]["error_rate"], 0.8)
            for operation in ("retrieval", "all"):
                self.assertEqual(window[operation]["evaluated_retrievals"], 1)
                self.assertEqual(window[operation]["zero_result_rate"], 1)
        self.assertFalse(any(a["code"].startswith("retrieval_zero_results") for a in snapshot["alerts"]))

    def test_persistence_round_trip_uses_jsonl_without_query_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            store = LangRAGTelemetry(max_events=10, persist_path=path)
            store.record_retrieval(
                query="sensitive query text",
                collection_id="kb1",
                status="completed",
                duration_ms=12,
                top_k=3,
                result_count=1,
            )

            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("sensitive query text", raw)
            self.assertEqual(len([line for line in raw.splitlines() if line]), 1)
            self.assertIsInstance(json.loads(raw.splitlines()[0]), dict)

            reloaded = LangRAGTelemetry(max_events=10, persist_path=path)
            snapshot = reloaded.snapshot()
            self.assertEqual(snapshot["persistence"]["loaded_events"], 1)
            self.assertEqual(snapshot["counters"]["retrieval.total"], 1)
        event, = snapshot["recent"]["retrieval"]
        self.assertEqual(event["collection_id"], "kb1")
        self.assertEqual(event["result_count"], 1)


class ObservabilityPageTests(unittest.IsolatedAsyncioTestCase):
    async def test_scope_replays_only_matching_events_and_preserves_legacy_history(self):
        plugin = await attach_installation_state(SimpleNamespace())
        plugin.list_knowledge_bases = AsyncMock(return_value=[
            {"uuid": "text", "name": "Handbook"}, {"uuid": "legacy", "name": "Archive"}
        ])
        page = LangRAGObservabilityPage()
        page.plugin = plugin
        store = plugin.telemetry
        await store.record_embedding_batch(
            collection_id="old-collection", ids=["id"], metas=[], texts=["chunk"],
            status="completed", duration_ms=3, vectors_stored=1,
        )
        for kb, mode, collection in [
            ("text", "full_text", "text"), ("legacy", "hybrid", "old-collection"),
            ("removed", "auto", "deleted"),
        ]:
            await store.record_retrieval(
                query="secret query", collection_id=collection, knowledge_base_id=kb,
                status="failed" if kb == "legacy" else "completed", duration_ms=5,
                search_type=mode, stage_durations_ms={"vector_search": 4, "rewrite_vector_search": 1},
                trace_id="tr", trace_spans=[{"name": "vector_search", "span_id": "tr:vector_search"}],
                retrieval_settings={"vector_weight": 0.7}, error="timeout" if kb == "legacy" else None,
            )
        plugin.list_knowledge_bases.assert_not_called()
        original = await plugin.get_plugin_storage(KEY)
        active = await store.snapshot("current")
        self.assertEqual(active["counters"]["retrieval.total"], 2)
        self.assertEqual(active["knowledge_bases"], {hash_text("text"): "Handbook", hash_text("legacy"): "Archive"})
        self.assertEqual(active["recent"]["errors"][0]["error"], "timeout")
        self.assertEqual(active["recent"]["errors"][0]["search_type"], "hybrid")
        legacy = await store.snapshot(hash_text("legacy"))
        self.assertEqual(legacy["counters"]["embedding_batch.total"], 1)
        self.assertIn("hybrid_search", legacy["latency"]["retrieval"]["stages_ms"])

        body = {"scope": hash_text("text")}
        response = await page.handle_api(PageRequest(endpoint="/export", method="GET", body=body))
        self.assertIsNone(response.error)
        data = response.data
        self.assertEqual(data["windows"]["5m"]["all"]["events"], 1)
        self.assertEqual(data["recent"]["errors"], [])
        self.assertEqual(data["recent"]["retrieval"][0]["trace_spans"][0]["span_id"], "tr:full_text_search")
        self.assertIn("rewrite_full_text_search", data["latency"]["retrieval"]["stages_ms"])
        self.assertNotIn("vector_search", json.dumps(data))
        self.assertNotIn("vector_weight", json.dumps(data))
        metrics = await page.handle_api(PageRequest(endpoint="/metrics", method="GET", body=body))
        self.assertIn('stage="full_text_search"', metrics.data["body"])
        self.assertNotIn("embedding_batch", metrics.data["body"])
        denied = await page.handle_api(PageRequest(endpoint="/clear", method="POST", body=body))
        self.assertIsNotNone(denied.error)
        history = await store.snapshot("all")
        self.assertEqual(history["counters"]["retrieval.total"], 3)
        self.assertIn("search", history["recent"]["retrieval"][0]["stage_durations_ms"])
        self.assertEqual(await plugin.get_plugin_storage(KEY), original)

    async def test_historical_auto_fallback_timing_cannot_be_split(self):
        plugin = await attach_installation_state(SimpleNamespace())
        await plugin.telemetry.record_retrieval(
            query="q", collection_id="kb", status="completed", duration_ms=41,
            search_type="vector", retrieval_settings={"search_type": "auto"},
            stage_durations_ms={"vector_search": 40},
            trace_spans=[{"name": "vector_search", "duration_ms": 40}],
        )
        raw = await plugin.get_plugin_storage(KEY)
        snapshot = await plugin.telemetry.snapshot()
        row, = snapshot["recent"]["retrieval"]
        self.assertEqual(row["search_type"], "vector")
        self.assertEqual(row["stage_durations_ms"], {"vector_fallback_total": 40})
        self.assertEqual(row["trace_spans"][0]["name"], "vector_fallback_total")
        self.assertEqual(await plugin.get_plugin_storage(KEY), raw)

    async def test_directory_outage_never_widens_current_scope(self):
        plugin = await attach_installation_state(SimpleNamespace())
        plugin.list_knowledge_bases = AsyncMock(side_effect=RuntimeError("directory offline"))
        await plugin.telemetry.record_retrieval(
            query="query", collection_id="legacy", status="completed", duration_ms=1,
            search_type="vector", stage_durations_ms={"vector_search": 1},
        )
        snapshot = await plugin.telemetry.snapshot("current")
        self.assertTrue(snapshot["names_unavailable"])
        self.assertEqual(snapshot["scope"], "current")
        self.assertEqual(snapshot["health"], "unknown")
        self.assertEqual(snapshot["knowledge_bases"], {})
        self.assertEqual(snapshot["counters"], {})
        self.assertEqual(snapshot["recent"]["retrieval"], [])
        with self.assertRaisesRegex(RuntimeError, "current knowledge bases"):
            await plugin.telemetry.prometheus("current")
        all_records = await plugin.telemetry.snapshot("all")
        self.assertIn(hash_text("legacy"), all_records["knowledge_bases"])
        self.assertEqual(all_records["counters"]["retrieval.total"], 1)
        scoped = await plugin.telemetry.snapshot(hash_text("legacy"))
        self.assertIn("vector_search", scoped["latency"]["retrieval"]["stages_ms"])
        self.assertEqual((await plugin.telemetry.snapshot(hash_text("expired")))["counters"], {})
        plugin.list_knowledge_bases = AsyncMock(return_value=[{"uuid": "legacy", "name": "Archive"}])
        refreshed = await plugin.telemetry.snapshot("current")
        self.assertFalse(refreshed["names_unavailable"])
        self.assertEqual(refreshed["counters"]["retrieval.total"], 1)

    async def test_snapshot_and_clear_endpoints(self):
        plugin = await attach_installation_state(SimpleNamespace())
        telemetry = plugin.telemetry
        await telemetry.record_delete(
            collection_id="kb1",
            document_id="doc1",
            status="completed",
            duration_ms=5.0,
            deleted=True,
            vectors_deleted=2,
        )

        page = LangRAGObservabilityPage()
        page.plugin = plugin
        response = await page.handle_api(
            PageRequest(endpoint="/snapshot", method="GET")
        )

        self.assertIsNone(response.error)
        self.assertEqual(response.data["counters"]["delete.total"], 1)

        response = await page.handle_api(PageRequest(endpoint="/metrics", method="GET"))

        self.assertIsNone(response.error)
        self.assertEqual(response.data["content_type"], "text/plain; version=0.0.4")
        self.assertIn("langrag_operations_total", response.data["body"])

        for method in ("POST", "DELETE"):
            for body in (None, {}, {"scope": "current"}, {"scope": ""}, {"scope": 1}):
                denied = await page.handle_api(PageRequest(endpoint="/clear", method=method, body=body))
                self.assertIsNotNone(denied.error)
        self.assertEqual((await telemetry.snapshot())["counters"]["delete.total"], 1)
        response = await page.handle_api(PageRequest(endpoint="/clear", method="POST", body={"scope": "all"}))

        self.assertIsNone(response.error)
        self.assertEqual(response.data["counters"], {})

        refreshed = await page.handle_api(PageRequest(endpoint="/snapshot", method="GET"))
        self.assertIsNone(refreshed.error)
        self.assertEqual(refreshed.data["counters"], {})
        self.assertEqual(refreshed.data["recent"]["delete"], [])

    async def test_unreadable_storage_fails_the_snapshot_instead_of_stale_data(self):
        plugin = await attach_installation_state(SimpleNamespace())
        await plugin.telemetry.record_delete(
            collection_id="kb1",
            document_id="doc1",
            status="completed",
            duration_ms=5.0,
            deleted=True,
            vectors_deleted=2,
        )

        async def offline():
            raise RuntimeError("fixture fence store offline")

        # An unreadable fence store is not "no fence": the Page answers with an
        # error the console can display, never with last-known counters.
        plugin.get_plugin_storage_keys = offline
        page = LangRAGObservabilityPage()
        page.plugin = plugin
        response = await page.handle_api(
            PageRequest(endpoint="/snapshot", method="GET")
        )

        self.assertIsNone(response.data)
        self.assertIn("Telemetry unavailable", response.error)

    async def test_unknown_endpoint_fails(self):
        page = LangRAGObservabilityPage()
        page.plugin = await attach_installation_state(SimpleNamespace())
        response = await page.handle_api(
            PageRequest(endpoint="/missing", method="GET")
        )

        self.assertIn("Unknown endpoint", response.error)


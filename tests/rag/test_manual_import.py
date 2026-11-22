"""增量入库、向量复用和按需上下文的行为验收，不调用云端服务。"""

import copy
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from rag.context import ManualContext
from rag.__main__ import main
from rag.manual_import import (
    VectorCache,
    estimate_vectors,
    import_inventory,
    import_lock,
    retry_import_request,
)
from rag.manual_scan import linked_chunks
from rag.services import Qdrant, ServiceError
from rag.search import search_linux_manual


class EmbeddingFixture:
    base_url = "http://localhost/embedding"
    model = "fixture"

    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(texts)
        return [[1.0, len(text) / 1000, 0.5] for text in texts]


class MemoryStore(Qdrant):
    def __init__(self):
        super().__init__(
            "http://localhost:6333",
            "english-test",
            "fixture",
            "http://localhost/embedding",
            strategy="context",
        )
        self.info = None
        self.points = {}
        self.calls = []
        self.fail_upsert = False

    def _call(self, method, path="", data=None, allow_missing=False, timeout=None):
        self.calls.append((method, path, data))
        if method == "GET" and not path:
            return copy.deepcopy(self.info)
        assert data is not None
        if method == "PUT" and not path:
            self.info = {
                "result": {
                    "config": {"params": {"vectors": data["vectors"]}, "metadata": data["metadata"]}
                }
            }
        elif method == "PATCH" and not path:
            assert self.info is not None
            self.info["result"]["config"]["metadata"] = data["metadata"]
        elif path == "/points/scroll":
            points = list(self.points.values())
            return {"result": {"points": copy.deepcopy(points), "next_page_offset": None}}
        elif path == "/points?wait=true":
            if self.fail_upsert:
                raise ServiceError("模拟数据库写入失败")
            for point in data["points"]:
                self.points[point["id"]] = copy.deepcopy(point)
        elif path == "/points/delete?wait=true":
            matches = []
            for identity, point in self.points.items():
                payload = point["payload"]
                rule = data["filter"]
                required = all(
                    payload.get(item["key"]) == item["match"]["value"]
                    for item in rule.get("must", [])
                )
                excluded = any(
                    payload.get(item["key"]) == item["match"]["value"]
                    for item in rule.get("must_not", [])
                )
                if required and not excluded:
                    matches.append(identity)
            for identity in matches:
                del self.points[identity]
        elif path == "/points/count":
            return {"result": {"count": len(self.points)}}
        elif path == "/points":
            return {
                "result": [
                    copy.deepcopy(self.points[key]) for key in data["ids"] if key in self.points
                ]
            }
        elif path == "/index?wait=true":
            pass
        else:
            raise AssertionError((method, path, data))
        return {"result": True}


def fixture_chunks(name, text):
    return linked_chunks(
        {
            "source": name + "(1)",
            "language": "en",
            "package": "fixture",
            "package_version": "1",
            "license_file": "/fixture/copyright",
            "manual_name": name,
            "man_section": "1",
            "aliases": [name + "(1)"],
            "source_path": "/usr/share/man/man1/" + name + ".1",
            "metadata_warnings": [],
            "text": text,
        }
    )


class IncrementalImportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.embedding = EmbeddingFixture()
        self.store = MemoryStore()
        self.cache = VectorCache(
            Path(self.directory.name), self.embedding.base_url, self.embedding.model
        )
        self.addCleanup(self.cache.connection.close)

    def report(self, sources):
        documents = []
        total = 0
        for name, text in sources:
            chunks = fixture_chunks(name, text)
            key = hashlib.sha256(json.dumps(chunks, sort_keys=True).encode()).hexdigest()
            self.cache.put(key, chunks)
            documents.append(
                {
                    "cache_key": key,
                    "source": name + "(1)",
                    "source_path": "/usr/share/man/man1/" + name + ".1",
                    "chunks": len(chunks),
                }
            )
            total += len(chunks)
        return {
            "complete": True,
            "root": "/usr/share/man",
            "manuals": documents,
            "documents": len(documents),
            "chunks": total,
            "snapshot_sha256": "snapshot",
            "elapsed_seconds": 0.1,
        }

    def test_reimport_skips_cloud_and_changed_or_removed_documents_are_synchronized(self):
        report = self.report(
            [("a", "NAME\n       alpha first body"), ("b", "NAME\n       beta second body")]
        )
        first = import_inventory(report, self.cache, self.embedding, self.store)
        self.assertEqual(first["updated_manuals"], 2)
        self.assertGreater(first["new_embedding_characters"], 0)
        self.embedding.calls.clear()
        second = import_inventory(report, self.cache, self.embedding, self.store)
        self.assertEqual(second["unchanged_manuals"], 2)
        self.assertEqual(self.embedding.calls, [])
        changed = self.report([("a", "NAME\n       alpha updated body")])
        result = import_inventory(changed, self.cache, self.embedding, self.store)
        self.assertEqual(result["removed_manuals"], 1)
        self.assertEqual(len(self.store.points), changed["chunks"])
        self.assertTrue(
            all("updated body" in point["payload"]["text"] for point in self.store.points.values())
        )
        assert self.store.info is not None
        self.assertTrue(self.store.info["result"]["config"]["metadata"]["ragent_manual_complete"])

    def test_database_failure_reuses_paid_vectors_after_reopening_cache(self):
        report = self.report([("a", "NAME\n       body")])
        self.store.fail_upsert = True
        with self.assertRaisesRegex(ServiceError, "写入失败"):
            import_inventory(report, self.cache, self.embedding, self.store)
        self.assertTrue(self.embedding.calls)
        self.embedding.calls.clear()
        self.store.fail_upsert = False
        with VectorCache(
            Path(self.directory.name), self.embedding.base_url, self.embedding.model
        ) as reopened:
            result = import_inventory(report, reopened, self.embedding, self.store)
        self.assertEqual(self.embedding.calls, [])
        self.assertEqual(result["new_embedding_characters"], 0)

    def test_recreated_collection_is_restored_from_vectors_not_false_local_checkpoints(self):
        report = self.report([("a", "NAME\n       body")])
        import_inventory(report, self.cache, self.embedding, self.store)
        self.store.info = None
        self.store.points.clear()
        self.store.verified_collection = None
        self.embedding.calls.clear()
        result = import_inventory(report, self.cache, self.embedding, self.store)
        self.assertEqual(result["chunks"], report["chunks"])
        self.assertEqual(self.embedding.calls, [])

    def test_failed_change_keeps_old_document_and_marks_collection_incomplete(self):
        first = self.report([("a", "NAME\n       old body")])
        import_inventory(first, self.cache, self.embedding, self.store)
        old_ids = set(self.store.points)
        changed = self.report([("a", "NAME\n       new body")])
        self.store.fail_upsert = True
        with self.assertRaises(ServiceError):
            import_inventory(changed, self.cache, self.embedding, self.store)
        self.assertEqual(old_ids, set(self.store.points))
        assert self.store.info is not None
        self.assertFalse(self.store.info["result"]["config"]["metadata"]["ragent_manual_complete"])

    def test_published_collection_rejects_local_sync_before_cloud_calls(self):
        report = self.report([("a", "NAME\n       body")])
        import_inventory(report, self.cache, self.embedding, self.store)
        assert self.store.info is not None
        self.store.info["result"]["config"]["metadata"]["ragent_knowledge_release"] = "english-v1"
        self.embedding.calls.clear()
        self.store.calls.clear()
        with self.assertRaisesRegex(ValueError, "发布知识库"):
            import_inventory(report, self.cache, self.embedding, self.store)
        self.assertEqual(self.embedding.calls, [])
        self.assertEqual([call[0] for call in self.store.calls], ["GET"])

    def test_fine_only_best_hit_is_not_suppressed_by_coarse_candidates(self):
        sources = [(f"other{index}", "NAME\n       unrelated text") for index in range(20)]
        sources.append(("signal", "NAME\n       real-time signals can be queued"))
        report = self.report(sources)
        import_inventory(report, self.cache, self.embedding, self.store)
        coarse = []
        fine = []
        for point in self.store.points.values():
            payload = point["payload"]
            if payload["chunking_version"] == "paragraph-v2" and payload["source"] != "signal(1)":
                coarse.append({**payload, "score": 0.8})
            if payload["chunking_version"] == "entry-v3" and payload["source"] == "signal(1)":
                fine.append({**payload, "score": 0.9})
        with patch.object(self.store, "search_multigrain", return_value=(coarse, fine)):
            matches = self.store.search_context([1.0, 0.2, 0.5], 5)
        self.assertEqual(matches[0]["source"], "signal(1)")

    def test_foreign_collection_is_rejected_before_cloud_calls(self):
        report = self.report([("a", "NAME\n       body")])
        self.store.ensure_collection(3, create=True)
        with self.assertRaisesRegex(ValueError, "独立的新集合"):
            import_inventory(report, self.cache, self.embedding, self.store)
        self.assertEqual(self.embedding.calls, [])

    def test_estimation_deduplicates_text_and_accounts_for_cached_vectors(self):
        report = self.report([("a", "NAME\n       body")])
        chunks = self.cache.get(report["manuals"][0]["cache_key"])
        assert chunks is not None
        key = self.cache.vector_key(chunks[0]["text"])
        first = estimate_vectors(report, self.cache)
        self.cache.save_vectors([key], [[1, 2, 3]])
        second = estimate_vectors(report, self.cache)
        self.assertEqual(first["new_vectors"] - second["new_vectors"], 1)
        self.assertEqual(second["cached_vectors"], 1)
        report["complete"] = False
        with self.assertRaisesRegex(ValueError, "未完整成功"):
            estimate_vectors(report, self.cache)

    def test_model_and_endpoint_are_part_of_vector_identity(self):
        key = self.cache.vector_key("same text")
        self.cache.save_vectors([key], [[1, 2, 3]])
        with VectorCache(Path(self.directory.name), self.embedding.base_url, "other") as other:
            self.assertIsNone(other.vector(other.vector_key("same text")))
        with VectorCache(Path(self.directory.name), "http://elsewhere", "fixture") as other:
            self.assertIsNone(other.vector(other.vector_key("same text")))

    def test_cli_dry_run_and_budget_rejection_never_call_remote_services(self):
        report = self.report([("a", "NAME\n       body")])
        for flags, expected in ((["--dry-run"], 0), (["--yes", "--max-new-characters", "0"], 1)):
            arguments = [
                "ragent-manual",
                "import",
                "--all",
                "--cache-dir",
                self.directory.name,
                *flags,
            ]
            with (
                patch("sys.argv", arguments),
                patch("rag.__main__.scan_manuals", return_value=report),
                patch(
                    "rag.__main__.configured_services", return_value=(self.embedding, self.store)
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(), expected)
        self.assertEqual(self.embedding.calls, [])
        self.assertEqual(self.store.calls, [])

    def test_embedding_concurrency_is_bounded(self):
        original = self.embedding.embed
        lock = threading.Lock()
        active = 0
        peak = 0

        def embed(texts):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.02)
                return original(texts)
            finally:
                with lock:
                    active -= 1

        self.embedding.embed = embed
        report = self.report(
            [(f"page{number}", f"NAME\n       body{number}") for number in range(8)]
        )
        import_inventory(report, self.cache, self.embedding, self.store, workers=2)
        self.assertEqual(peak, 2)

    def test_lazy_context_rejects_missing_linked_body(self):
        chunks = fixture_chunks("example", "DESCRIPTION\n       " + "text " * 1000)
        coarse = [{**chunks[0], "score": 0.9}]
        self.assertIn("next_chunk_id", coarse[0])
        self.store.points = {}
        self.store.search_multigrain = lambda vector, limit: (coarse, [])
        with self.assertRaisesRegex(ServiceError, "上下文缺失"):
            self.store.search_context([1, 2, 3], 1)

    def test_concurrent_import_lock_is_released(self):
        directory = Path(self.directory.name)
        with import_lock(directory, self.store.url):
            with self.assertRaisesRegex(ValueError, "已有入库进程"):
                import_lock(directory, self.store.url)
        with import_lock(directory, self.store.url):
            pass

    def test_import_duration_includes_remote_inventory_check(self):
        report = self.report([("a", "NAME\n       body")])
        clock = [0.0]
        checked = False
        original = self.store._call

        def call(method, path="", data=None, allow_missing=False, timeout=None):
            nonlocal checked
            if method == "GET" and not checked:
                clock[0] += 5
                checked = True
            return original(method, path, data, allow_missing, timeout)

        self.store._call = call
        with patch("rag.manual_import.time.monotonic", side_effect=lambda: clock[0]):
            result = import_inventory(report, self.cache, self.embedding, self.store)
        self.assertEqual(result["elapsed_seconds"], 5)

    def test_transient_retry_is_bounded_and_permission_errors_are_not_retried(self):
        stopped = Mock()
        stopped.is_set.return_value = False
        stopped.wait.return_value = False
        temporary = ServiceError("超时", retryable=True)
        request = Mock(side_effect=[temporary, "success"])
        self.assertEqual(retry_import_request(request, stopped, "Embedding"), "success")
        self.assertEqual(request.call_count, 2)
        denied = Mock(side_effect=ServiceError("403"))
        with self.assertRaisesRegex(ServiceError, "403"):
            retry_import_request(denied, stopped, "Embedding")
        self.assertEqual(denied.call_count, 1)
        failing = Mock(side_effect=temporary)
        with self.assertRaisesRegex(ServiceError, "超时"):
            retry_import_request(failing, stopped, "Embedding")
        self.assertEqual(failing.call_count, 3)

    def test_retry_backoff_stops_when_import_is_cancelled(self):
        stopped = Mock()
        stopped.is_set.return_value = False
        stopped.wait.return_value = True
        request = Mock(side_effect=ServiceError("超时", retryable=True))
        with self.assertRaises(ServiceError):
            retry_import_request(request, stopped, "Embedding")
        self.assertEqual(request.call_count, 1)

    def test_retry_after_committed_upsert_does_not_repeat_embedding_or_duplicate_points(self):
        report = self.report([("a", "NAME\n       body")])
        original = self.store.upsert
        attempts = 0

        def upsert(chunks, vectors):
            nonlocal attempts
            attempts += 1
            original(chunks, vectors)
            if attempts == 1:
                raise ServiceError("已写入但响应超时", retryable=True)

        self.store.upsert = upsert
        with patch("rag.manual_import.threading.Event.wait", return_value=False):
            result = import_inventory(report, self.cache, self.embedding, self.store)
        self.assertEqual(attempts, 2)
        self.assertEqual(len(self.embedding.calls), 1)
        self.assertEqual(result["chunks"], report["chunks"])

    def test_lazy_context_does_not_scroll_entire_collection(self):
        report = self.report([("a", "NAME\n       body")])
        import_inventory(report, self.cache, self.embedding, self.store)
        self.store.calls.clear()
        self.store.prepare_search()
        self.assertTrue(self.store.lazy_context)
        self.assertIsNone(self.store.search_index)
        self.assertFalse(any(path == "/points/scroll" for _, path, _ in self.store.calls))
        self.store.check_ready()
        assert self.store.info is not None
        self.store.info["result"]["config"]["metadata"]["ragent_manual_complete"] = False
        with self.assertRaisesRegex(ServiceError, "尚未完成"):
            self.store.check_ready()

    def test_lazy_context_preserves_multigrain_selection(self):
        text = "NAME\n       example - manual\n\nDESCRIPTION\n"
        for number in range(12):
            text += f"\n       -option{number}\n           " + (f"Detail {number}. " * 50) + "\n"
        chunks = fixture_chunks("example", text)
        coarse = [
            {**chunk, "score": 0.9}
            for chunk in chunks
            if chunk["chunking_version"] == "paragraph-v2"
        ][2:4]
        fine = [
            {**chunk, "score": 0.8} for chunk in chunks if chunk["chunking_version"] == "entry-v3"
        ][3:5]
        self.store.points = {
            chunk["chunk_id"]: {"id": chunk["chunk_id"], "payload": chunk} for chunk in chunks
        }
        self.store.search_multigrain = lambda vector, limit: (coarse, fine)
        expected = ManualContext(chunks).select_multigrain(coarse, fine, 3, fine_weight=1.5)
        actual = self.store.search_context([1, 2, 3], 3)
        self.assertEqual(actual, expected)
        self.assertLessEqual(sum(path == "/points" for _, path, _ in self.store.calls), 2)

    def test_lazy_context_does_not_merge_repeated_titles_across_missing_sections(self):
        text = (
            "OPTIONS\n       First option.\n\n"
            "DESCRIPTION\n       An intervening section.\n\n"
            "OPTIONS\n       Second option."
        )
        chunks = fixture_chunks("example", text)
        coarse = []
        for chunk in chunks:
            if chunk["chunking_version"] == "paragraph-v2" and chunk["section"] == "OPTIONS":
                coarse.append({**chunk, "score": 0.9})
        self.assertEqual(len(coarse), 2)
        self.store.points = {
            chunk["chunk_id"]: {"id": chunk["chunk_id"], "payload": chunk} for chunk in chunks
        }
        self.store.search_multigrain = lambda vector, limit: (coarse, [])
        expected = ManualContext(chunks).select_multigrain(coarse, [], 2)
        actual = self.store.search_context([1, 2, 3], 2)
        self.assertEqual(actual, expected)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_QDRANT_URL"), "未指定独立Qdrant验证地址")
    def test_real_qdrant_incremental_and_lazy_context(self):
        store = Qdrant(
            os.environ["RAGENT_TEST_QDRANT_URL"],
            "manual_validation_" + uuid.uuid4().hex,
            self.embedding.model,
            self.embedding.base_url,
            strategy="context",
        )
        try:
            report = self.report(
                [("a", "NAME\n       alpha first body"), ("b", "NAME\n       beta second body")]
            )
            import_inventory(report, self.cache, self.embedding, store)
            self.embedding.calls.clear()
            repeated = import_inventory(report, self.cache, self.embedding, store)
            self.assertEqual(repeated["unchanged_manuals"], 2)
            self.assertEqual(self.embedding.calls, [])
            changed = self.report([("a", "NAME\n       alpha updated body")])
            result = import_inventory(changed, self.cache, self.embedding, store)
            self.assertEqual(result["removed_manuals"], 1)
            store.prepare_search()
            store.check_ready()
            self.assertTrue(store.lazy_context)
            matches = search_linux_manual("updated body", self.embedding, store, 1)
            self.assertEqual(matches[0]["source"], "a(1)")
            self.assertIn("updated body", matches[0]["text"])
        finally:
            store._call("DELETE")


if __name__ == "__main__":
    unittest.main()

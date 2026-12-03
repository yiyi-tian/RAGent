"""文档原子发布、镜像删除、缓存及联合检索；可选连接真实Qdrant独立集合。"""

from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from rag.document_cli import main
from rag.document_import import preview, synchronize
from rag.document_manage import inventory, manage, prepare_changes
from rag.document_store import DocumentStore
from rag.documents import scan_documents
from rag.manual_import import VectorCache, import_lock
from rag.search import search_linux_manual
from rag.services import Qdrant, ServiceError
from ragent.retrieval import format_matches
from tests.document_fixtures import FixtureEmbedding, pdf_bytes
from tools.evaluate_rag import evaluate


class MemoryCollection(Qdrant):
    def __init__(self, backend, name):
        super().__init__("http://localhost:6333", name, backend.model, backend.embedding_url)
        self.backend = backend
        self.name = name

    def _call(self, method, path="", data=None, allow_missing=False, timeout=None):
        name = self.backend.aliases.get(self.name, self.name)
        collections = self.backend.collections
        self.backend.calls.append((method, name, path))
        if method == "PUT" and not path:
            assert data is not None
            collections[name] = {
                "config": {"params": {"vectors": data["vectors"]}, "metadata": data["metadata"]},
                "points": {},
            }
            return {"status": "ok", "result": True}
        if name not in collections:
            if allow_missing:
                return None
            raise ServiceError("集合不存在")
        collection = collections[name]
        if method == "DELETE":
            del collections[name]
            return {"status": "ok", "result": True}
        elif method == "GET":
            return {"status": "ok", "result": {"config": copy.deepcopy(collection["config"])}}
        assert data is not None
        if method == "PUT":
            for point in data["points"]:
                collection["points"][point["id"]] = copy.deepcopy(point)
        elif path == "/points/count":
            return {"status": "ok", "result": {"count": len(collection["points"])}}
        elif path == "/points/scroll":
            return {
                "status": "ok",
                "result": {
                    "points": copy.deepcopy(list(collection["points"].values())),
                    "next_page_offset": None,
                },
            }
        elif path == "/points/query":
            points = []
            query = data["query"]
            for point in collection["points"].values():
                score = sum(a * b for a, b in zip(query, point["vector"], strict=True))
                points.append({**copy.deepcopy(point), "score": score})
            points.sort(key=lambda point: -point["score"])
            return {"status": "ok", "result": {"points": points[: data["limit"]]}}
        return {"status": "ok", "result": True}


class MemoryDocuments(DocumentStore):
    def __init__(self, alias):
        super().__init__("http://localhost:6333", alias, "document-test", FixtureEmbedding.base_url)
        self.collections = {}
        self.aliases = {}
        self.calls = []

    def generation(self, name):
        return MemoryCollection(self, name)

    def _call(self, method, path="", data=None, allow_missing=False, timeout=None):
        return self.generation(self.alias)._call(method, path, data, allow_missing, timeout)

    def control(self, method, path, data=None):
        if method == "GET":
            return {
                "status": "ok",
                "result": {
                    "aliases": [
                        {"alias_name": key, "collection_name": value}
                        for key, value in self.aliases.items()
                    ]
                },
            }
        assert data is not None
        updated = dict(self.aliases)
        for action in data["actions"]:
            if "delete_alias" in action:
                del updated[action["delete_alias"]["alias_name"]]
            else:
                item = action["create_alias"]
                updated[item["alias_name"]] = item["collection_name"]
        self.aliases = updated
        return {"status": "ok", "result": True}


class DocumentImportTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.cache = VectorCache(self.root / "cache", FixtureEmbedding.base_url, "document-test")
        self.addCleanup(self.cache.connection.close)
        self.embedding = FixtureEmbedding()
        self.store = self.make_store("docs_test_" + uuid.uuid4().hex[:12])

    def make_store(self, alias):
        return MemoryDocuments(alias)

    def scan(self):
        return scan_documents(self.source, self.cache)

    def run_import(self):
        report = self.scan()
        previous = self.store.current()
        changes = preview(report, self.store.inventory(previous), self.cache)
        return synchronize(report, self.cache, self.embedding, self.store, previous, changes)

    def write(self, text="mdkey00 first"):
        (self.source / "guide.md").write_text("# 测试\n\n" + text)

    def test_interactive_management_updates_and_removes_only_selected_document(self):
        self.write()
        extra = self.source / "extra.md"
        extra.write_text("# 其他手册\n\nextra 文档。")
        renamed = self.source / "新版手册.md"

        def publish(verb, argument):
            previous = self.store.current()
            entries = inventory(self.store, previous)
            report = prepare_changes(verb, str(argument), entries, self.cache)
            changes = preview(
                report, {key: value["revision"] for key, value in entries.items()}, self.cache
            )
            result = synchronize(report, self.cache, self.embedding, self.store, previous, changes)
            return inventory(self.store, result["generation"])

        entries = publish("import", self.source)
        entry = next(value for value in entries.values() if value["path"].endswith("guide.md"))
        identifier = f"doc-{entry['document_id']}"
        with self.assertRaisesRegex(ValueError, "/docs update"):
            publish("import", self.source / "guide.md")

        renamed.write_text("# 新版手册\n\nmdkey09 更新后的文档。")
        entries = publish("update", f"{identifier} {renamed}")
        self.assertEqual(len(entries), 2)
        updated = next(value for value in entries.values() if value["path"] == str(renamed))
        self.assertEqual(updated["document_id"], entry["document_id"])
        self.assertNotEqual(updated["revision"], entry["revision"])
        entries = publish("remove", identifier)
        self.assertEqual([value["path"] for value in entries.values()], [str(extra)])
        self.assertTrue(renamed.is_file())

    def test_interactive_management_protects_default_collection(self):
        for value in ("", "linux_documents_v1"):
            with (
                patch.dict(os.environ, {"RAGENT_DOCUMENTS_COLLECTION": value}),
                patch("rag.document_manage.configured_services") as configured,
            ):
                with self.assertRaisesRegex(ValueError, "非默认名称"):
                    manage(Path("unused.json"), "127.0.0.1", 9000, "list", "")
                configured.assert_not_called()

    def test_repeated_import_update_delete_and_rename(self):
        self.write()
        first = self.run_import()
        self.assertEqual(first["status"], "published")
        calls = len(self.embedding.calls)
        self.assertEqual(self.run_import()["status"], "unchanged")
        self.assertEqual(len(self.embedding.calls), calls)
        self.write("mdkey01 changed")
        second = self.run_import()
        self.assertNotEqual(first["generation"], second["generation"])
        (self.source / "guide.md").rename(self.source / "renamed.md")
        calls = len(self.embedding.calls)
        result = self.run_import()
        self.assertEqual(len(self.embedding.calls), calls)
        self.assertEqual(result["removed"], ["guide.md"])
        self.assertEqual(list(self.store.inventory(self.store.current())), ["renamed.md"])
        (self.source / "renamed.md").unlink()
        self.assertEqual(self.run_import()["documents"], 0)
        self.assertEqual(self.store.inventory(self.store.current()), {})

    def test_unchanged_documents_are_copied_and_previous_is_retained(self):
        self.write()
        (self.source / "other.md").write_text("# Other\n\nmdkey02 unchanged")
        first = self.run_import()
        self.write("mdkey01 changed")
        second = self.run_import()
        self.store.validate(self.store.generation(first["generation"]))
        self.assertEqual(len(self.store.inventory(self.store.current())), 2)
        self.write("mdkey03 third")
        third = self.run_import()
        self.assertEqual(third["cleanup_warnings"], [])
        self.store.validate(self.store.generation(second["generation"]))
        self.assertIsNone(
            self.store.generation(first["generation"])._call("GET", allow_missing=True)
        )

    def test_failed_embedding_and_write_preserve_previous(self):
        self.write()
        first = self.run_import()
        self.write("mdkey02 changed")
        self.embedding.fail = True
        with self.assertRaisesRegex(ValueError, "故障"):
            self.run_import()
        self.embedding.fail = False
        self.assertEqual(self.store.current(), first["generation"])
        with patch.object(Qdrant, "upsert", side_effect=ServiceError("模拟写入失败")):
            with self.assertRaises(ServiceError):
                self.run_import()
        self.assertEqual(self.store.current(), first["generation"])
        calls = len(self.embedding.calls)
        self.run_import()
        self.assertEqual(len(self.embedding.calls), calls)

    def test_parse_failure_does_not_delete_existing_data(self):
        self.write()
        first = self.run_import()
        (self.source / "guide.md").unlink()
        (self.source / "broken.pdf").write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            self.run_import()
        self.assertEqual(self.store.current(), first["generation"])
        self.assertEqual(list(self.store.inventory(first["generation"])), ["guide.md"])

    def test_wrong_dimension_is_not_cached_or_published(self):
        self.write()
        first = self.run_import()
        self.write("mdkey04 wrong dimension")
        with patch.object(self.embedding, "embed", return_value=[[1.0] * 32]):
            with self.assertRaises(ServiceError):
                self.run_import()
        self.assertEqual(self.store.current(), first["generation"])
        report = self.scan()
        text = report["documents"]["guide.md"]["chunks"][0]["text"]
        self.assertFalse(self.cache.has_vector(self.cache.vector_key(text)))

    def test_regular_collection_cannot_be_replaced_by_alias(self):
        ordinary = self.store.generation(self.store.alias)
        ordinary.ensure_collection(31, create=True)
        try:
            with self.assertRaises(ServiceError):
                self.store.current()
        finally:
            ordinary._call("DELETE")

    def test_lost_publish_response_does_not_delete_live_collection(self):
        self.write()
        original = self.store.publish

        def lost(name, previous):
            original(name, previous)
            raise ServiceError("模拟发布响应丢失")

        with patch.object(self.store, "publish", side_effect=lost):
            with self.assertRaises(ServiceError):
                self.run_import()
        self.assertEqual(list(self.store.inventory(self.store.current())), ["guide.md"])

    def test_dry_run_budget_and_cancel_do_not_embed(self):
        self.write()
        arguments = [
            "ragent-documents",
            "import",
            "--root",
            str(self.source),
            "--cache-dir",
            str(self.root / "cli-cache"),
        ]
        with (
            patch("rag.document_cli.configured_services", return_value=(self.embedding, None)),
            patch("rag.document_cli.configured_document_store", return_value=self.store),
            patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.root / "xdg")}),
        ):
            for extra, expected in [
                (["--dry-run"], 0),
                (["--yes", "--max-new-characters", "0"], 1),
                ([], 0),
            ]:
                with (
                    patch("sys.argv", arguments + extra),
                    patch("sys.stdin.isatty", return_value=False),
                    redirect_stdout(StringIO()),
                    redirect_stderr(StringIO()),
                ):
                    self.assertEqual(main(), expected)
        self.assertEqual(self.embedding.calls, [])
        self.assertIsNone(self.store.current())
        cache_file = self.root / "cli-cache/cache.sqlite3"
        self.assertEqual(cache_file.stat().st_mode & 0o077, 0)

    def test_empty_initial_directory_and_conflicting_model(self):
        self.assertEqual(self.run_import()["status"], "unchanged")
        self.assertEqual(self.embedding.calls, [])
        self.write()
        self.run_import()
        old = self.store.model
        self.store.model = "other-model"
        try:
            with self.assertRaises(ServiceError):
                self.store.search_documents([1.0] * 31)
        finally:
            self.store.model = old

    def test_lock_and_invalid_directory(self):
        with import_lock(self.root / "cache", self.store.url):
            with self.assertRaises(ValueError):
                with import_lock(self.root / "cache", self.store.url):
                    pass
        with self.assertRaises(OSError):
            scan_documents(self.root / "missing", self.cache)

    def test_joint_retrieval_reuses_one_embedding_and_returns_sources(self):
        pages = [f"pdfkey{index:02d} document fact number {index}" for index in range(10)]
        (self.source / "manual.pdf").write_bytes(pdf_bytes(pages))
        sections = [
            f"# Topic {index}\n\nmdkey{index:02d} markdown fact {index}\n" for index in range(10)
        ]
        (self.source / "notes.md").write_text("\n".join(sections))
        self.run_import()
        manual = self.store.generation(self.store.alias + "_manual_fixture")
        manual.ensure_collection(31, create=True)
        chunks = []
        for index in range(10):
            chunks.append(
                {
                    "source": f"man-fixture-{index}(1)",
                    "chunk_id": str(uuid.uuid4()),
                    "text": f"mankey{index:02d} manual fact {index}",
                }
            )
        manual.upsert(chunks, self.embedding.embed([chunk["text"] for chunk in chunks]))
        try:
            cases = []
            retrieved = {}
            for kind in ("pdf", "md", "man"):
                source_type = {"pdf": "pdf", "md": "markdown", "man": "man"}[kind]
                for index in range(10):
                    query = f"{kind}key{index:02d}"
                    calls = len(self.embedding.calls)
                    matches = search_linux_manual(
                        query, self.embedding, manual, documents=self.store
                    )
                    self.assertEqual(len(self.embedding.calls), calls + 1)
                    retrieved[query] = matches
                    if kind == "pdf":
                        expected = f"manual.pdf，第{index + 1}页"
                    elif kind == "md":
                        line = index * 4 + 3
                        expected = f"notes.md，Topic {index}，行{line}–{line}"
                    else:
                        expected = f"man-fixture-{index}(1)"
                    cases.append(
                        {
                            "id": query,
                            "query": query,
                            "source_type": source_type,
                            "expected_sources": [expected],
                        }
                    )
                    self.assertLessEqual(len(matches), 10)
                    group = [
                        match
                        for match in matches
                        if match.get("document_type", "man") == source_type
                    ]
                    self.assertTrue(any(query in match["text"] for match in group[:5]), query)
                    formatted = format_matches(matches)
                    self.assertTrue(any(query in source["text"] for source in formatted["sources"]))
            report = evaluate({"cases": cases}, lambda query, limit: retrieved[query])
            for group in report["groups"].values():
                self.assertEqual(group["positive"], 10)
                self.assertEqual(group["source_hit_at_5"], 10)
            self.assertEqual(report["summary"]["joint_evidence_hit"], 30)
            report["dataset_version"] = "documents-controlled-v1"
            report["embedding"] = "deterministic-fixture-not-semantic-model"
            if os.environ.get("RAGENT_DOCUMENT_TEST_REPORT_DIR"):
                directory = Path(os.environ["RAGENT_DOCUMENT_TEST_REPORT_DIR"])
                directory.mkdir(parents=True, exist_ok=True)
                backend = "qdrant" if type(self.store) is DocumentStore else "in-memory"
                (directory / f"{backend}.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2)
                )
            first = self.store.search_documents(self.embedding.embed(["pdfkey00"])[0])[0]
            self.assertIn("第1页", first["source"])
        finally:
            manual._call("DELETE")


@unittest.skipUnless(os.environ.get("RAGENT_TEST_QDRANT_URL"), "显式启用真实Qdrant独立集合测试")
class RealDocumentImportTests(DocumentImportTests):
    def make_store(self, alias):
        store = DocumentStore(
            os.environ["RAGENT_TEST_QDRANT_URL"], alias, "document-test", FixtureEmbedding.base_url
        )
        self.addCleanup(self.clean_store, store)
        return store

    def clean_store(self, store):
        current = store.current()
        if current is not None:
            store.control(
                "POST",
                "/collections/aliases",
                {"actions": [{"delete_alias": {"alias_name": store.alias}}]},
            )
        response = store.control("GET", "/collections")
        for item in response["result"]["collections"]:
            if item["name"].startswith(store.alias + "_"):
                store.generation(item["name"])._call("DELETE")

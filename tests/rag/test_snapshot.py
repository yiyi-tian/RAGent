"""快照发布与恢复的边界和失败路径，不调用云端模型。"""

import copy
import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from rag.snapshot import check_version, download, export_sources, read_manifest, restore, upload


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.snapshot = self.root / "test.snapshot"
        self.snapshot.write_bytes(b"test snapshot")
        self.manifest = {
            "schema": 1,
            "release": "english-v1",
            "collection": "linux_manual_en_v1",
            "qdrant_version": "1.20.0",
            "embedding": {
                "provider": "aliyun-bailian",
                "model": "text-embedding-v4",
                "dimension": 1024,
                "distance": "Cosine",
            },
            "points": 3,
            "metadata": {
                "ragent_manual_snapshot": "body-hash",
                "ragent_manual_complete": True,
            },
            "snapshot": {
                "filename": "test.snapshot",
                "bytes": self.snapshot.stat().st_size,
                "sha256": hashlib.sha256(self.snapshot.read_bytes()).hexdigest(),
                "url": None,
            },
        }
        self.source = self.root / "manifest.json"
        self.save_manifest()
        self.store = Mock()
        self.store.model = "text-embedding-v4"
        self.store.url = "http://127.0.0.1:6333/collections/test"
        self.store.embedding_identity = "new-business-space"
        self.info = {
            "result": {
                "config": {
                    "params": {"vectors": {"size": 1024, "distance": "Cosine"}},
                    "metadata": {
                        **self.manifest["metadata"],
                        "ragent_embedding_model": "text-embedding-v4",
                        "ragent_embedding_endpoint_sha256": "old-business-space",
                    },
                }
            }
        }
        self.version = patch("rag.snapshot.server_version", return_value="1.20.0")
        self.version.start()
        self.addCleanup(self.version.stop)

    def save_manifest(self):
        self.source.write_text(json.dumps(self.manifest))

    def recover(self):
        return restore(self.store, str(self.source), cache=self.root / "cache")

    def test_version_compatibility(self):
        check_version("1.20.1", "1.20.2")
        check_version("1.20.1", "1.21.0")
        for target in ("1.20.0", "1.19.0", "1.22.0", "2.20.0"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                check_version("1.20.1", target)

    def test_manifest_rejects_unsafe_filename_and_wrong_model(self):
        for value in ("../test.snapshot", "/tmp/test.snapshot"):
            self.manifest["snapshot"]["filename"] = value
            self.save_manifest()
            with self.assertRaises(ValueError):
                read_manifest(str(self.source))
        self.manifest["snapshot"]["filename"] = "test.snapshot"
        self.manifest["embedding"]["model"] = "other"
        self.save_manifest()
        with self.assertRaises(ValueError):
            read_manifest(str(self.source))

    def test_matching_existing_collection_skips_download_and_upload(self):
        self.store._call.side_effect = [self.info, {"result": {"count": 3}}]
        self.snapshot.unlink()
        with patch("rag.snapshot.upload") as uploading, patch("rag.snapshot.download") as fetching:
            self.assertEqual(self.recover()["status"], "reused")
        uploading.assert_not_called()
        fetching.assert_not_called()

    def test_existing_invalid_collection_is_never_overwritten(self):
        for kind in ("incomplete", "different", "count"):
            info = copy.deepcopy(self.info)
            if kind == "incomplete":
                info["result"]["config"]["metadata"]["ragent_manual_complete"] = False
            if kind == "different":
                info["result"]["config"]["metadata"]["ragent_manual_snapshot"] = "different"
            self.store._call.side_effect = [info, {"result": {"count": 2}}]
            with patch("rag.snapshot.upload") as uploading, self.assertRaises(ValueError):
                self.recover()
            uploading.assert_not_called()

    def test_checksum_failure_stops_before_upload(self):
        self.store._call.return_value = None
        self.snapshot.write_bytes(b"corrupt file!")
        with patch("rag.snapshot.upload") as uploading, self.assertRaises(ValueError):
            self.recover()
        uploading.assert_not_called()

    def test_restore_validates_before_binding_new_embedding_endpoint(self):
        self.store._call.side_effect = [None, self.info, {"result": {"count": 3}}, {}]
        with patch("rag.snapshot.upload") as uploading:
            result = self.recover()
        self.assertEqual(result["status"], "restored")
        uploading.assert_called_once()
        metadata = self.store._call.call_args.kwargs["data"]["metadata"]
        self.assertEqual(metadata["ragent_embedding_endpoint_sha256"], "new-business-space")
        self.assertEqual(metadata["ragent_knowledge_release"], "english-v1")
        self.store.ensure_collection.assert_called_once_with(1024)

    def test_adjacent_local_snapshot_is_preferred_to_published_url(self):
        self.manifest["snapshot"]["url"] = "https://example.com/test.snapshot"
        self.save_manifest()
        self.store._call.side_effect = [None, self.info, {"result": {"count": 3}}, {}]
        with patch("rag.snapshot.upload"), patch("rag.snapshot.download") as fetching:
            result = self.recover()
        self.assertEqual(result["status"], "restored")
        fetching.assert_not_called()

    def test_upload_failure_does_not_bind_metadata_or_report_success(self):
        self.store._call.side_effect = [None]
        with patch("rag.snapshot.upload", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.recover()
        self.assertEqual(self.store._call.call_count, 1)
        self.store.ensure_collection.assert_not_called()

    def test_unpublished_snapshot_reports_actionable_error(self):
        self.store._call.return_value = None
        self.snapshot.unlink()
        with self.assertRaisesRegex(ValueError, "RAGENT_KNOWLEDGE_SNAPSHOT"):
            self.recover()

    def test_download_checks_integrity_and_removes_partial_files(self):
        content = self.snapshot.read_bytes()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/snapshot"
            output = self.root / "download.snapshot"
            download(url, output, len(content), self.manifest["snapshot"]["sha256"])
            self.assertEqual(output.read_bytes(), content)
            for size, digest in ((len(content) - 1, "0" * 64), (len(content), "0" * 64)):
                with self.assertRaises(ValueError):
                    download(url, output, size, digest)
                self.assertEqual(list(self.root.glob("*.part")), [])
                self.assertEqual(output.read_bytes(), content)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_interrupted_range_download_resumes_and_checks_range(self):
        content = self.snapshot.read_bytes()
        requests = []
        wrong_range = False

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requested = self.headers["Range"]
                requests.append(requested)
                left, right = requested.removeprefix("bytes=").split("-")
                start, end = int(left), int(right)
                data = content[start : end + 1]
                self.send_response(206)
                reported_start = start + 1 if wrong_range else start
                self.send_header("Content-Range", f"bytes {reported_start}-{end}/{len(content)}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if len(requests) == 1:
                    data = data[:4]
                self.wfile.write(data)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/snapshot"
            output = self.root / "download.snapshot"
            digest = self.manifest["snapshot"]["sha256"]
            with patch("rag.snapshot.DOWNLOAD_CHUNK_BYTES", 8):
                with self.assertRaisesRegex(OSError, "断点"):
                    download(url, output, len(content), digest)
                partial = output.with_suffix(".snapshot.part")
                self.assertEqual(partial.read_bytes(), content[:4])
                self.assertFalse(output.exists())
                download(url, output, len(content), digest)
                self.assertEqual(output.read_bytes(), content)
                self.assertEqual(requests, ["bytes=0-7", "bytes=4-11", "bytes=12-12"])
                self.assertFalse(partial.exists())
                wrong_range = True
                with self.assertRaisesRegex(ValueError, "Content-Range"):
                    download(url, self.root / "other.snapshot", len(content), digest)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_source_archive_keeps_license_text_and_missing_metadata(self):
        license_path = self.root / "copyright"
        license_path.write_text("Fixture license")
        record = {
            "source": "ls(1)",
            "source_path": "/usr/share/man/man1/ls.1.gz",
            "source_sha256": "hash",
            "aliases": ["ls(1)"],
            "package": "coreutils",
            "package_version": "1",
            "license_file": str(license_path),
            "metadata_warnings": [],
        }
        report = {
            "complete": True,
            "snapshot_sha256": "body-hash",
            "manuals": [record, {**record, "license_file": ""}],
        }
        report_path = self.root / "scan.json"
        report_path.write_text(json.dumps(report))
        export_sources(report_path, self.root)
        inventory = json.loads((self.root / "sources.json").read_text())
        self.assertEqual(inventory["unresolved_license_documents"], 1)
        bundled = self.root / inventory["manuals"][0]["bundled_license"]
        self.assertEqual(bundled.read_text(), "Fixture license")
        notice = self.root / "NOTICE"
        notice.write_text("Upstream notice")
        overrides = {
            "coreutils": {
                "package_version": "1",
                "license_file": str(license_path),
                "notice_file": str(notice),
                "license_url": "https://example.com/LICENSE",
                "source_url": "https://example.com/source",
            }
        }
        override_path = self.root / "overrides.json"
        override_path.write_text(json.dumps(overrides))
        export_sources(report_path, self.root, override_path)
        inventory = json.loads((self.root / "sources.json").read_text())
        self.assertEqual(inventory["unresolved_license_documents"], 0)
        item = inventory["manuals"][1]
        self.assertEqual((self.root / item["bundled_notice"]).read_text(), "Upstream notice")
        overrides["coreutils"]["package_version"] = "other"
        override_path.write_text(json.dumps(overrides))
        with self.assertRaisesRegex(ValueError, "版本"):
            export_sources(report_path, self.root, override_path)
        report["snapshot_sha256"] = "other"
        report_path.write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            export_sources(report_path, self.root)

    def test_upload_streams_multipart_with_exact_length(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"result":true}'
        opener = Mock()
        opener.open.return_value = response
        with patch("rag.snapshot.http_opener", return_value=opener):
            upload(self.store, self.snapshot, self.manifest["snapshot"]["sha256"])
        request = opener.open.call_args.args[0]
        data = b"".join(request.data)
        self.assertEqual(len(data), int(request.get_header("Content-length")))
        self.assertIn(self.snapshot.read_bytes(), data)
        self.assertIn("priority=snapshot", request.full_url)


if __name__ == "__main__":
    unittest.main()

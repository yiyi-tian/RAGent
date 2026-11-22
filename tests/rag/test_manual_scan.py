"""全量英文扫描、引用处理和构建耗时记录；不调用云端接口。"""

import bz2
from contextlib import redirect_stderr, redirect_stdout
import gzip
import io
import json
import lzma
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from rag.__main__ import main
from rag.manual_scan import (
    ManualCache,
    link_neighbors,
    manual_identity,
    resolve_manual,
    scan_manuals,
)


class ManualScanTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "man"
        self.cache = Path(self.directory.name) / "cache"
        self.root.mkdir()
        self.catalog = patch("rag.manual_scan.package_catalog", return_value=({}, ""))
        self.catalog.start()
        self.addCleanup(self.catalog.stop)
        self.renderer = patch(
            "rag.manual_scan.render_manual",
            return_value="NAME\n       example - example manual\n\nDESCRIPTION\n       Manual body.",
        )
        self.render = self.renderer.start()
        self.addCleanup(self.renderer.stop)

    def page(self, name, section="1", text=None, compression=""):
        folder = self.root / ("man" + section[0])
        folder.mkdir(exist_ok=True)
        path = folder / f"{name}.{section}{compression}"
        content = text or f".TH {name.upper()} {section}\n.SH NAME\n{name} - manual\n"
        data = content.encode()
        if compression == ".gz":
            data = gzip.compress(data)
        elif compression == ".bz2":
            data = bz2.compress(data)
        elif compression == ".xz":
            data = lzma.compress(data)
        path.write_bytes(data)
        return path

    def test_all_sections_extended_suffixes_and_language_boundary(self):
        for number in range(1, 10):
            self.page("example", str(number))
        self.page("library", "3pm", compression=".bz2")
        self.page("type", "3type", compression=".xz")
        self.page("tls", "7ssl", compression=".gz")
        translated = self.root / "zh_CN/man1"
        translated.mkdir(parents=True)
        (translated / "translated.1").write_text("not included")
        report = scan_manuals(self.root, self.cache)
        self.assertTrue(report["complete"])
        self.assertEqual(report["entries"], 12)
        sources = {manual["source"] for manual in report["manuals"]}
        self.assertIn("example(1)", sources)
        self.assertIn("example(3)", sources)
        self.assertIn("library(3pm)", sources)
        self.assertEqual(report["embedding_cache_hits"], 0)
        self.assertGreater(report["embedding_characters"], 0)
        self.assertEqual(manual_identity(self.root / "man7/tls.7ssl.gz"), ("tls", "7ssl"))

    def test_aliases_share_document_and_cache_survives_restart(self):
        canonical = self.page("real", compression=".gz")
        (canonical.parent / "link.1.gz").symlink_to(canonical.name)
        self.page("forward", text='.\\" comment\n.so man1/real.1\n')
        first = scan_manuals(self.root, self.cache)
        second = scan_manuals(self.root, self.cache)
        self.assertEqual(first["entries"], 3)
        self.assertEqual(first["documents"], 1)
        self.assertEqual(first["aliases"], 2)
        self.assertEqual(second["cached_documents"], 1)
        self.assertEqual(self.render.call_count, 1)
        self.assertIsNotNone(second["previous_scan_seconds"])
        manual = second["manuals"][0]
        self.assertEqual(set(manual["aliases"]), {"real(1)", "link(1)", "forward(1)"})
        with ManualCache(self.cache) as cache:
            chunks = cache.get(manual["cache_key"])
        assert chunks is not None
        ids = {chunk["chunk_id"] for chunk in chunks}
        for chunk in chunks:
            self.assertEqual(chunk["language"], "en")
            self.assertEqual(chunk["man_section"], "1")
            for key in (
                "previous_chunk_id",
                "next_chunk_id",
                "parent_chunk_id",
                "entry_head_chunk_id",
            ):
                if key in chunk:
                    self.assertIn(chunk[key], ids)

    def test_cycles_broken_links_and_outside_references_are_reported(self):
        self.page("good")
        self.page("a", text=".so man1/b.1\n")
        self.page("b", text=".so man1/a.1\n")
        self.page("missing", text=".so man1/absent.1\n")
        (self.root / "man1/outside.1").symlink_to("/etc/passwd")
        report = scan_manuals(self.root, self.cache)
        self.assertFalse(report["complete"])
        self.assertEqual(report["entries"], 5)
        self.assertEqual(report["failed"], 4)
        self.assertEqual(report["documents"], 1)
        self.assertTrue(
            all(item.get("error") for item in report["items"] if item["status"] == "failed")
        )

    def test_external_english_manual_links_are_included(self):
        folder = self.root / "man1"
        folder.mkdir()
        for name, location in (("java", "jdk/man/man1"), ("mvn", "maven/man")):
            target = Path(self.directory.name) / location / f"{name}.1"
            target.parent.mkdir(parents=True)
            target.write_text(f".TH {name.upper()} 1\n.SH NAME\n{name} - documentation\n")
            (folder / f"{name}.1").symlink_to(target)
        report = scan_manuals(self.root, self.cache)
        self.assertTrue(report["complete"])
        self.assertEqual(report["documents"], 2)
        self.assertEqual({item["source"] for item in report["manuals"]}, {"java(1)", "mvn(1)"})

    def test_external_translations_and_nonmanual_files_are_rejected(self):
        folder = self.root / "man1"
        folder.mkdir()
        for name, location in (("translated", "vendor/man/fr/man1"), ("private", "private")):
            target = Path(self.directory.name) / location / f"{name}.1"
            target.parent.mkdir(parents=True)
            target.write_text("must not be read")
            (folder / f"{name}.1").symlink_to(target)
        report = scan_manuals(self.root, self.cache)
        self.assertEqual(report["failed"], 2)
        self.assertEqual(report["documents"], 0)
        self.render.assert_not_called()

    def test_unknown_package_and_missing_sections_do_not_drop_text(self):
        self.page("local", "2")
        report = scan_manuals(self.root, self.cache)
        self.assertTrue(report["complete"])
        self.assertIn("9", report["missing_sections"])
        self.assertEqual(report["manuals"][0]["package"], "")
        self.assertIn("缺少package", report["manuals"][0]["metadata_warnings"])

    def test_included_page_change_invalidates_parent_cache(self):
        child = self.page("child")
        self.page("parent", text=".TH PARENT 1\n.so man1/child.1\n.SH DESCRIPTION\nbody\n")
        first = scan_manuals(self.root, self.cache)
        child.write_text(".TH CHILD 1\n.SH NAME\nupdated\n")
        second = scan_manuals(self.root, self.cache)
        self.assertEqual(first["documents"], 2)
        self.assertEqual(second["cached_documents"], 0)
        self.assertEqual(self.render.call_count, 4)

    def test_failed_render_is_not_cached_and_success_can_resume(self):
        self.page("a")
        self.page("b")
        self.render.side_effect = [ValueError("bad source"), "NAME\n       b - good manual"]
        first = scan_manuals(self.root, self.cache, workers=1)
        self.assertFalse(first["complete"])
        self.assertEqual(first["failed"], 1)
        self.assertEqual(sum(item["status"] == "failed" for item in first["manuals"]), 1)
        self.render.side_effect = None
        second = scan_manuals(self.root, self.cache, workers=1)
        self.assertTrue(second["complete"])
        self.assertEqual(second["cached_documents"], 1)

    def test_empty_render_is_explicit_failure(self):
        self.page("empty")
        self.render.return_value = ""
        report = scan_manuals(self.root, self.cache)
        self.assertFalse(report["complete"])
        self.assertEqual(report["manuals"][0]["error"], "手册正文为空")

    def test_scan_cli_never_initializes_cloud_services(self):
        self.page("example")
        output = Path(self.directory.name) / "report.json"
        arguments = [
            "ragent-manual",
            "scan",
            "--root",
            str(self.root),
            "--cache-dir",
            str(self.cache),
            "--output",
            str(output),
        ]
        with patch("sys.argv", arguments), patch("rag.__main__.configured_services") as services:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(), 0)
        services.assert_not_called()
        self.assertTrue(json.loads(output.read_text())["complete"])

    def test_reference_resolves_compressed_page(self):
        path = self.page("example", compression=".gz")
        alias = self.page("alias", text=".so man1/example.1\n")
        target, text = resolve_manual(alias, self.root)
        self.assertEqual(target, path)
        self.assertIn("EXAMPLE", text)

    def test_broken_uncompressed_aliases_use_existing_compressed_body(self):
        target = self.page("native-cpp-13", compression=".gz")
        (target.parent / "cpp-13.1").symlink_to("native-cpp-13.1")
        (target.parent / "cpp.1.gz").symlink_to("cpp-13.1.gz")
        self.page("forward", text=".so man1/cpp.1.gz\n")
        report = scan_manuals(self.root, self.cache)
        self.assertTrue(report["complete"])
        self.assertEqual(report["documents"], 1)
        self.assertEqual(report["aliases"], 3)
        self.assertEqual(report["failed"], 0)
        self.assertTrue((target.parent / "cpp-13.1").is_symlink())

    def test_compression_fallback_still_rejects_translated_targets(self):
        target = self.root / "fr/man1/private.1.gz"
        target.parent.mkdir(parents=True)
        target.write_bytes(gzip.compress(b"must not read"))
        folder = self.root / "man1"
        folder.mkdir()
        (folder / "alias.1").symlink_to(target.with_suffix(""))
        report = scan_manuals(self.root, self.cache)
        self.assertEqual(report["failed"], 1)
        self.render.assert_not_called()

    def test_neighbor_links_do_not_jump_across_repeated_section_titles(self):
        chunks = []
        for index, section in enumerate(("DESCRIPTION", "OPTIONS", "DESCRIPTION")):
            chunks.append(
                {"chunk_id": str(index), "section": section, "chunking_version": "paragraph-v2"}
            )
        link_neighbors(chunks)
        for chunk in chunks:
            self.assertNotIn("previous_chunk_id", chunk)
            self.assertNotIn("next_chunk_id", chunk)

    def test_link_schema_upgrade_reuses_body_without_rendering(self):
        self.page("example")
        with patch("rag.manual_scan.CACHE_VERSION", "english-man-scan-v1"):
            first = scan_manuals(self.root, self.cache)
        second = scan_manuals(self.root, self.cache)
        self.assertTrue(second["complete"])
        self.assertNotEqual(first["schema"], second["schema"])
        self.assertEqual(second["cached_documents"], 1)
        self.assertEqual(self.render.call_count, 1)

    def test_scan_eta_uses_recent_speed_after_cached_prefix(self):
        def scan(root, directory, workers, progress):
            progress("discover", 100, 0, 40.0)
            progress("render", 4500, 5738, 60.0)
            progress("render", 4525, 5738, 65.0)
            return {"complete": True, "items": [], "manuals": []}

        arguments = ["ragent-manual", "scan", "--cache-dir", str(self.cache)]
        error = io.StringIO()
        with patch("sys.argv", arguments), patch("rag.__main__.scan_manuals", side_effect=scan):
            with redirect_stderr(error), redirect_stdout(io.StringIO()):
                self.assertEqual(main(), 0)
        self.assertIn("预计剩余242.6秒", error.getvalue())

    def test_relative_reference_named_man_is_not_treated_as_directory(self):
        target = self.page("man")
        alias = self.page("alias", text=".so man.1\n")
        resolved, _ = resolve_manual(alias, self.root)
        self.assertEqual(resolved, target)

    def test_interrupted_scan_keeps_completed_documents(self):
        self.page("a")
        self.page("b")
        self.render.side_effect = ["NAME\n       a - valid manual", KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            scan_manuals(self.root, self.cache, workers=1)
        self.render.side_effect = None
        report = scan_manuals(self.root, self.cache, workers=1)
        self.assertEqual(report["cached_documents"], 1)
        self.assertTrue(report["complete"])

    def test_incomplete_cli_report_has_failure_exit_status(self):
        self.page("empty")
        self.render.return_value = ""
        output = Path(self.directory.name) / "failed.json"
        arguments = [
            "ragent-manual",
            "scan",
            "--root",
            str(self.root),
            "--cache-dir",
            str(self.cache),
            "--output",
            str(output),
        ]
        with patch("sys.argv", arguments), patch("rag.__main__.configured_services") as services:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(), 2)
        self.assertFalse(json.loads(output.read_text())["complete"])
        self.assertFalse(list(output.parent.glob(".manual-report-*")))
        services.assert_not_called()

    def test_invalid_cache_content_fails_explicitly(self):
        with ManualCache(self.cache) as cache:
            cache.connection.execute("INSERT INTO documents VALUES ('invalid', '123')")
            cache.connection.commit()
            with self.assertRaisesRegex(ValueError, "缓存格式错误"):
                cache.get("invalid")


class BuildTimingTests(unittest.TestCase):
    def test_import_records_success_and_uses_previous_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            arguments = ["ragent-manual", "import", "ls", "--cache-dir", directory]
            services = (
                SimpleNamespace(model="model", base_url="https://embedding.invalid"),
                SimpleNamespace(url="http://localhost/collections/test"),
            )
            with (
                patch("sys.argv", arguments),
                patch("rag.__main__.configured_services", return_value=services),
            ):
                with patch("rag.__main__.import_manuals", return_value={"manuals": 1, "chunks": 2}):
                    first = io.StringIO()
                    second = io.StringIO()
                    with redirect_stderr(first), redirect_stdout(io.StringIO()):
                        self.assertEqual(main(), 0)
                    with redirect_stderr(second), redirect_stdout(io.StringIO()):
                        self.assertEqual(main(), 0)
                    self.assertIn("首次知识库构建", first.getvalue())
                    self.assertIn("上次同配置构建用时", second.getvalue())
                with patch("rag.__main__.import_manuals", side_effect=ValueError("failed")):
                    with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                        self.assertEqual(main(), 1)
            with ManualCache(Path(directory)) as cache:
                rows = cache.connection.execute(
                    "SELECT count(*) FROM timings WHERE kind='import'"
                ).fetchone()
                assert rows is not None
                self.assertEqual(rows[0], 1)

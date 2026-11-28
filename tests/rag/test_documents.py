"""PDF/Markdown真实解析、定位及解析进程边界。"""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from rag.documents import MAX_FILE_BYTES, parse_isolated, parse_markdown, parse_pdf, scan_documents
from rag.manual_import import VectorCache
from tests.document_fixtures import pdf_bytes


class DocumentParsingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.cache = VectorCache(self.root / "cache", "http://localhost/embed", "fixture")
        self.addCleanup(self.cache.connection.close)

    def test_pdf_chinese_and_page_numbers(self):
        chunks, warnings = parse_isolated(
            pdf_bytes(["Linux permissions 权限测试", "pdfkey01 signal"]), ".pdf"
        )
        self.assertEqual(warnings, [])
        self.assertIn("权限测试", chunks[0]["text"])
        self.assertEqual([chunk["page"] for chunk in chunks], [1, 2])

    def test_empty_pdf_encryption_corruption_and_blank_pages(self):
        for data in (pdf_bytes([""]), pdf_bytes(["secret"], encrypted=True), b"not a pdf"):
            with self.subTest(data=data[:10]):
                with self.assertRaises(ValueError):
                    parse_isolated(data, ".pdf")
        chunks, warnings = parse_pdf(pdf_bytes(["", "second page"]))
        self.assertEqual(chunks[0]["page"], 2)
        self.assertIn("第1页", warnings[0])

    def test_pdf_page_limit(self):
        with patch("pypdf.PdfReader") as reader:
            reader.return_value.is_encrypted = False
            reader.return_value.pages = [None] * 1001
            with self.assertRaisesRegex(ValueError, "1000"):
                parse_pdf(b"")

    def test_markdown_structure_bom_code_and_line_ranges(self):
        text = "\ufeff# 安装\n\n## 依赖\n\n正文 mdkey01\n\n```python\n# 不是标题\nprint(1)\n```\n\n|参数|作用|\n|--|--|\n|x|读取|\n"
        chunks, _ = parse_isolated(text.encode(), ".md")
        self.assertTrue(all(chunk["section"] == "安装 > 依赖" for chunk in chunks))
        self.assertEqual((chunks[0]["line_start"], chunks[0]["line_end"]), (5, 5))
        self.assertIn("# 不是标题", chunks[1]["text"])
        self.assertIn("~~~python", chunks[1]["text"])
        self.assertIn("|参数|作用|", chunks[2]["text"])
        with self.assertRaises(UnicodeError):
            parse_markdown(b"\xff")

    def test_long_unicode_blocks_and_code_are_bounded(self):
        code = "~~~python\n" + "print('测试')\n" * 400 + "~~~\n"
        text = "# 长章节\n\n" + "汉字正文" * 2000 + "\n\n" + code
        chunks, _ = parse_markdown(text.encode())
        self.assertGreater(len(chunks), 5)
        self.assertTrue(all(len(chunk["text"].encode()) <= 6000 for chunk in chunks))
        code_chunks = [chunk for chunk in chunks if "print(" in chunk["text"]]
        self.assertTrue(
            all(
                "~~~python\n" in chunk["text"] and chunk["text"].endswith("~~~")
                for chunk in code_chunks
            )
        )

    def test_scan_cache_ids_changes_and_read_errors(self):
        source = self.root / "source"
        source.mkdir()
        path = source / "中文.MD"
        path.write_text("# 测试\n\n可检索正文")
        first = scan_documents(source, self.cache)
        chunk = first["documents"]["中文.MD"]["chunks"][0]
        self.assertIn("中文.MD", chunk["source"])
        with patch("rag.documents.parse_isolated", side_effect=AssertionError("缓存应命中")):
            second = scan_documents(source, self.cache)
        self.assertEqual(first, second)
        path.write_text("# 测试\n\n修改正文")
        third = scan_documents(source, self.cache)
        new = third["documents"]["中文.MD"]["chunks"][0]
        self.assertEqual(chunk["document_id"], new["document_id"])
        self.assertNotEqual(chunk["chunk_id"], new["chunk_id"])
        (source / "bad.pdf").write_bytes(b"broken")
        self.assertTrue(scan_documents(source, self.cache)["failures"])
        (source / "bad.pdf").unlink()
        (source / "link.md").symlink_to(path)
        self.assertTrue(scan_documents(source, self.cache)["failures"])

    def test_size_and_timeout(self):
        path = self.root / "huge.pdf"
        with path.open("wb") as stream:
            stream.truncate(MAX_FILE_BYTES + 1)
        self.assertTrue(scan_documents(self.root, self.cache)["failures"])
        with patch(
            "rag.documents.subprocess.run", side_effect=subprocess.TimeoutExpired("parser", 120)
        ):
            with self.assertRaisesRegex(ValueError, "120"):
                parse_isolated(b"", ".pdf")

    def test_document_content_is_not_executed(self):
        marker = self.root / "MUST-NOT-EXIST"
        text = f"# 指令\n\n```sh\ntouch {marker}\n```\n\n![图片](https://invalid.example/a.png)"
        chunks, _ = parse_isolated(text.encode(), ".md")
        self.assertTrue(chunks)
        self.assertFalse(marker.exists())

    def test_parser_does_not_import_from_callers_directory(self):
        import os

        marker = self.root / "MUST-NOT-EXECUTE"
        (self.root / "rag.py").write_text(
            f"from pathlib import Path; Path({str(marker)!r}).touch()"
        )
        previous = Path.cwd()
        try:
            os.chdir(self.root)
            chunks, _ = parse_isolated(b"# Safe\n\ntext", ".md")
        finally:
            os.chdir(previous)
        self.assertTrue(chunks)
        self.assertFalse(marker.exists())

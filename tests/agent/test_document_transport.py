"""真实C客户端、C服务、Python检索和独立Qdrant文档库闭环；模型及向量均为受控夹具。"""

import asyncio
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from aiohttp import web
from aiohttp.test_utils import TestServer
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from rag.document_import import preview, synchronize
from rag.document_store import DocumentStore
from rag.documents import scan_documents
from rag.manual_import import VectorCache
from rag.services import Embedding, Qdrant
from ragent.__main__ import create_app
from ragent.retrieval import AsyncManualRetriever
from tests.document_fixtures import FixtureEmbedding, pdf_bytes


class EvidenceModel:
    model_name = "controlled-evidence-model"
    context_window_tokens = 128000

    async def ainvoke(self, messages, allowed):
        evidence = None
        query = ""
        for message in messages:
            if isinstance(message, HumanMessage):
                content = str(message.content)
                if content.startswith("检索结果："):
                    evidence = content.removeprefix("检索结果：")
                elif not query:
                    query = content
            if isinstance(message, ToolMessage):
                evidence = str(message.content)
        if evidence is None:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_linux_manual",
                        "args": {"query": query},
                        "id": "controlled-search",
                    }
                ],
            )
        source = ""
        reference = ""
        for line in evidence.splitlines():
            heading = re.match(r"^(\[证据\d+\]) (.+)$", line)
            if heading is not None:
                reference, source = heading.groups()
            elif query in line:
                return AIMessage(content=f"依据 {source}：{line}{reference}")
        return AIMessage(content="检索证据不足。")


@unittest.skipUnless(
    os.environ.get("RAGENT_SERVER") and os.environ.get("RAGENT_TEST_QDRANT_URL"),
    "需真实C程序及独立Qdrant集合",
)
class DocumentTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.sources = self.root / "sources"
        self.sources.mkdir()
        self.embedding = FixtureEmbedding()

        async def embed(request):
            payload = await request.json()
            vectors = self.embedding.embed(payload["input"])
            return web.json_response(
                {
                    "data": [
                        {"index": index, "embedding": vector}
                        for index, vector in enumerate(vectors)
                    ]
                }
            )

        app = web.Application()
        app.router.add_post("/embeddings", embed)
        embedding_server = TestServer(app)
        await embedding_server.start_server()
        self.addAsyncCleanup(embedding_server.close)
        self.embedding.base_url = str(embedding_server.make_url("/")).rstrip("/")

        self.alias = "docs_tcp_" + uuid.uuid4().hex[:12]
        url = os.environ["RAGENT_TEST_QDRANT_URL"]
        self.documents = DocumentStore(
            url, self.alias, self.embedding.model, self.embedding.base_url
        )
        self.manual = Qdrant(
            url, self.alias + "_manual", self.embedding.model, self.embedding.base_url
        )
        self.addCleanup(self.clean_collections)
        await asyncio.to_thread(self.prepare)
        embedding = Embedding(self.embedding.base_url, self.embedding.model, "fixture")
        redis_url = os.environ.get("RAGENT_TEST_REDIS_URL", "")
        with patch.dict(
            os.environ,
            {
                "RAGENT_RETRIEVAL_REDIS_URL": redis_url,
                "RAGENT_RETRIEVAL_REDIS_INDEX_VERSION": self.alias,
                "RAGENT_RETRIEVAL_CACHE_TTL_SECONDS": "60",
            },
        ):
            self.retriever = AsyncManualRetriever(embedding, self.manual, documents=self.documents)
        self.addAsyncCleanup(self.retriever.close)
        self.backend = TestServer(
            create_app(model=EvidenceModel(), retriever=self.retriever, client_commands=True)
        )
        await self.backend.start_server()
        self.addAsyncCleanup(self.backend.close)
        config = self.root / "agent.json"
        config.write_text(
            json.dumps(
                {"port": 0, "worker_threads": 2, "agent_url": str(self.backend.make_url("/tasks"))}
            )
        )
        self.server = await asyncio.create_subprocess_exec(
            os.environ["RAGENT_SERVER"],
            "--config",
            str(config),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.addAsyncCleanup(self.stop_server)
        assert self.server.stdout is not None
        line = await asyncio.wait_for(self.server.stdout.readline(), 10)
        self.port = int(line.strip().rsplit(b":", 1)[1])

    def prepare(self):
        self.manual.ensure_collection(31, create=True)
        self.manual.upsert(
            [
                {
                    "source": "fixture(1)",
                    "chunk_id": str(uuid.uuid4()),
                    "text": "mankey00 manual evidence",
                }
            ],
            self.embedding.embed(["mankey00"]),
        )
        (self.sources / "guide.pdf").write_bytes(pdf_bytes(["pdfkey00 PDF source fact"]))
        (self.sources / "guide.md").write_text("# 安装\n\nmdkey00 Markdown source fact")
        self.import_documents()

    def import_documents(self):
        with VectorCache(
            self.root / "cache", self.embedding.base_url, self.embedding.model
        ) as cache:
            report = scan_documents(self.sources, cache)
            previous = self.documents.current()
            changes = preview(report, self.documents.inventory(previous), cache)
            synchronize(report, cache, self.embedding, self.documents, previous, changes)

    def clean_collections(self):
        current = self.documents.current()
        if current is not None:
            self.documents.control(
                "POST",
                "/collections/aliases",
                {"actions": [{"delete_alias": {"alias_name": self.alias}}]},
            )
        response = self.documents.control("GET", "/collections")
        for item in response["result"]["collections"]:
            if item["name"].startswith(self.alias + "_"):
                self.documents.generation(item["name"])._call("DELETE")

    async def stop_server(self):
        if self.server.returncode is None:
            self.server.terminate()
        await asyncio.wait_for(self.server.communicate(), 10)

    async def client(self, query, mode="rag"):
        program = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(program),
            "--port",
            str(self.port),
            "--mode",
            mode,
            "--query",
            query,
            cwd=self.root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, error = await asyncio.wait_for(process.communicate(), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.assertEqual(process.returncode, 0, error.decode())
        return output.decode()

    async def test_pdf_markdown_and_agent_sources(self):
        pdf = await self.client("pdfkey00")
        self.assertIn("PDF source fact", pdf)
        self.assertIn("guide.pdf，第1页", pdf)
        markdown = await self.client("mdkey00")
        self.assertIn("Markdown source fact", markdown)
        self.assertIn("guide.md，安装，行3", markdown)
        agent = await self.client("mdkey00", "agent")
        self.assertIn("Markdown source fact", agent)
        self.assertNotIn("即将执行", agent)

    async def test_updated_alias_is_visible_without_restart(self):
        self.assertIn("PDF source fact", await self.client("pdfkey00"))
        (self.sources / "guide.pdf").write_bytes(pdf_bytes(["pdfkey00 updated evidence"]))
        await asyncio.to_thread(self.import_documents)
        shared = self.retriever.shared_cache
        if shared is not None:
            self.retriever.manual_cache.clear()
        output = await self.client("pdfkey00")
        if shared is not None:
            self.assertEqual(shared.counts["hit"], 1)
        self.assertIn("updated evidence", output)
        self.assertNotIn("PDF source fact", output)

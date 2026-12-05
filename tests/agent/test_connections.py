"""在线检索复用异步 HTTP 连接，并在退出时关闭连接池。"""

import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from rag.services import Embedding, ServiceError
from rag.document_store import DocumentStore
from ragent.retrieval import AsyncDocumentRetriever


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_keepalive_boundaries_and_cleanup(self):
        ports = set()

        async def response(request):
            peer = request.transport.get_extra_info("peername") if request.transport else None
            assert peer is not None
            ports.add(peer[1])
            status = {"/limited": 429, "/missing": 404, "/redirect": 302}.get(request.path, 200)
            payload = {"padding": "a" * 100} if request.path == "/large" else {"ok": True}
            return web.json_response(payload, status=status)

        app = web.Application()
        app.router.add_get("/{path}", response)
        async with TestServer(app) as server:
            address = str(server.make_url("/")).rstrip("/")
            retrieve = AsyncDocumentRetriever(
                Embedding(address, "fixture", "fixture"),
                DocumentStore(address, "fixture", "fixture", address),
                workers=1,
            )
            transport = await retrieve.start()
            try:
                for _ in range(2):
                    result = await transport.request("GET", address, "/ok", None, {}, 2)
                    self.assertEqual(result, {"ok": True})
                self.assertEqual(len(ports), 1)
                for path, message in (("/limited", "429"), ("/redirect", "302")):
                    with self.assertRaisesRegex(ServiceError, message):
                        await transport.request("GET", address, path, None, {}, 2)
                self.assertIsNone(
                    await transport.request("GET", address, "/missing", None, {}, 2, True)
                )
                with patch("rag.async_search.MAX_RESPONSE", 32):
                    with self.assertRaisesRegex(ServiceError, "大小限制"):
                        await transport.request("GET", address, "/large", None, {}, 2)
            finally:
                await retrieve.close()
            self.assertTrue(transport.session.closed)

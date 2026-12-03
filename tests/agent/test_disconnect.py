"""验证上游传输并行以及客户端断连后的回收。"""

import json
import os
from pathlib import Path
import socket
from tools.http_protocol import frame, receive
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@unittest.skipUnless(os.environ.get("RAGENT_SERVER"), "需要C服务")
class DisconnectTests(unittest.TestCase):
    def test_queued_request_is_not_executed_after_disconnect(self):
        self.run_upstream_case(overlap=False)

    def test_fast_request_finishes_while_another_transfer_is_pending(self):
        self.run_upstream_case(overlap=True)

    def run_upstream_case(self, *, overlap: bool):
        entered = threading.Event()
        release = threading.Event()
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(data["query"])
                if data["query"] == "blocked":
                    entered.set()
                    release.wait(8)
                body = b'{"text":"ok","sources":[]}'
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    # 断连场景的预期结果，不影响检查后续请求是否被执行。
                    pass

            def log_message(self, *args):
                pass

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        process = None
        try:
            with tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "server.json"
                config.write_text(
                    json.dumps(
                        {
                            "port": 0,
                            "worker_threads": 2 if overlap else 1,
                            "agent_url": f"http://127.0.0.1:{upstream.server_port}/agent",
                            "agent_timeout_ms": 10000,
                        }
                    )
                )
                with (Path(directory) / "server.log").open("w") as log:
                    process = subprocess.Popen(
                        [os.environ["RAGENT_SERVER"], "--config", str(config)],
                        stdout=subprocess.PIPE,
                        stderr=log,
                        text=True,
                    )
                    assert process.stdout is not None
                    port = int(process.stdout.readline().strip().rsplit(":", 1)[1])
                    with socket.create_connection(("127.0.0.1", port), timeout=3) as first:
                        first.settimeout(3)
                        body = b'{"query":"blocked"}'
                        first.sendall(frame(1, 1, body))
                        self.assertTrue(entered.wait(3))
                        if not overlap:
                            body = b'{"query":"must-not-run"}'
                            first.sendall(frame(1, 2, body))
                            first.close()
                        with socket.create_connection(("127.0.0.1", port), timeout=3) as second:
                            body = b'{"query":"new"}'
                            second.sendall(frame(1, 1, body))
                            kind, _, response = receive(second)
                            self.assertEqual(kind, 100)
                            self.assertEqual(response["text"], "ok")
                        if overlap:
                            release.set()
                            self.assertEqual(receive(first)[0], 100)
                    self.assertEqual(requests, ["blocked", "new"])
        finally:
            release.set()
            if process is not None:
                process.terminate()
                process.communicate(timeout=5)
            upstream.shutdown()
            upstream.server_close()
            thread.join()

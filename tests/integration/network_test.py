"""网络黑盒验收：独立构造HTTP消息，不复用客户端或服务器编解码实现。"""

import concurrent.futures
from contextlib import contextmanager
import errno
import json
import os
import pty
import re
import resource
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

SERVER, CLIENT = map(os.path.abspath, sys.argv[1:3])
del sys.argv[1:3]
from tools.http_protocol import frame, receive

LIMIT = 1024 * 1024


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


class RunningServer:
    def __init__(self, *arguments):
        self.log = tempfile.TemporaryFile(mode="w+")
        self.process = subprocess.Popen(
            [SERVER, "--port", "0", *arguments],
            stdout=subprocess.PIPE,
            stderr=self.log,
            text=True,
        )
        stdout = self.process.stdout
        assert stdout is not None
        self.stdout = stdout
        if not select.select([self.stdout], [], [], 10)[0]:
            self.close()
            raise AssertionError("服务器启动超时")
        line = self.stdout.readline().strip()
        if not line.startswith("Listening on 127.0.0.1:"):
            self.close()
            raise AssertionError(f"服务器启动失败: {line}")
        self.port = int(line.rsplit(":", 1)[1])

    def connect(self):
        connection = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        connection.settimeout(5)
        return connection

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
                raise AssertionError("服务器未正常停止")
        self.stdout.close()
        self.log.seek(0)
        log_output = self.log.read(8192)
        self.log.close()
        if self.process.returncode != 0:
            raise AssertionError(f"服务器退出码为 {self.process.returncode}，日志: {log_output}")


class NetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = RunningServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        assert cls.server.process.returncode == 0

    def test_server_raises_its_file_descriptor_soft_limit(self):
        wrapper = """
import os
import resource
import sys

soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (64, hard))
os.execv(sys.argv[1], sys.argv[1:])
"""
        process = subprocess.Popen(
            [sys.executable, "-c", wrapper, SERVER, "--port", "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert process.stdout is not None
            self.assertTrue(select.select([process.stdout], [], [], 10)[0])
            self.assertTrue(process.stdout.readline().startswith("Listening on"))
            soft, _ = resource.prlimit(process.pid, resource.RLIMIT_NOFILE)
            self.assertGreaterEqual(soft, 2048 + 2 * 64 + 64)
        finally:
            process.terminate()
            process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)

    def client(self, *arguments, input=None, timeout=10):
        return subprocess.run(
            [CLIENT, "--remote-only", "--port", str(self.server.port), *arguments],
            input=input,
            text=True,
            capture_output=True,
            timeout=timeout,
        )

    def assert_closed(self, connection):
        try:
            self.assertEqual(connection.recv(1), b"")
        except ConnectionResetError:
            pass

    def test_wire_example_and_64_bit_id(self):
        self.assertTrue(frame().startswith(b"POST /v1/chat HTTP/1.1\r\n"))
        with self.server.connect() as connection:
            request_id = 0x12345678ABCDEF01
            connection.sendall(frame(request_id=request_id))
            self.assertEqual(
                receive(connection),
                (100, request_id, {"text": "server received: hello", "sources": []}),
            )

    def test_modes_unicode_and_unknown_fields(self):
        with self.server.connect() as connection:
            for kind in (1, 2, 3, 4):
                connection.sendall(
                    frame(kind, kind, dump({"query": "  你好，epoll！\n", "extra": [1, 2]}))
                )
                self.assertEqual(
                    receive(connection),
                    (100, kind, {"text": "server received:   你好，epoll！\n", "sources": []}),
                )

    def test_fragmented_frames(self):
        data = frame()
        with self.server.connect() as connection:
            for request_id, cut in enumerate(range(1, len(data)), start=1):
                data = frame(request_id=request_id)
                connection.sendall(data[:cut])
                # 确认服务器没有在半帧时提前回复。
                self.assertFalse(select.select([connection], [], [], 0.002)[0])
                connection.sendall(data[cut:])
                self.assertEqual(receive(connection)[0:2], (100, request_id))

    def test_coalesced_frames(self):
        with self.server.connect() as connection:
            connection.sendall(b"".join(frame(request_id=i) for i in range(1, 101)))
            results = [receive(connection) for _ in range(100)]
            self.assertEqual({result[1] for result in results}, set(range(1, 101)))
            self.assertTrue(all(result[0] == 100 for result in results))

    def test_ping(self):
        with self.server.connect() as connection:
            connection.sendall(frame(200, 1, b"{}"))
            self.assertEqual(receive(connection), (201, 1, {}))

    def test_invalid_bodies_keep_connection(self):
        invalid = [
            b"",
            b"[]",
            b"null",
            b"{}",
            b'{"query":2}',
            b'{"query":""}',
            b'{"query":" \\t\\n\\r"}',
            b'{"query":"\xff"}',
            b'\xef\xbb\xbf{"query":"hello"}',
            b'{"query":"hello"}trailing',
            b'{"query":',
        ]
        with self.server.connect() as connection:
            for request_id, body in enumerate(invalid, start=1):
                connection.sendall(frame(request_id=request_id, body=body))
                kind, response_id, result = receive(connection)
                self.assertEqual(
                    (kind, response_id, result["code"]), (101, request_id, "INVALID_REQUEST")
                )
            connection.sendall(frame(request_id=100))
            self.assertEqual(receive(connection)[0:2], (100, 100))

    def test_http_10_close_and_automatic_ids(self):
        import http.client

        with self.server.connect() as connection:
            connection.sendall(b"GET /health HTTP/1.0\r\n\r\n")
            response = http.client.HTTPResponse(connection)
            response.begin()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["kind"], "health")
            self.assert_closed(connection)
        with self.server.connect() as connection:
            for identity in (1, 2):
                connection.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
                self.assertEqual(receive(connection), (201, identity, {}))

    def test_http_routes_methods_and_framing_errors(self):
        import http.client

        base = b"POST /v1/chat HTTP/1.1\r\nHost: localhost\r\n"
        cases = [
            (b"GET /missing HTTP/1.1\r\nHost: localhost\r\n\r\n", 404),
            (b"POST /health HTTP/1.1\r\nHost: localhost\r\n\r\n", 405),
            (b"get /health HTTP/1.1\r\nHost: localhost\r\n\r\n", 405),
            (b"GET /health HTTP/1.1\r\n\r\n", 400),
            (base + b"Content-Length: 0\r\nContent-Length: 0\r\n\r\n", 400),
            (base + b"Content-Length: -1\r\n\r\n", 400),
            (base + b"Content-Length: 1048577\r\n\r\n", 413),
            (base + b"Transfer-Encoding: chunked\r\n\r\n", 501),
            (base + b"Transfer-Encoding: chunked\r\nContent-Length: 0\r\n\r\n", 400),
            (base + b"Content-Encoding: gzip\r\n\r\n", 415),
            (base + b"Expect: 100-continue\r\n\r\n", 417),
            (base + b"Content-Length: 0\r\nContent-Type: text/plain\r\n\r\n", 415),
            (base + b"Content-Type: application/json\r\n\r\n", 411),
            (base + b"Ragent-Request-Id: 0\r\n\r\n", 400),
            (base + b"X-Padding: " + b"x" * 16384 + b"\r\n\r\n", 431),
            (base + b"X-Value: ok\r\n" * 64 + b"\r\n", 431),
        ]
        for raw, status in cases:
            with self.subTest(status=status), self.server.connect() as connection:
                connection.sendall(raw)
                response = http.client.HTTPResponse(connection)
                response.begin()
                self.assertEqual(response.status, status)
                if status == 405:
                    self.assertEqual(response.getheader("Allow"), "GET")
                self.assertEqual(json.loads(response.read())["kind"], "error")
                self.assert_closed(connection)

    def test_partial_request_deadlines(self):
        import http.client

        cases = [
            (b"POST /v1/chat HTTP/1.1\r\nHost:", 10),
            (
                b"POST /v1/chat HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Length: 20\r\nContent-Type: application/json\r\n\r\n{",
                30,
            ),
        ]
        for raw, seconds in cases:
            with self.subTest(seconds=seconds), self.server.connect() as connection:
                connection.settimeout(seconds + 8)
                started = time.monotonic()
                connection.sendall(raw)
                response = http.client.HTTPResponse(connection)
                response.begin()
                self.assertEqual(response.status, 408)
                response.read()
                self.assertGreaterEqual(time.monotonic() - started, seconds - 0.1)
                self.assert_closed(connection)

    def test_duplicate_and_decreasing_ids(self):
        for second_id in (1, 2):
            with self.server.connect() as connection:
                connection.sendall(frame(request_id=2))
                receive(connection)
                connection.sendall(frame(request_id=second_id))
                self.assertEqual(receive(connection)[2]["code"], "INVALID_REQUEST")

    def test_body_size_boundary(self):
        body = dump({"query": "hello", "padding": ""})
        body = dump({"query": "hello", "padding": "x" * (LIMIT - len(body))})
        self.assertEqual(len(body), LIMIT)
        with self.server.connect() as connection:
            connection.sendall(frame(body=body))
            self.assertEqual(receive(connection)[0], 100)

    def test_response_size_boundary_and_overflow(self):
        overhead = len(
            dump(
                {"text": "server received: ", "sources": [], "request_id": "1", "kind": "response"}
            )
        )
        with self.server.connect() as connection:
            for request_id, extra in ((1, 0), (2, 1)):
                query = "x" * (LIMIT - overhead + extra)
                connection.sendall(frame(request_id=request_id, body=dump({"query": query})))
                kind, _, result = receive(connection)
                if extra == 0:
                    self.assertEqual(kind, 100)
                    self.assertEqual(result["text"], "server received: " + query)
                    self.assertEqual(
                        len(dump(result))
                        + len(dump({"request_id": str(request_id), "kind": "response"}))
                        - 1,
                        LIMIT,
                    )
                else:
                    self.assertEqual((kind, result["code"]), (101, "INTERNAL_ERROR"))

    def test_ten_clients_connected_at_once(self):
        barrier = threading.Barrier(10)

        def run(index):
            with self.server.connect() as connection:
                barrier.wait(timeout=5)
                for request_id in range(1, 11):
                    query = f"client-{index}-request-{request_id}"
                    connection.sendall(frame((index % 3) + 1, request_id, dump({"query": query})))
                    self.assertEqual(
                        receive(connection),
                        (100, request_id, {"text": "server received: " + query, "sources": []}),
                    )

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            list(executor.map(run, range(10)))

    def test_disconnect_mid_header_and_body(self):
        for cut in (5, 25):
            with self.server.connect() as connection:
                connection.sendall(frame()[:cut])
        with self.server.connect() as connection:
            connection.sendall(frame())
            self.assertEqual(receive(connection)[0], 100)

    def test_slow_reader_large_response(self):
        query = "x" * 400000
        with self.server.connect() as connection:
            connection.sendall(frame(body=dump({"query": query})))
            # 服务端每轮最多写64 KiB；大响应需要保留偏移并重复处理EPOLLOUT。
            time.sleep(0.03)
            self.assertEqual(receive(connection)[2]["text"], "server received: " + query)

    def test_client_single_request_modes(self):
        for mode in ("agent", "chat", "rag", "cmd"):
            result = self.client("--mode", mode, "--query", "你好")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "server received: 你好")
            self.assertNotIn("RAGent", result.stdout)
        result = self.client("--mode", "chat", "--query", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "server received: --help")

    def test_client_repl(self):
        script = (
            "普通输入\n/help\n/chat\nfirst\n/rag one-shot\nsecond\n"
            "/agent\n/cmd\n/list\nthird\n/agent\n/status\n/exit\n"
        )
        result = self.client(input=script)
        self.assertEqual(result.returncode, 0, result.stderr)
        for query in ("普通输入", "first", "one-shot", "second", "third"):
            self.assertIn("server received: " + query, result.stdout)
        self.assertIn("  ____      _    ____", result.stdout)
        self.assertNotIn("第一阶段", result.stdout)
        self.assertIn("检索用户文档后回答", result.stdout)
        self.assertIn("未知命令，输入 /help 查看帮助。", result.stdout)
        self.assertNotIn("命令工具：run_command", result.stdout)
        self.assertNotIn("[问题]", result.stdout)
        self.assertNotIn("不带问题时切换模式", result.stdout)
        help_rows = []
        for line in result.stdout.splitlines():
            if re.match(r"^/[a-z]+\s{2,}", line):
                help_rows.append(line)
        self.assertEqual(len(help_rows), 12)
        self.assertTrue(any(row.startswith("/rules") for row in help_rows))
        docs_help = next(row for row in help_rows if row.startswith("/docs"))
        self.assertNotIn("/docs help", docs_help)
        self.assertIn(
            "输入 /rules help、/docs help、/details help 或 /permissions help", result.stdout
        )
        for row in help_rows:
            command, description = row.split(maxsplit=1)
            self.assertEqual(row, f"{command:<14}{description}")
        self.assertNotIn("/list", "\n".join(help_rows))
        self.assertIn("默认使用 agent 模式", result.stdout.casefold())
        self.assertIn("agent>", result.stdout)
        self.assertIn("chat>", result.stdout)
        self.assertIn("服务连接   : 正常", result.stdout)

    def test_agent_is_default_repl_mode(self):
        result = self.client(input="问题直接发给Agent\n/exit\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("server received: 问题直接发给Agent", result.stdout)

    def test_client_usage_errors(self):
        for args in (
            ("--mode", "rag"),
            ("--query", "q"),
            ("--port", "-1"),
            ("--mode", "unknown", "--query", "q"),
            ("--mode", "chat", "--query", "  "),
        ):
            self.assertEqual(self.client(*args).returncode, 2)

    def test_slow_reader_does_not_block_other_connections(self):
        with self.server.connect() as slow, self.server.connect() as healthy:
            slow.sendall(frame(body=dump({"query": "x" * 900000})))
            healthy.sendall(frame())
            self.assertEqual(receive(healthy)[0], 100)

    def test_server_signal_shutdown_with_connections(self):
        server = RunningServer()
        try:
            with server.connect():
                server.process.send_signal(signal.SIGINT)
                self.assertEqual(server.process.wait(timeout=5), 0)
        finally:
            server.close()

    def test_connection_limit(self):
        server = RunningServer("--max-connections", "1")
        try:
            with server.connect() as first:
                first.sendall(frame())
                receive(first)
                with server.connect() as second:
                    self.assert_closed(second)
                first.sendall(frame(request_id=2))
                self.assertEqual(receive(first)[0:2], (100, 2))
        finally:
            server.close()

    def test_config_and_command_line_override(self):
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".json") as config:
            json.dump(
                {
                    "host": "127.0.0.1",
                    "port": 9000,
                    "max_connections": 1,
                    "max_pending_bytes": 2097152,
                },
                config,
            )
            config.flush()
            # RunningServer的--port 0在--config之前，仍然应覆盖配置中的9000。
            server = RunningServer("--config", config.name)
            try:
                with server.connect() as connection:
                    connection.sendall(frame())
                    self.assertEqual(receive(connection)[0], 100)
            finally:
                server.close()

    def test_client_interrupt_while_waiting_for_input(self):
        process = subprocess.Popen(
            [CLIENT, "--remote-only", "--port", str(self.server.port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert process.stdout is not None
            self.assertTrue(select.select([process.stdout], [], [], 5)[0])
            process.send_signal(signal.SIGINT)
            process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


class ClientPeerTests(unittest.TestCase):
    @contextmanager
    def interactive_peer(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            listener.settimeout(5)
            master, slave = pty.openpty()
            process = subprocess.Popen(
                [CLIENT, "--remote-only", "--port", str(listener.getsockname()[1])],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=dict(os.environ, TERM="xterm", LC_ALL="C.UTF-8", INPUTRC="/dev/null"),
            )
            os.close(slave)
            try:
                yield listener, master, process
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                os.close(master)

    def read_terminal(self, master, expected):
        output = bytearray()
        deadline = time.monotonic() + 5
        while True:
            if expected == "agent>":
                # 编辑时的行内重绘也可能包含提示符，只接受新一行的完整提示符。
                ready = re.search(rb"\r?\n(?:\x1b\[[0-9;]*m)*agent> ", output) is not None
            else:
                ready = expected.encode() in output
            if ready:
                break
            self.assertLess(time.monotonic(), deadline, output)
            if select.select([master], [], [], 0.1)[0]:
                output.extend(os.read(master, 65536))
        return output.decode()

    def test_interrupt_discards_queued_input_before_next_question(self):
        with self.interactive_peer() as (listener, master, process):
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                self.read_terminal(master, "agent>")
                process.send_signal(signal.SIGSTOP)
                _, status = os.waitpid(process.pid, os.WUNTRACED)
                self.assertTrue(os.WIFSTOPPED(status))
                # 固定复现取消时文字尚在TTY队列、Readline还未读取的时序。
                os.write(master, "不应发送的草稿".encode())
                process.send_signal(signal.SIGINT)
                process.send_signal(signal.SIGCONT)
                self.read_terminal(master, "agent>")
                os.write(master, "取消后的新问题\n".encode())
                kind, identity, body = receive(connection)
                self.assertEqual((kind, body), (4, {"query": "取消后的新问题"}))
                connection.sendall(frame(100, identity, dump({"text": "已回答", "sources": []})))
                self.read_terminal(master, "agent>")
                os.write(master, b"/exit\n")
                self.assertEqual(process.wait(timeout=5), 0)

    def test_interactive_unicode_editing_history_and_input_cancel(self):
        with self.interactive_peer() as (listener, master, process):
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                self.read_terminal(master, "agent>")
                # 在两个汉字之间插入，退格一次删除完整汉字。
                os.write(master, "甲乙丙".encode() + b"\x1b[D\x7f" + "中\n".encode())
                kind, request_id, body = receive(connection)
                self.assertEqual((kind, body), (4, {"query": "甲中丙"}))
                connection.sendall(frame(100, request_id, dump({"text": "已回答", "sources": []})))
                self.read_terminal(master, "agent>")
                # 上箭头恢复提问，Home/右箭头/Delete从中间删除。
                os.write(master, b"\x1b[A\x01\x1b[C\x1b[3~\n")
                _, request_id, body = receive(connection)
                self.assertEqual(body["query"], "甲丙")
                connection.sendall(frame(100, request_id, dump({"text": "已回答", "sources": []})))
                self.read_terminal(master, "agent>")
                # Ctrl+U在行中也能清空整行，长中文输入不留下残余字节。
                os.write(master, ("中文" * 100).encode() + b"\x01\x1b[C\x15")
                os.write(master, "清空后\n".encode())
                _, request_id, body = receive(connection)
                self.assertEqual(body["query"], "清空后")
                connection.sendall(frame(100, request_id, dump({"text": "已回答", "sources": []})))
                self.read_terminal(master, "agent>")
                os.write(master, ("中文" * 100).encode() + b"\x7f" * 200)
                os.write(master, "全部退格后\n".encode())
                _, request_id, body = receive(connection)
                self.assertEqual(body["query"], "全部退格后")
                connection.sendall(frame(100, request_id, dump({"text": "已回答", "sources": []})))
                self.read_terminal(master, "agent>")
                os.write(master, "草稿".encode() + b"\x1b[A\x1b[B\n")
                _, request_id, body = receive(connection)
                self.assertEqual(body["query"], "草稿")
                connection.sendall(frame(100, request_id, dump({"text": "已回答", "sources": []})))
                self.read_terminal(master, "agent>")
                os.write(master, "不发送的输入".encode())
                process.send_signal(signal.SIGINT)
                cancelled = self.read_terminal(master, "agent>")
                self.assertNotIn("已取消当前输入", cancelled)
                self.assertIsNone(process.poll())
                os.write(master, b"/exit\n")
                self.assertEqual(process.wait(timeout=5), 0)

    def test_interactive_multiline_editing_and_history(self):
        sequences = (b"\x1b\r", b"\x1b\n", b"\x1b[13;2u", b"\x1b[27;2;13~")
        with self.interactive_peer() as (listener, master, process):
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                self.read_terminal(master, "agent>")
                for sequence in sequences:
                    os.write(master, "第一行".encode() + sequence + "第二行".encode())
                    edited = self.read_terminal(master, "第二行")
                    self.assertIn("\r\n", edited)
                    self.assertNotIn("^J", edited)
                    # 换行只能编辑输入，不能提前发送请求。
                    self.assertFalse(select.select([connection], [], [], 0.1)[0])
                    os.write(master, b"\r")
                    _, request_id, body = receive(connection)
                    self.assertEqual(body["query"], "第一行\n第二行")
                    connection.sendall(
                        frame(100, request_id, dump({"text": "多行回答", "sources": []}))
                    )
                    self.read_terminal(master, "agent>")
                os.write(master, b"\x1b[A\r")
                _, request_id, body = receive(connection)
                self.assertEqual(body["query"], "第一行\n第二行")
                connection.sendall(frame(100, request_id, dump({"text": "回答", "sources": []})))
                self.read_terminal(master, "agent>")
                os.write(master, "待清空".encode() + sequences[0] + "第二行".encode())
                os.write(master, b"\x15" + "清空后".encode() + b"\r")
                _, request_id, body = receive(connection)
                self.assertEqual(body["query"], "清空后")
                connection.sendall(frame(100, request_id, dump({"text": "回答", "sources": []})))
                self.read_terminal(master, "agent>")
                os.write(master, b"/exit\r")
                self.assertEqual(process.wait(timeout=5), 0)

    def test_interactive_elapsed_covers_fragmented_response(self):
        with self.interactive_peer() as (listener, master, process):
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                self.read_terminal(master, "agent>")
                os.write(master, "计时测试\n".encode())
                _, request_id, _ = receive(connection)
                self.read_terminal(master, "等待服务响应")
                response = frame(100, request_id, dump({"text": "计时回答", "sources": []}))
                connection.sendall(response[:10])
                time.sleep(0.6)
                waiting = self.read_terminal(master, "等待服务响应")
                connection.sendall(response[10:20])
                time.sleep(0.6)
                waiting += self.read_terminal(master, "等待服务响应")
                # 收到半包后，清除控制码始终紧跟新状态，而不是留下空白行。
                for update in waiting.split("\x1b[2K")[1:]:
                    self.assertIn("等待服务响应", update)
                connection.sendall(response[20:])
                answer = self.read_terminal(master, "agent>")
                self.assertIn("计时回答", answer)
                duration = re.search(r"总耗时：(?:(\d+)h)?(?:(\d+)m)?(\d+)s", answer)
                self.assertIsNotNone(duration, answer)
                assert duration is not None
                seconds = sum(
                    int(value or 0) * unit for value, unit in zip(duration.groups(), (3600, 60, 1))
                )
                self.assertGreaterEqual(seconds, 1)
                os.write(master, b"/exit\n")
                self.assertEqual(process.wait(timeout=5), 0)

    def test_interrupt_answer_animation_keeps_response_and_connection(self):
        with self.interactive_peer() as (listener, master, process):
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                self.read_terminal(master, "agent>")
                os.write(master, "动画测试\n".encode())
                with connection.makefile("rb", buffering=0) as stream:
                    request_line = stream.readline()
                    self.assertTrue(request_line.startswith(b"POST /v1/agent "))
                    headers = {}
                    for line in iter(stream.readline, b"\r\n"):
                        self.assertTrue(line)
                        name, value = line.split(b":", 1)
                        headers[name.lower()] = value.strip()
                    self.assertNotIn(b"accept", headers)
                    self.assertEqual(
                        json.loads(stream.read(int(headers[b"content-length"]))),
                        {"query": "动画测试"},
                    )
                    request_id = int(headers[b"ragent-request-id"])

                answer = "正文开头[1]\n" + "中文🙂" * 160 + "\n    正文结尾"
                source = {"source": "ls(1)", "chunk_id": "1", "text": "依据", "score": 1.0}
                connection.sendall(frame(100, request_id, dump({
                    "text": answer,
                    "sources": [source],
                })))
                first = self.read_terminal(master, "正文开头")
                self.assertNotIn("正文结尾", first)
                process.send_signal(signal.SIGINT)
                output = (first + self.read_terminal(master, "agent>")).replace("\r\n", "\n")
                colored = "\x1b[38;2;198;160;246m[1]\x1b[0m"
                if os.environ.get("NO_COLOR") is None:
                    self.assertEqual(output.count(colored), 2)
                self.assertIn(answer + "\n来源：\n[1] ls(1)", output.replace(colored, "[1]"))
                self.assertIn("总耗时：", output)
                self.assertNotIn("已取消当前任务", output)
                os.write(master, "下一问\n".encode())
                _, next_id, body = receive(connection)
                self.assertEqual(body["history"][-1]["content"], answer)
                connection.sendall(frame(100, next_id, dump({"text": "继续回答", "sources": []})))
                self.read_terminal(master, "agent>")
                os.write(master, b"/exit\n")
                self.assertEqual(process.wait(timeout=5), 0)

    def test_interactive_request_cancel_reconnects(self):
        with self.interactive_peer() as (listener, master, process):
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                self.read_terminal(master, "agent>")
                os.write(master, "等待回答\n".encode())
                receive(connection)
                process.send_signal(signal.SIGINT)
                with listener.accept()[0] as replacement:
                    replacement.settimeout(5)
                    self.read_terminal(master, "agent>")
                    self.assertEqual(connection.recv(1), b"")
                    os.write(master, "新的提问\n".encode())
                    _, request_id, body = receive(replacement)
                    self.assertEqual(body["query"], "新的提问")
                    self.assertEqual(body["history"][0]["content"], "等待回答")
                    self.assertIn("用户中断", body["history"][1]["content"])
                    replacement.sendall(
                        frame(100, request_id, dump({"text": "新回答", "sources": []}))
                    )
                    self.read_terminal(master, "agent>")
                    os.write(master, b"/exit\n")
                    self.assertEqual(process.wait(timeout=5), 0)

    def run_peer(self, response, timeout_ms=2000, mode="chat", expected_type=1):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            process = subprocess.Popen(
                [
                    CLIENT,
                    "--remote-only",
                    "--port",
                    str(listener.getsockname()[1]),
                    "--timeout-ms",
                    str(timeout_ms),
                    "--mode",
                    mode,
                    "--query",
                    "hello",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            listener.settimeout(5)
            with listener.accept()[0] as connection:
                connection.settimeout(5)
                self.assertEqual(receive(connection)[0:2], (expected_type, 1))
                if response is not None:
                    # 按字节发送，验证客户端也处理半包。
                    for byte in response:
                        try:
                            connection.sendall(bytes([byte]))
                        except (BrokenPipeError, ConnectionResetError):
                            break
                stdout, stderr = process.communicate(timeout=5)
            return process.returncode, stdout, stderr

    def test_fragmented_response(self):
        result = self.run_peer(frame(100, 1, dump({"text": "answer", "sources": []})))
        self.assertEqual(result[:2], (0, "answer\n"))

    def test_client_rag_sources(self):
        source = {"source": "ls(1)", "chunk_id": "chunk-1", "text": "说明", "score": 0.8}
        result = self.run_peer(frame(100, 1, dump({"text": "answer", "sources": [source]})))
        self.assertEqual(result[:2], (0, "answer\n来源：\n[1] ls(1)\n"))
        source["score"] = "invalid"
        result = self.run_peer(frame(100, 1, dump({"text": "answer", "sources": [source]})))
        self.assertNotEqual(result[0], 0)
        self.assertIn("非法检索来源", result[2])

    def test_agent_client_uses_agent_request_type(self):
        result = self.run_peer(
            frame(100, 1, dump({"text": "answer", "sources": []})), mode="agent", expected_type=4
        )
        self.assertEqual(result[:2], (0, "answer\n"))

    def test_default_repl_sends_agent_request_type(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            process = subprocess.Popen(
                [CLIENT, "--remote-only", "--port", str(listener.getsockname()[1])],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                listener.settimeout(5)
                assert process.stdin is not None
                with listener.accept()[0] as connection:
                    process.stdin.write("直接提问\n")
                    process.stdin.flush()
                    kind, request_id, body = receive(connection)
                    self.assertEqual((kind, request_id, body), (4, 1, {"query": "直接提问"}))
                    connection.sendall(frame(100, 1, dump({"text": "answer", "sources": []})))
                    process.stdin.write("/exit\n")
                    process.stdin.flush()
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertIn("answer", stdout)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_terminal_wait_indicator(self):
        for outcome in ("success", "error", "disconnect", "timeout", "interrupt"):
            with self.subTest(outcome=outcome), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(5)
                master, slave = pty.openpty()
                process = subprocess.Popen(
                    [
                        CLIENT,
                        "--remote-only",
                        "--port",
                        str(listener.getsockname()[1]),
                        "--timeout-ms",
                        "1800",
                        "--mode",
                        "chat",
                        "--query",
                        "hello",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=slave,
                    stderr=slave,
                    env=dict(os.environ, TERM="xterm"),
                )
                os.close(slave)
                output = bytearray()
                try:
                    with listener.accept()[0] as connection:
                        connection.settimeout(5)
                        receive(connection)
                        deadline = time.monotonic() + 3
                        while "等待服务响应".encode() not in output:
                            self.assertLess(time.monotonic(), deadline, output)
                            if select.select([master], [], [], 0.2)[0]:
                                output.extend(os.read(master, 65536))
                        if outcome == "success":
                            connection.sendall(
                                frame(100, 1, dump({"text": "answer", "sources": []}))
                            )
                        elif outcome == "error":
                            connection.sendall(
                                frame(101, 1, dump({"code": "SERVER_BUSY", "message": "繁忙"}))
                            )
                        elif outcome == "disconnect":
                            connection.shutdown(socket.SHUT_RDWR)
                        elif outcome == "interrupt":
                            process.send_signal(signal.SIGINT)
                        process.wait(timeout=5)
                    while True:
                        try:
                            chunk = os.read(master, 65536)
                        except OSError as error:
                            if error.errno != errno.EIO:
                                raise
                            break
                        if not chunk:
                            break
                        output.extend(chunk)
                    text = output.decode()
                    self.assertRegex(text, r"等待服务响应 \d+s")
                    self.assertGreater(text.rfind("\x1b[2K"), text.index("等待服务响应"))
                    if outcome == "success":
                        self.assertEqual(process.returncode, 0, text)
                        self.assertIn("answer", text)
                        self.assertLess(text.rfind("\x1b[2K"), text.index("answer"))
                    else:
                        self.assertNotEqual(process.returncode, 0, text)
                    if outcome == "interrupt":
                        self.assertIn("服务端任务可能仍在执行", text)
                    if outcome == "timeout":
                        self.assertIn("请求执行结果未知", text)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                    os.close(master)

    def test_redirected_wait_has_no_animation(self):
        result = self.run_peer(None, timeout_ms=800)
        self.assertEqual(result[0], 1)
        self.assertNotIn("等待服务响应", result[2])
        self.assertNotIn("\x1b", result[2])

    def test_remote_error_exit_code(self):
        result = self.run_peer(frame(101, 1, dump({"code": "INVALID_REQUEST", "message": "失败"})))
        self.assertEqual(result[0], 3)
        self.assertIn("INVALID_REQUEST", result[2])

    def test_wrong_id_and_type(self):
        for reply in (frame(100, 2, dump({"text": "answer", "sources": []})), frame(1, 1)):
            self.assertEqual(self.run_peer(reply)[0], 1)

    def test_timeout_without_retry(self):
        result = self.run_peer(None, timeout_ms=100)
        self.assertEqual(result[0], 1)
        self.assertIn("不自动重试", result[2])


if __name__ == "__main__":
    unittest.main(verbosity=2)

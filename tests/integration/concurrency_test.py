"""使用仅测试版本的可控慢任务验证并发与过载。"""

import os
import signal
import subprocess
import time
import unittest

os.environ["RAGENT_TEST_DELAY_MS"] = "700"
from network_test import SERVER, RunningServer, dump, frame, receive


def wait_for_log(server, text):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if text.encode() in os.pread(server.log.fileno(), 1024 * 1024, 0):
            return
        time.sleep(0.01)
    raise AssertionError(f"未观察到日志: {text}")


class ConcurrencyTests(unittest.TestCase):
    def test_overload_ping_and_disconnect(self):
        server = RunningServer(
            "--worker-threads", "1", "--task-capacity", "1", "--result-capacity", "1"
        )
        try:
            with (
                server.connect() as first,
                server.connect() as queued,
                server.connect() as rejected,
            ):
                first.sendall(frame(request_id=1))
                wait_for_log(server, "stage=task_start req=1")
                queued.sendall(frame(request_id=2))
                time.sleep(0.05)
                rejected.sendall(frame(request_id=3))
                response = receive(rejected)
                self.assertEqual(response[0], 101)
                self.assertEqual(response[2]["code"], "SERVER_BUSY")
                rejected.sendall(frame(200, 4, b"{}"))
                self.assertEqual(receive(rejected), (201, 4, {}))
            wait_for_log(server, "stage=close reason=连接断开")
            with server.connect() as second:
                second.sendall(frame(200, 1, b"{}"))
                self.assertEqual(receive(second), (201, 1, {}))
                wait_for_log(server, "stage=discard reason=disconnect")
                second.sendall(frame(request_id=2, body=dump({"query": "new"})))
                self.assertEqual(
                    receive(second), (100, 2, {"text": "server received: new", "sources": []})
                )
        finally:
            server.close()

    def test_queue_timeout_rejects_before_worker_is_free(self):
        server = RunningServer(
            "--worker-threads", "1", "--task-capacity", "1", "--queue-timeout-ms", "100"
        )
        try:
            with server.connect() as active, server.connect() as queued:
                active.sendall(frame(request_id=1))
                wait_for_log(server, "stage=task_start req=1")
                queued.sendall(frame(request_id=2))
                kind, identity, body = receive(queued)
                self.assertEqual((kind, identity, body["code"]), (101, 2, "SERVER_BUSY"))
                self.assertIn("排队", body["message"])
                self.assertEqual(receive(active)[0], 100)
                self.assertNotIn(
                    b"stage=task_start req=2", os.pread(server.log.fileno(), 1024 * 1024, 0)
                )
                queued.sendall(frame(request_id=3))
                self.assertEqual(receive(queued)[0], 100)
        finally:
            server.close()

    def test_pipelined_responses_stay_in_request_order(self):
        os.environ["RAGENT_TEST_DELAY_FIRST_ONLY"] = "1"
        try:
            server = RunningServer("--worker-threads", "2")
        finally:
            del os.environ["RAGENT_TEST_DELAY_FIRST_ONLY"]
        try:
            with server.connect() as connection:
                connection.sendall(frame(request_id=1))
                wait_for_log(server, "stage=task_start req=1")
                connection.sendall(frame(request_id=2))
                self.assertEqual(receive(connection)[1], 1)
                self.assertEqual(receive(connection)[1], 2)
        finally:
            server.close()

    def test_invalid_pool_options(self):
        for option, value in (
            ("--worker-threads", "0"),
            ("--worker-threads", "257"),
            ("--task-capacity", "0"),
            ("--result-capacity", "4097"),
        ):
            result = subprocess.run(
                [SERVER, option, value], capture_output=True, text=True, timeout=3
            )
            self.assertEqual(result.returncode, 2)

    def test_shutdown_with_waiting_work(self):
        server = RunningServer("--worker-threads", "1", "--task-capacity", "1")
        try:
            with server.connect() as connection:
                connection.sendall(frame())
                wait_for_log(server, "stage=task_start req=1")
                connection.sendall(frame(request_id=2))
                server.process.send_signal(signal.SIGTERM)
                self.assertEqual(server.process.wait(timeout=3), 0)
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()

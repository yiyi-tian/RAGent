"""固定HTTP工作进程的就绪、故障联动与退出回收，不调用云端。"""

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest


class WorkerIntegrationTests(unittest.TestCase):
    def run_case(self, fail_worker, local_commands=False):
        with tempfile.TemporaryFile() as log:
            env = dict(os.environ, RAGENT_MODEL_CONCURRENCY="8", RAGENT_RETRIEVAL_WORKERS="4")
            arguments = [sys.executable, "-m", "ragent", "--workers", "4", "--port", "0"]
            process = subprocess.Popen(
                arguments,
                env=env,
                stdout=subprocess.PIPE,
                stderr=log,
                start_new_session=True,
            )
            stdout = process.stdout
            assert stdout is not None
            children = []
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(120), "工作进程未就绪")
                line = stdout.readline().decode()
                self.assertIn("workers=4", line)
                port = int(line.split()[2].rsplit(":", 1)[1])
                children = (
                    Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
                )
                forkservers = [
                    child
                    for child in children
                    if b"multiprocessing.forkserver" in Path(f"/proc/{child}/cmdline").read_bytes()
                ]
                self.assertEqual(len(forkservers), 1)
                forkserver = forkservers[0]
                children = (
                    Path(f"/proc/{forkserver}/task/{forkserver}/children").read_text().split()
                )
                self.assertEqual(len(children), 4)

                def request(identity):
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        if local_commands:
                            body = {
                                "request_id": str(identity),
                                "mode": "cmd",
                                "query": "输出目录",
                                "workspace": {"name": "fixture"},
                            }
                            connection.request(
                                "POST",
                                "/tasks",
                                json.dumps(body),
                                {"Content-Type": "application/json"},
                            )
                            response = connection.getresponse()
                            self.assertEqual(response.status, 200)
                            proposal = json.loads(response.read())
                            self.assertEqual(proposal["kind"], "command_proposal")
                            command = proposal["commands"][0]
                            self.assertEqual(command["command"], "pwd")
                            state = proposal["state"]
                            connection.close()
                            # 重新建立连接，使下一阶段可落到任意一个HTTP工作进程。
                            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                            body = {
                                "request_id": str(identity),
                                "mode": "cmd",
                                "task_state": state,
                                "results": [
                                    {
                                        "id": command["id"],
                                        "status": "success",
                                        "effect": "none",
                                        "text": "fixture-directory",
                                    }
                                ],
                            }
                            connection.request(
                                "POST",
                                "/tasks",
                                json.dumps(body),
                                {"Content-Type": "application/json"},
                            )
                        else:
                            body = {
                                "request_id": str(identity),
                                "mode": "chat",
                                "query": "测试问题",
                            }
                            connection.request(
                                "POST",
                                "/agent",
                                json.dumps(body),
                                {"Content-Type": "application/json"},
                            )
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200)
                        text = json.loads(response.read())["text"]
                        self.assertIn("模拟回答", text)
                        if local_commands:
                            self.assertIn("fixture-directory", text)
                    finally:
                        connection.close()

                with ThreadPoolExecutor(max_workers=8) as executor:
                    list(executor.map(request, range(16)))
                if fail_worker:
                    os.kill(int(children[0]), signal.SIGKILL)
                    self.assertNotEqual(process.wait(timeout=45), 0)
                else:
                    os.killpg(process.pid, signal.SIGINT)
                    self.assertEqual(process.wait(timeout=45), 0)
                with socket.socket() as listener:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    listener.bind(("127.0.0.1", port))
                for child in children:
                    self.assertFalse(Path(f"/proc/{child}").exists(), f"工作进程{child}未回收")
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=45)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                stdout.close()
                for child in children:
                    if Path(f"/proc/{child}").exists():
                        os.kill(int(child), signal.SIGKILL)

    def test_local_commands_across_workers(self):
        self.run_case(False, local_commands=True)

    def test_ready_and_shutdown(self):
        self.run_case(False)

    def test_worker_failure_stops_group(self):
        self.run_case(True)


if __name__ == "__main__":
    unittest.main()

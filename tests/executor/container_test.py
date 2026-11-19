"""真实rootless挂载隔离；测试夹具直接调用C边界，不提供生产自动批准入口。"""

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

FIXTURE = str(Path(sys.argv.pop(1)).resolve())
SOCKET = f"/run/user/{os.getuid()}/ragent-sandbox-docker.sock"


@unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用rootless容器验证")
class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='ragent-目录,quote"-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / ".env").write_text("SECRET-SENTINEL")

    def run_command(self, command):
        arguments = [FIXTURE, str(self.root), command, SOCKET]
        environment = os.environ.copy()
        environment["TEST_TOKEN"] = "HOST-ONLY-SENTINEL"
        process = subprocess.run(
            arguments, capture_output=True, text=True, timeout=75, env=environment
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertFalse(result["cleanup_failed"], result)
        return result

    def test_host_environment_is_not_injected(self):
        result = self.run_command(
            "python3 -c \"import os; print(os.environ.get('TEST_TOKEN')); "
            "print(os.environ.get('RAGENT_API_KEY'))\""
        )
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["output"], "None\nNone\n")

    def test_network_is_available_without_grants(self):
        result = self.run_command(
            'python3 -c "import urllib.request; '
            "r=urllib.request.urlopen('https://example.com',timeout=15); "
            "assert r.status==200; assert b'Example Domain' in r.read(65536); "
            "print('NETWORK_OK')\""
        )
        self.assertEqual(result["status"], 0, result)
        self.assertIn("NETWORK_OK", result["output"])

    def test_real_writeback_and_ownership(self):
        result = self.run_command("mkdir notes; printf hello > notes/a; cat notes/a")
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["output"], "hello")
        self.assertEqual((self.root / "notes/a").read_text(), "hello")
        self.assertEqual((self.root / "notes/a").stat().st_uid, os.getuid())

    def test_secret_and_hardlink_are_inaccessible(self):
        (self.root / "alias").hardlink_to(self.root / ".env")
        for name in (".env", "alias"):
            result = self.run_command(f"python3 -c \"print(open('{name}').read())\"")
            self.assertTrue(result["invoked"], result)
            self.assertNotEqual(result["status"], 0)
            self.assertNotIn("SECRET-SENTINEL", result["output"])

    def test_host_socket_is_masked(self):
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.root / "service.sock"))
            listener.listen()
            result = self.run_command(
                'python3 -c "import socket; s=socket.socket(socket.AF_UNIX);'
                "s.connect('service.sock')\""
            )
            self.assertTrue(result["invoked"], result)
            self.assertNotEqual(result["status"], 0)

    def test_outside_host_data_is_not_available(self):
        with tempfile.NamedTemporaryFile(mode="w") as outside:
            outside.write("OUTSIDE-SENTINEL")
            outside.flush()
            (self.root / "escape").symlink_to(outside.name)
            result = self.run_command("python3 -c \"print(open('escape').read())\"")
            self.assertNotEqual(result["status"], 0)
            self.assertNotIn("OUTSIDE-SENTINEL", result["output"])
        result = self.run_command("touch /etc/ragent-forbidden")
        self.assertNotEqual(result["status"], 0)
        self.assertIn("Read-only file system", result["output"])

    def test_cancel_reaps_container_before_late_write(self):
        process = subprocess.Popen(
            [FIXTURE, str(self.root), "touch started; sleep 30; touch MUST-NOT", SOCKET],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 45
            while not (self.root / "started").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((self.root / "started").exists())
            process.send_signal(signal.SIGTERM)
            output, error = process.communicate(timeout=25)
            self.assertEqual(process.returncode, 0, error)
            result = json.loads(output)
            self.assertTrue(result["invoked"])
            self.assertNotEqual(result["status"], 0)
            self.assertFalse(result["cleanup_failed"])
            self.assertFalse((self.root / "MUST-NOT").exists())
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()


if __name__ == "__main__":
    unittest.main()

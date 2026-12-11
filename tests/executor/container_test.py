"""真实rootless挂载隔离；测试夹具直接调用C边界，不提供生产自动批准入口。"""

import json
import os
import pwd
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

FIXTURE = str(Path(sys.argv.pop(1)).resolve())


@unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用rootless容器验证")
class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='ragent-目录,quote"-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / ".env").write_text("SECRET-SENTINEL")

    def run_command(self, command, proxies=None, network=False):
        arguments = [FIXTURE, str(self.root), command]
        if network:
            arguments.append("--network")
        environment = os.environ.copy()
        environment["TEST_TOKEN"] = "HOST-ONLY-SENTINEL"
        environment.pop("RAGENT_COMMAND_HTTP_PROXY", None)
        environment.pop("RAGENT_COMMAND_HTTPS_PROXY", None)
        if proxies is not None:
            environment.update(proxies)
        process = subprocess.run(
            arguments, capture_output=True, text=True, timeout=75, env=environment
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertFalse(result["cleanup_failed"], result)
        return result

    def test_preparation_refreshes_before_command_execution(self):
        result = self.run_command("touch prepared")
        self.assertEqual(result["status"], 0, result)
        self.assertTrue(result["invoked"])
        self.assertGreater(result["updates"], 0)

    def test_nonzero_exit_retains_completion_and_partial_write(self):
        result = self.run_command("printf saved > partial; missing-ragent-check partial")
        self.assertNotEqual(result["status"], 0)
        self.assertEqual(result["exit_code"], 127)
        self.assertTrue(result["completed"])
        self.assertEqual((self.root / "partial").read_text(), "saved")

    def test_file_tool_is_available(self):
        result = self.run_command("file --version")
        self.assertEqual(result["status"], 0, result)
        self.assertIn("file-", result["output"])

    def test_host_environment_is_not_injected(self):
        result = self.run_command(
            "python3 -c \"import os; print(os.environ.get('TEST_TOKEN')); "
            "print(os.environ.get('RAGENT_API_KEY'))\""
        )
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["output"], "None\nNone\n")

    def test_only_explicit_command_proxies_are_injected(self):
        command = (
            'python3 -c "import os, json; print(json.dumps({k: os.environ.get(k) '
            "for k in ('HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy')}))\""
        )
        result = self.run_command(command)
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(list(json.loads(result["output"]).values()), [None] * 4)
        result = self.run_command(
            command,
            {
                "RAGENT_COMMAND_HTTP_PROXY": "http://proxy.test:7890",
                "RAGENT_COMMAND_HTTPS_PROXY": "http://proxy.test:7891",
            },
            network=True,
        )
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(
            json.loads(result["output"]),
            {
                "HTTP_PROXY": "http://proxy.test:7890",
                "http_proxy": "http://proxy.test:7890",
                "HTTPS_PROXY": "http://proxy.test:7891",
                "https_proxy": "http://proxy.test:7891",
            },
        )

    def test_network_is_offline_by_default(self):
        result = self.run_command('python3 -c "import socket; print(socket.if_nameindex())"')
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["output"].strip(), "[(1, 'lo')]")

    def test_network_is_available_with_grant(self):
        result = self.run_command(
            'python3 -c "import urllib.request; '
            "r=urllib.request.urlopen('https://example.com',timeout=15); "
            "assert r.status==200; assert b'Example Domain' in r.read(65536); "
            "print('NETWORK_OK')\"",
            network=True,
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
        self.assertFalse(result["invoked"])
        self.assertIn("超出授权工作区", result["output"])

    def test_explicit_paths_outside_workspace_are_rejected_before_execution(self):
        with tempfile.NamedTemporaryFile(mode="w") as outside:
            outside.write("OUTSIDE-SENTINEL")
            outside.flush()
            (self.root / "escape").symlink_to(Path(outside.name).parent)
            for command in (
                "ls -la /etc 2>&1 | head -60",
                f"rm -- {outside.name}",
                f"ls escape/{Path(outside.name).name}",
                "printf '%s' test > ../ragent-forbidden",
            ):
                with self.subTest(command=command):
                    result = self.run_command(command)
                    self.assertFalse(result["invoked"])
                    self.assertIn("超出授权工作区", result["output"])
            self.assertEqual(Path(outside.name).read_text(), "OUTSIDE-SENTINEL")

    def test_container_keeps_original_workspace_path_and_user(self):
        output = self.root / "local"
        command = f"touch -- {shlex.quote(str(output))} && pwd && whoami && id -u && id -g"
        result = self.run_command(command)
        self.assertEqual(result["status"], 0, result)
        expected = [
            str(self.root),
            pwd.getpwuid(os.getuid()).pw_name,
            str(os.getuid()),
            str(os.getgid()),
        ]
        self.assertEqual(result["output"].splitlines(), expected)
        self.assertEqual(output.stat().st_uid, os.getuid())
        self.assertEqual(output.stat().st_gid, os.getgid())

    def test_cancel_reaps_container_before_late_write(self):
        process = subprocess.Popen(
            [FIXTURE, str(self.root), "touch started; sleep 30; touch MUST-NOT"],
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
            self.assertFalse(result["completed"])
            self.assertGreater(result["cancelled_updates"], 0)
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

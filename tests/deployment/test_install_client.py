"""客户端包装脚本只读取部署目录的命令代理配置，保留调用者工作目录。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest


class ClientInstallTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.project = self.root / "project with spaces"
        (self.project / "scripts").mkdir(parents=True)
        source = Path(__file__).resolve().parents[2] / "scripts/install-client.sh"
        shutil.copyfile(source, self.project / "scripts/install-client.sh")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.prefix = self.root / "installed files"
        self.work = self.root / "workspace"
        self.work.mkdir()
        (self.project / ".env").write_text(
            "RAGENT_API_KEY=must-not-inherit\n"
            "export RAGENT_EMBEDDING_API_KEY=must-not-inherit\n"
            "RAGENT_COMMAND_HTTP_PROXY=http://proxy.test:7890\n"
            "RAGENT_COMMAND_HTTPS_PROXY=http://proxy.test:7891\n"
        )
        self.environment = os.environ.copy()
        for key in (
            "RAGENT_API_KEY",
            "RAGENT_EMBEDDING_API_KEY",
            "RAGENT_COMMAND_HTTP_PROXY",
            "RAGENT_COMMAND_HTTPS_PROXY",
        ):
            self.environment.pop(key, None)
        self.environment["PATH"] = str(self.bin) + os.pathsep + self.environment["PATH"]
        self.environment["HOME"] = str(self.root)
        self.environment["RAGENT_INSTALL_PREFIX"] = str(self.prefix)
        self.executable("systemctl", "#!/bin/sh\nexit 0\n")
        self.executable(
            "client-fixture",
            """\
            #!/usr/bin/env python3
            import json
            import os
            import sys

            print(json.dumps({
                "environment": dict(os.environ),
                "cwd": os.getcwd(),
                "arguments": sys.argv[1:],
            }))
            """,
        )
        self.executable(
            "cmake",
            """\
            #!/usr/bin/env python3
            from pathlib import Path
            import shutil
            import sys

            prefix = Path(sys.argv[sys.argv.index("--prefix") + 1])
            licenses = prefix / "share/licenses/ragent"
            licenses.mkdir(parents=True)
            (licenses / "tree-sitter.txt").write_text("MIT")
            target = prefix / "libexec/ragent"
            target.mkdir(parents=True)
            source = Path(__file__).with_name("client-fixture")
            for name in ("agent", "ragent-observe", "ragent-policy", "ragent-reaper"):
                shutil.copyfile(source, target / name)
                (target / name).chmod(0o755)
            """,
        )
        subprocess.run(
            ["bash", str(self.project / "scripts/install-client.sh")],
            env=self.environment,
            check=True,
            capture_output=True,
            text=True,
        )

    def executable(self, name, content):
        path = self.bin / name
        path.write_text(textwrap.dedent(content))
        path.chmod(0o755)

    def run_client(self):
        result = subprocess.run(
            [str(self.prefix / "bin/ragent"), "--query", "hello world"],
            cwd=self.work,
            env=self.environment,
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(result.stdout)

    def test_installs_dependency_licenses(self):
        license_file = self.prefix / "share/licenses/ragent/tree-sitter.txt"
        self.assertEqual(license_file.read_text(), "MIT")

    def test_bash_startup_finds_client_without_duplicate_path_entries(self):
        files = [self.root / ".profile", self.root / ".bashrc"]
        before = [path.read_text() for path in files]
        subprocess.run(
            ["bash", str(self.project / "scripts/install-client.sh")],
            env=self.environment,
            check=True,
            capture_output=True,
        )
        self.assertEqual([path.read_text() for path in files], before)
        result = subprocess.run(
            [
                "bash",
                "-c",
                '. "$1"; . "$2"; command -v ragent; printf "%s\\n" "$PATH"',
                "-",
                *files,
            ],
            env=self.environment,
            check=True,
            capture_output=True,
            text=True,
        )
        command, path = result.stdout.splitlines()
        self.assertEqual(command, str(self.prefix / "bin/ragent"))
        self.assertEqual(path.split(os.pathsep).count(str(self.prefix / "bin")), 1)

    def test_loads_only_proxy_and_preserves_workspace(self):
        result = self.run_client()
        environment = result["environment"]
        self.assertEqual(environment["RAGENT_COMMAND_HTTP_PROXY"], "http://proxy.test:7890")
        self.assertEqual(environment["RAGENT_COMMAND_HTTPS_PROXY"], "http://proxy.test:7891")
        self.assertNotIn("RAGENT_API_KEY", environment)
        self.assertNotIn("RAGENT_EMBEDDING_API_KEY", environment)
        self.assertEqual(result["cwd"], str(self.work))
        self.assertEqual(result["arguments"], ["--query", "hello world"])

    def test_explicit_environment_and_configuration_changes(self):
        self.environment["RAGENT_COMMAND_HTTP_PROXY"] = ""
        (self.project / ".env").write_text(
            "RAGENT_COMMAND_HTTP_PROXY=http://updated.test:80\n"
            "RAGENT_COMMAND_HTTPS_PROXY=http://updated.test:443\n"
        )
        environment = self.run_client()["environment"]
        self.assertEqual(environment["RAGENT_COMMAND_HTTP_PROXY"], "")
        self.assertEqual(environment["RAGENT_COMMAND_HTTPS_PROXY"], "http://updated.test:443")

    def test_missing_configuration_keeps_environment(self):
        (self.project / ".env").unlink()
        self.environment["RAGENT_COMMAND_HTTPS_PROXY"] = "http://explicit.test:7890"
        environment = self.run_client()["environment"]
        self.assertEqual(environment["RAGENT_COMMAND_HTTPS_PROXY"], "http://explicit.test:7890")
        self.assertNotIn("RAGENT_COMMAND_HTTP_PROXY", environment)

    def test_configuration_failure_does_not_start_client(self):
        (self.project / ".env").write_text("return 1\n")
        result = subprocess.run(
            [str(self.prefix / "bin/ragent")],
            cwd=self.work,
            env=self.environment,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

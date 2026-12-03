"""Проверка цепочки локальных агентов без модели и внешнего сервиса."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/sdp_agents.py"


class MockOllama(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, request))
        report = {
            "summary": "Журнал CTest обработан.",
            "findings": [{"text": "Итог из CTest.", "ref": self.server.ref}],
            "next_steps": [],
            "unverified": ["Режим Qt не запускался."],
        }
        if self.server.repeat_finding:
            report["findings"].append(report["findings"][0])
        response = json.dumps({"done": True, "message": {"content": json.dumps(report)}}).encode()
        self.send_response(self.server.code)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


class LocalAgentsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.logs = self.work / "logs"
        self.logs.mkdir()
        (self.logs / "тесты.txt").write_text(
            "Start 1: sample_test\n100% tests passed, 0 tests failed out of 1\n", encoding="utf-8"
        )
        self.task = self.work / "task.md"
        self.task.write_text("Проверить сборку СДП.\n", encoding="utf-8")
        self.output = self.work / "reports"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockOllama)
        self.server.requests = []
        self.server.ref = "E2"
        self.server.code = 200
        self.server.repeat_finding = False
        server_thread = Thread(target=self.server.serve_forever)
        server_thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(server_thread.join)
        self.addCleanup(self.server.shutdown)

    def invoke(self, model="test-model", check_args=None, env=None):
        check_args = check_args or ["--evidence-dir", str(self.logs)]
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--task", str(self.task), *check_args,
             "--source", "include/dp/engine.hpp:91-99", "--model", model, "--out", str(self.output),
             "--port", str(self.server.server_port)],
            cwd=self.work, env=env, text=True, capture_output=True, timeout=15,
        )

    def test_tester_passes_validated_report_to_coordinator(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path for path, _ in self.server.requests], ["/api/chat", "/api/chat"])
        tester, coordinator = [request for _, request in self.server.requests]
        for request in (tester, coordinator):
            self.assertFalse(request["stream"])
            self.assertEqual(request["format"]["type"], "object")
            self.assertEqual(request["model"], "test-model")
        initial = json.loads(tester["messages"][1]["content"])
        self.assertEqual(initial["facts"]["ctest"], {"failed": 0, "total": 1, "line": 2})
        self.assertTrue(any(line == 91 for _, line, _ in initial["sources"]["include/dp/engine.hpp"]))
        self.assertNotIn("tester_report", initial)
        final = json.loads(coordinator["messages"][1]["content"])
        folder = next(self.output.iterdir())
        report = json.loads((folder / "тестировщик.json").read_text(encoding="utf-8"))
        self.assertEqual(report["findings"][0]["source"], "test-out/тесты.txt")
        self.assertEqual(report["findings"][0]["line"], 2)
        self.assertEqual(final["tester_report"], report)
        markdown = (folder / "координатор.md").read_text(encoding="utf-8")
        self.assertIn("прошли 1 из 1", markdown)
        self.assertIn("> 100% tests passed, 0 tests failed out of 1", markdown)

    def test_rejects_nonexistent_evidence_and_keeps_facts(self):
        self.server.ref = "E99"
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertIn("отсутствующую строку", result.stderr)
        self.assertEqual(len(self.server.requests), 1)
        folder = next(self.output.iterdir())
        self.assertEqual({path.name for path in folder.iterdir()}, {"доказательства.json"})

    def test_http_failure_preserves_facts(self):
        self.server.code = 503
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertIn("HTTP 503", result.stderr)
        self.assertEqual(len(self.server.requests), 1)
        self.assertTrue((next(self.output.iterdir()) / "доказательства.json").is_file())

    def test_rejects_template_repetition(self):
        self.server.repeat_finding = True
        result = self.invoke()
        self.assertEqual(result.returncode, 2)
        self.assertIn("повторяет один и тот же вывод", result.stderr)
        self.assertEqual(len(self.server.requests), 1)

    def test_cloud_model_is_rejected(self):
        result = self.invoke("foreign-model:cloud")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.server.requests, [])

    def test_isolated_failed_check_preserves_reports_and_exit_code(self):
        test_bin = self.work / "bin"
        test_bin.mkdir()
        shell = test_bin / "bash"
        shell.write_text(
            "#!/bin/sh\n"
            "test \"$1\" = tools/ci_build.sh && test \"$2\" = --no-editor || exit 3\n"
            "test -f README.md && test -f .git || exit 3\n"
            "mkdir -p test-out\n"
            "printf '%s\\n' 'Start 1: sample_test' '0% tests passed, 1 tests failed out of 1'"
            " > test-out/тесты.txt\n"
            "exit 1\n",
            encoding="utf-8",
        )
        shell.chmod(0o755)
        env = os.environ | {"PATH": str(test_bin) + os.pathsep + os.environ["PATH"]}
        git_worktrees = ["git", "-C", str(ROOT), "worktree", "list", "--porcelain"]
        before = subprocess.check_output(git_worktrees)
        result = self.invoke(check_args=["--run-checks", "core"], env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(subprocess.check_output(git_worktrees), before)
        folder = next(self.output.iterdir())
        data = json.loads((folder / "доказательства.json").read_text(encoding="utf-8"))
        self.assertEqual(data["facts"]["check_exit_code"], 1)
        self.assertEqual(data["facts"]["ctest"]["failed"], 1)
        self.assertTrue((folder / "координатор.md").is_file())


if __name__ == "__main__":
    unittest.main()

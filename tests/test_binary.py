"""The plugin end to end, the way Claude Code runs it: the launcher execs the real attacca-sidecar
binary, against a stub sidecar on loopback (no network). The logic itself is unit-tested in Rust
(`cargo test` in sidecar/); this checks the wiring between the pieces.

Build first:  (cd sidecar && cargo build --release)
Run with:     python3 -m unittest discover -s tests -v
"""

import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "hooks" / "launch.py"
BINARY = ROOT / "sidecar" / "target" / "release" / ("attacca-sidecar" + (".exe" if os.name == "nt" else ""))
BASE_URL = "http://127.0.0.1:9/api"
ZYRIS_URL = "ws://127.0.0.1:9/api/zyris/v1/ws"


class _Stub(socketserver.StreamRequestHandler):
    def handle(self):
        request = json.loads(self.rfile.readline() or b"{}")
        method, params = request.get("method"), request.get("params") or {}
        self.server.calls.append((method, params))
        answers = {
            "status": {"state": "ready"},
            "memory_recall": {"rendered": "Profile: Allen.", "nodes": [{"name": "Allen"}]},
            "list_projects": [{"id": "p-plugin", "name": "Attacca Claude Plugin"}],
            "docs_list": [{"name": "2026-12-02.md", "path": "docs/journal/2026-12-02.md", "is_dir": False}],
            "docs_read": {"content": "## 10:00 — Newest\n\n- newest entry"},
            "docs_append": {"commit": "c1", "path": params.get("path")},
        }
        if request.get("token") != "stub":
            answer = {"error": {"code": "unauthorized", "message": "bad token"}}
        elif method in answers:
            answer = {"result": answers[method]}
        else:
            answer = {"error": {"code": "method_not_found", "message": str(method)}}
        self.wfile.write(json.dumps(answer).encode() + b"\n")


@unittest.skipUnless(BINARY.is_file(), "build the sidecar first: cargo build --release in sidecar/")
class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.repo = Path(self.tmp.name) / "attacca-claude-plugin"
        (self.repo / ".git").mkdir(parents=True)
        self.stub = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Stub)
        self.stub.daemon_threads = True
        self.stub.calls = []
        threading.Thread(target=self.stub.serve_forever, daemon=True).start()
        self.addCleanup(self.stub.server_close)
        self.addCleanup(self.stub.shutdown)
        self.data.mkdir()
        info = {"port": self.stub.server_address[1], "token": "stub", "pid": 0, "server": ZYRIS_URL}
        (self.data / "sidecar.json").write_text(json.dumps(info))

    def env(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ATTACCA_", "CLAUDE_"))}
        env.update(CLAUDE_PLUGIN_DATA=str(self.data), CLAUDE_PLUGIN_OPTION_ATTACCA_URL=BASE_URL)
        return env

    def run_launcher(self, args, stdin):
        return subprocess.run(
            [sys.executable, "-I", "-S", str(LAUNCHER), *args],
            input=stdin, capture_output=True, text=True, timeout=30, env=self.env(),
        )

    def hook(self, mode, event):
        done = self.run_launcher(["hook", mode], json.dumps(event))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout) if done.stdout.strip() else None

    def test_session_start_then_prompt_then_stop(self):
        out = self.hook("session-start", {"session_id": "s1", "cwd": str(self.repo)})
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Profile: Allen.", context)
        self.assertIn("newest entry", context)
        self.assertIn(("memory_recall", {"query": self.stub.calls[1][1]["query"], "session_id": "cc:s1", "budget_tokens": 1200}), self.stub.calls)

        prompt = {"session_id": "s1", "prompt": "why did we split the plugin out of the main repository?"}
        self.assertIsNone(self.hook("prompt-submit", prompt), "Allen was already shown at session start")

        transcript = Path(self.tmp.name) / "t.jsonl"
        transcript.write_text("\n".join(json.dumps(line) for line in [
            {"type": "user", "message": {"content": "fix it"}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit"}]}},
        ]))
        stop = self.hook("stop", {"session_id": "s1", "transcript_path": str(transcript)})
        self.assertEqual(stop["decision"], "block")

    def test_an_opted_out_repository_sends_nothing(self):
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude" / "attacca.toml").write_text("observe = false\n")
        self.assertIsNone(self.hook("session-start", {"session_id": "s2", "cwd": str(self.repo)}))
        self.assertEqual(self.stub.calls, [])

    def test_the_mcp_server_appends_to_this_projects_journal(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "journal_append", "arguments": {"entry": "## 10:00 — x\n\n- y"}}},
        ]
        env = self.env()
        env["CLAUDE_PROJECT_DIR"] = str(self.repo)
        done = subprocess.run(
            [sys.executable, "-I", "-S", str(LAUNCHER), "mcp"],
            input="".join(json.dumps(m) + "\n" for m in messages),
            capture_output=True, text=True, timeout=30, env=env,
        )
        answers = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([a["id"] for a in answers], [1, 2])
        self.assertNotIn("isError", answers[1]["result"])
        method, params = self.stub.calls[-1]
        self.assertEqual((method, params["project_id"]), ("docs_append", "p-plugin"))
        self.assertRegex(params["path"], r"^docs/journal/\d{4}-\d{2}-\d{2}\.md$")


@unittest.skipUnless(BINARY.is_file(), "build the sidecar first: cargo build --release in sidecar/")
class ServeTest(unittest.TestCase):
    """The real `serve`, with no Attacca to reach: started by a hook, it guards its socket."""

    def test_a_hook_starts_serve_which_guards_its_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if not k.startswith(("ATTACCA_", "CLAUDE_"))}
            env.update(CLAUDE_PLUGIN_DATA=tmp, CLAUDE_PLUGIN_OPTION_ATTACCA_URL=BASE_URL)
            event = json.dumps({"session_id": "s1", "prompt": "a prompt long enough to be recalled for"})
            done = subprocess.run([str(BINARY), "hook", "prompt-submit"], input=event, capture_output=True,
                                  text=True, timeout=30, env=env)
            self.assertEqual((done.returncode, done.stdout), (0, ""), "no login yet: the hook stays quiet")
            info = json.loads((Path(tmp) / "sidecar.json").read_text())
            try:
                self.assertEqual(info["server"], ZYRIS_URL)
                if os.name != "nt":
                    self.assertEqual(os.stat(Path(tmp) / "sidecar.json").st_mode & 0o777, 0o600)

                def ask(token, method):
                    with socket.create_connection(("127.0.0.1", info["port"]), timeout=10) as sock:
                        sock.sendall((json.dumps({"token": token, "method": method, "params": {}}) + "\n").encode())
                        return json.loads(sock.makefile().readline())

                self.assertEqual(ask("wrong", "status")["error"]["code"], "unauthorized")
                self.assertEqual(ask(info["token"], "delete_project")["error"]["code"], "method_not_found")
                self.assertEqual(ask(info["token"], "memory_status")["error"]["code"], "login_required")
                self.assertEqual(ask(info["token"], "status")["result"]["state"], "login_required")
            finally:
                os.kill(int(info["pid"]), signal.SIGTERM if os.name != "nt" else signal.SIGINT)
                time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()

"""The journal, the login prompt and the MCP server, against in-process stubs. No network.

Run with:  python3 -m unittest discover -s tests -v
"""

import datetime
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))
os.environ.pop("CLAUDE_PROJECT_DIR", None)

import attacca_mcp  # noqa: E402
import attacca_memory as am  # noqa: E402

PROJECTS = [
    {"id": "p-default", "name": "Default", "is_default": True},
    {"id": "p-plugin", "name": "Attacca Claude Plugin"},
]
DAY = "## 09:00 — Earlier\n\n- older entry\n\n## 10:00 — Newest\n\n- newest entry"


class StubApi:
    """`attacca_api` as the sidecar relays it: projects, one journal day, and appends."""

    def __init__(self, status=None):
        self.calls = []
        self.status = status or {"state": "ready"}

    def recall(self, session_id, message, budget_tokens, timeout=10.0):
        return {"rendered": "", "nodes": []}

    def call(self, method, params=None, timeout=10.0):
        self.calls.append((method, params))
        if method in ("status", "login"):
            return self.status
        if method == "list_projects":
            return PROJECTS
        if method == "docs_list":
            return [
                {"name": "2026-12-01.md", "path": "docs/journal/2026-12-01.md", "is_dir": False, "size": 9},
                {"name": "2026-12-02.md", "path": "docs/journal/2026-12-02.md", "is_dir": False, "size": 9},
                {"name": "notes.md", "path": "docs/journal/notes.md", "is_dir": False, "size": 9},
            ]
        if method == "docs_read":
            return {"path": params["path"], "content": DAY}
        if method == "docs_append":
            return {"commit": "c1", "path": params["path"]}
        raise am.SidecarError("method_not_found", method)


def repo(tmp, name="attacca-claude-plugin", toml=None):
    root = Path(tmp) / name
    (root / ".git").mkdir(parents=True)
    (root / "src").mkdir()
    if toml is not None:
        (root / ".claude").mkdir()
        (root / ".claude" / "attacca.toml").write_text(toml)
    return root


class ProjectTest(unittest.TestCase):
    def test_a_project_matches_by_name_or_id(self):
        self.assertEqual(am.match_project(PROJECTS, "attacca-claude-plugin")["id"], "p-plugin")
        self.assertEqual(am.match_project(PROJECTS, "p-default")["id"], "p-default")
        self.assertIsNone(am.match_project(PROJECTS, "kospi200"))
        self.assertIsNone(am.match_project(PROJECTS, "---"))

    def test_attacca_toml_names_the_project_and_can_opt_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = repo(tmp, toml='project = "Default"\nobserve = true\n[x]\nproject = "no"\n')
            event = {"cwd": str(root / "src")}
            self.assertEqual(am.wanted_project(event), "Default")
            self.assertFalse(am.repo_opted_out(event))
            (root / ".claude" / "attacca.toml").write_text("observe = false\n")
            self.assertTrue(am.repo_opted_out(event))
            self.assertEqual(am.wanted_project(event), "attacca-claude-plugin")

    def test_the_fallback_parser_reads_top_level_keys_only(self):
        self.assertEqual(
            am._toml_top_level('project = "kospi"\nobserve = false\n[s]\nobserve = true\n'),
            {"project": "kospi", "observe": False},
        )


class JournalContextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = am.Config(state_dir=self.tmp.name)

    def test_the_newest_day_and_the_guide_are_shown_and_the_project_is_kept(self):
        api, state = StubApi(), am.SessionState()
        text = am.journal_context({"cwd": str(repo(self.tmp.name))}, self.config, api, state)
        self.assertIn("project Attacca Claude Plugin", text)
        self.assertIn("docs/journal/2026-12-02.md", text)
        self.assertIn("newest entry", text)
        self.assertIn("journal_append", text)
        self.assertEqual(state.project_id, "p-plugin")
        self.assertIn(("docs_read", {"project_id": "p-plugin", "path": "docs/journal/2026-12-02.md"}), api.calls)

    def test_a_repository_without_a_project_is_told_the_journal_is_off(self):
        state = am.SessionState(project_id="stale")
        text = am.journal_context({"cwd": str(repo(self.tmp.name, "kospi200"))}, self.config, StubApi(), state)
        self.assertIn("off for this repository", text)
        self.assertEqual(state.project_id, "")

    def test_outside_a_repository_there_is_nothing_to_say(self):
        api = StubApi()
        self.assertEqual(am.journal_context({"cwd": self.tmp.name}, self.config, api, am.SessionState()), "")
        self.assertEqual(api.calls, [])

    def test_a_long_day_is_cut_at_an_entry_heading(self):
        day = "## 08:00 — a\n\n" + "x" * 5000 + "\n\n## 09:00 — b\n\n- kept"
        self.assertEqual(am.journal_tail(day), "## 09:00 — b\n\n- kept")


class StopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = am.Config(state_dir=self.tmp.name)
        am.save_state(self.config, "cc:s1", am.SessionState(project_id="p-plugin"))

    def transcript(self, *turns):
        path = Path(self.tmp.name) / "t.jsonl"
        lines = []
        for prompt, tools in turns:
            lines.append({"type": "user", "message": {"content": prompt}})
            for name in tools:
                lines.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": name}]}})
                lines.append({"type": "user", "message": {"content": [{"type": "tool_result"}]}})
        path.write_text("\n".join(json.dumps(line) for line in lines))
        return str(path)

    def stop(self, path, **extra):
        return am.handle_stop({"session_id": "s1", "transcript_path": path, **extra}, self.config)

    def test_work_without_a_journal_entry_is_sent_back_once(self):
        path = self.transcript(("fix the bug", ["Read", "Edit"]))
        self.assertEqual(self.stop(path)["decision"], "block")
        self.assertIsNone(self.stop(path, stop_hook_active=True))

    def test_a_turn_that_wrote_the_journal_or_did_no_work_stops(self):
        wrote = self.transcript(("fix", ["Edit", "mcp__plugin_attacca_attacca__journal_append"]))
        self.assertIsNone(self.stop(wrote))
        read_only = self.transcript(("what is this", ["Read", "Grep"]))
        self.assertIsNone(self.stop(read_only))

    def test_only_the_last_prompt_counts(self):
        path = self.transcript(("fix", ["Edit"]), ("thanks, explain it", []))
        self.assertIsNone(self.stop(path))

    def test_no_project_no_reminder(self):
        am.save_state(self.config, "cc:s1", am.SessionState())
        self.assertIsNone(self.stop(self.transcript(("fix", ["Bash"]))))


class LoginTest(unittest.TestCase):
    def run_main(self, api, tmp):
        os.environ["CLAUDE_PLUGIN_DATA"] = tmp
        out = io.StringIO()
        real, sys.stdout = sys.stdout, out
        try:
            am.main(["session-start"], stdin=io.StringIO(json.dumps({"session_id": "s1"})), client=api)
        finally:
            sys.stdout = real
            os.environ.pop("CLAUDE_PLUGIN_DATA", None)
        return json.loads(out.getvalue())

    def test_a_session_without_a_credential_shows_the_code(self):
        api = StubApi({"state": "enrolling", "user_code": "ABCD-EFGH", "verification_uri": "https://attacca.cc/device"})
        with tempfile.TemporaryDirectory() as tmp:
            out = self.run_main(api, tmp)
        self.assertIn("ABCD-EFGH", out["systemMessage"])
        self.assertIn("https://attacca.cc/device", out["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("login", [method for method, _ in api.calls], "a code already issued is kept")

    def test_login_required_starts_the_device_grant(self):
        api = StubApi({"state": "login_required"})
        with tempfile.TemporaryDirectory() as tmp:
            self.run_main(api, tmp)
        self.assertEqual([method for method, _ in api.calls], ["status", "login"])


class McpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api = StubApi()
        self.server = attacca_mcp.Server(self.api, {"cwd": str(repo(self.tmp.name))})

    def rpc(self, method, params=None, msg_id=1):
        return self.server.handle({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}})

    def test_initialize_and_the_tool_list(self):
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["name"], "attacca")
        names = [tool["name"] for tool in self.rpc("tools/list")["result"]["tools"]]
        self.assertEqual(
            names,
            ["memory_recall", "memory_search", "memory_status", "memory_remember", "journal_read", "journal_append"],
        )
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_journal_append_goes_to_todays_file_of_this_project(self):
        answer = self.rpc("tools/call", {"name": "journal_append", "arguments": {"entry": "## 10:00 — x\n\n- y"}})
        self.assertNotIn("isError", answer["result"])
        method, params = self.api.calls[-1]
        self.assertEqual(method, "docs_append")
        self.assertEqual(params["project_id"], "p-plugin")
        self.assertEqual(params["path"], f"docs/journal/{datetime.date.today().isoformat()}.md")

    def test_a_tool_error_is_reported_to_the_model(self):
        answer = self.rpc("tools/call", {"name": "journal_append", "arguments": {"entry": "  "}})
        self.assertTrue(answer["result"]["isError"])
        server = attacca_mcp.Server(self.api, {"cwd": str(repo(self.tmp.name, "kospi200"))})
        answer = server.handle({"id": 2, "method": "tools/call", "params": {"name": "journal_read", "arguments": {}}})
        self.assertIn("no_project", answer["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()


SIDECAR_BIN = ROOT / "sidecar" / "target" / "release" / ("attacca-sidecar" + (".exe" if os.name == "nt" else ""))


@unittest.skipUnless(SIDECAR_BIN.is_file(), "build the sidecar first: cargo build --release in sidecar/")
class SidecarSmokeTest(unittest.TestCase):
    """The real binary, with nothing to connect to: it starts, guards its socket, and asks for a login."""

    def test_status_token_and_allowlist(self):
        from sidecar import SidecarClient, SidecarError

        with tempfile.TemporaryDirectory() as tmp:
            client = SidecarClient("http://127.0.0.1:9/api", tmp, env={"ATTACCA_SIDECAR_BIN": str(SIDECAR_BIN)})
            try:
                self.assertEqual(client.call("status", timeout=10)["state"], "login_required")
                info = json.loads((Path(tmp) / "sidecar.json").read_text())
                if os.name != "nt":
                    self.assertEqual(os.stat(Path(tmp) / "sidecar.json").st_mode & 0o777, 0o600)
                with self.assertRaises(SidecarError) as refused:
                    client._send(dict(info, token="wrong"), "status", {}, 5)
                self.assertEqual(refused.exception.code, "unauthorized")
                with self.assertRaises(SidecarError) as unknown:
                    client.call("delete_project", {"project_id": "x"})
                self.assertEqual(unknown.exception.code, "method_not_found")
                with self.assertRaises(SidecarError) as no_login:
                    client.call("memory_status")
                self.assertEqual(no_login.exception.code, "login_required")
            finally:
                import signal

                info = json.loads((Path(tmp) / "sidecar.json").read_text())
                os.kill(int(info["pid"]), signal.SIGTERM if os.name != "nt" else signal.SIGINT)

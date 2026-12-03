#!/usr/bin/env python3
"""The plugin's MCP server (stdio): Attacca memory and the project journal, through the sidecar.

Newline-delimited JSON-RPC 2.0 on stdin/stdout, the MCP stdio transport. Standard library only.
Every tool is one `attacca_api` call over attacca-sidecar's Zyris connection; the two journal tools
resolve this repository's Attacca project the same way the hooks do (`.claude/attacca.toml`, else
the git repository's name).
"""

from __future__ import annotations

import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import attacca_memory as am  # noqa: E402
from sidecar import PLUGIN_VERSION, SidecarError  # noqa: E402

CALL_TIMEOUT = 60.0


def _schema(properties: dict, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}


TOOLS = [
    {
        "name": "memory_recall",
        "description": "Recall what Attacca memory holds for a question or topic: the rendered block "
        "plus the nodes and claims it came from. Pass the session's `cc:<session_id>` to make "
        "recall diff-only within this conversation.",
        "inputSchema": _schema(
            {
                "query": {"type": "string"},
                "session_id": {"type": "string"},
                "budget_tokens": {"type": "integer"},
            },
            ["query"],
        ),
    },
    {
        "name": "memory_search",
        "description": "Answer a question from Attacca memory. The expensive read: use it when the "
        "recalled block does not cover what the user decided or asked before.",
        "inputSchema": _schema({"query": {"type": "string"}}, ["query"]),
    },
    {
        "name": "memory_status",
        "description": "How much memory this Attacca account holds: graph size, live claims, last "
        "consolidation. Use it before telling the user memory is empty.",
        "inputSchema": _schema({}),
    },
    {
        "name": "memory_remember",
        "description": "Save a sentence the user asked you to remember ('remember this', '기억해', "
        "'잊지 마'), in their own words. `kind`: note (default), decision, open_question, rationale.",
        "inputSchema": _schema(
            {
                "statement": {"type": "string"},
                "kind": {"type": "string"},
                "project_id": {"type": "string"},
            },
            ["statement"],
        ),
    },
    {
        "name": "journal_read",
        "description": "Read this project's Attacca journal for a day (YYYY-MM-DD), the newest day "
        "when omitted. Read it before searching the filesystem for where the project lives.",
        "inputSchema": _schema({"date": {"type": "string"}}),
    },
    {
        "name": "journal_append",
        "description": "Append one entry to today's journal of this project in Attacca "
        "(docs/journal/YYYY-MM-DD.md). Call it when you finish a meaningful piece of work. The "
        "entry starts with `## HH:MM — <short title>`; follow the journal guide from session start.",
        "inputSchema": _schema({"entry": {"type": "string"}}, ["entry"]),
    },
]


class Server:
    def __init__(self, client, event):
        self.client = client
        self.event = event
        self.project = None

    def project_id(self) -> str:
        if self.project is None:
            self.project = am.resolve_project(self.event, self.client, CALL_TIMEOUT) or {}
        if not self.project:
            raise SidecarError(
                "no_project",
                "no Attacca project matches this repository; name one in .claude/attacca.toml "
                '(project = "<name or id>") or create a project named after the repository',
            )
        return str(self.project["id"])

    def call_tool(self, name: str, args: dict):
        if name in ("memory_recall", "memory_search", "memory_status", "memory_remember"):
            return self.client.call(name, args, timeout=CALL_TIMEOUT)
        if name == "journal_read":
            project_id = self.project_id()
            date = str(args.get("date") or "").strip()
            if not date:
                latest = am.latest_journal(self.client, project_id, CALL_TIMEOUT)
                return {"path": latest[0], "content": latest[1]} if latest else {"content": ""}
            path = am.journal_path(datetime.date.fromisoformat(date))
            return self.client.call("docs_read", {"project_id": project_id, "path": path}, timeout=CALL_TIMEOUT)
        if name == "journal_append":
            entry = str(args.get("entry") or "").strip()
            if not entry:
                raise SidecarError("invalid_params", "entry is empty")
            return self.client.call(
                "docs_append",
                {
                    "project_id": self.project_id(),
                    "path": am.journal_path(datetime.date.today()),
                    "entry": entry,
                    "message": "Journal entry from Claude Code",
                },
                timeout=CALL_TIMEOUT,
            )
        raise SidecarError("method_not_found", f"no tool {name}")

    def handle(self, message: dict):
        method, msg_id = message.get("method"), message.get("id")
        if method == "initialize":
            requested = (message.get("params") or {}).get("protocolVersion") or "2025-06-18"
            result = {
                "protocolVersion": requested,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "attacca", "version": PLUGIN_VERSION},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            params = message.get("params") or {}
            try:
                value = self.call_tool(str(params.get("name")), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
            except Exception as exc:  # noqa: BLE001 - a tool error is the model's to read
                text = exc.message if isinstance(exc, SidecarError) else str(exc)
                code = exc.code if isinstance(exc, SidecarError) else type(exc).__name__
                result = {"content": [{"type": "text", "text": f"{code}: {text}"}], "isError": True}
        elif method == "ping":
            result = {}
        elif msg_id is None:
            return None  # a notification (`notifications/initialized`, …) needs no answer
        else:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"no method {method}"}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def main() -> int:
    config = am.Config.from_env()
    event = {"cwd": os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()}
    server = Server(am.make_client(config), event)
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        answer = server.handle(message)
        if answer is not None:
            sys.stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())

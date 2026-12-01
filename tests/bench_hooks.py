"""Measure the hooks' wall time the way Claude Code runs them.

Each sample is a fresh interpreter with the hook event on stdin and the rendered
block on stdout, which is what the hooks actually are; nothing here imports the
hook module in-process, because the cost being measured is largely the cost of
starting an interpreter at all.

The server side is a loopback stub of ``POST /v1/memory/recall`` that answers in
a millisecond or so with a block the size the real server returns. That keeps
the network and the engine out of the number: what is left is the plugin's own
contribution (process start, imports, the request, the render, the token cap,
the state write). The engine's own latency is measured separately, against a
real deployment.

Run it with::

    python3 tests/bench_hooks.py                 # 30 runs per hook, fails over 2 s
    python3 tests/bench_hooks.py --runs 10 --no-fail   # a host you know is slow

The SessionStart budget is the one CI enforces: p95 <= 2000 ms. The prompt hook
prints its numbers but is not gated on a wall clock, because its 4 s deadline is
a hard stop rather than a target.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hooks" / "attacca_memory.py"

# The character budgets the hook enforces on the text it injects. The stub block
# is deliberately larger than either, so every sample walks the trimming path.
START_BUDGET_TOKENS = 1200
PROMPT_BUDGET_TOKENS = 800
CHARS_PER_TOKEN = 2.5

SESSION_START_BUDGET_MS = 2000.0


def _stub_block(lines: int = 60) -> str:
    """A rendered block shaped like the server's, big enough to be trimmed."""
    out = ["Attacca memory — what this account already holds"]
    for i in range(lines):
        out.append(
            f"- attacca-node-{i:02d} [fact]: the plugin keeps its own repository, "
            f"decision {i:02d}, settled while working on P1-5 and still in force"
        )
        out.append(
            f"  attacca-node-{i:02d} --decided_by--> walrus lab, entry {i:02d}"
        )
    return "\n".join(out)


class _StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    block = ""

    def do_POST(self):  # noqa: N802 - the base class names it this way
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            body = {}
        payload = json.dumps(
            {
                "rendered": self.block,
                "nodes": [
                    {"name": f"attacca-node-{i:02d}", "type": "fact"}
                    for i in range(60)
                ],
                "claims": [],
                "diagnostics": {
                    "why": "",
                    "budget_tokens": body.get("budget_tokens"),
                    "elapsed_ms": 1,
                },
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep CI output to the numbers
        return


def _serve(block: str):
    _StubHandler.block = block
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, server.server_address[1]


def _event(mode: str, session_id: str, cwd: str, prompt: str = "") -> dict:
    if mode == "session-start":
        return {
            "session_id": session_id,
            "hook_event_name": "SessionStart",
            "source": "startup",
            "cwd": cwd,
        }
    return {
        "session_id": session_id,
        "hook_event_name": "UserPromptSubmit",
        "prompt": prompt,
        "cwd": cwd,
    }


def _run_once(mode: str, port: int, workdir: str, index: int) -> tuple[float, str]:
    """One sample: a fresh interpreter, the event on stdin, the block on stdout."""
    session_id = f"cc:bench-{mode}-{index}"
    prompt = (
        f"Why does the plugin keep its own repository, sample {index}, and what "
        f"did we settle about the token budget?"
    )
    event = _event(mode, session_id, workdir, prompt)
    env = dict(os.environ)
    env.update(
        {
            "CLAUDE_PLUGIN_OPTION_ATTACCA_URL": f"http://127.0.0.1:{port}",
            "CLAUDE_PLUGIN_OPTION_ATTACCA_TOKEN": "atk_bench",
            "CLAUDE_PLUGIN_OPTION_RECALL_ON_PROMPT": "true",
            "CLAUDE_PLUGIN_OPTION_OBSERVE_ENABLED": "false",
            "CLAUDE_PLUGIN_DATA": tempfile.mkdtemp(prefix="attacca-bench-data-"),
        }
    )
    started = time.perf_counter()
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), mode],
        input=json.dumps(event).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=workdir,
        env=env,
        timeout=120,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if completed.returncode != 0:
        raise SystemExit(
            f"{mode} exited {completed.returncode}: "
            f"{completed.stderr.decode('utf-8', 'replace')}"
        )
    return elapsed_ms, completed.stdout.decode("utf-8", "replace")


def _percentile(values: list, fraction: float) -> float:
    """Nearest-rank percentile: no interpolation, so the number is a real sample."""
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = max(0, min(len(ordered) - 1, int(round(fraction * len(ordered) + 0.5)) - 1))
    return ordered[index]


def _measure(mode: str, port: int, runs: int, workdir: str) -> dict:
    samples = []
    for index in range(runs):
        elapsed, stdout = _run_once(mode, port, workdir, index)
        samples.append(elapsed)
        if not stdout.strip():
            raise SystemExit(
                f"{mode} run {index} printed nothing; the hook failed open "
                "instead of injecting the stub block"
            )
    budget_tokens = START_BUDGET_TOKENS if mode == "session-start" else PROMPT_BUDGET_TOKENS
    limit = int(budget_tokens * CHARS_PER_TOKEN)
    payload = json.loads(stdout)
    block = payload["hookSpecificOutput"]["additionalContext"]
    if len(block) > limit:
        raise SystemExit(
            f"{mode} injected {len(block)} characters, over its {limit}-character "
            f"budget ({budget_tokens} tokens)"
        )
    return {
        "mode": mode,
        "n": len(samples),
        "p50": statistics.median(samples),
        "p95": _percentile(samples, 0.95),
        "max": max(samples),
        "min": min(samples),
        "chars": len(block),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=30, help="samples per hook")
    parser.add_argument(
        "--budget-ms",
        type=float,
        default=SESSION_START_BUDGET_MS,
        help="SessionStart p95 ceiling in milliseconds",
    )
    parser.add_argument(
        "--no-fail",
        action="store_true",
        help="report the numbers without failing the build (a host you know is slow)",
    )
    args = parser.parse_args(argv)

    workdir = tempfile.mkdtemp(prefix="attacca-bench-cwd-")
    server, port = _serve(_stub_block())
    try:
        results = [
            _measure("session-start", port, args.runs, workdir),
            _measure("prompt-submit", port, args.runs, workdir),
        ]
    finally:
        server.shutdown()
        server.server_close()

    print()
    print("| Hook | n | p50 | p95 | max | injected chars |")
    print("|---|---|---|---|---|---|")
    for row in results:
        print(
            f"| `{row['mode']}` | {row['n']} | {row['p50']:.0f} ms | "
            f"{row['p95']:.0f} ms | {row['max']:.0f} ms | {row['chars']} |"
        )
    print()

    start = next(row for row in results if row["mode"] == "session-start")
    if start["p95"] > args.budget_ms:
        message = (
            f"SessionStart p95 is {start['p95']:.0f} ms, over the "
            f"{args.budget_ms:.0f} ms budget"
        )
        if args.no_fail:
            print(f"FAILING? {message} (--no-fail: reported only)")
            return 0
        print(f"FAIL: {message}")
        return 1
    print(
        f"SessionStart p95 {start['p95']:.0f} ms is inside the "
        f"{args.budget_ms:.0f} ms budget."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

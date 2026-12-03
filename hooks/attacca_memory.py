#!/usr/bin/env python3
"""Attacca memory hooks for Claude Code. Standard library only.

Three events, one process each, all talking to Attacca through attacca-sidecar
(`sidecar.py`), which holds the plugin's Zyris connection and its `zc_`
credential:

  session-start   SessionStart (startup, resume, clear, compact)
                  -> log in with an 8-character code when there is no credential;
                     otherwise memory_recall with a fixed profile query, plus the
                     newest entries of the project journal and how to write one
  prompt-submit   UserPromptSubmit, run async
                  -> memory_recall for the prompt; Claude Code hands the block to
                     Claude on the next turn, so a prompt never waits on Attacca
  stop            Stop
                  -> local only: when the turn changed files or ran commands and
                     no journal entry was written, ask Claude to write one

Everything here fails open. A timeout, a sidecar that will not start, an error
from Attacca or a payload that does not parse prints nothing and exits 0,
because a memory plugin must never be the reason a prompt is slow, blocked or
lost.

Configuration comes from the environment: Claude Code exports every userConfig
option as CLAUDE_PLUGIN_OPTION_<KEY> to hook processes. The names this reads
are listed in README.md.

Hook output schema (https://code.claude.com/docs/en/hooks):
  - SessionStart and UserPromptSubmit add context through
    {"hookSpecificOutput": {"hookEventName": "...", "additionalContext": "..."}}
  - an async hook's additionalContext reaches Claude on the next turn.
  - Stop continues the turn with {"decision": "block", "reason": "..."}.
  - Exit 0 with no output means "no decision, add nothing".
  - additionalContext is capped by Claude Code at 10,000 characters per string.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sidecar import PLUGIN_VERSION, SidecarClient, SidecarError  # noqa: E402,F401

VERSION = PLUGIN_VERSION

# Claude Code caps additionalContext, systemMessage and plain stdout at 10,000
# characters per string and replaces anything longer with a file path plus a
# 2,000-character preview. Staying under the cap is how the text keeps reaching
# Claude instead of being moved to a file nobody reads.
MAX_CONTEXT_CHARS = 10_000
TRUNCATION_MARKER = "\n\n[attacca: context truncated at 10000 characters]"

# The token budget a request carries bounds the nodes the server *selects*, not
# the text it renders: the profile header and one line per relation are written
# outside it, so a `budget_tokens: 800` answer measured 977 tokens at the median
# and 1,300 at p95 on staging (2026-11-24). The number the budget names is the
# promise made to the reader, so the hook holds that line on the rendered text
# as well. The measured ratio ranged from 2.6 to 3.8 characters per token, and
# the cap uses 2.5: erring low costs some block, erring high would make the
# budget a decoration.
CHARS_PER_TOKEN = 2.5
BUDGET_TRIM_NOTE = "\n\n[attacca: trimmed to fit the token budget]"

# A prompt under this many characters is a "yes", "continue", "fix it" -- too
# small to carry a topic worth spending a recall round trip on.
MIN_PROMPT_CHARS = 20

# Defaults. Every one of these can be overridden by an environment variable,
# which is how the tests drive them without waiting real seconds. Session start
# may have to start the sidecar and dial Attacca first, hence more than a recall
# alone needs; the prompt recall runs async, off the prompt's path.
DEFAULT_START_BUDGET_TOKENS = 1200
DEFAULT_PROMPT_BUDGET_TOKENS = 800
DEFAULT_START_DEADLINE_SECS = 8.0
DEFAULT_PROMPT_DEADLINE_SECS = 15.0
DEFAULT_CIRCUIT_BREAKER_SECS = 60.0

# The repository's own settings file, relative to its root: `observe = false`
# keeps the repository out of Attacca, `project = "..."` names its project.
REPO_CONFIG_FILE = os.path.join(".claude", "attacca.toml")

# How much of the newest journal day is shown at session start. A day can grow
# long; its newest entries are what a session resumes from.
JOURNAL_CONTEXT_CHARS = 4_000
JOURNAL_DIR = "docs/journal"

# Tools whose use in a turn means the turn did work worth a journal entry.
WORK_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"})
JOURNAL_TOOL_SUFFIX = "__journal_append"

# The fixed query asked at session start. There is no user prompt yet, so it
# asks for exactly what a fresh session needs: who the user is, what they are
# working on, and what has been settled recently.
PROFILE_QUERY = (
    "Account profile: who this user is, the projects they are working on now, "
    "their standing preferences, and the decisions they have settled recently."
)

EXTERNAL_SESSION_PREFIX = "cc:"
NEXT_TURN_LABEL = "Attacca memory recalled for your previous prompt:\n\n"

# How to keep the journal, adapted from Attacca's own journalist and main-agent
# prompts (attacca-cc/prompts: journal_entry.md, main_agent_system.md,
# project_location.md) so a Claude Code session writes the entries Attacca's
# memory pipeline already knows how to read.
JOURNAL_GUIDE = """## How to keep this project's journal

The journal is `docs/journal/YYYY-MM-DD.md` in the Attacca project, one file per day, append-only. It is the durable record later sessions (here and in Attacca) read back to remember what this project is and what has been done.

Every time you finish a meaningful piece of work, call the `journal_append` tool (MCP server `attacca`) with one entry before you end your reply. The tool picks today's file and appends; it never rewrites a day.

Write the entry as markdown starting with a `## HH:MM — <short title>` heading (the current local time). Under it, cover what the work actually supports, as bullets or short paragraphs:
- **What the user wanted.** What they asked for, decided, chose between, corrected, or did themselves.
- **What was done.** The concrete work: files created or edited by path, commands run, tools and sub-agents used, searches made, what was found out. Name real things.
- **What came of it.** The result, and how it was checked: tests run and their outcome, output observed, whether it actually worked.
- **What's still open.** Unfinished work, known breakage, unanswered questions, the obvious next step.
- **What this taught about the project.** How it is built, its conventions, how its pieces fit.
- **Project location.** When this work establishes or moves it: the path together with the machine, e.g. `/home/me/repo` on this machine (Claude Code). Omit it when unchanged.

Rules:
- Write only what happened. Never invent work, results or verification. If something failed or was left broken, say so and give the failure; that is the most valuable thing to record.
- Name entities explicitly; no bare pronouns. A future reader has no access to this conversation.
- Prefer specific detail over summary: concrete paths, names, numbers and error text.
- Do not repeat what today's journal already records (shown above when there is any).
- Write in the language the user is speaking.
- Never write an em dash except in the `## HH:MM — <title>` heading, which a parser reads.
- No session ids, episode ids or other identifiers.
- Greetings, small talk, a question answered from general knowledge, or an aborted request is not work: write no entry for those.
"""


def _debug(message: str) -> None:
    """Write a diagnostic line to stderr when ATTACCA_DEBUG is set."""
    if os.environ.get("ATTACCA_DEBUG", "").strip().lower() in ("1", "true", "yes", "on"):
        sys.stderr.write(f"[attacca] {message}\n")


def _read(env, name, default=None):
    value = env.get(name)
    return default if value is None or value == "" else value


def _read_bool(env, name, default):
    value = env.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _read_int(env, name, default):
    try:
        return int(env[name])
    except (KeyError, ValueError):
        return default


def _read_float(env, name, default):
    try:
        return float(env[name])
    except (KeyError, ValueError):
        return default


@dataclass
class Config:
    base_url: str = "https://attacca.cc/api"
    recall_on_prompt: bool = True
    start_budget_tokens: int = DEFAULT_START_BUDGET_TOKENS
    prompt_budget_tokens: int = DEFAULT_PROMPT_BUDGET_TOKENS
    start_deadline_secs: float = DEFAULT_START_DEADLINE_SECS
    prompt_deadline_secs: float = DEFAULT_PROMPT_DEADLINE_SECS
    circuit_breaker_secs: float = DEFAULT_CIRCUIT_BREAKER_SECS
    state_dir: str = ""
    plugin_root: str = ""

    @classmethod
    def from_env(cls, env=None) -> "Config":
        env = os.environ if env is None else env
        state_dir = _read(env, "CLAUDE_PLUGIN_DATA")
        if not state_dir:
            state_dir = os.path.join(
                os.path.expanduser("~"), ".cache", "attacca-claude-plugin"
            )
        return cls(
            base_url=_read(env, "CLAUDE_PLUGIN_OPTION_ATTACCA_URL", "https://attacca.cc/api"),
            recall_on_prompt=_read_bool(
                env, "CLAUDE_PLUGIN_OPTION_RECALL_ON_PROMPT", True
            ),
            start_budget_tokens=_read_int(
                env, "ATTACCA_START_BUDGET_TOKENS", DEFAULT_START_BUDGET_TOKENS
            ),
            prompt_budget_tokens=_read_int(
                env, "ATTACCA_PROMPT_BUDGET_TOKENS", DEFAULT_PROMPT_BUDGET_TOKENS
            ),
            start_deadline_secs=_read_float(
                env, "ATTACCA_START_DEADLINE_SECS", DEFAULT_START_DEADLINE_SECS
            ),
            prompt_deadline_secs=_read_float(
                env, "ATTACCA_PROMPT_DEADLINE_SECS", DEFAULT_PROMPT_DEADLINE_SECS
            ),
            circuit_breaker_secs=_read_float(
                env, "ATTACCA_CIRCUIT_BREAKER_SECS", DEFAULT_CIRCUIT_BREAKER_SECS
            ),
            state_dir=state_dir,
            plugin_root=_read(env, "CLAUDE_PLUGIN_ROOT", ""),
        )


# ---------------------------------------------------------------------------
# Per-session state: which nodes this session has already been shown, when the
# last recall failed (the circuit breaker), and the Attacca project its journal
# goes to.
# ---------------------------------------------------------------------------


@dataclass
class SessionState:
    injected_nodes: list = field(default_factory=list)
    last_failure_at: float = 0.0
    project_id: str = ""
    project_name: str = ""


def _state_file(config: Config, session_id: str) -> str:
    return os.path.join(config.state_dir, "sessions", f"{_session_slug(session_id)}.json")


def _session_slug(session_id: str) -> str:
    return "".join(
        ch if (ch.isalnum() or ch in "-_.") else "_" for ch in session_id
    )[:120]


def load_state(config: Config, session_id: str) -> SessionState:
    try:
        with open(_state_file(config, session_id), "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return SessionState()
    if not isinstance(raw, dict):
        return SessionState()
    nodes = raw.get("injected_nodes")
    if not isinstance(nodes, list):
        nodes = []
    try:
        last_failure = float(raw.get("last_failure_at") or 0.0)
    except (TypeError, ValueError):
        last_failure = 0.0
    text = lambda key: raw.get(key) if isinstance(raw.get(key), str) else ""  # noqa: E731
    return SessionState(
        injected_nodes=[n for n in nodes if isinstance(n, str)],
        last_failure_at=last_failure,
        project_id=text("project_id"),
        project_name=text("project_name"),
    )


def save_state(config: Config, session_id: str, state: SessionState) -> None:
    try:
        path = _state_file(config, session_id)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "injected_nodes": state.injected_nodes,
                    "last_failure_at": state.last_failure_at,
                    "project_id": state.project_id,
                    "project_name": state.project_name,
                },
                handle,
            )
        os.replace(tmp, path)
    except OSError as exc:
        # State is an optimisation, never a requirement: without it a session
        # gets duplicate context, never missing context.
        _debug(f"could not write session state: {exc}")


# ---------------------------------------------------------------------------
# The client: memory_recall and the rest of attacca_api, through the sidecar
# ---------------------------------------------------------------------------


class AttaccaClient:
    """`attacca_api` over the sidecar. `recall` keeps the shape the handlers were written against."""

    def __init__(self, sidecar: SidecarClient):
        self.sidecar = sidecar

    def recall(self, session_id: str, message: str, budget_tokens: int, timeout: float = 10.0):
        data = self.sidecar.call(
            "memory_recall",
            {"query": message, "session_id": session_id, "budget_tokens": budget_tokens},
            timeout=timeout,
        )
        if not isinstance(data, dict):
            raise ValueError("recall response is not a JSON object")
        return data

    def call(self, method: str, params=None, timeout: float = 10.0):
        return self.sidecar.call(method, params, timeout=timeout)


class DeadlineExceeded(Exception):
    """The recall did not answer inside its budget."""


class DeadlineExceeded(Exception):
    """The recall did not answer inside its budget."""


def call_with_deadline(function, deadline_secs: float):
    """Run `function` on a worker thread and give up after `deadline_secs`.

    A socket `timeout` bounds one operation, not the whole exchange, and
    a hanging TLS handshake or a slow trickle of bytes would outlive it. A
    daemon thread plus a join is the only way to promise the hook returns
    within its budget; the thread is abandoned, and the process exits right
    after, which kills it.
    """
    result = {}

    def run():
        try:
            result["value"] = function()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller
            result["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(deadline_secs)
    if worker.is_alive():
        raise DeadlineExceeded(f"no answer within {deadline_secs}s")
    if "error" in result:
        raise result["error"]
    return result.get("value")


# ---------------------------------------------------------------------------
# The repository: `.claude/attacca.toml`, its root, and its Attacca project
# ---------------------------------------------------------------------------


def _candidate_project_dirs(event) -> list:
    dirs = []
    if isinstance(event, dict):
        for key in ("cwd", "project_dir"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                dirs.append(value.strip())
    env_dir = os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
    if env_dir:
        dirs.append(env_dir)
    return dirs


def _walk_up(event):
    """Each directory from the session's working directory upwards, twelve at most."""
    seen = set()
    for start in _candidate_project_dirs(event):
        directory = os.path.abspath(start)
        for _ in range(12):
            if directory in seen:
                break
            seen.add(directory)
            yield directory
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent


def _toml_top_level(text: str) -> dict:
    """The top-level `key = true|false|"string"` pairs of an attacca.toml.

    Deliberately small: the file is a few keys, not a configuration language,
    and a hook should not carry a TOML parser for Python versions that lack
    `tomllib`. Only top-level keys count; a key inside `[section]` does not.
    """
    values = {}
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped.startswith("["):
            break
        match = re.match(r'(\w+)\s*=\s*(true|false|"([^"]*)")\s*$', stripped, re.IGNORECASE)
        if match:
            key, raw, string = match.group(1), match.group(2), match.group(3)
            values[key] = string if string is not None else raw.lower() == "true"
    return values


def read_repo_config(path: str) -> dict:
    """The settings in one attacca.toml; a missing, huge or broken file reads as none."""
    try:
        if os.path.getsize(path) > 64 * 1024:
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return {}
    try:  # Python 3.11+; the regex is the fallback for older runtimes.
        import tomllib

        data = tomllib.loads(text)
        return data if isinstance(data, dict) else {}
    except ImportError:
        return _toml_top_level(text)
    except (ValueError, TypeError):
        # A broken file is not an opt-out: fail towards the user's setting.
        return {}


def repo_config(event=None) -> dict:
    """The nearest `.claude/attacca.toml` going up from the session's directory.

    A session can start in a subdirectory, so the search walks up; the first
    file found decides, so a nested repository's file decides for it.
    """
    for directory in _walk_up(event):
        candidate = os.path.join(directory, REPO_CONFIG_FILE)
        if os.path.isfile(candidate):
            return read_repo_config(candidate)
    return {}


def repo_opted_out(event=None) -> bool:
    """Whether the project this hook runs in asked not to send anything."""
    if repo_config(event).get("observe") is False:
        _debug("outbound call skipped: the repository sets observe = false")
        return True
    return False


def repo_name(event=None) -> str:
    """The name of the git repository the session is in, or ""."""
    for directory in _walk_up(event):
        if os.path.exists(os.path.join(directory, ".git")):
            return os.path.basename(directory)
    return ""


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def match_project(projects, wanted: str):
    """The project `wanted` names, by id or by name (case, spaces and punctuation ignored)."""
    if not wanted or not isinstance(projects, list):
        return None
    for project in projects:
        if not isinstance(project, dict):
            continue
        if project.get("id") == wanted or (
            _slug(str(project.get("name", ""))) == _slug(wanted) and _slug(wanted)
        ):
            return project
    return None


def wanted_project(event) -> str:
    """What names this session's project: `project = "..."` in attacca.toml, else the git
    repository's name, else "" (not in a repository)."""
    wanted = repo_config(event).get("project")
    wanted = wanted.strip() if isinstance(wanted, str) else ""
    return wanted or repo_name(event)


def resolve_project(event, client, timeout: float):
    """This session's Attacca project, or None when nothing names one of the account's projects;
    the journal is then off."""
    wanted = wanted_project(event)
    if not wanted:
        return None
    return match_project(client.call("list_projects", {}, timeout=timeout), wanted)


# ---------------------------------------------------------------------------
# The journal
# ---------------------------------------------------------------------------


def journal_path(day: datetime.date) -> str:
    return f"{JOURNAL_DIR}/{day.isoformat()}.md"


def journal_tail(text: str, limit: int = JOURNAL_CONTEXT_CHARS) -> str:
    """The newest entries of a day that fit in `limit`, cut at an entry heading."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    heading = cut.find("\n## ")
    return cut[heading + 1:] if heading >= 0 else cut


def latest_journal(client, project_id: str, timeout: float):
    """(path, newest entries) of the project's newest journal day, or None."""
    entries = client.call("docs_list", {"project_id": project_id, "path": JOURNAL_DIR}, timeout=timeout)
    days = sorted(
        e["path"]
        for e in (entries if isinstance(entries, list) else [])
        if isinstance(e, dict)
        and not e.get("is_dir")
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.md", str(e.get("name", "")))
    )
    if not days:
        return None
    doc = client.call("docs_read", {"project_id": project_id, "path": days[-1]}, timeout=timeout)
    content = doc.get("content") if isinstance(doc, dict) else ""
    return days[-1], journal_tail(content if isinstance(content, str) else "")


def journal_context(event, config: Config, client, state: SessionState) -> str:
    """The journal half of the session-start block. Records the project in `state`."""
    state.project_id = state.project_name = ""
    if not wanted_project(event):
        return ""  # not in a repository: no journal, and nothing to say about it
    project = resolve_project(event, client, config.start_deadline_secs)
    if project is None:
        return (
            "## Attacca journal: off for this repository\n\n"
            "No Attacca project matches this repository. To keep a journal, create a project "
            "named after the repository in Attacca, or name one in `.claude/attacca.toml` "
            '(`project = "<name or id>"`). Do not call `journal_append` until then.'
        )
    state.project_id = str(project.get("id", ""))
    state.project_name = str(project.get("name", ""))
    parts = [f"## Attacca journal: project {state.project_name}"]
    latest = latest_journal(client, state.project_id, config.start_deadline_secs)
    if latest:
        path, text = latest
        parts.append(f"Newest entries, from `{path}`:\n\n{text}")
    else:
        parts.append("The journal has no entries yet.")
    parts.append(JOURNAL_GUIDE)
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def truncate_context(text: str, limit: int = MAX_CONTEXT_CHARS) -> str:
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(TRUNCATION_MARKER))
    return text[:keep] + TRUNCATION_MARKER


def cap_to_token_budget(text: str, budget_tokens: int) -> str:
    """Cut a rendered block down to `budget_tokens`, keeping whole lines.

    A block is bullets and one line per relation, so cutting on a line boundary
    leaves every surviving line readable. The note costs part of the budget and
    says why the block stops where it does.
    """
    if not text or budget_tokens <= 0:
        return text
    limit = int(budget_tokens * CHARS_PER_TOKEN)
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(BUDGET_TRIM_NOTE))
    cut = text[:keep]
    newline = cut.rfind("\n")
    if newline > 0:
        cut = cut[:newline]
    return cut.rstrip() + BUDGET_TRIM_NOTE


def rendered_context(response) -> str:
    """The block the server rendered, or an empty string.

    The server answers a second recall for the same `cc:` session with
    `rendered: ""` and `diagnostics.why: "no_delta"` -- it keeps a per-session
    ledger of what it already said. Empty is the healthy answer, not a failure.
    """
    if not isinstance(response, dict):
        return ""
    rendered = response.get("rendered")
    return rendered.strip() if isinstance(rendered, str) else ""


def node_names(response) -> list:
    if not isinstance(response, dict):
        return []
    nodes = response.get("nodes")
    if not isinstance(nodes, list):
        return []
    names = []
    for node in nodes:
        if isinstance(node, dict):
            name = node.get("name")
            if isinstance(name, str) and name:
                names.append(name)
    return names


def visible_node_names(response, text: str) -> list:
    """Names of the nodes whose line survived the budget cut.

    The ledger records what the session was *shown*. A node the server selected
    but the cap dropped never reached the reader, so marking it injected would
    keep it out of every later answer -- the quietest possible way to lose a
    memory.
    """
    return [name for name in node_names(response) if name in text]


def already_injected(response, injected, names=None) -> bool:
    """True when this answer carries nothing the session has not already seen."""
    names = node_names(response) if names is None else names
    if not names:
        return False
    if isinstance(response, dict) and response.get("claims"):
        return False
    known = set(injected)
    return all(name in known for name in names)


def _output_context(event_name: str, text: str):
    return {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": truncate_context(text),
        }
    }


def _session_id(event) -> str:
    raw = ""
    if isinstance(event, dict):
        raw = event.get("session_id") or ""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    return EXTERNAL_SESSION_PREFIX + raw.strip()


def _record_success(
    config: Config, session_id: str, state: SessionState, response, names=None
) -> None:
    state.last_failure_at = 0.0
    for name in (node_names(response) if names is None else names):
        if name not in state.injected_nodes:
            state.injected_nodes.append(name)
    # Keep the file from growing without bound across a long session.
    if len(state.injected_nodes) > 500:
        state.injected_nodes = state.injected_nodes[-500:]
    save_state(config, session_id, state)


def _record_failure(config: Config, session_id: str, state: SessionState, now: float) -> None:
    state.last_failure_at = now
    save_state(config, session_id, state)


def login_output(status) -> dict:
    """What a session without a credential shows: the code to type into Attacca."""
    status = status if isinstance(status, dict) else {}
    if status.get("state") == "enrolling":
        uri, code = status.get("verification_uri", ""), status.get("user_code", "")
        message = (
            f"Attacca memory is not connected yet. Open {uri} and enter the code {code} "
            "to connect this machine; memory and the journal start with the next session "
            "(/clear is enough)."
        )
    else:
        why = status.get("error") or "no code could be issued"
        message = f"Attacca memory could not start a login: {why}. It will try again next session."
    return {
        "systemMessage": message,
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": (
                "[attacca] " + message + " Tell the user this once, in their language, "
                "including the address and the code exactly as written."
            ),
        },
    }


def handle_session_start(event, config: Config, client, now=None):
    """SessionStart: the account profile and the project journal, fail open."""
    now = time.time() if now is None else now
    session_id = _session_id(event)
    if not session_id:
        _debug("session-start skipped: no session_id in the hook input")
        return None
    state = load_state(config, session_id)
    parts = []
    try:
        response = call_with_deadline(
            lambda: client.recall(
                session_id,
                PROFILE_QUERY,
                config.start_budget_tokens,
                timeout=config.start_deadline_secs,
            ),
            config.start_deadline_secs,
        )
    except Exception as exc:  # noqa: BLE001 - fail open by design
        _debug(f"session-start recall failed: {type(exc).__name__}: {exc}")
        _record_failure(config, session_id, state, now)
        response = None
    if response is not None:
        text = cap_to_token_budget(rendered_context(response), config.start_budget_tokens)
        _record_success(config, session_id, state, response, names=visible_node_names(response, text))
        if text:
            parts.append(text)
    try:
        journal = journal_context(event, config, client, state)
        save_state(config, session_id, state)
        if journal:
            parts.append(journal)
    except Exception as exc:  # noqa: BLE001 - fail open by design
        _debug(f"session-start journal failed: {type(exc).__name__}: {exc}")
    if not parts:
        return None
    return _output_context("SessionStart", "\n\n".join(parts))


def skip_reason(prompt: str, config: Config, state: SessionState, now: float) -> str:
    """Why this prompt should not be recalled for, or "" to go ahead."""
    if not config.recall_on_prompt:
        return "recall_on_prompt=false"
    text = prompt.strip()
    if not text:
        return "empty_prompt"
    if text.startswith("/"):
        # A slash command is the user driving a command, not describing a topic.
        return "slash_command"
    if len(text) < MIN_PROMPT_CHARS:
        return "too_short"
    if (
        state.last_failure_at
        and (now - state.last_failure_at) < config.circuit_breaker_secs
    ):
        return "circuit_open"
    return ""


def handle_prompt_submit(event, config: Config, client, now=None):
    """UserPromptSubmit (async): recall for the prompt; the block lands on the next turn."""
    now = time.time() if now is None else now
    session_id = _session_id(event)
    if not session_id:
        return None
    prompt = event.get("prompt") if isinstance(event, dict) else ""
    prompt = prompt if isinstance(prompt, str) else ""
    state = load_state(config, session_id)
    reason = skip_reason(prompt, config, state, now)
    if reason:
        _debug(f"prompt-submit skipped: {reason}")
        return None
    try:
        response = call_with_deadline(
            lambda: client.recall(
                session_id,
                prompt.strip(),
                config.prompt_budget_tokens,
                timeout=config.prompt_deadline_secs,
            ),
            config.prompt_deadline_secs,
        )
    except Exception as exc:  # noqa: BLE001 - fail open by design
        _debug(f"prompt-submit recall failed: {type(exc).__name__}: {exc}")
        _record_failure(config, session_id, state, now)
        return None
    # The block lands on the next turn, so it says which prompt it answers; the label is
    # paid for out of the same budget.
    budget = config.prompt_budget_tokens - int(len(NEXT_TURN_LABEL) / CHARS_PER_TOKEN + 1)
    text = cap_to_token_budget(rendered_context(response), budget)
    names = visible_node_names(response, text)
    if not text:
        _record_success(config, session_id, state, response, names=names)
        return None
    if already_injected(response, state.injected_nodes, names=names):
        _debug("prompt-submit skipped: every node was already injected")
        _record_success(config, session_id, state, response, names=names)
        return None
    _record_success(config, session_id, state, response, names=names)
    return _output_context("UserPromptSubmit", NEXT_TURN_LABEL + text)


# ---------------------------------------------------------------------------
# Stop: the journal reminder
# ---------------------------------------------------------------------------


def _is_prompt(line: dict) -> bool:
    """A transcript line the user typed, as opposed to a tool result fed back."""
    if line.get("type") != "user":
        return False
    content = (line.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    return isinstance(content, list) and not any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    )


def turn_tools(transcript_path: str) -> list:
    """Names of the tools called since the user's last prompt."""
    tools = []
    try:
        with open(transcript_path, "r", encoding="utf-8") as handle:
            for raw in handle:
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(line, dict):
                    continue
                if _is_prompt(line):
                    tools = []
                elif line.get("type") == "assistant":
                    for block in (line.get("message") or {}).get("content") or []:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            tools.append(str(block.get("name", "")))
    except OSError:
        return []
    return tools


def handle_stop(event, config: Config):
    """Stop: if the turn did work and wrote no journal entry, ask for one, once."""
    if not isinstance(event, dict) or event.get("stop_hook_active"):
        return None
    session_id = _session_id(event)
    path = event.get("transcript_path")
    if not session_id or not isinstance(path, str):
        return None
    if not load_state(config, session_id).project_id:
        return None  # no project, no journal
    tools = turn_tools(path)
    if not any(name in WORK_TOOLS for name in tools):
        return None
    if any(name.endswith(JOURNAL_TOOL_SUFFIX) for name in tools):
        return None
    return {
        "decision": "block",
        "reason": (
            "[attacca] This turn changed files or ran commands and wrote no journal entry. "
            "If it was a meaningful piece of work, call `journal_append` now with one entry, "
            "following the journal guide from the session start; if it was not, end without one."
        ),
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _mode(argv, event) -> str:
    if argv:
        return argv[0].strip()
    name = event.get("hook_event_name") if isinstance(event, dict) else ""
    return name if isinstance(name, str) else ""


def make_client(config: Config) -> AttaccaClient:
    return AttaccaClient(SidecarClient(config.base_url, config.state_dir, config.plugin_root))


def main(argv=None, stdin=None, client=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdin = sys.stdin if stdin is None else stdin
    try:
        raw = stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except (ValueError, OSError) as exc:
        _debug(f"hook input was not JSON: {exc}")
        return 0
    if not isinstance(event, dict):
        return 0

    config = Config.from_env()
    mode = _mode(argv, event)
    try:
        if mode in ("stop", "Stop"):
            output = handle_stop(event, config)
        elif repo_opted_out(event):
            # "This repository stays out of Attacca memory" is a promise about the
            # repository: no recall, no login, not even the session id.
            return 0
        elif mode in ("session-start", "SessionStart"):
            client = client or make_client(config)
            status = client.call("status", timeout=config.start_deadline_secs)
            if not isinstance(status, dict) or status.get("state") != "ready":
                # A login under way keeps its code; only a missing one asks for a new one.
                if not isinstance(status, dict) or status.get("state") == "login_required":
                    status = client.call("login", timeout=config.start_deadline_secs)
                output = login_output(status)
            else:
                output = handle_session_start(event, config, client)
        elif mode in ("prompt-submit", "UserPromptSubmit"):
            output = handle_prompt_submit(event, config, client or make_client(config))
        else:
            _debug(f"unknown hook mode: {mode!r}")
            return 0
    except Exception as exc:  # noqa: BLE001 - the hook never fails a prompt
        _debug(f"hook handler raised: {type(exc).__name__}: {exc}")
        return 0

    if output:
        sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

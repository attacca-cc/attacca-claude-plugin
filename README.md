# Attacca Memory for Claude Code

Bring your [Attacca](https://attacca.cc) long-term memory into Claude Code. What Attacca already
knows about you, your projects and the decisions you have settled is injected at session start and
after every compaction; memory is recalled for each prompt you send; and each piece of work you
finish here is written to the project's Attacca journal, which Attacca compiles back into memory.

This is v0.4. The plugin reaches Attacca over [Zyris](https://github.com/attacca-cc/zyris-protocol)
rather than the REST API: a small local sidecar holds one Zyris connection and the credential, and
you log in with an 8-character code instead of pasting an API key.

## Install

Inside a Claude Code session:

```
/plugin marketplace add attacca-cc/attacca-claude-plugin
/plugin install attacca@attacca-claude-plugin
```

Then start a new session (`/clear` is enough). The first session downloads the sidecar for your
platform (from this repository's release for the plugin's version) and shows a code:

> Attacca memory is not connected yet. Open https://attacca.cc/… and enter the code ABCD-EFGH …

Type the code into Attacca on any device with a browser and approve it. The next session (or
`/clear`) has memory. Nothing else to configure: `/plugin configure` is only for a self-hosted
**Attacca URL** or to turn off **Recall on every prompt**.

**What the login grants.** The sidecar enrolls as program `claude-code` on your machine's system and
asks for `memory:read`, `memory:write`, `projects:read` and `projects:write`: recall and remember,
and reading and appending the project journal. Every call it can make is in the allowlist in
`sidecar/src/main.rs` (`TOOLS`). Revoke it in Attacca like any Zyris credential; the next session
asks for a new code.

## What it does

| Hook | When | What it does |
|---|---|---|
| `SessionStart` | startup, resume, clear, compact, fork | log in if needed; else the account profile (`memory_recall`, fixed query, 1,200 tokens) plus the newest journal day and how to write an entry |
| `UserPromptSubmit` | each prompt, **async** | `memory_recall` for the prompt (800 tokens); Claude Code gives the block to Claude on the next turn |
| `Stop` | Claude finishes a response | local only: when the turn changed files or ran commands and wrote no journal entry, ask Claude for one, once |

**Why the per-prompt recall lands on the next turn.** The hook is declared `"async": true`, so a
prompt never waits on Attacca; Claude Code delivers an async hook's `additionalContext` on the next
conversation turn. The block is labelled "Attacca memory recalled for your previous prompt" so Claude
reads it as such. Recall is diff-only per session (`cc:<session_id>`), so a node is not injected
twice.

**Why session start runs on compact too.** Compaction drops the injected profile and journal along
with the rest of the conversation; the `compact` matcher puts them back.

Everything fails open. If the sidecar cannot start, Attacca is unreachable, slow or answers an error,
the hook prints nothing and exits 0; a failure silences the recall hooks for 60 seconds (circuit
breaker). A prompt is never delayed, blocked or lost because of this plugin.

### When the prompt recall stays quiet

- the prompt starts with `/` (a slash command, not a topic)
- the prompt is empty or under 20 characters
- `recall_on_prompt` is off (session start still recalls)
- every node in the answer was already injected in this session
- a recall failed in the last 60 seconds
- the repository's `.claude/attacca.toml` sets `observe = false` (no outbound call at all)

## The journal

Attacca keeps a work journal per project: `docs/journal/YYYY-MM-DD.md` in the project's docs, one
file per day, append-only, each entry headed `## HH:MM — <short title>`. Attacca's own agents write
it, and its memory pipeline compiles it into claims, so an entry written here is recalled later in
Claude Code and in Attacca chat alike.

- **Which project.** `project = "<name or id>"` in the repository's `.claude/attacca.toml`, else the
  Attacca project whose name matches the git repository's directory name (case, spaces and
  punctuation ignored). When neither matches, the journal is off for that repository and session
  start says so. Outside a repository there is no journal.
- **Reading.** Session start injects the newest day's latest entries (about 4,000 characters, cut at
  an entry heading). `journal_read` reads any day.
- **Writing.** Session start also injects the journal guide, adapted from Attacca's own journalist
  prompt (`attacca-cc/prompts`: `journal_entry.md`, `main_agent_system.md`, `project_location.md`):
  what the user wanted, what was done, what came of it, what is open, what it taught, and the
  project location, concretely and without invented results. Claude writes the entry and calls
  `journal_append`, which appends to today's file (local date). The `Stop` hook is the reminder: a
  turn that used `Edit`, `Write`, `MultiEdit`, `NotebookEdit` or `Bash` and called no
  `journal_append` is sent back once with "write the entry if this was meaningful work".

```toml
# .claude/attacca.toml at the repository root
project = "kospi200"   # the Attacca project this repository's journal goes to
# observe = false      # keep this repository out of Attacca entirely
```

`observe = false` wins over everything: no recall, no login prompt, no journal, no outbound call.

## The sidecar

Everything the plugin does runs in one Rust binary, `attacca-sidecar` (`sidecar/`, built on the
`zyris` crate):

| Command | Started by | What it is |
|---|---|---|
| `attacca-sidecar hook <event>` | each hook | the hook itself: reads the event, prints the output, exits |
| `attacca-sidecar mcp` | Claude Code, once per session | the MCP server, on stdio |
| `attacca-sidecar serve` | the first `hook` or `mcp` that finds none | the one process holding the Zyris connection |

A Zyris connection is a TLS websocket plus a handshake, too slow to open per hook, so `serve` holds
it for all of them:

- It connects as a `cli` consumer: it serves no capability and registers no node, and calls
  `attacca_api` (`memory_*`, `docs_*`, `list_projects`) on the connection Attacca announces it over.
- It listens on `127.0.0.1` (a random port) and writes `${CLAUDE_PLUGIN_DATA}/sidecar.json` with the
  port and a random token, mode `0600`. A client sends one JSON line `{token, method, params}` and
  reads one line back. A request with the wrong token, or a method outside the allowlist, is refused.
- The credential is `${CLAUDE_PLUGIN_DATA}/credential.json`, mode `0600`. It never expires; if
  Attacca refuses it, `serve` deletes it and the next session shows a new code.
- It runs on one thread and exits after 30 idle minutes; the next hook starts it again. One `serve`
  serves every session on the machine.

**What it costs** (Linux x86_64, measured with `/usr/bin/time` and `ps`; the release binary is
3.6 MB):

| Process | Lives | Memory |
|---|---|---|
| a hook (`Stop`, `UserPromptSubmit`, `SessionStart`) | ~5 ms of its own, plus the recall | 12 MB peak while Python execs, 5 MB after |
| the MCP server | the session | 3.8 MB |
| `serve`, before login | until 30 idle minutes | 4.4 MB, one thread |

The v0.3 Python hooks took 26 MB and ~40 ms per hook, and the Python MCP server 26 MB per session.
`serve` with a live connection was not measured; TLS and the websocket add a few MB.

**How Claude Code reaches it.** `hooks.json` and `.mcp.json` run `python3 -I -S hooks/launch.py
…`, because `python3` is what Claude Code can run on every platform before anything is downloaded.
The launcher finds the binary and `exec`s it (on Windows it waits for it instead). The binary is,
in order: `ATTACCA_SIDECAR_BIN`; a development build at `sidecar/target/release/attacca-sidecar`;
`${CLAUDE_PLUGIN_DATA}/bin/attacca-sidecar-v<version>`, downloaded once from the release
`v<version>` of this repository (`attacca-sidecar-<os>-<arch>`, for linux and macOS on x86_64 and
aarch64, and windows on x86_64). Only session start and the MCP server download it; the per-turn
hooks stay quiet until it is there. Elsewhere, build it with `cargo build --release` in `sidecar/`
and point `ATTACCA_SIDECAR_BIN` at it.

## Token budgets

Counted with `tiktoken`'s `cl100k_base` on v0.3 against staging (a proxy for Anthropic's tokenizer):
the profile block measured 738 tokens against its 1,200, the per-prompt block 470 at the median and
544 at p95 against its 800. What keeps them there:

- **The request budget does not bound the block.** It bounds the nodes the server selects; the
  rendered text adds a header and one line per relation outside it (977 tokens at the median against
  `budget_tokens: 800` before the cap).
- **So the hook enforces the number on the text it injects.** `cap_to_token_budget` cuts a block that
  passes `budget x 2.5` characters at the last whole line and ends it with
  `[attacca: trimmed to fit the token budget]`. The next-turn label is paid for out of the same
  budget.
- **A node the cut dropped is not recorded as injected**, so a later recall can still offer it.

The journal section comes on top of the profile block at session start: up to ~4,000 characters of
entries plus the guide. The whole `additionalContext` stays under Claude Code's 10,000-character cap.

## Hook wall time

`tests/bench_hooks.py` runs each hook the way Claude Code does (the launcher, the event on stdin)
against a stub sidecar that spends 150 ms per recall, the engine's own p50. CI runs it on every push
and fails when a p95 passes its budget (SessionStart 2 s, UserPromptSubmit 4 s; the prompt hook is
async now, so its number is for the record). A local run (Linux, n=10): SessionStart p50 160 ms /
p95 161 ms, UserPromptSubmit p50 160 ms / p95 164 ms, so about 10 ms on top of the recall (v0.3's
Python hooks: about 45 ms).

The first session on a machine is slower: it downloads the sidecar, starts it and dials Attacca. The
`SessionStart` hook allows 90 seconds for that; the hook's own recall deadline is 8 seconds.

## Privacy

**Two parties see your session.** The prompt text you type goes to Anthropic (as it always does) and,
for the per-prompt recall, to the Attacca instance in `attacca_url` (by default
`https://attacca.cc/api`). The journal entries Claude writes go to that project's docs in Attacca. No
file contents, tool output or terminal history is sent by the plugin itself; a journal entry contains
what Claude chose to write in it, following the guide (paths, commands, outcomes). `observe = false`
in `.claude/attacca.toml` stops all of it for a repository.

The credential and the sidecar's discovery file sit in `${CLAUDE_PLUGIN_DATA}` (mode `0600`).
Privacy policy: <https://attacca.cc/privacy>.

## Configuration

Claude Code exports every `userConfig` option to hook processes as `CLAUDE_PLUGIN_OPTION_<KEY>`; the
MCP server gets the URL through `.mcp.json`'s `env`.

| Variable | Default | Meaning |
|---|---|---|
| `CLAUDE_PLUGIN_OPTION_ATTACCA_URL` | `https://attacca.cc/api` | Attacca base URL with the `/api` prefix; the sidecar dials `<url>/zyris/v1/ws` |
| `CLAUDE_PLUGIN_OPTION_RECALL_ON_PROMPT` | `true` | recall for each prompt |
| `ATTACCA_SIDECAR_BIN` | unset | use this sidecar binary instead of downloading one |
| `ATTACCA_START_BUDGET_TOKENS` | `1200` | graph budget for the session-start recall |
| `ATTACCA_PROMPT_BUDGET_TOKENS` | `800` | graph budget for the per-prompt recall |
| `ATTACCA_START_DEADLINE_SECS` | `8` | session-start recall deadline (the sidecar may have to dial first) |
| `ATTACCA_PROMPT_DEADLINE_SECS` | `15` | per-prompt recall deadline (async) |
| `ATTACCA_CIRCUIT_BREAKER_SECS` | `60` | how long a failure silences the recall hooks |
| `ATTACCA_DEBUG` | unset | `1` writes diagnostics to stderr |

The only Python is `hooks/launch.py` (standard library, any Python 3.8+), which hands over to the
binary.

## `/attacca:recall`, `/attacca:remember` and `/attacca:status`

The commands use the plugin's MCP server, `attacca` (stdio, `attacca-sidecar mcp`), whose tools
Claude Code names `mcp__plugin_attacca_attacca__<tool>`:

| Tool | What it does |
|---|---|
| `memory_recall` | the block a turn would inject, with its nodes and claims |
| `memory_search` | answer a question from memory (the expensive read) |
| `memory_status` | graph size, live claims, last consolidation |
| `memory_remember` | save a sentence in the user's own words |
| `journal_read` | read a day of this project's journal (the newest by default) |
| `journal_append` | append one entry to today's journal |

Claude Code lists them as deferred tools; `ToolSearch` loads a schema before the first call.

## Hook output schema, as implemented

From <https://code.claude.com/docs/en/hooks>:

- Context is added through `hookSpecificOutput.additionalContext` with the event name, capped at
  10,000 characters per string (this plugin truncates itself there).
- An async hook's `additionalContext` and `systemMessage` are delivered to Claude on the next
  conversation turn, and not shown to the user. Async hooks cannot block or decide anything.
- A synchronous `SessionStart` `systemMessage` is shown to the user: that is how the login code
  reaches you.
- `Stop` continues the turn with `{"decision": "block", "reason": …}`; `stop_hook_active` is `true`
  when the turn is already continuing because of a Stop hook, which is when this plugin lets it end.
- `SessionStart` matcher values are `startup`, `resume`, `clear`, `compact`, `fork`.

## Development

```
(cd sidecar && cargo test)                    # hooks, journal, MCP server: the logic, no network
(cd sidecar && cargo build --release)         # the binary the launcher finds in a checkout
python3 -m unittest discover -s tests -v      # manifests, and the launcher + binary end to end
python3 tests/bench_hooks.py --runs 30        # hook wall time against a stub sidecar
claude plugin validate .
```

`tests/test_manifests.py` cross-checks the manifests: every `${user_config.x}` is declared, every
`CLAUDE_PLUGIN_OPTION_*` the hook reads is an option, `hooks.json` and `.mcp.json` point at files that
exist, and `hooks/launch.py` and `sidecar/Cargo.toml` carry `plugin.json`'s version (the download is
named after it).

**Releasing.** Bump the version in `plugin.json`, `hooks/launch.py` and `sidecar/Cargo.toml`, then push the tag
`v<version>`: `.github/workflows/release.yml` builds the sidecar for each platform and attaches it to
that release. A version without its release cannot start a sidecar on a machine without a local
build.

**Server side.** The plugin needs an Attacca whose `attacca_api` has the memory and docs tools
(`memory_recall`, `memory_search`, `memory_status`, `memory_remember`, `docs_list`, `docs_read`,
`docs_append`) and accepts the `memory:*` scopes at enrollment; against an older deployment the calls
answer `method_not_found` and the hooks stay quiet.

## Status

- Recall at session start, after compaction and for each prompt (next turn): working against a
  deployment with the Zyris memory tools.
- Journal read at session start, `journal_append`, and the Stop reminder: working.
- The v0.3 opt-in turn write-back (`observe_enabled`, six-turn batches over `/v1/memory/observe`) is
  gone with the API key it needed; the journal is how work done here reaches Attacca now.
- License: not chosen yet; `claude plugin validate . --profile directory` fails on `LICENSE_MISSING`
  until the owner sets one.

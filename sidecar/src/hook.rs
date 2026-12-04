//! `attacca-sidecar hook <session-start|prompt-submit|stop>`: the Claude Code hooks.
//!
//! - session-start (startup, resume, clear, compact, fork): the login code when there is no
//!   credential; otherwise memory_recall with a fixed profile query, plus the newest entries of
//!   the project journal and how to write one.
//! - prompt-submit (run async): memory_recall for the prompt; Claude Code hands the block to
//!   Claude on the next turn, so a prompt never waits on Attacca.
//! - stop: local only. When the turn changed files or ran commands and wrote no journal entry,
//!   ask Claude to write one.
//!
//! Everything fails open: a timeout, a sidecar that will not start, an error from Attacca or a
//! payload that does not parse prints nothing and exits 0. Hook output schema:
//! <https://code.claude.com/docs/en/hooks>; additionalContext is capped at 10,000 characters.

use std::io::{BufRead, BufReader, Read};
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Value, json};

use crate::client::{Api, Client, Config, debug};
use crate::repo;

/// Claude Code moves a longer string to a file nobody reads.
pub const MAX_CONTEXT_CHARS: usize = 10_000;
const TRUNCATION_MARKER: &str = "\n\n[attacca: context truncated at 10000 characters]";
/// The request budget bounds the nodes the server selects, not the text it renders (a
/// `budget_tokens: 800` answer measured 977 tokens at the median on staging), so the hook holds the
/// line on the text too. Measured 2.6 to 3.8 characters per token; 2.5 errs towards the budget.
const CHARS_PER_TOKEN: f64 = 2.5;
pub const BUDGET_TRIM_NOTE: &str = "\n\n[attacca: trimmed to fit the token budget]";
/// "yes", "continue", "fix it": too small to carry a topic worth a recall.
const MIN_PROMPT_CHARS: usize = 20;
const WORK_TOOLS: [&str; 5] = ["Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"];
const JOURNAL_TOOL_SUFFIX: &str = "__journal_append";
pub const PROFILE_QUERY: &str = "Account profile: who this user is, the projects they are working on now, \
their standing preferences, and the decisions they have settled recently.";
const EXTERNAL_SESSION_PREFIX: &str = "cc:";
pub const NEXT_TURN_LABEL: &str = "Attacca memory recalled for your previous prompt:\n\n";
/// The node ledger is kept from growing without bound across a long session.
const MAX_LEDGER: usize = 500;

/// Per-session state: the nodes already shown, when the last recall failed (the circuit
/// breaker), and the project the journal goes to. An optimisation, never a requirement: without
/// it a session gets duplicate context, never missing context.
#[derive(Default, Debug, PartialEq)]
pub struct State {
    pub injected_nodes: Vec<String>,
    pub last_failure_at: f64,
    pub project_id: String,
    pub project_name: String,
}

fn state_file(config: &Config, session_id: &str) -> PathBuf {
    let slug: String = session_id
        .chars()
        .map(|c| if c.is_alphanumeric() || "-_.".contains(c) { c } else { '_' })
        .take(120)
        .collect();
    config.data.join("sessions").join(format!("{slug}.json"))
}

pub fn load_state(config: &Config, session_id: &str) -> State {
    let raw: Value = std::fs::read_to_string(state_file(config, session_id))
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(Value::Null);
    let text = |key: &str| raw[key].as_str().unwrap_or("").to_string();
    State {
        injected_nodes: raw["injected_nodes"]
            .as_array()
            .map(|a| a.iter().filter_map(|n| n.as_str().map(String::from)).collect())
            .unwrap_or_default(),
        last_failure_at: raw["last_failure_at"].as_f64().unwrap_or(0.0),
        project_id: text("project_id"),
        project_name: text("project_name"),
    }
}

pub fn save_state(config: &Config, session_id: &str, state: &State) {
    let path = state_file(config, session_id);
    let body = json!({
        "injected_nodes": state.injected_nodes,
        "last_failure_at": state.last_failure_at,
        "project_id": state.project_id,
        "project_name": state.project_name,
    });
    let tmp = path.with_extension("tmp");
    let written = path
        .parent()
        .map_or(Ok(()), std::fs::create_dir_all)
        .and_then(|()| std::fs::write(&tmp, body.to_string()))
        .and_then(|()| std::fs::rename(&tmp, &path));
    if let Err(e) = written {
        debug(&format!("could not write session state: {e}"));
    }
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

fn char_prefix(text: &str, chars: usize) -> &str {
    text.char_indices().nth(chars).map_or(text, |(i, _)| &text[..i])
}

pub fn truncate_context(text: &str) -> String {
    if text.chars().count() <= MAX_CONTEXT_CHARS {
        return text.to_string();
    }
    let keep = MAX_CONTEXT_CHARS.saturating_sub(TRUNCATION_MARKER.chars().count());
    format!("{}{TRUNCATION_MARKER}", char_prefix(text, keep))
}

/// Cut a rendered block down to `budget_tokens`, keeping whole lines, and say why it stops.
pub fn cap_to_token_budget(text: &str, budget_tokens: i64) -> String {
    if text.is_empty() || budget_tokens <= 0 {
        return text.to_string();
    }
    let limit = (budget_tokens as f64 * CHARS_PER_TOKEN) as usize;
    if text.chars().count() <= limit {
        return text.to_string();
    }
    let mut cut = char_prefix(text, limit.saturating_sub(BUDGET_TRIM_NOTE.chars().count()));
    if let Some(newline) = cut.rfind('\n').filter(|i| *i > 0) {
        cut = &cut[..newline];
    }
    format!("{}{BUDGET_TRIM_NOTE}", cut.trim_end())
}

/// The block the server rendered. Empty is a healthy answer: the server keeps a per-session
/// ledger and answers a repeat with `rendered: ""`.
fn rendered(response: &Value) -> String {
    response["rendered"].as_str().unwrap_or("").trim().to_string()
}

fn node_names(response: &Value) -> Vec<String> {
    response["nodes"]
        .as_array()
        .map(|a| a.iter().filter_map(|n| n["name"].as_str().filter(|s| !s.is_empty()).map(String::from)).collect())
        .unwrap_or_default()
}

/// The nodes whose line survived the budget cut. A node the cap dropped never reached the
/// reader; marking it injected would keep it out of every later answer.
pub fn visible_node_names(response: &Value, text: &str) -> Vec<String> {
    node_names(response).into_iter().filter(|n| text.contains(n.as_str())).collect()
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null | Value::Bool(false) => false,
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
        _ => true,
    }
}

/// True when this answer carries nothing the session has not already seen.
pub fn already_injected(response: &Value, injected: &[String], names: &[String]) -> bool {
    !names.is_empty() && !truthy(&response["claims"]) && names.iter().all(|n| injected.contains(n))
}

fn output_context(event_name: &str, text: &str) -> Value {
    json!({ "hookSpecificOutput": { "hookEventName": event_name, "additionalContext": truncate_context(text) } })
}

fn session_id(event: &Value) -> Option<String> {
    let raw = event["session_id"].as_str()?.trim();
    (!raw.is_empty()).then(|| format!("{EXTERNAL_SESSION_PREFIX}{raw}"))
}

fn record_success(config: &Config, session_id: &str, state: &mut State, names: &[String]) {
    state.last_failure_at = 0.0;
    for name in names {
        if !state.injected_nodes.contains(name) {
            state.injected_nodes.push(name.clone());
        }
    }
    let excess = state.injected_nodes.len().saturating_sub(MAX_LEDGER);
    state.injected_nodes.drain(..excess);
    save_state(config, session_id, state);
}

fn record_failure(config: &Config, session_id: &str, state: &mut State, at: f64) {
    state.last_failure_at = at;
    save_state(config, session_id, state);
}

fn recall(api: &dyn Api, session_id: &str, query: &str, budget: i64, timeout: std::time::Duration) -> Result<Value, String> {
    let response = api
        .call("memory_recall", json!({ "query": query, "session_id": session_id, "budget_tokens": budget }), timeout)
        .map_err(|e| e.to_string())?;
    if response.is_object() { Ok(response) } else { Err("recall response is not a JSON object".into()) }
}

/// What a session without a credential shows: the code to type into Attacca.
pub fn login_output(status: &Value) -> Value {
    let message = if status["state"] == "enrolling" {
        format!(
            "Attacca memory is not connected yet. Open {} and enter the code {} to connect this machine; \
             memory and the journal start with the next session (/clear is enough).",
            status["verification_uri"].as_str().unwrap_or(""),
            status["user_code"].as_str().unwrap_or(""),
        )
    } else {
        let why = status["error"].as_str().unwrap_or("no code could be issued");
        format!("Attacca memory could not start a login: {why}. It will try again next session.")
    };
    json!({
        "systemMessage": message,
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": format!(
                "[attacca] {message} Tell the user this once, in their language, including the address and the code exactly as written."
            ),
        },
    })
}

/// The journal half of the session-start block. Records the project in `state`.
pub fn journal_context(event: &Value, config: &Config, api: &dyn Api, state: &mut State) -> Result<String, crate::client::ApiError> {
    state.project_id.clear();
    state.project_name.clear();
    if repo::wanted_project(event).is_empty() {
        return Ok(String::new()); // not in a repository: no journal, and nothing to say about it
    }
    let Some(project) = repo::resolve_project(event, api, config.start_deadline)? else {
        return Ok("## Attacca journal: off for this repository\n\n\
            No Attacca project matches this repository. To keep a journal, create a project named after the \
            repository in Attacca, or name one in `.claude/attacca.toml` (`project = \"<name or id>\"`). \
            Do not call `journal_append` until then."
            .into());
    };
    state.project_id = project["id"].as_str().unwrap_or("").to_string();
    state.project_name = project["name"].as_str().unwrap_or("").to_string();
    let mut parts = vec![format!("## Attacca journal: project {}", state.project_name)];
    parts.push(match repo::latest_journal(api, &state.project_id, config.start_deadline)? {
        Some((path, text)) => format!("Newest entries, from `{path}`:\n\n{text}"),
        None => "The journal has no entries yet.".into(),
    });
    parts.push(repo::JOURNAL_GUIDE.into());
    Ok(parts.join("\n\n"))
}

/// SessionStart with a credential: the account profile and the project journal.
pub fn session_start(event: &Value, config: &Config, api: &dyn Api, at: f64) -> Option<Value> {
    let Some(sid) = session_id(event) else {
        debug("session-start skipped: no session_id in the hook input");
        return None;
    };
    let mut state = load_state(config, &sid);
    let mut parts = Vec::new();
    match recall(api, &sid, PROFILE_QUERY, config.start_budget_tokens, config.start_deadline) {
        Ok(response) => {
            let text = cap_to_token_budget(&rendered(&response), config.start_budget_tokens);
            record_success(config, &sid, &mut state, &visible_node_names(&response, &text));
            if !text.is_empty() {
                parts.push(text);
            }
        }
        Err(e) => {
            debug(&format!("session-start recall failed: {e}"));
            record_failure(config, &sid, &mut state, at);
        }
    }
    match journal_context(event, config, api, &mut state) {
        Ok(journal) => {
            save_state(config, &sid, &state);
            if !journal.is_empty() {
                parts.push(journal);
            }
        }
        Err(e) => debug(&format!("session-start journal failed: {e}")),
    }
    (!parts.is_empty()).then(|| output_context("SessionStart", &parts.join("\n\n")))
}

/// Why this prompt should not be recalled for, or None to go ahead.
pub fn skip_reason(prompt: &str, config: &Config, state: &State, at: f64) -> Option<&'static str> {
    let text = prompt.trim();
    if !config.recall_on_prompt {
        Some("recall_on_prompt=false")
    } else if text.is_empty() {
        Some("empty_prompt")
    } else if text.starts_with('/') {
        Some("slash_command") // the user driving a command, not describing a topic
    } else if text.chars().count() < MIN_PROMPT_CHARS {
        Some("too_short")
    } else if state.last_failure_at > 0.0 && at - state.last_failure_at < config.circuit_breaker_secs {
        Some("circuit_open")
    } else {
        None
    }
}

/// UserPromptSubmit (async): recall for the prompt; the block lands on the next turn.
pub fn prompt_submit(event: &Value, config: &Config, api: &dyn Api, at: f64) -> Option<Value> {
    let sid = session_id(event)?;
    let prompt = event["prompt"].as_str().unwrap_or("");
    let mut state = load_state(config, &sid);
    if let Some(reason) = skip_reason(prompt, config, &state, at) {
        debug(&format!("prompt-submit skipped: {reason}"));
        return None;
    }
    let response = match recall(api, &sid, prompt.trim(), config.prompt_budget_tokens, config.prompt_deadline) {
        Ok(response) => response,
        Err(e) => {
            debug(&format!("prompt-submit recall failed: {e}"));
            record_failure(config, &sid, &mut state, at);
            return None;
        }
    };
    // The label says which prompt the block answers, and is paid for out of the same budget.
    let budget = config.prompt_budget_tokens - (NEXT_TURN_LABEL.chars().count() as f64 / CHARS_PER_TOKEN + 1.0) as i64;
    let text = cap_to_token_budget(&rendered(&response), budget);
    let names = visible_node_names(&response, &text);
    let repeat = already_injected(&response, &state.injected_nodes, &names);
    record_success(config, &sid, &mut state, &names);
    if text.is_empty() || repeat {
        return None;
    }
    Some(output_context("UserPromptSubmit", &format!("{NEXT_TURN_LABEL}{text}")))
}

/// A transcript line the user typed, as opposed to a tool result fed back.
fn is_prompt(line: &Value) -> bool {
    if line["type"] != "user" {
        return false;
    }
    match &line["message"]["content"] {
        Value::String(_) => true,
        Value::Array(blocks) => !blocks.iter().any(|b| b["type"] == "tool_result"),
        _ => false,
    }
}

/// Names of the tools called since the user's last prompt.
pub fn turn_tools(transcript: &std::path::Path) -> Vec<String> {
    let Ok(file) = std::fs::File::open(transcript) else { return Vec::new() };
    let mut tools = Vec::new();
    for raw in BufReader::new(file).lines().map_while(Result::ok) {
        // Most lines are neither: skip the parse for them, the transcript can be large.
        if !raw.contains("\"user\"") && !raw.contains("tool_use") {
            continue;
        }
        let Ok(line) = serde_json::from_str::<Value>(&raw) else { continue };
        if is_prompt(&line) {
            tools.clear();
        } else if line["type"] == "assistant" {
            if let Some(blocks) = line["message"]["content"].as_array() {
                tools.extend(
                    blocks.iter().filter(|b| b["type"] == "tool_use").map(|b| b["name"].as_str().unwrap_or("").to_string()),
                );
            }
        }
    }
    tools
}

/// Stop: if the turn did work and wrote no journal entry, ask for one, once.
pub fn stop(event: &Value, config: &Config) -> Option<Value> {
    if event["stop_hook_active"].as_bool().unwrap_or(false) {
        return None;
    }
    let sid = session_id(event)?;
    let path = event["transcript_path"].as_str()?;
    if load_state(config, &sid).project_id.is_empty() {
        return None; // no project, no journal
    }
    let tools = turn_tools(std::path::Path::new(path));
    if !tools.iter().any(|t| WORK_TOOLS.contains(&t.as_str())) || tools.iter().any(|t| t.ends_with(JOURNAL_TOOL_SUFFIX)) {
        return None;
    }
    Some(json!({
        "decision": "block",
        "reason": "[attacca] This turn changed files or ran commands and wrote no journal entry. \
            If it was a meaningful piece of work, call `journal_append` now with one entry, following the \
            journal guide from the session start; if it was not, end without one.",
    }))
}

/// SessionStart: log in when there is no credential, else recall.
pub fn session_start_or_login(event: &Value, config: &Config, api: &dyn Api) -> Option<Value> {
    let mut status = api.call("status", json!({}), config.start_deadline).ok()?;
    if status["state"] == "ready" {
        return session_start(event, config, api, now());
    }
    // A login under way keeps its code; only a missing one asks for a new one.
    if status["state"] == "login_required" || !status.is_object() {
        status = api.call("login", json!({}), config.start_deadline).ok()?;
    }
    Some(login_output(&status))
}

pub fn run(mode: Option<&str>) -> i32 {
    let mut raw = String::new();
    if std::io::stdin().read_to_string(&mut raw).is_err() {
        return 0;
    }
    let event: Value = if raw.trim().is_empty() { json!({}) } else { serde_json::from_str(&raw).unwrap_or(Value::Null) };
    if !event.is_object() {
        debug("hook input was not a JSON object");
        return 0;
    }
    let mode = mode.or(event["hook_event_name"].as_str()).unwrap_or("").to_string();
    let config = Config::from_env();
    let output = match mode.as_str() {
        "stop" | "Stop" => stop(&event, &config),
        // "This repository stays out of Attacca" is a promise: no recall, no login, no session id.
        _ if repo::opted_out(&event) => None,
        "session-start" | "SessionStart" => session_start_or_login(&event, &config, &Client::new(&config)),
        "prompt-submit" | "UserPromptSubmit" => prompt_submit(&event, &config, &Client::new(&config), now()),
        other => {
            debug(&format!("unknown hook mode: {other:?}"));
            None
        }
    };
    if let Some(output) = output {
        println!("{output}");
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::client::ApiError;
    use crate::repo::tests::{StubApi, repo, tempdir};

    fn config() -> Config {
        let dir = tempdir();
        Config {
            base_url: "http://127.0.0.1:1/api".into(),
            recall_on_prompt: true,
            start_budget_tokens: 1200,
            prompt_budget_tokens: 800,
            start_deadline: std::time::Duration::from_secs(1),
            prompt_deadline: std::time::Duration::from_secs(1),
            circuit_breaker_secs: 60.0,
            data: dir,
        }
    }

    fn context(out: &Value) -> String {
        out["hookSpecificOutput"]["additionalContext"].as_str().unwrap().to_string()
    }

    #[test]
    fn caps_hold_on_character_boundaries() {
        let block = (0..400).map(|i| format!("- ノード{i}: 한국어 설명")).collect::<Vec<_>>().join("\n");
        let capped = cap_to_token_budget(&block, 100);
        assert!(capped.chars().count() <= 250 && capped.ends_with(BUDGET_TRIM_NOTE));
        assert_eq!(cap_to_token_budget("short", 100), "short");
        let long = "y".repeat(50_000);
        let cut = truncate_context(&long);
        assert_eq!(cut.chars().count(), MAX_CONTEXT_CHARS);
        assert!(cut.ends_with("characters]"));
    }

    #[test]
    fn session_start_injects_the_profile_and_the_journal() {
        let config = config();
        let root = repo("attacca-claude-plugin", None);
        let api = StubApi { recall: Ok(json!({ "rendered": "Profile: Allen.", "nodes": [{ "name": "Allen" }] })), ..Default::default() };
        let out = session_start(&json!({ "session_id": "sess-1", "cwd": root }), &config, &api, 1.0).unwrap();
        let text = context(&out);
        assert!(text.starts_with("Profile: Allen.\n\n## Attacca journal: project Attacca Claude Plugin"));
        assert!(text.contains("newest entry") && text.contains("journal_append"));
        let (_, params) = &api.calls.borrow()[0];
        assert_eq!(params["session_id"], "cc:sess-1");
        assert_eq!(params["query"], PROFILE_QUERY);
        let state = load_state(&config, "cc:sess-1");
        assert_eq!((state.project_id.as_str(), state.injected_nodes.clone()), ("p-plugin", vec!["Allen".to_string()]));
    }

    #[test]
    fn a_failed_recall_opens_the_breaker_and_outside_a_repository_says_nothing() {
        let config = config();
        let api = StubApi { recall: Err(ApiError::new("unreachable", "down")), ..Default::default() };
        let outside = config.data.clone(); // a temporary directory, in no repository
        assert!(session_start(&json!({ "session_id": "s1", "cwd": outside }), &config, &api, 100.0).is_none());
        let state = load_state(&config, "cc:s1");
        assert_eq!(state.last_failure_at, 100.0);
        assert_eq!(skip_reason("a prompt long enough to recall for", &config, &state, 130.0), Some("circuit_open"));
        assert_eq!(skip_reason("a prompt long enough to recall for", &config, &state, 170.0), None);
    }

    #[test]
    fn a_repository_without_a_project_is_told_the_journal_is_off() {
        let config = config();
        let root = repo("kospi200", None);
        let out = session_start(&json!({ "session_id": "s2", "cwd": root }), &config, &StubApi::default(), 1.0).unwrap();
        assert!(context(&out).contains("off for this repository"));
    }

    #[test]
    fn prompt_recall_is_labelled_and_never_repeats_a_node() {
        let config = config();
        let api = StubApi { recall: Ok(json!({ "rendered": "About B.", "nodes": [{ "name": "B" }] })), ..Default::default() };
        let event = json!({ "session_id": "s3", "prompt": "what did we decide about B last week?" });
        let out = prompt_submit(&event, &config, &api, 1.0).unwrap();
        assert_eq!(context(&out), format!("{NEXT_TURN_LABEL}About B."));
        assert!(prompt_submit(&event, &config, &api, 2.0).is_none(), "B was already injected");
        for skipped in ["/clear the cache now please", "yes", ""] {
            assert!(prompt_submit(&json!({ "session_id": "s3", "prompt": skipped }), &config, &api, 3.0).is_none());
        }
        assert_eq!(api.methods().len(), 2);
    }

    #[test]
    fn a_node_the_cut_dropped_is_offered_again() {
        let names: Vec<String> = (0..300).map(|i| format!("node-{i:03}")).collect();
        let rendered = names.iter().map(|n| format!("- {n} [concept]: a fact about {n}")).collect::<Vec<_>>().join("\n");
        let response = json!({ "rendered": rendered, "nodes": names.iter().map(|n| json!({ "name": n })).collect::<Vec<_>>() });
        let text = cap_to_token_budget(&rendered, 800);
        let visible = visible_node_names(&response, &text);
        assert!(!visible.is_empty() && visible.len() < names.len());
        assert!(!visible.contains(&"node-299".to_string()));
    }

    #[test]
    fn login_shows_the_code_and_a_failure_says_why() {
        let out = login_output(&json!({ "state": "enrolling", "user_code": "ABCD-EFGH", "verification_uri": "https://attacca.cc/device" }));
        assert!(out["systemMessage"].as_str().unwrap().contains("ABCD-EFGH"));
        assert!(context(&out).contains("https://attacca.cc/device"));
        let failed = login_output(&json!({ "state": "login_required", "error": "offline" }));
        assert!(failed["systemMessage"].as_str().unwrap().contains("offline"));
    }

    #[test]
    fn login_required_starts_the_device_grant_and_enrolling_keeps_its_code() {
        let config = config();
        let api = StubApi { status: json!({ "state": "login_required" }), ..Default::default() };
        session_start_or_login(&json!({ "session_id": "s4" }), &config, &api);
        assert_eq!(api.methods(), ["status", "login"]);
        let api = StubApi { status: json!({ "state": "enrolling", "user_code": "X", "verification_uri": "u" }), ..Default::default() };
        session_start_or_login(&json!({ "session_id": "s4" }), &config, &api);
        assert_eq!(api.methods(), ["status"]);
    }

    fn transcript(config: &Config, turns: &[(&str, &[&str])]) -> String {
        let mut lines = Vec::new();
        for (prompt, tools) in turns {
            lines.push(json!({ "type": "user", "message": { "content": prompt } }));
            for name in *tools {
                lines.push(json!({ "type": "assistant", "message": { "content": [{ "type": "tool_use", "name": name }] } }));
                lines.push(json!({ "type": "user", "message": { "content": [{ "type": "tool_result" }] } }));
            }
        }
        let path = config.data.join("t.jsonl");
        std::fs::write(&path, lines.iter().map(Value::to_string).collect::<Vec<_>>().join("\n")).unwrap();
        path.to_string_lossy().into_owned()
    }

    #[test]
    fn stop_asks_once_for_an_entry_after_work() {
        let config = config();
        save_state(&config, "cc:s5", &State { project_id: "p-plugin".into(), ..Default::default() });
        let ev = |path: &str, active: bool| json!({ "session_id": "s5", "transcript_path": path, "stop_hook_active": active });
        let worked = transcript(&config, &[("fix the bug", &["Read", "Edit"])]);
        assert_eq!(stop(&ev(&worked, false), &config).unwrap()["decision"], "block");
        assert!(stop(&ev(&worked, true), &config).is_none());
        let wrote = transcript(&config, &[("fix", &["Edit", "mcp__plugin_attacca_attacca__journal_append"])]);
        assert!(stop(&ev(&wrote, false), &config).is_none());
        let read_only = transcript(&config, &[("what is this", &["Read", "Grep"])]);
        assert!(stop(&ev(&read_only, false), &config).is_none());
        let later = transcript(&config, &[("fix", &["Edit"]), ("thanks, explain it", &[])]);
        assert!(stop(&ev(&later, false), &config).is_none());
        save_state(&config, "cc:s5", &State::default());
        assert!(stop(&ev(&worked, false), &config).is_none(), "no project, no reminder");
    }
}

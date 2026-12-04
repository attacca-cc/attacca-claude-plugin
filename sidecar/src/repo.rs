//! The repository a session runs in, its Attacca project, and the project journal.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::{Map, Value, json};

use crate::client::{Api, ApiError};

/// The repository's own settings file: `observe = false` keeps the repository out of Attacca,
/// `project = "..."` names its project.
const REPO_CONFIG_FILE: [&str; 2] = [".claude", "attacca.toml"];
pub const JOURNAL_DIR: &str = "docs/journal";
/// How much of the newest journal day session start shows: its newest entries are what a
/// session resumes from.
pub const JOURNAL_CONTEXT_CHARS: usize = 4_000;

/// How to keep the journal, adapted from Attacca's own journalist and main-agent prompts
/// (attacca-cc/prompts: journal_entry.md, main_agent_system.md, project_location.md) so a Claude
/// Code session writes the entries Attacca's memory pipeline already knows how to read.
pub const JOURNAL_GUIDE: &str = "## How to keep this project's journal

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
";

/// Each directory from the session's working directory upwards, twelve at most per start.
fn walk_up(event: &Value) -> Vec<PathBuf> {
    let mut starts: Vec<String> = ["cwd", "project_dir"]
        .iter()
        .filter_map(|key| event[*key].as_str().map(str::trim).filter(|v| !v.is_empty()).map(String::from))
        .collect();
    // Tests stay hermetic: a test run inside a Claude Code session would find its repository here.
    if let Some(dir) = std::env::var("CLAUDE_PROJECT_DIR").ok().filter(|d| !cfg!(test) && !d.trim().is_empty()) {
        starts.push(dir.trim().to_string());
    }
    let mut seen: Vec<PathBuf> = Vec::new();
    for start in starts {
        let mut dir = std::path::absolute(&start).unwrap_or_else(|_| PathBuf::from(&start));
        for _ in 0..12 {
            if seen.contains(&dir) {
                break;
            }
            seen.push(dir.clone());
            match dir.parent() {
                Some(parent) => dir = parent.to_path_buf(),
                None => break,
            }
        }
    }
    seen
}

/// The top-level `key = true|false|"string"` pairs of an attacca.toml. The file is a few keys,
/// not a configuration language; a key inside a `[section]` does not count.
pub fn toml_top_level(text: &str) -> Map<String, Value> {
    let mut values = Map::new();
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if line.starts_with('[') {
            break;
        }
        let Some((key, raw)) = line.split_once('=') else { continue };
        let (key, raw) = (key.trim(), raw.trim());
        if key.is_empty() || !key.chars().all(|c| c.is_alphanumeric() || c == '_') {
            continue;
        }
        let value = match raw.to_lowercase().as_str() {
            "true" => Value::Bool(true),
            "false" => Value::Bool(false),
            _ => {
                let quoted = |q: char| raw.strip_prefix(q).and_then(|r| r.strip_suffix(q)).filter(|r| !r.contains(q));
                match quoted('"').or_else(|| quoted('\'')) {
                    Some(text) => Value::String(text.to_string()),
                    None => continue,
                }
            }
        };
        values.insert(key.to_string(), value);
    }
    values
}

/// The nearest `.claude/attacca.toml` going up from the session's directory; a missing, huge or
/// unreadable file reads as no settings.
pub fn repo_config(event: &Value) -> Map<String, Value> {
    for dir in walk_up(event) {
        let path = REPO_CONFIG_FILE.iter().fold(dir, |p, part| p.join(part));
        if path.is_file() {
            return read_small(&path).map(|text| toml_top_level(&text)).unwrap_or_default();
        }
    }
    Map::new()
}

fn read_small(path: &Path) -> Option<String> {
    if std::fs::metadata(path).ok()?.len() > 64 * 1024 {
        return None;
    }
    std::fs::read_to_string(path).ok()
}

/// Whether the repository asked to stay out of Attacca: no recall, no login, no journal.
pub fn opted_out(event: &Value) -> bool {
    repo_config(event).get("observe") == Some(&Value::Bool(false))
}

/// The name of the git repository the session is in, or "".
pub fn repo_name(event: &Value) -> String {
    walk_up(event)
        .into_iter()
        .find(|dir| dir.join(".git").exists())
        .and_then(|dir| dir.file_name().map(|n| n.to_string_lossy().into_owned()))
        .unwrap_or_default()
}

fn slug(name: &str) -> String {
    let lower = name.to_lowercase();
    let mut out = String::new();
    for c in lower.chars() {
        if c.is_ascii_lowercase() || c.is_ascii_digit() {
            out.push(c);
        } else if !out.ends_with('-') {
            out.push('-');
        }
    }
    out.trim_matches('-').to_string()
}

/// The project `wanted` names, by id or by name (case, spaces and punctuation ignored).
pub fn match_project(projects: &Value, wanted: &str) -> Option<Value> {
    let want = slug(wanted);
    projects.as_array()?.iter().find(|p| {
        p["id"].as_str() == Some(wanted) || (!want.is_empty() && slug(p["name"].as_str().unwrap_or("")) == want)
    }).cloned()
}

/// What names this session's project: `project = "..."` in attacca.toml, else the git
/// repository's name, else "" (not in a repository).
pub fn wanted_project(event: &Value) -> String {
    match repo_config(event).get("project").and_then(Value::as_str).map(str::trim) {
        Some(name) if !name.is_empty() => name.to_string(),
        _ => repo_name(event),
    }
}

/// This session's Attacca project, or None when nothing names one of the account's projects.
pub fn resolve_project(event: &Value, api: &dyn Api, timeout: Duration) -> Result<Option<Value>, ApiError> {
    let wanted = wanted_project(event);
    if wanted.is_empty() {
        return Ok(None);
    }
    Ok(match_project(&api.call("list_projects", json!({}), timeout)?, &wanted))
}

pub fn journal_path(day: &str) -> String {
    format!("{JOURNAL_DIR}/{day}.md")
}

/// Whether `name` is a journal day file, `YYYY-MM-DD.md`.
fn is_day_file(name: &str) -> bool {
    let b = name.as_bytes();
    b.len() == 13
        && name.ends_with(".md")
        && b[4] == b'-'
        && b[7] == b'-'
        && b[..10].iter().enumerate().all(|(i, c)| i == 4 || i == 7 || c.is_ascii_digit())
}

/// The newest entries of a day that fit in `limit` characters, cut at an entry heading.
pub fn journal_tail(text: &str, limit: usize) -> String {
    let text = text.trim();
    let count = text.chars().count();
    if count <= limit {
        return text.to_string();
    }
    let start = text.char_indices().nth(count - limit).map(|(i, _)| i).unwrap_or(0);
    let cut = &text[start..];
    match cut.find("\n## ") {
        Some(i) => cut[i + 1..].to_string(),
        None => cut.to_string(),
    }
}

/// (path, newest entries) of the project's newest journal day, or None.
pub fn latest_journal(api: &dyn Api, project_id: &str, timeout: Duration) -> Result<Option<(String, String)>, ApiError> {
    let entries = api.call("docs_list", json!({ "project_id": project_id, "path": JOURNAL_DIR }), timeout)?;
    let mut days: Vec<String> = entries
        .as_array()
        .map(|list| {
            list.iter()
                .filter(|e| !e["is_dir"].as_bool().unwrap_or(false) && is_day_file(e["name"].as_str().unwrap_or("")))
                .filter_map(|e| e["path"].as_str().map(String::from))
                .collect()
        })
        .unwrap_or_default();
    days.sort();
    let Some(newest) = days.pop() else { return Ok(None) };
    let doc = api.call("docs_read", json!({ "project_id": project_id, "path": newest }), timeout)?;
    let content = journal_tail(doc["content"].as_str().unwrap_or(""), JOURNAL_CONTEXT_CHARS);
    Ok(Some((newest, content)))
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use std::cell::RefCell;

    pub fn projects() -> Value {
        json!([
            { "id": "p-default", "name": "Default", "is_default": true },
            { "id": "p-plugin", "name": "Attacca Claude Plugin" },
        ])
    }

    /// `attacca_api` as the sidecar relays it: projects, one journal day, and appends.
    pub struct StubApi {
        pub calls: RefCell<Vec<(String, Value)>>,
        pub recall: Result<Value, ApiError>,
        pub status: Value,
    }

    impl Default for StubApi {
        fn default() -> Self {
            StubApi { calls: RefCell::default(), recall: Ok(json!({ "rendered": "", "nodes": [] })), status: json!({ "state": "ready" }) }
        }
    }

    impl StubApi {
        pub fn methods(&self) -> Vec<String> {
            self.calls.borrow().iter().map(|(m, _)| m.clone()).collect()
        }
    }

    impl Api for StubApi {
        fn call(&self, method: &str, params: Value, _timeout: Duration) -> Result<Value, ApiError> {
            self.calls.borrow_mut().push((method.to_string(), params.clone()));
            match method {
                "status" | "login" => Ok(self.status.clone()),
                "memory_recall" => self.recall.clone(),
                "list_projects" => Ok(projects()),
                "docs_list" => Ok(json!([
                    { "name": "2026-12-01.md", "path": "docs/journal/2026-12-01.md", "is_dir": false },
                    { "name": "2026-12-02.md", "path": "docs/journal/2026-12-02.md", "is_dir": false },
                    { "name": "notes.md", "path": "docs/journal/notes.md", "is_dir": false },
                ])),
                "docs_read" => Ok(json!({ "path": params["path"], "content": "## 09:00 — Earlier\n\n- older entry\n\n## 10:00 — Newest\n\n- newest entry" })),
                "docs_append" => Ok(json!({ "commit": "c1", "path": params["path"] })),
                other => Err(ApiError::new("method_not_found", other)),
            }
        }
    }

    /// A fresh directory under the system temporary directory, outside any repository.
    pub fn tempdir() -> PathBuf {
        let mut raw = [0u8; 8];
        getrandom::fill(&mut raw).unwrap();
        let dir = std::env::temp_dir().join(format!("attacca-test-{}", raw.iter().map(|b| format!("{b:02x}")).collect::<String>()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// A repository named `name` under a fresh temporary directory.
    pub fn repo(name: &str, toml: Option<&str>) -> PathBuf {
        let root = tempdir().join(name);
        std::fs::create_dir_all(root.join(".git")).unwrap();
        std::fs::create_dir_all(root.join("src")).unwrap();
        if let Some(toml) = toml {
            std::fs::create_dir_all(root.join(".claude")).unwrap();
            std::fs::write(root.join(".claude/attacca.toml"), toml).unwrap();
        }
        root
    }

    #[test]
    fn a_project_matches_by_name_or_id() {
        assert_eq!(match_project(&projects(), "attacca-claude-plugin").unwrap()["id"], "p-plugin");
        assert_eq!(match_project(&projects(), "p-default").unwrap()["id"], "p-default");
        assert!(match_project(&projects(), "kospi200").is_none());
        assert!(match_project(&projects(), "---").is_none());
    }

    #[test]
    fn attacca_toml_names_the_project_and_can_opt_out() {
        let root = repo("attacca-claude-plugin", Some("project = \"Default\"\nobserve = true\n[x]\nproject = \"no\"\n"));
        let event = json!({ "cwd": root.join("src") });
        assert_eq!(wanted_project(&event), "Default");
        assert!(!opted_out(&event));
        std::fs::write(root.join(".claude/attacca.toml"), "observe = false # stay out\n").unwrap();
        assert!(opted_out(&event));
        assert_eq!(wanted_project(&event), "attacca-claude-plugin");
    }

    #[test]
    fn the_parser_reads_top_level_keys_only() {
        let parsed = toml_top_level("project = 'kospi'\nobserve = FALSE\nbad = 3\n[s]\nobserve = true\n");
        assert_eq!(Value::Object(parsed), json!({ "project": "kospi", "observe": false }));
    }

    #[test]
    fn a_long_day_is_cut_at_an_entry_heading() {
        let day = format!("## 08:00 — a\n\n{}\n\n## 09:00 — b\n\n- kept", "x".repeat(5000));
        assert_eq!(journal_tail(&day, JOURNAL_CONTEXT_CHARS), "## 09:00 — b\n\n- kept");
        assert_eq!(journal_tail("  short  ", 10), "short");
    }

    #[test]
    fn the_newest_day_file_is_read() {
        let api = StubApi::default();
        let (path, text) = latest_journal(&api, "p-plugin", Duration::from_secs(1)).unwrap().unwrap();
        assert_eq!(path, "docs/journal/2026-12-02.md");
        assert!(text.contains("newest entry"));
        assert!(is_day_file("2026-12-02.md") && !is_day_file("notes.md") && !is_day_file("2026-1x-02.md"));
    }
}

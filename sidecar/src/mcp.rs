//! `attacca-sidecar mcp`: the plugin's MCP server (stdio), Attacca memory and the project journal.
//!
//! Newline-delimited JSON-RPC 2.0 on stdin/stdout. Every tool is one `attacca_api` call through
//! `serve`; the journal tools resolve this repository's project the way the hooks do.

use std::cell::RefCell;
use std::io::{BufRead, Write};
use std::time::Duration;

use serde_json::{Value, json};

use crate::client::{Api, ApiError, Client, Config};
use crate::repo;

const CALL_TIMEOUT: Duration = Duration::from_secs(60);
const MEMORY_TOOLS: [&str; 4] = ["memory_recall", "memory_search", "memory_status", "memory_remember"];

fn tools() -> Value {
    let schema = |properties: Value, required: &[&str]| json!({ "type": "object", "properties": properties, "required": required });
    json!([
        {
            "name": "memory_recall",
            "description": "Recall what Attacca memory holds for a question or topic: the rendered block plus the nodes and claims it came from. Pass the session's `cc:<session_id>` to make recall diff-only within this conversation.",
            "inputSchema": schema(json!({ "query": { "type": "string" }, "session_id": { "type": "string" }, "budget_tokens": { "type": "integer" } }), &["query"]),
        },
        {
            "name": "memory_search",
            "description": "Answer a question from Attacca memory. The expensive read: use it when the recalled block does not cover what the user decided or asked before.",
            "inputSchema": schema(json!({ "query": { "type": "string" } }), &["query"]),
        },
        {
            "name": "memory_status",
            "description": "How much memory this Attacca account holds: graph size, live claims, last consolidation. Use it before telling the user memory is empty.",
            "inputSchema": schema(json!({}), &[]),
        },
        {
            "name": "memory_remember",
            "description": "Save a sentence the user asked you to remember ('remember this', '기억해', '잊지 마'), in their own words. `kind`: note (default), decision, open_question, rationale.",
            "inputSchema": schema(json!({ "statement": { "type": "string" }, "kind": { "type": "string" }, "project_id": { "type": "string" } }), &["statement"]),
        },
        {
            "name": "journal_read",
            "description": "Read this project's Attacca journal for a day (YYYY-MM-DD), the newest day when omitted. Read it before searching the filesystem for where the project lives.",
            "inputSchema": schema(json!({ "date": { "type": "string" } }), &[]),
        },
        {
            "name": "journal_append",
            "description": "Append one entry to today's journal of this project in Attacca (docs/journal/YYYY-MM-DD.md). Call it when you finish a meaningful piece of work. The entry starts with `## HH:MM — <short title>`; follow the journal guide from session start.",
            "inputSchema": schema(json!({ "entry": { "type": "string" } }), &["entry"]),
        },
    ])
}

pub struct Server<'a> {
    api: &'a dyn Api,
    event: Value,
    project: RefCell<Option<Value>>,
    today: fn() -> String,
}

fn local_today() -> String {
    chrono::Local::now().format("%Y-%m-%d").to_string()
}

impl<'a> Server<'a> {
    pub fn new(api: &'a dyn Api, event: Value) -> Self {
        Server { api, event, project: RefCell::new(None), today: local_today }
    }

    fn project_id(&self) -> Result<String, ApiError> {
        if self.project.borrow().is_none() {
            let found = repo::resolve_project(&self.event, self.api, CALL_TIMEOUT)?.unwrap_or(Value::Null);
            *self.project.borrow_mut() = Some(found);
        }
        match self.project.borrow().as_ref().and_then(|p| p["id"].as_str().map(String::from)) {
            Some(id) => Ok(id),
            None => Err(ApiError::new(
                "no_project",
                "no Attacca project matches this repository; name one in .claude/attacca.toml \
                 (project = \"<name or id>\") or create a project named after the repository",
            )),
        }
    }

    fn call_tool(&self, name: &str, args: Value) -> Result<Value, ApiError> {
        let args = if args.is_object() { args } else { json!({}) };
        match name {
            _ if MEMORY_TOOLS.contains(&name) => self.api.call(name, args, CALL_TIMEOUT),
            "journal_read" => {
                let project_id = self.project_id()?;
                let date = args["date"].as_str().unwrap_or("").trim();
                if date.is_empty() {
                    return Ok(match repo::latest_journal(self.api, &project_id, CALL_TIMEOUT)? {
                        Some((path, content)) => json!({ "path": path, "content": content }),
                        None => json!({ "content": "" }),
                    });
                }
                // The date becomes a path: only a real calendar day gets through.
                if chrono::NaiveDate::parse_from_str(date, "%Y-%m-%d").is_err() || date.len() != 10 {
                    return Err(ApiError::new("invalid_params", "date must be YYYY-MM-DD"));
                }
                self.api.call("docs_read", json!({ "project_id": project_id, "path": repo::journal_path(date) }), CALL_TIMEOUT)
            }
            "journal_append" => {
                let entry = args["entry"].as_str().unwrap_or("").trim();
                if entry.is_empty() {
                    return Err(ApiError::new("invalid_params", "entry is empty"));
                }
                let params = json!({
                    "project_id": self.project_id()?,
                    "path": repo::journal_path(&(self.today)()),
                    "entry": entry,
                    "message": "Journal entry from Claude Code",
                });
                self.api.call("docs_append", params, CALL_TIMEOUT)
            }
            other => Err(ApiError::new("method_not_found", format!("no tool {other}"))),
        }
    }

    pub fn handle(&self, message: &Value) -> Option<Value> {
        let id = message.get("id").cloned().unwrap_or(Value::Null);
        let result = match message["method"].as_str().unwrap_or("") {
            "initialize" => json!({
                "protocolVersion": message["params"]["protocolVersion"].as_str().unwrap_or("2025-06-18"),
                "capabilities": { "tools": {} },
                "serverInfo": { "name": "attacca", "version": env!("CARGO_PKG_VERSION") },
            }),
            "tools/list" => json!({ "tools": tools() }),
            "tools/call" => {
                let params = &message["params"];
                match self.call_tool(params["name"].as_str().unwrap_or(""), params["arguments"].clone()) {
                    Ok(value) => json!({ "content": [{ "type": "text", "text": value.to_string() }] }),
                    // A tool error is the model's to read.
                    Err(e) => json!({ "content": [{ "type": "text", "text": e.to_string() }], "isError": true }),
                }
            }
            "ping" => json!({}),
            _ if id.is_null() => return None, // a notification needs no answer
            other => {
                return Some(json!({ "jsonrpc": "2.0", "id": id, "error": { "code": -32601, "message": format!("no method {other}") } }));
            }
        };
        Some(json!({ "jsonrpc": "2.0", "id": id, "result": result }))
    }
}

pub fn run() -> i32 {
    let config = Config::from_env();
    let cwd = std::env::var("CLAUDE_PROJECT_DIR")
        .ok()
        .filter(|d| !d.is_empty())
        .or_else(|| std::env::current_dir().ok().map(|d| d.to_string_lossy().into_owned()))
        .unwrap_or_default();
    let client = Client::new(&config);
    let server = Server::new(&client, json!({ "cwd": cwd }));
    let stdout = std::io::stdout();
    for line in std::io::stdin().lock().lines().map_while(Result::ok) {
        let Ok(message) = serde_json::from_str::<Value>(&line) else { continue };
        if !message.is_object() {
            continue;
        }
        if let Some(answer) = server.handle(&message) {
            let mut out = stdout.lock();
            if writeln!(out, "{answer}").and_then(|()| out.flush()).is_err() {
                break;
            }
        }
    }
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::repo::tests::{StubApi, repo};

    fn rpc(server: &Server, method: &str, params: Value) -> Value {
        server.handle(&json!({ "jsonrpc": "2.0", "id": 1, "method": method, "params": params })).unwrap()
    }

    #[test]
    fn initialize_and_the_tool_list() {
        let api = StubApi::default();
        let server = Server::new(&api, json!({}));
        assert_eq!(rpc(&server, "initialize", json!({ "protocolVersion": "2025-06-18" }))["result"]["serverInfo"]["name"], "attacca");
        let names: Vec<String> = rpc(&server, "tools/list", json!({}))["result"]["tools"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| t["name"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(names, ["memory_recall", "memory_search", "memory_status", "memory_remember", "journal_read", "journal_append"]);
        assert!(server.handle(&json!({ "jsonrpc": "2.0", "method": "notifications/initialized" })).is_none());
    }

    #[test]
    fn journal_append_goes_to_todays_file_of_this_project() {
        let api = StubApi::default();
        let mut server = Server::new(&api, json!({ "cwd": repo("attacca-claude-plugin", None) }));
        server.today = || "2026-12-04".into();
        let answer = rpc(&server, "tools/call", json!({ "name": "journal_append", "arguments": { "entry": "## 10:00 — x\n\n- y" } }));
        assert!(answer["result"].get("isError").is_none(), "{answer}");
        let calls = api.calls.borrow();
        let (method, params) = calls.last().unwrap();
        assert_eq!(method, "docs_append");
        assert_eq!(params["project_id"], "p-plugin");
        assert_eq!(params["path"], "docs/journal/2026-12-04.md");
    }

    #[test]
    fn tool_errors_are_reported_to_the_model() {
        let api = StubApi::default();
        let server = Server::new(&api, json!({ "cwd": repo("attacca-claude-plugin", None) }));
        let empty = rpc(&server, "tools/call", json!({ "name": "journal_append", "arguments": { "entry": "  " } }));
        assert_eq!(empty["result"]["isError"], true);
        let traversal = rpc(&server, "tools/call", json!({ "name": "journal_read", "arguments": { "date": "../../x" } }));
        assert!(traversal["result"]["content"][0]["text"].as_str().unwrap().starts_with("invalid_params"));
        let elsewhere = Server::new(&api, json!({ "cwd": repo("kospi200", None) }));
        let answer = rpc(&elsewhere, "tools/call", json!({ "name": "journal_read", "arguments": {} }));
        assert!(answer["result"]["content"][0]["text"].as_str().unwrap().starts_with("no_project"));
    }
}

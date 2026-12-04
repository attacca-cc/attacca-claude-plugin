//! Configuration, and the loopback client the hooks and the MCP server use to reach `serve`.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{Value, json};

const MAX_ANSWER_BYTES: u64 = 4 << 20;

/// What the hooks read from the environment. Claude Code exports every `userConfig` option to
/// hook processes as `CLAUDE_PLUGIN_OPTION_<KEY>`; the rest are overrides for tests and tuning.
pub struct Config {
    pub base_url: String,
    pub recall_on_prompt: bool,
    pub start_budget_tokens: i64,
    pub prompt_budget_tokens: i64,
    pub start_deadline: Duration,
    pub prompt_deadline: Duration,
    pub circuit_breaker_secs: f64,
    pub data: PathBuf,
}

fn env(name: &str) -> Option<String> {
    std::env::var(name).ok().filter(|v| !v.is_empty())
}

fn env_secs(name: &str, default: f64) -> Duration {
    Duration::from_secs_f64(env(name).and_then(|v| v.parse::<f64>().ok()).filter(|v| *v >= 0.0).unwrap_or(default))
}

pub fn debug(message: &str) {
    if env("ATTACCA_DEBUG").is_some_and(|v| matches!(v.trim().to_lowercase().as_str(), "1" | "true" | "yes" | "on")) {
        eprintln!("[attacca] {message}");
    }
}

impl Config {
    pub fn from_env() -> Self {
        let data = env("CLAUDE_PLUGIN_DATA").map(PathBuf::from).unwrap_or_else(|| {
            let home = env("HOME").or_else(|| env("USERPROFILE")).unwrap_or_else(|| ".".into());
            PathBuf::from(home).join(".cache").join("attacca-claude-plugin")
        });
        Config {
            base_url: env("CLAUDE_PLUGIN_OPTION_ATTACCA_URL").unwrap_or_else(|| "https://attacca.cc/api".into()),
            recall_on_prompt: env("CLAUDE_PLUGIN_OPTION_RECALL_ON_PROMPT")
                .map(|v| matches!(v.trim().to_lowercase().as_str(), "1" | "true" | "yes" | "on"))
                .unwrap_or(true),
            start_budget_tokens: env("ATTACCA_START_BUDGET_TOKENS").and_then(|v| v.parse().ok()).unwrap_or(1200),
            prompt_budget_tokens: env("ATTACCA_PROMPT_BUDGET_TOKENS").and_then(|v| v.parse().ok()).unwrap_or(800),
            start_deadline: env_secs("ATTACCA_START_DEADLINE_SECS", 8.0),
            prompt_deadline: env_secs("ATTACCA_PROMPT_DEADLINE_SECS", 15.0),
            circuit_breaker_secs: env("ATTACCA_CIRCUIT_BREAKER_SECS").and_then(|v| v.parse().ok()).unwrap_or(60.0),
            data,
        }
    }
}

/// `https://attacca.cc/api` -> `wss://attacca.cc/api/zyris/v1/ws` (http -> ws for local dev).
pub fn zyris_url(attacca_url: &str) -> String {
    let base = attacca_url.trim().trim_end_matches('/');
    let base = if let Some(rest) = base.strip_prefix("https://") {
        format!("wss://{rest}")
    } else if let Some(rest) = base.strip_prefix("http://") {
        format!("ws://{rest}")
    } else {
        base.to_string()
    };
    format!("{base}/zyris/v1/ws")
}

#[derive(Debug, Clone, PartialEq)]
pub struct ApiError {
    pub code: String,
    pub message: String,
}

impl ApiError {
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        ApiError { code: code.into(), message: message.into() }
    }
}

impl std::fmt::Display for ApiError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

/// `attacca_api`, as the sidecar relays it. A trait so the handlers can be tested against a stub.
pub trait Api {
    fn call(&self, method: &str, params: Value, timeout: Duration) -> Result<Value, ApiError>;
}

pub struct Client {
    server: String,
    data: PathBuf,
}

struct Info {
    port: u16,
    token: String,
}

impl Client {
    pub fn new(config: &Config) -> Self {
        Client { server: zyris_url(&config.base_url), data: config.data.clone() }
    }

    fn info(&self) -> Option<Info> {
        let text = std::fs::read_to_string(self.data.join("sidecar.json")).ok()?;
        let info: Value = serde_json::from_str(&text).ok()?;
        // A sidecar for another server (the user changed attacca_url) is not ours to use.
        if info["server"].as_str() != Some(self.server.as_str()) {
            return None;
        }
        Some(Info { port: u16::try_from(info["port"].as_u64()?).ok()?, token: info["token"].as_str()?.to_string() })
    }

    /// Start `serve` from this same binary, detached so it outlives the hook that started it.
    fn start(&self, deadline: Instant) -> Result<Info, ApiError> {
        let exe = std::env::current_exe().map_err(|e| ApiError::new("unreachable", e.to_string()))?;
        let _ = std::fs::create_dir_all(&self.data);
        let _ = std::fs::remove_file(self.data.join("sidecar.json"));
        let mut command = Command::new(exe);
        command
            .arg("serve")
            .arg("--server")
            .arg(&self.server)
            .arg("--data")
            .arg(&self.data)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(unix)]
        std::os::unix::process::CommandExt::process_group(&mut command, 0);
        #[cfg(windows)]
        std::os::windows::process::CommandExt::creation_flags(&mut command, 0x0000_0008 | 0x0000_0200);
        command.spawn().map_err(|e| ApiError::new("unreachable", format!("could not start the sidecar: {e}")))?;
        while Instant::now() < deadline {
            if let Some(info) = self.info() {
                return Ok(info);
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        Err(ApiError::new("unreachable", "the sidecar did not start in time"))
    }
}

impl Api for Client {
    fn call(&self, method: &str, params: Value, timeout: Duration) -> Result<Value, ApiError> {
        let deadline = Instant::now() + timeout;
        let info = match self.info() {
            Some(info) => info,
            None => self.start(deadline)?,
        };
        let (stream, token) = match connect(&info, deadline) {
            Ok(stream) => (stream, info.token),
            // Nothing listens there: the sidecar exited (idle, or killed). Only then start another;
            // a slow answer from a live one must not spawn a second process.
            Err(_) => {
                let fresh = self.start(deadline)?;
                let stream = connect(&fresh, deadline).map_err(|e| ApiError::new("unreachable", e.to_string()))?;
                (stream, fresh.token)
            }
        };
        exchange(stream, &token, method, params, deadline)
    }
}

fn remaining(deadline: Instant) -> Duration {
    deadline.saturating_duration_since(Instant::now()).max(Duration::from_millis(50))
}

fn connect(info: &Info, deadline: Instant) -> std::io::Result<TcpStream> {
    let addr = SocketAddr::from(([127, 0, 0, 1], info.port));
    TcpStream::connect_timeout(&addr, remaining(deadline))
}

fn exchange(stream: TcpStream, token: &str, method: &str, params: Value, deadline: Instant) -> Result<Value, ApiError> {
    let io = |e: std::io::Error| {
        let code = if matches!(e.kind(), std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut) {
            "timeout"
        } else {
            "unreachable"
        };
        ApiError::new(code, e.to_string())
    };
    let mut stream = stream;
    stream.set_write_timeout(Some(remaining(deadline))).map_err(io)?;
    stream.set_read_timeout(Some(remaining(deadline))).map_err(io)?;
    let request = json!({ "token": token, "method": method, "params": params });
    stream.write_all(format!("{request}\n").as_bytes()).map_err(io)?;
    let mut line = String::new();
    BufReader::new(stream.take(MAX_ANSWER_BYTES)).read_line(&mut line).map_err(io)?;
    let answer: Value = serde_json::from_str(&line).map_err(|e| ApiError::new("unreachable", e.to_string()))?;
    match answer.get("error").filter(|e| !e.is_null()) {
        Some(error) => Err(ApiError::new(
            error["code"].as_str().unwrap_or("error"),
            error["message"].as_str().unwrap_or_default(),
        )),
        None => Ok(answer.get("result").cloned().unwrap_or(Value::Null)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_zyris_endpoint_hangs_off_the_api_base() {
        assert_eq!(zyris_url("https://attacca.cc/api/"), "wss://attacca.cc/api/zyris/v1/ws");
        assert_eq!(zyris_url("http://127.0.0.1:3000/api"), "ws://127.0.0.1:3000/api/zyris/v1/ws");
    }
}

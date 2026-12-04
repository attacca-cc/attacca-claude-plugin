//! `attacca-sidecar serve`: the one long-lived process, holding the Zyris connection.
//!
//! A Zyris connection is a TLS websocket plus a handshake, too slow to open per hook. So this
//! process holds it (kind `cli`: it serves nothing and registers no node) and answers the plugin's
//! short-lived processes (`hook`, `mcp`) over a loopback socket:
//!
//! ```text
//! attacca-sidecar serve --server wss://attacca.cc/api/zyris/v1/ws --data <dir> [--idle-secs 1800]
//! ```
//!
//! On start it binds `127.0.0.1:0` and writes `<dir>/sidecar.json` (`{port, token, pid, server}`,
//! mode 0600). A client sends one JSON line `{"token", "method", "params"}` and reads one JSON line
//! back, `{"result": …}` or `{"error": {"code", "message"}}`. Methods:
//!
//! - `status`: `{"state": "ready" | "login_required" | "enrolling", "user_code"?, "verification_uri"?, "error"?}`
//! - `login`: start the device grant when there is no credential, then answer like `status`.
//! - any name in [`TOOLS`]: forwarded as `attacca_api.<name>` with `params` untouched.
//!
//! The credential (`zc_…`) lives at `<dir>/credential.json`, mode 0600. It never expires; a server
//! that refuses it (401) makes this process delete it and go back to `login_required`. The process
//! exits after `--idle-secs` without a request; the next client starts a new one. It runs on one
//! thread: it waits on the network nearly all the time.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::Mutex;
use zyris::enroll::{EnrollRequest, Progress};
use zyris::proto::Payload;
use zyris::{ConnectError, Connection, Credential, Node, NodeKind};

/// What the enrollment asks for: recall and remember, and the project journal.
const SCOPES: [&str; 4] = ["memory:read", "memory:write", "projects:read", "projects:write"];
/// The `attacca_api` tools a client may reach through this process, and nothing else: the token
/// keeps other local users out, this keeps a leaked token from driving agents or jobs.
const TOOLS: [&str; 9] = [
    "me",
    "list_projects",
    "memory_recall",
    "memory_search",
    "memory_status",
    "memory_remember",
    "docs_list",
    "docs_read",
    "docs_append",
];
const PROGRAM: &str = "claude-code";
const CALL_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_REQUEST_BYTES: usize = 1 << 20;

enum Auth {
    LoginRequired(Option<String>),
    Enrolling { user_code: String, verification_uri: String },
    Ready(String),
}

struct Sidecar {
    server: String,
    data: PathBuf,
    token: String,
    auth: Mutex<Auth>,
    conn: Mutex<Option<Connection>>,
    touched: Mutex<tokio::time::Instant>,
}

pub fn main(args: &[String]) -> i32 {
    let arg = |name: &str| args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).cloned();
    let (Some(server), Some(data)) = (arg("--server"), arg("--data")) else {
        eprintln!("usage: attacca-sidecar serve --server <wss url> --data <dir> [--idle-secs N]");
        return 2;
    };
    let idle = Duration::from_secs(arg("--idle-secs").and_then(|s| s.parse().ok()).unwrap_or(1800));
    let runtime = match tokio::runtime::Builder::new_current_thread().enable_all().build() {
        Ok(runtime) => runtime,
        Err(e) => {
            eprintln!("attacca-sidecar: {e}");
            return 1;
        }
    };
    match runtime.block_on(run(server, PathBuf::from(data), idle)) {
        Ok(()) => 0,
        Err(e) => {
            eprintln!("attacca-sidecar: {e}");
            1
        }
    }
}

async fn run(server: String, data: PathBuf, idle: Duration) -> std::io::Result<()> {
    std::fs::create_dir_all(&data)?;
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let mut raw = [0u8; 16];
    getrandom::fill(&mut raw).map_err(std::io::Error::other)?;
    let token: String = raw.iter().map(|b| format!("{b:02x}")).collect();

    let auth = match read_credential(&data) {
        Some(c) => Auth::Ready(c.secret),
        None => Auth::LoginRequired(None),
    };
    let me = Arc::new(Sidecar {
        server: server.clone(),
        data: data.clone(),
        token: token.clone(),
        auth: Mutex::new(auth),
        conn: Mutex::new(None),
        touched: Mutex::new(tokio::time::Instant::now()),
    });
    let info = json!({
        "port": listener.local_addr()?.port(),
        "token": token,
        "pid": std::process::id(),
        "server": server,
    });
    write_private(&data.join("sidecar.json"), &info.to_string())?;

    loop {
        let deadline = *me.touched.lock().await + idle;
        tokio::select! {
            accepted = listener.accept() => {
                let Ok((stream, _)) = accepted else { continue };
                let me = me.clone();
                tokio::spawn(async move { me.serve(stream).await });
            }
            _ = tokio::time::sleep_until(deadline) => {
                if *me.touched.lock().await + idle <= tokio::time::Instant::now() {
                    break;
                }
            }
        }
    }
    // Only our own discovery file: a newer sidecar may have replaced it.
    if let Ok(text) = std::fs::read_to_string(data.join("sidecar.json")) {
        if text.contains(&token) {
            let _ = std::fs::remove_file(data.join("sidecar.json"));
        }
    }
    Ok(())
}

impl Sidecar {
    async fn serve(self: Arc<Self>, stream: TcpStream) {
        let (read, mut write) = stream.into_split();
        let mut line = String::new();
        let mut reader = BufReader::new(read).take(MAX_REQUEST_BYTES as u64);
        if reader.read_line(&mut line).await.is_err() {
            return;
        }
        let answer = match serde_json::from_str::<Value>(&line) {
            Ok(request) if request["token"].as_str() == Some(self.token.as_str()) => {
                *self.touched.lock().await = tokio::time::Instant::now();
                let method = request["method"].as_str().unwrap_or_default().to_string();
                match self.dispatch(&method, request["params"].clone()).await {
                    Ok(result) => json!({ "result": result }),
                    Err(error) => json!({ "error": error }),
                }
            }
            Ok(_) => json!({ "error": { "code": "unauthorized", "message": "bad token" } }),
            Err(e) => json!({ "error": { "code": "parse_error", "message": e.to_string() } }),
        };
        let _ = write.write_all(format!("{answer}\n").as_bytes()).await;
    }

    async fn dispatch(self: &Arc<Self>, method: &str, params: Value) -> Result<Value, Value> {
        match method {
            "status" => Ok(self.status().await),
            "login" => {
                self.login().await;
                Ok(self.status().await)
            }
            name if TOOLS.contains(&name) => self.call(name, params).await,
            other => Err(error("method_not_found", &format!("no method {other}"))),
        }
    }

    async fn status(&self) -> Value {
        match &*self.auth.lock().await {
            Auth::Ready(_) => json!({ "state": "ready" }),
            Auth::LoginRequired(why) => json!({ "state": "login_required", "error": why }),
            Auth::Enrolling { user_code, verification_uri } => json!({
                "state": "enrolling",
                "user_code": user_code,
                "verification_uri": verification_uri,
            }),
        }
    }

    /// Start the device grant: ask for a code now, so the caller can show it, and wait for the
    /// approval in the background. A login already under way or already done is left alone.
    async fn login(self: &Arc<Self>) {
        let mut auth = self.auth.lock().await;
        if !matches!(*auth, Auth::LoginRequired(_)) {
            return;
        }
        let request = EnrollRequest {
            program: PROGRAM.to_string(),
            system_hint: zyris::machine_name().unwrap_or_default(),
            platform: std::env::consts::OS.to_string(),
            scopes: SCOPES.iter().map(|s| s.to_string()).collect(),
        };
        let mut enrollment = match zyris::enroll(&self.server, request).await {
            Ok(enrollment) => enrollment,
            Err(e) => {
                *auth = Auth::LoginRequired(Some(e.to_string()));
                return;
            }
        };
        *auth = enrolling(enrollment.code());
        drop(auth);
        let me = self.clone();
        tokio::spawn(async move {
            let outcome = loop {
                match enrollment.poll().await {
                    Ok(Progress::Waiting { .. }) => {}
                    Ok(Progress::Granted(credential)) => break Ok(credential),
                    Ok(Progress::Lapsed) => match enrollment.renew().await {
                        Ok(()) => *me.auth.lock().await = enrolling(enrollment.code()),
                        Err(e) => break Err(e.to_string()),
                    },
                    Ok(Progress::Denied) => break Err("the request was declined".to_string()),
                    Err(e) => break Err(e.to_string()),
                }
                // A login nobody finishes must not keep the process alive past its idle limit.
                *me.touched.lock().await = tokio::time::Instant::now();
            };
            let next = match outcome {
                Ok(credential) => match serde_json::to_string(&credential)
                    .map_err(std::io::Error::other)
                    .and_then(|text| write_private(&me.data.join("credential.json"), &text))
                {
                    Ok(()) => Auth::Ready(credential.secret),
                    Err(e) => Auth::LoginRequired(Some(format!("could not save the credential: {e}"))),
                },
                Err(why) => Auth::LoginRequired(Some(why)),
            };
            *me.auth.lock().await = next;
        });
    }

    async fn call(&self, tool: &str, params: Value) -> Result<Value, Value> {
        let conn = self.connection().await?;
        let params = if params.is_null() { json!({}) } else { params };
        let method = format!("attacca_api.{tool}");
        match tokio::time::timeout(CALL_TIMEOUT, conn.call_raw(&method, Payload::from_json(params))).await {
            Err(_) => Err(error("timeout", "Attacca did not answer in time")),
            Ok(Err(wire)) => Err(serde_json::to_value(&wire).unwrap_or(Value::Null)),
            Ok(Ok(payload)) => payload
                .to_json()
                .map_err(|e| serde_json::to_value(&e).unwrap_or(Value::Null)),
        }
    }

    /// The live connection, dialling one when there is none. A refused credential is forgotten,
    /// on disk too, so the next session asks for a login instead of failing quietly forever.
    async fn connection(&self) -> Result<Connection, Value> {
        let mut slot = self.conn.lock().await;
        if let Some(conn) = slot.as_ref().filter(|c| !c.is_closed()) {
            return Ok(conn.clone());
        }
        let secret = match &*self.auth.lock().await {
            Auth::Ready(secret) => secret.clone(),
            _ => return Err(error("login_required", "log in to Attacca first")),
        };
        let node = Node::builder()
            .name(PROGRAM)
            .kind(NodeKind::Cli)
            .build()
            .map_err(|e| error("internal", &e.to_string()))?;
        let conn = match node.dial(&self.server, &secret).await {
            Ok(conn) => conn,
            Err(e @ (ConnectError::Unauthorized | ConnectError::Revoked)) => {
                let _ = std::fs::remove_file(self.data.join("credential.json"));
                *self.auth.lock().await =
                    Auth::LoginRequired(Some(format!("Attacca refused the saved credential: {e}")));
                return Err(error("login_required", "the saved credential was refused; log in again"));
            }
            Err(e) => return Err(error("unreachable", &e.to_string())),
        };
        // Attacca announces `attacca_api` right after the handshake; a call before that lands
        // would be `capability_not_announced`.
        for _ in 0..50 {
            if conn.has_peer_capability("attacca_api", 1) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        *slot = Some(conn.clone());
        Ok(conn)
    }
}

fn enrolling(code: &zyris::enroll::Code) -> Auth {
    Auth::Enrolling {
        user_code: code.user_code.clone(),
        verification_uri: code.verification_uri.clone(),
    }
}

fn error(code: &str, message: &str) -> Value {
    json!({ "code": code, "message": message })
}

fn read_credential(data: &Path) -> Option<Credential> {
    let text = std::fs::read_to_string(data.join("credential.json")).ok()?;
    serde_json::from_str(&text).ok()
}

/// Write a file only the owner can read, replacing it atomically.
pub fn write_private(path: &Path, text: &str) -> std::io::Result<()> {
    let tmp = path.with_extension("tmp");
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    std::io::Write::write_all(&mut options.open(&tmp)?, text.as_bytes())?;
    std::fs::rename(&tmp, path)
}

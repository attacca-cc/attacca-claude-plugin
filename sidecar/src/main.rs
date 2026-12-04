//! attacca-sidecar: everything the Attacca Claude Code plugin runs, in one small binary.
//!
//! ```text
//! attacca-sidecar hook <session-start|prompt-submit|stop>   a Claude Code hook (event on stdin)
//! attacca-sidecar mcp                                       the plugin's MCP server (stdio)
//! attacca-sidecar serve --server <wss> --data <dir>         the process holding the Zyris connection
//! ```
//!
//! `hook` and `mcp` are what Claude Code starts; they reach Attacca through `serve`, which the
//! first of them starts and which exits when idle. One native process each, instead of a Python
//! interpreter per hook and per session.

mod client;
mod hook;
mod mcp;
mod repo;
mod serve;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = match args.first().map(String::as_str) {
        Some("hook") => hook::run(args.get(1).map(String::as_str)),
        Some("mcp") => mcp::run(),
        Some("serve") => serve::main(&args[1..]),
        _ => {
            eprintln!("usage: attacca-sidecar hook <event> | mcp | serve --server <wss url> --data <dir>");
            2
        }
    };
    std::process::exit(code);
}

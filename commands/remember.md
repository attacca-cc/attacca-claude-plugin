---
description: Remember something in Attacca memory, so it comes back in later sessions
argument-hint: <the sentence to remember>
allowed-tools: mcp__plugin_attacca_attacca__memory_remember
---

Remember this in Attacca memory: $ARGUMENTS

Call the `memory_remember` MCP tool **once**, with `statement` set to "$ARGUMENTS" exactly as the
user wrote it (do not rephrase, summarise or translate it — the sentence they gave is the memory),
and then report back in one short block:

- **Stored**: the sentence, as the tool returned it in `statement`. If `redacted` is `true`, say that
  a credential in it was masked before it was saved, and show the masked sentence rather than the
  original.
- **Kind**: report the `kind` the tool returns (it is `note` unless you passed one).
- **New or repeated**: `created: true` means this is a new memory; `created: false` means the same
  sentence was already remembered and this call refreshed it. Say which, plainly — do not report a
  repeat as a second memory.
- **Where it applies**: an account note (no `project_id`) is recalled in every session; say that.

Two refusals come from the server itself and are worth their own sentence, because retrying will not
change them: a statement longer than 2,000 characters ("statement must be at most 2000 characters") and
a statement that is entirely a credential ("statement is entirely a credential; nothing was stored") —
for both, say what the server said and ask for a shorter or non-secret sentence.

If the tool refuses with `forbidden_scope`, the plugin's login was approved without `memory:write`;
say so: the user can revoke the `claude-code` credential in Attacca and approve the next login with
every scope it asks for. If the tool answers `login_required`, Attacca is not connected yet: the
code to enter is shown at session start. If the tool is unavailable at all (the MCP server is not
connected), say that and suggest `/attacca:status` rather than pretending it was saved.

Keep the reply to those few lines: the user wants to know it was kept, not to read the payload.

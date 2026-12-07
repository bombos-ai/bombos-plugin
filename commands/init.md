---
description: Send Claude Code's built-in memory on this machine to Bombos, and see what was sent
allowed-tools: Bash(sh:*), Bash(git remote get-url:*), mcp__plugin_bombos_memory__privacy_settings, mcp__plugin_bombos_memory__read_docs
---

Run:

```
sh "${CLAUDE_PLUGIN_ROOT}/hooks/bombos_python.sh" "${CLAUDE_PLUGIN_ROOT}/hooks/bombos_hook.py" --init "${CLAUDE_PLUGIN_DATA}"
```

Give that Bash call a 600000 ms timeout: with no token yet it signs the person in to Bombos in
their browser and waits up to five minutes for them. Before running it, say in one sentence that a
Bombos sign-in may open in their browser.

Show the person its whole output as it came, the sign-in address included. If it stopped, tell
them what it said and stop there.

If its output says `Signed in.`, this session's Bombos tools started before the sign-in and
cannot use it yet. Ask the person to run `/mcp` and choose Reconnect for the Bombos `memory`
and `library` servers: that takes the new sign-in, no second one is needed. Without it a new
Claude Code session picks the sign-in up by itself within a quarter of an hour. Continue below
once they reconnected; a step below that needs a Bombos tool you do not have, name and skip.

If its output says the built-in memory is still on, ask the person whether to switch it off,
so Bombos is the one memory. Only after their yes, set `"autoMemoryEnabled": false` in the
settings file the output names. If they say no, leave it.

Then tell them their past sessions are a separate step with a cost: `/bombos:backfill` shows
the estimate first and sends nothing without their yes.

Then the person's MCP connectors (their mail, drive or CRM connected to Claude). Read Bombos's
page first: `read_docs("connectors")`. List the MCP servers in your own tool list other than
Bombos's, and `read_config("connectors")` for the decisions already made. For each connector
not yet decided, ask the person in one sentence whether Bombos may keep what you read through it:
map, ignore, or decide later; write the answer to `connectors/<label>/decision`. On map, call
the connector's who-am-I tool (Microsoft 365: `get_me`) and pass that account with the
decision. Then, for each read tool that returns records and has no mapping yet
(`read_config("connectors/<label>/tools")`), call it once and write its mapping from that call;
Microsoft 365's mail tools are mapped already, so there is nothing to write for them.
For a mapped mail connector, its mailbox's side: `read_config("connectors/<label>")` names its
`connection`; read `privacy_settings(kind: "connection", key: <that connection>)` and ask the
person in one sentence whether this mailbox lands private (only they read it) or public (the
team reads it, each thread checked first), prefilled with the stored side, else private. One
setting for the whole mailbox. On their answer call `set_privacy_setting(kind: "connection",
key: <that connection>, side: <their answer>)`.

Then how this workspace is shared. Run `git remote get-url origin`; its output is the workspace key, or, when it fails, `local:`
followed by the workspace folder's absolute path. Read
`privacy_settings(kind: "workspace", key: <that key>)` and `read_docs("privacy")`. Put the
page's questionnaire to the person in their language and their words, with the stored mode
marked as their current choice (unset: Balanced with a git remote, Keep everything private
without). Then end your turn and wait for their reply: never choose for them, and send nothing
before they answered. On their answer call `set_privacy_setting(kind: "workspace", key: <that
key>, mode: <balanced, privacy_first, sharing_first or always_private>)`. When they say
something else counts as private, run the page's interview: ask for an example that counts and
one that does not, write each criterion back in their words, read them back, and call
`set_privacy_setting(kind: "workspace", key: <that key>, criteria: [...])` only on their yes.
`/bombos:private` and `/bombos:public` change one conversation later.

Then claude.ai, the same way. Read `privacy_settings()` and name every `claude-ai-project` setting
it lists (key = the project's uuid) with its side. Ask in one sentence whether the person's
claude.ai chats outside a project land private or public, prefilled with
`privacy_settings(kind: "claude-ai-project", key: "no-project")`, else public, with the same
recommendation; on their answer call `set_privacy_setting(kind: "claude-ai-project", key:
"no-project", side: <their answer>)`. A project they name by its uuid (the part after
`/project/` in its claude.ai address) is set the same way with that uuid as key; every project
is public until set. Say the Bombos browser extension's popup lists their projects by name under
"Private or public, per project".

Last, Claude chats reading Bombos memory. When the configured Bombos URL is loopback
(`localhost`, `127.0.0.1`, `::1`), claude.ai cannot reach it: claude.ai connects from
Anthropic's servers, on every client. Then point the person at the Claude Desktop extension:
`${CLAUDE_PLUGIN_ROOT}/bombos.mcpb` (give the full path; the memory image's `init` put it in the
plugin; in a plugin installed from the repository, `sh integrations/claude-desktop/build.sh`
writes it to `integrations/claude-desktop/dist/bombos.mcpb`), install it in Claude Desktop under
Settings → Extensions → Install Extension…, and enter the configured Bombos URL as the address and their
personal token (the one this plugin uses, or a new one from the Tokens page of the memory web app:
the configured Bombos URL without its `/api`, followed by `/memory/tokens`). It works in Desktop chat only; for claude.ai web or
phone the server needs a public HTTPS address in `BOMBOS_PUBLIC_URL`.

Otherwise name the connector address: the configured Bombos URL followed by `/doorway/mcp`.
Tell the person to add it in claude.ai under Settings → Connectors → Add custom connector, then
either Connect and sign in to Bombos, or add the fixed request header `Authorization: Bearer
<personal token>` with a token made on the Tokens page of the memory web app (the configured Bombos
URL without its `/api`, followed by `/memory/tokens`).

Either way, suggest switching off Claude's own memory (Settings → Capabilities) so chats use
Bombos instead.

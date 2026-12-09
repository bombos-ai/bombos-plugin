# Bombos plugin for Claude Code

Sends your Claude Code sessions to Bombos, so it learns how you work, and gives Claude Code Bombos's memory tools over MCP. Every hook (session start and end, each prompt, each subagent call before it runs, each tool result, stop, subagents, compaction) is posted as Claude Code wrote it, plus a `bombos` key with the send time, the repo's `origin` remote, the repo root (`git rev-parse --show-toplevel`, null outside a repo) and the plugin version. A message you type while Claude is mid-turn fires no prompt hook; the main session's next tool hook or stop reads it from Claude Code's transcript (from where the last one stopped reading) and carries it as `bombos.mid_turn` (`id`, `text`, `at`), so Bombos records your words in that turn. Decision: Claude Code reaches memory through hooks and MCP.

## Contents

- `.claude-plugin/plugin.json` — the plugin; asks for `url`, and takes an optional `token` (`userConfig`, stored in Claude Code's credential store). Without one, `/bombos:init` signs in.
- `hooks/bombos_signin.py` — stdlib-only: `/bombos:init`'s browser sign-in, an OAuth public client of Bombos's `<url>/doorway/oauth` (registration named "Claude Code plugin on <host>", authorization code with PKCE S256, a one-request listener on a free `127.0.0.1` port as the redirect); the minted token lands in `$CLAUDE_PLUGIN_DATA/sign-in.json` (owner-only) with its URL and is used only for that URL. `--headers <data folder>` is the MCP servers' `headersHelper`: the configured token (as the hook last kept it in `connection.json`, for the same URL), else `BOMBOS_TOKEN`, else the signed-in one; none prints `{}` and Claude Code signs the server in itself. It finds the URL in `CLAUDE_CODE_MCP_SERVER_URL`, the server's own address, which Claude Code does hand a helper, so the sign-in counts before any hook ran (version 0.19.2, issue 1436).
- `.claude-plugin/marketplace.json` — this folder is also a one-plugin marketplace named `bombos`.
- `.mcp.json` — the MCP server `memory` at `<url>/doorway/mcp`, same token through `headersHelper` (Claude Code substitutes no `${user_config.*}` into a helper and passes it no `env` block, so the helper reads the server's URL and what the sign-in and the hook keep): the Shelf tools, `ask_librarian`, `search_rules`, `remember_rule`, `remember_rule_forced`, `update_rule`, `retire_rule`, `restore_rule`, `remember_fact`, `correct_memory`; and `library` at `<url>/doorway/library/mcp`, the librarian's own reads (below); and the settings tools `read_docs`, `read_config`, `write_config`, `delete_config`.
- `agents/librarian.md` — the `librarian` subagent (below).
- `hooks/bombos_dream.py` — the dream runner (below).
- `hooks/bombos_workspace.py` and `commands/init-workspace.md` — your workspace's documents (below).
- `hooks/hooks.json` — the twelve hooks, each running the script (`PreToolUse` only for `Agent`, whose brief opens the delegation, and Bombos's own MCP tools, `mcp__plugin_bombos_.*` and a dream session's `mcp__bombos_dream__.*`, whose announcement tells Bombos which session a call belongs to; a write Bombos saw no announcement for is refused), plus the guard on `PreToolUse` for Bash, Edit, Write, MultiEdit and NotebookEdit.
- `hooks/bombos_python.sh` — every hook and the backfill command start through it: it runs the script under the first of `python3`, `python`, `py -3` that actually runs Python 3.8+ (Windows has `python`, and its `python3` is often the Store alias that runs nothing), remembers the one that worked in `$CLAUDE_PLUGIN_DATA/python`, and with none says so once and lets the turn go on. It needs a POSIX shell: on Windows that is Git Bash, which Claude Code uses for hooks when Git for Windows is installed.
- `hooks/bombos_guard.py` — the action-rule guard, stdlib only, run with `-S`. Matches the call against the cached table of your action rules in code: no network, no judge. A match denies the call once with the rule's text; the identical call again passes (Claude read the rule and judged it does not apply here) and the deny is posted with `bombos.denied_by`, so Bombos records it as a failed step. No table yet allows, with one warning per session.
- `hooks/bombos_ask.py` — makes Claude Code ask you before a forced rule save (`remember_rule_forced`) or a retire (`retire_rule`), in every permission mode including auto mode; stdlib only, no network (version 0.19.0). Every other Bombos write runs when Claude Code's own permissions let it: in auto mode, your asking for it is enough. To always be asked about one more tool, add an `ask` rule for it to your own settings (`"permissions": {"ask": ["mcp__plugin_bombos_memory__update_rule"]}`). Decision: A memory write runs when Claude Code lets it.
- `hooks/command_patterns.py` — the pattern grammar (`bash: <words>`, `path: <glob>`), a byte copy of `src/learning_loop/domain/command_patterns.py`; a test holds the two equal. Copy it over after changing the source.
- The table lives in the plugin's data folder (`$CLAUDE_PLUGIN_DATA/action-rules/`, per token and repository). The hook script refreshes it by a conditional GET of `<url>/claude-code/action-rules?repo=<remote>` (ETag, 304) on every prompt, after a Bombos rule tool ran, and after any other tool once it is a minute old; a failed fetch keeps the old table. SessionEnd forgets the session's denials.
- `hooks/bombos_hook.py` — stdlib-only Python 3: reads the hook from stdin, POSTs it to `<url>/doorway/records` as `{"client": "claude-code", "event": <the hook>}` with `Authorization: Bearer <token>`, 2 s timeout (5 s for a prompt). Bombos answers with `context` (memory's rules and handle lines found since the last hook of that thread; a prompt's answer waits up to 4 s for that prompt's own scan, so what memory has on what it names comes before Claude starts, and anything later rides the next hook); the script prints it as `additionalContext` on UserPromptSubmit, PostToolUse, PostToolUseFailure and SessionStart, and as `{"decision": "block", "reason": ...}` on Stop and SubagentStop, so Claude continues the turn with it. No context, or an unreadable answer, prints nothing. Every SessionStart (not a dream session's) also tells Claude, ahead of any context, that its memory in this session is Bombos and not Claude Code's own memory files under `~/.claude`, so "your memory" is looked up in Bombos first. Built-in memory (issue 1292): until `/bombos:init` ran on this machine (`memory-import.done` in `$CLAUDE_PLUGIN_DATA`), every SessionStart shows one line saying to run it. `--init <data folder>` is that command's work: it POSTs every memory file but `MEMORY.md` of `<config dir>/projects/*/memory/` (`CLAUDE_CONFIG_DIR`, else `~/.claude`) and the user-level `autoMemoryDirectory` to `<url>/claude-code/memory` (project folder, file name, text), prints the count per project, writes the marker only on a 2xx, and names the `autoMemoryEnabled` setting while built-in memory is still on.
- `commands/init.md` — the `/bombos:init` command: sends the built-in memory, shows what was sent, asks whether to switch built-in memory off, then asks map / ignore / later for each MCP connector of the session and writes the answers (Your connectors, below).
- `commands/backfill.md` — the `/bombos:backfill` command: runs the backfill's dry run, shows it, and sends only after your yes.
- `commands/sync.md` — the `/bombos:sync` command: pages each connection that has a sync recipe from its watermark and reads every new record (Keeping your connectors current, below).
- `commands/private.md` and `commands/public.md` — `/bombos:private` and `/bombos:public`: this conversation stays with you, or goes to your team (`set_privacy`); `/bombos:private <session id>` does it for a past session. A session lands held, readable by you alone, until it ends; then it is chosen by your word, else your workspace setting, else public with a git remote and private without. One chosen public waits a grace window (`PRIVACY_GRACE_HOURS`, 2 hours) before your team reads it; the dashboard lists it with a flip to private. `/bombos:init` and `/bombos:init-workspace` ask the workspace's side and store it (`set_privacy_setting`) as a **privacy mode** (version 0.16.0; A person sets how privacy is judged per workspace):
  - **Balanced**: Bombos shares what is clearly ordinary, keeps what is clearly sensitive, asks you the rest.
  - **Privacy first**: nothing is shared without your yes; clearly sensitive stays private silently.
  - **Sharing first**: nothing is kept from your team without your yes; clearly ordinary is shared silently.
  - **Always private**: nothing here is judged or shared.
  The **questionnaire** (the `read_docs("privacy")` page) asks a few plain questions and proposes a mode; your person-wide default (`kind: person`) is what a new workspace's question starts from. The **criteria interview** then asks what else counts as private to you here (a name, what it covers, what it does not, one or two examples), reads it back, and saves it only on your yes (`set_privacy_setting` with `criteria`, for this workspace or for every one). The judge reads your criteria beside its own list from the next sweep. The memory web app's dashboard edits the same mode and criteria.
- **A session whose extraction stopped is sent again** (version 0.19.1, issue 1300). With `--send` the backfill first asks Bombos which sessions it sent before stopped in extraction or are not in memory (their ids only) and sends those again; Bombos picks their extraction up where it failed, so nothing extracted is paid twice. The last line counts them as "picked up again". The dry run still sends nothing.
- **A session with no prompt a person typed is not sent** (version 0.17.0; rule 1 of a person sees and tunes how their conversations were judged). The hook reads the first prompt's `turnOrigin` from the transcript at its UserPromptSubmit (waiting up to a second for the row) and keeps it per session: `sdk` (a script's `claude -p`, such as an automatic reviewer) sends nothing for the whole session; `human`, or no field (older Claude Code), sends as before. A scheduled `/bombos:sync` and a dream session keep their own handling. The prompt carries the origin as `bombos.turn_origin`, and the receiver lands nothing for a session whose first prompt says `sdk`.
- `commands/backfill-mail.md` and `backfill/bombos_mail_backfill.py` — the mail history backfill from an Outlook export (below).
- `backfill/bombos_backfill.py` — the history backfill, stdlib only (below). `backfill/secret_patterns.py` is a byte copy of `src/learning_loop/domain/secret_patterns.py`; a test holds the two equal. Copy it over after changing the source.

## Install

The plugin is developed in the Bombos repository. People install it from [`bombos-ai/bombos-plugin`](https://github.com/bombos-ai/bombos-plugin), a public repository holding only copies: on every push to main that changes the plugin, the claude.ai browser extension or the Claude Desktop extension, `.github/workflows/plugin-repo.yml` writes them there with `bombos-memory plugin` (the plugin with `claude-ai-extension/` and `bombos.mcpb` inside, the same tree the standalone `init` writes into `plugin/`) and commits only when something changed. Never edit that repository by hand; the next push overwrites it. Links from this README into the Bombos repository become plain text there, since readers of the plugin repository cannot open them (`cli._unlink_outside`).

Without Bombos itself, on your own machine with your own models: the standalone deployment (standalone/README.md).

1. Add the plugin repository, [`bombos-ai/bombos-plugin`](https://github.com/bombos-ai/bombos-plugin), as a marketplace and install the plugin (an organisation can do both for everyone through Claude Code's managed settings: `extraKnownMarketplaces` and `enabledPlugins`):

```sh
claude plugin marketplace add bombos-ai/bombos-plugin
claude plugin install bombos@bombos --config url=<Bombos URL>
```

2. Start Claude Code, send one prompt (the plugin keeps the URL then), and run `/bombos:init`. It opens Bombos's sign-in in your browser (the address is printed too, for when no browser opens); sign in and allow. The personal token that mints is listed on the **Tokens** page (`<Bombos address>/memory/tokens`) as "Claude Code plugin on <your computer>"; revoke it there to sign this computer out. The hooks, the guard, the workspace sync, the backfills, the dream runner and the `memory` and `library` MCP servers all use it.

The URL is asked once, by Claude Code, when it is not set; change it with `/plugin configure bombos@bombos`. A token is optional: one set as the `token` option, or in the environment variable `BOMBOS_TOKEN` (e.g. in your settings' `env`), wins over the signed-in one; `BOMBOS_URL` stands in for the URL option. When Bombos refuses the token (revoked or expired), the next session says once to run `/bombos:init` again. There `/bombos:init` drops a refused signed-in token and signs you in again; a refused configured token it leaves for you to replace. The plugin's `memory` and `library` servers start with the session, so in the session you signed in from, `/mcp` → Reconnect gives them the sign-in; Claude Code otherwise retries a server that asked for a sign-in only after a quarter of an hour. Sign in with `/bombos:init`, not through `/mcp`'s **Authenticate**: that is Claude Code's own browser sign-in, which the Claude desktop app refuses for a Bombos at an `http://` address such as the standalone ("Refused to open sign-in URL … must be https"; the app opens `https:` sign-in addresses only, loopback included), while `/bombos:init`'s sign-in reaches the servers through the header helper.

`<Bombos URL>`:

| Where | URL |
|---|---|
| A box | `https://app.<env>.bombos.ai/api` (prod `https://app.bombos.ai/api`) |
| Local, through the dev SPA | `http://localhost:4200/api` |
| Standalone, on your machine | `http://127.0.0.1:8765/api` (`<BOMBOS_PUBLIC_URL>/api`) |

## Bombos memory in claude.ai chats

claude.ai can read and write Bombos memory as a custom connector, so a chat answers from what Bombos learned instead of from Claude's own memory. In claude.ai: **Settings → Connectors → Add custom connector**, address `<Bombos URL>/doorway/mcp` (e.g. `https://app.bombos.ai/api/doorway/mcp`), then either **Connect** and sign in to Bombos (OAuth), or, under **Request headers**, add `Authorization: Bearer <your personal token>` as a fixed header. Signing in makes a personal token named after the connector ("claude.ai connector"), listed and revoked on the Tokens page (`/memory/tokens`) like any other. Switch off claude.ai's own memory (Settings → Capabilities) so chats use Bombos. claude.ai reaches a connector from Anthropic's servers, so the address must be public HTTPS: a standalone server on `localhost` is not reachable (set `BOMBOS_PUBLIC_URL` to a public address, and see standalone/README.md). For Claude Desktop's chat, a standalone server on `localhost` works through the Bombos memory Desktop extension.

## Your past sessions

`/bombos:backfill [--since YYYY-MM-DD] [--project PATH] [--max-sessions N]`, or the script itself (`python3 backfill/bombos_backfill.py`, the same flags). It reads the session files Claude Code keeps on your machine (`<config dir>/projects/*/*.jsonl` and each session's `subagents/`; `--root` adds another folder), turns each into the hooks the plugin would have posted, at the times the file holds, and sends them to `<url>/doorway/records` (`{"client": "claude-code", "conversation": <a part>}`), one session at a time in parts of at most 4 MiB or 500 hooks. Bombos lands them as it lands live hooks, keyed by Claude Code's own ids: a session sent twice, or sent and resumed later, is one conversation, and a session already in Bombos (every turn of it closed there) is skipped. Your files never leave your machine; only the hooks do, with your token. They land in your workspace's memory, as live sessions do. Sessions written to in the last hour are left to their live hooks; a session sent before and unchanged since is passed over, and so is a dream session (one whose folder lies under `$CLAUDE_PLUGIN_DATA/dream/`): it is the dreamer's work, never your words, and Bombos refuses one sent anyway. A session no person typed a prompt in (each prompt `turnOrigin: sdk`, a script's `claude -p`) is passed over too.

**Spending is yours to decide.** Without `--send` nothing is sent: the dry run prints how many sessions, requests and characters it would send, an estimate of extracting them ($5.68 per million characters, between $2.7 and $7.2 depending on the sessions) plus judging their turns, and how many values it would scrub by kind. Every run, dry or sent, appends one line to `ledger.jsonl` in `$CLAUDE_PLUGIN_DATA/backfill/` (else `~/.bombos/backfill/`), beside `sent.json`, the sessions sent whole. A run stopped halfway is resumed by running it again.

**Bombos goes on learning from your live sessions meanwhile.** Backfilled conversations wait behind live ones for extraction. But after a large backfill the first sweeps judge the backlog: live turns' judging waits behind it until the backlog is through.

**Secrets.** Before anything is sent, and again in Bombos before anything is recorded (live hooks too), values shaped like a secret are replaced by a marker naming their kind (`[secret:password assignment]`): private key blocks; Anthropic, OpenAI-style, GitHub, AWS, Google, Slack and Bombos keys and tokens; JWTs; `Bearer` headers; a password in a URL (`postgres://user:pw@host`); `--password` and `--token` flags; and `password`, `token`, `secret`, `api_key` assignments whose value is a plain literal (`PASSWORD=...`, `"token": "..."`); an assignment whose value is code (`settings.admin_password`, `rows[0]`, a path, `${DB_PASSWORD:?...}`, a regex or sed expression, an ellipsis) is left alone. Ids, file paths and the plugin's `bombos` key are never touched, except the mid-turn messages it carries, which are your words and scrubbed like them. The patterns cannot catch a secret pasted as bare prose ("the password is correct horse battery staple"), a value shorter than eight characters in an assignment, an assigned password holding a slash, backslash or bracket or two words joined by a dot, or a key format they do not know.

URL and token: Claude Code hands the install's `url` and `token` to hook processes only, not to the shell a command runs in. So the hook keeps both in `connection.json` in the plugin's data folder (`$CLAUDE_PLUGIN_DATA`, owner-only), and the command passes that folder to the backfill; with no token configured, the one `/bombos:init`'s sign-in kept there for the same URL is used. Outside the command, set `BOMBOS_URL` and `BOMBOS_TOKEN`, or pass `--url` and `--token-file <file>`. Without them, `--send` stops and says so. A `localhost` URL is sent to `127.0.0.1`: the standalone container publishes on IPv4 only, and on Windows the refused IPv6 attempt costs two seconds a request.

## Your mail history

`/bombos:backfill-mail <export file> --since YYYY-MM-DD`, or the script itself (`python3 backfill/bombos_mail_backfill.py <file> --since <date> [--send]`). Decision: rule 16 of what Claude reads through an MCP connector lands as its records.

**Exporting.** Classic Outlook for Windows: File > Open & Export > Import/Export > Export to a file > Outlook Data File (.pst), pick the mailbox, include subfolders. Outlook for Mac: File > Export > Outlook for Mac Archive (.olm), mail only is enough. The new Outlook for Windows and Outlook on the web cannot export a mailbox; use classic Outlook or a Mac.

**What it reads.** An OLM is read with Python alone. A PST needs `libpff-python` (`python3 -m pip install libpff-python`, wheels for Linux, Windows and macOS); without it the command says so and stops. It keeps the mails sent from `--since` to the export's newest (other items in a PST, such as appointments and contacts, are passed over), and makes one mail per message: Message-ID (none: sent empty, Bombos keys it by a hash of sender, sent time and subject), sender, to, cc, bcc, sent and received time, subject, HTML and plain body, In-Reply-To and References (Bombos threads by these), the folder, PST's Exchange conversation id when present, and the attachments. A non-inline attachment carries its text for txt, md, csv, html, json, xml and docx; a pdf or any other format carries its name, type and size only, and an inline image nothing more. Every string but the ids is scrubbed with the session backfill's patterns (Secrets, above).

**Dry run by default.** Without `--send` it prints the mails, the attachments, the characters, the estimated extraction cost (the session backfill's rate) and the values it would scrub, by kind, and appends a `"kind": "mail"` line to the same `ledger.jsonl`. `--send` posts the mails in sent-time order, in parts of at most 4 MiB or 500 mails, to `<url>/claude-code/mail-history` with your token, found as the session backfill finds it. A mail Bombos already has (read through Claude's Outlook connector, or sent before) lands once; running it again is safe. The request body is documented in the script's docstring.

## Your connectors

What Claude reads through your other MCP connectors (Outlook mail first) can land in Bombos, if you say so, per connector: map (Bombos keeps it), ignore (never) or later. `/bombos:init` asks for each; a connector you have not decided makes Claude ask you once when it first uses it in a session (the hook adds a note to the tool's answer; the tool's own output is never changed). On map, Claude reads your account with the connector's who-am-I tool and writes a mapping for each read tool that returns records; Microsoft 365's mail tools are mapped already. Deleting a connector's connection tells you first how many records and facts it removes. Decision: what Claude reads through an MCP connector lands as its records; how the settings work: `read_docs("index")` in Claude Code.

## Keeping your connectors current

By default Bombos keeps only what Claude reads through a connector in your normal work. To keep one current (new mail every morning), ask Claude to set up a sync for it: Claude tells you the first window and its estimated cost, and after your yes writes a sync recipe (`read_docs("sync")`). Then schedule the sync on your machine; it runs Claude Code headless on the Haiku model, which reads through your claude.ai connectors as you do. A headless run cannot ask you to allow a tool, so the line names the connector's two read tools; Claude gives you the line with their full names (`mcp__claude_ai_Microsoft_365__outlook_email_search,mcp__claude_ai_Microsoft_365__read_resource` for Outlook) when it writes the recipe:

```
claude -p "/bombos:sync" --model haiku --allowedTools "<start tool>,<read tool>" < /dev/null
```

A sync session lands records and nothing else (no thread in your history, no context). Bombos itself checks that a run paged to the end and read every listed record; only then does the next run start from this run's start. An interrupted run is repeated in full next time, and nothing lands twice. Each run logs one ledger line (records, characters, estimated cost) in Bombos's log.

**Linux or macOS (cron).** `crontab -e`, then a line such as, every day at 06:00:

```
0 6 * * * cd "$HOME" && claude -p "/bombos:sync" --model haiku --allowedTools "<start tool>,<read tool>" < /dev/null >> "$HOME/.bombos-sync.log" 2>&1
```

cron runs with a short `PATH`; if `claude` is not found, use its full path (`command -v claude`). On macOS, give `cron` Full Disk Access if your home folder refuses it.

**Windows (Task Scheduler).** In PowerShell:

```
$action = New-ScheduledTaskAction -Execute "claude" -Argument '-p "/bombos:sync" --model haiku --allowedTools "<start tool>,<read tool>"' -WorkingDirectory $HOME
$trigger = New-ScheduledTaskTrigger -Daily -At 6am
Register-ScheduledTask -TaskName "Bombos sync" -Action $action -Trigger $trigger
```

Use the full path of `claude` (`(Get-Command claude).Source`) if the task cannot find it. The task runs only while you are signed in, which the claude.ai connectors need anyway.

## Approving changes

`write_config` and `delete_config` always ask you, like the rule changes below; your yes is your approval.

## Your workspace's documents

The text a team already wrote in a workspace (CLAUDE.md, READMEs, guides) lands in Bombos with its content, in the tenant's shared memory, as records of the `git` connector keyed `<repository key>/<path>`. `/bombos:init-workspace` (`commands/init-workspace.md`, `hooks/bombos_workspace.py`) proposes the selection with its document count, size and estimated extraction cost, and writes and sends only after your yes; a change first writes the settings file for editing; "not here" declines the workspace (kept in `$CLAUDE_PLUGIN_DATA/workspace/declined.json`, never in the repo). Until one of those, every session start there says so in one line.

- **Selection:** `.bombos/settings.json` at the workspace root (the git top level, else the session's folder): `include` and `exclude` globs (`**` any folders), `max_kb` (default 200), `branch`, and a `workspace` id. The default takes non-code text (`.md`, `.mdx`, `.txt`, `.rst`, READMEs, AGENTS.md) and leaves out changelogs, licences, vendored and build folders. The file in your working copy applies at once.
- **Version:** a repository with `origin` is read from origin's default branch as last fetched (`origin/HEAD`, else `origin/main`, `origin/master`), never your working copy or your branch; one without a remote from its local default branch, under `workspace/<id>`; a folder without git from disk. The plugin never fetches. Non-UTF-8 files and submodules are left out.
- **Updates:** at session start, after a Bash command naming `git` or `gh`, after an Edit or Write of the settings file, and at session end, the hook starts the sync detached. It compares content hashes with what Bombos holds (`POST <url>/claude-code/documents/plan`) and sends the difference in batches of at most 1 MB (`POST <url>/claude-code/documents`), files that left the selection as `gone`. A clone behind what Bombos holds sends nothing. You see one line: `Bombos: 3 documents are being updated in Bombos.` Each outcome is a line in `$CLAUDE_PLUGIN_DATA/workspace/sync.log`; a failed or refused send is logged and repeated at the next sync.

## Dreaming on your machine

At the end of every session that is not itself a dream, the hook starts the dream runner (`hooks/bombos_dream.py`) detached and returns at once. The runner asks Bombos for dreaming work (`POST <url>/doorway/dreams/claim` with `{"client": "claude-code"}`, which also tells Bombos your plugin can dream): a thread of yours worth a dreamer, or a tidy of rules and facts. For each item it runs a headless Claude Code session:

```
claude -p --session-id <id> --model <opus|sonnet> --system-prompt-file <prompt> --mcp-config <config> --strict-mcp-config --tools "" --allowedTools mcp__bombos_dream --permission-mode dontAsk
```

The claim names a tier (`large` for a dream, `medium` for a tidy); the runner maps it to `opus` or `sonnet`.

with the opening on stdin, from `$CLAUDE_PLUGIN_DATA/dream/sessions/<id>/`, with `BOMBOS_DREAM=<claim>`, Claude Code's auto-memory off and the person's own session's variables (`CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, its SSE port and the like) left out, so it runs as a session of its own. The config names one MCP server, `bombos_dream` at `<url>/doorway/dream/mcp` with your token and the claim; the session has that server's tools and no built-in tool. Its hooks carry `bombos.dream`, so Bombos lands it as the dreamer's thread, not as your words; it shows no init line, fetches no action rules and starts no runner. The runner claims again until Bombos has nothing (204), at most three items per start, one runner per install at a time (`dream/runner.lock`; a lock left by a runner that died is taken over). Each step goes to `$CLAUDE_PLUGIN_DATA/dream/runner.log`; a failure (no `claude` on PATH, a signed-out subscription, a session past 45 minutes) is logged with its cause and ends the runner. A runner the hook cannot start (its Python gone) says so in the same log. Bombos sends the work of a broken runner back to its server.

**What it costs: your Claude subscription.** Dream and tidy sessions run on your own Claude Code login and count against its usage, like any session of yours; Bombos pays nothing for them. A tidy question it cannot settle alone is put to you in your next session.

## The librarian

The `librarian` subagent answers a composite question about what Bombos remembers (people, organisations, projects, facts and where each came from) on your subscription, with the brief Claude gives it. Its tools are the eleven reads of the `library` server (`find_entities`, `facts_on`, `fact_neighbours`, `provenance`, `tensions`, `path`, `similar_facts`, `similar_passages`, `open_span`, `document_versions`, `conversations`) and the main server's Shelf reads. A plugin's subagent cannot declare its own MCP server (Claude Code ignores `mcpServers` in a plugin agent's frontmatter), so the library endpoint is the plugin's second server in `.mcp.json`: the main session sees its tools too.

## Approving rule changes

`remember_rule_forced`, `update_rule`, `retire_rule` and `restore_rule` always ask you in Claude Code's permission prompt, whatever your permission mode; your yes there is your approval in Bombos. Do not add them to an allow list. A rule you are not a holder of (you did not state it, it is not yours, you are no admin) is refused with its holders named, however you answer.

## When Bombos is down

The hook never blocks or fails your turn: it always exits 0. If Bombos cannot be reached, refuses the token, answers a server error, or the plugin is not set up, you see one warning line (`systemMessage`) per session per kind of problem. Claude Code drops that line on PreCompact, PostCompact, SessionEnd and StopFailure, so a warning waits for the next hook that shows it. Hooks sent while Bombos was down are lost; the backfill can send those sessions again once it is back.

## Check

```sh
claude plugin validate ./integrations/claude-code   # in the plugin repository: claude plugin validate .
```

Tests: `tests/integrations/test_claude_code_hook_script.py` (the script), `tests/integrations/test_claude_code_guard.py` (the guard, the grammar, the table refresh, the no-match timing), `tests/bff/test_claude_code_door.py` (the BFF door), `tests/integrations/test_claude_code_backfill_client.py` (the backfill), `tests/integrations/test_claude_code_dream_runner.py` (the dream runner and its start), `tests/integrations/test_claude_code_mail_backfill.py` (the mail backfill, on `tests/fixtures/mail_export/`), `tests/learning_loop/test_claude_code_history.py` (its landing), `tests/learning_loop/test_claude_code_mcp.py` and `test_claude_code_mcp_live.py` (the MCP server).

The two servers are named `memory` and `library` so Claude Code labels their calls "Bombos Memory" and "Bombos Library" (it shows a plugin tool as plugin, then server; a server named `bombos` read "Bombos Bombos"). Their tools are `mcp__plugin_bombos_memory__*` and `mcp__plugin_bombos_library__*`; Bombos recognises its own calls by the `mcp__plugin_bombos_` prefix.

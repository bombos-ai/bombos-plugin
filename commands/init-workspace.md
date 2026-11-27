---
description: Choose which documents of this workspace Bombos keeps for your team, and send them
allowed-tools: Bash(sh:*), Bash(git remote get-url:*), mcp__plugin_bombos_memory__privacy_settings, mcp__plugin_bombos_memory__read_docs
---

First how this workspace is shared, before anything is sent: the documents land on the side it sets.
Run `git remote get-url origin`; its output is the workspace key, or, when it fails, `local:`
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

Then run:

```
sh "${CLAUDE_PLUGIN_ROOT}/hooks/bombos_python.sh" "${CLAUDE_PLUGIN_ROOT}/hooks/bombos_workspace.py" --propose "${CLAUDE_PLUGIN_DATA}"
```

Show the person its whole output as it came. If it stopped, tell them what it said and stop
there.

Then ask in one sentence: send these, change something first, or not for this workspace.

- Yes: run the same command with `--apply` in place of `--propose` and show its line.
- A change: run it with `--write`, edit `.bombos/settings.json` at the workspace root as they
  asked (`documents.include`, `exclude`, `max_kb`, `branch`), then run `--propose` again and ask
  again.
- Not for this workspace: run it with `--decline`. Nothing is sent and the session-start line
  stops.

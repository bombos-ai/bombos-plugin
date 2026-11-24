---
description: Choose which documents of this workspace Bombos keeps for your team, and send them
allowed-tools: Bash(sh:*), Bash(git remote get-url:*), mcp__plugin_bombos_memory__privacy_settings
---

First the workspace's side, before anything is sent: the documents land on the side you set.
Run `git remote get-url origin`; its output is the workspace key, or, when it fails, `local:`
followed by the workspace folder's absolute path. Read
`privacy_settings(kind: "workspace", key: <that key>)`. Ask the person in one sentence whether
this workspace's conversations and documents land private (only they read them) or public (the
team reads them), prefilled with the stored side, else public with a git remote and private
without. Say: "we recommend public wherever you can live with it; the privacy check catches the
sensitive conversations". Then end your turn and wait for their reply: never choose a side for
them, and send nothing before they answered. On their answer call `set_privacy_setting(kind: "workspace", key:
<that key>, side: <their answer>)`. `/bombos:private` and `/bombos:public` change one
conversation later.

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

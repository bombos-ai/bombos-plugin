---
description: Send your past Claude Code sessions to Bombos, after showing what it costs
argument-hint: "[--since YYYY-MM-DD] [--project PATH] [--max-sessions N]"
allowed-tools: Bash(sh:*)
---

Run the backfill's dry run with the person's selection; it sends nothing:

```
sh "${CLAUDE_PLUGIN_ROOT}/hooks/bombos_python.sh" "${CLAUDE_PLUGIN_ROOT}/backfill/bombos_backfill.py" --plugin-data "${CLAUDE_PLUGIN_DATA}" $ARGUMENTS
```

Show the person its whole output as it came: the sessions, the requests, the characters, the
estimated cost and the values it would scrub. Then ask whether to send these sessions. The cost
is theirs to accept; do not send on your own judgement, and do not send if they say no or change
the selection (run the dry run again with the new selection instead).

Only after their yes, run the same command with `--send` added. If it stops on a missing URL
or token, tell the person what it said. Report the last line of the send's output.

---
description: Send your mail history from an Outlook export to Bombos, after showing what it costs
argument-hint: "<export.pst | export.olm> --since YYYY-MM-DD"
allowed-tools: Bash(sh:*)
---

Run the mail backfill's dry run on the person's export and cutoff; it sends nothing:

```
sh "${CLAUDE_PLUGIN_ROOT}/hooks/bombos_python.sh" "${CLAUDE_PLUGIN_ROOT}/backfill/bombos_mail_backfill.py" --plugin-data "${CLAUDE_PLUGIN_DATA}" $ARGUMENTS
```

If it stops saying a PST needs `libpff-python`, tell the person the install line it printed and
stop. Otherwise show the person its whole output as it came: the mails, the attachments, the
characters, the estimated cost and the values it would scrub. Then ask whether to send these
mails. The cost is theirs to accept; do not send on your own judgement, and do not send if they
say no or change the cutoff (run the dry run again with the new cutoff instead).

Only after their yes, run the same command with `--send` added. If it stops on a missing URL or
token, or on Bombos refusing a part, tell the person what it said. Report the last line of the
send's output.

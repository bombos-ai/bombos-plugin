"""Claude Code pre-tool hook: always ask the person before a forced rule save or a retire.

Every other Bombos write runs when Claude Code's own permission layer lets it: its prompt, an
allow rule, or auto mode reading the person's request. These two are asked about whatever the
mode, because a forced save overrides the check that refused the rule and a retire stops a rule
holding for everyone it binds. Plugins cannot ship auto-mode or permission rules, so this hook is
the plugin's one way to set that default (docs/adr/2026-12-07-a-memory-write-runs-when-claude-code-lets-it.md).

Standard library only, run with ``-S``; no network, so it asks even when Bombos is unreachable.
"""

from __future__ import annotations

import json
import sys

ALWAYS_ASK = {
    "remember_rule_forced": "Bombos: save this rule even though it collides with others?",
    "retire_rule": "Bombos: stop this rule holding for everyone it binds?",
}


def main() -> int:
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    tool = str(payload.get("tool_name") or "").rsplit("__", 1)[-1]
    reason = ALWAYS_ASK.get(tool)
    if reason is None:
        return 0
    decision = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "ask",
        "permissionDecisionReason": reason,
    }
    print(json.dumps({"hookSpecificOutput": decision}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Claude Code pre-tool guard: deny a Bash, Edit or Write call a Bombos action rule matches, once.

Standard library only, run with ``-S``. Reads the cached action-rule table the hook script
keeps fresh (``bombos_hook.py``) and matches the call in code (``command_patterns.py``): no
network and no judge on the path where nothing matches. A match denies the call with the rule's
text and remembers it for the session; the identical retry passes. Only a deny posts, the
original payload plus ``bombos.denied_by``, so Bombos records the call as denied by the rule.
A missing or unreadable table allows, with one warning per session.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import bombos_signin as signin
from command_patterns import GUARDED_TOOLS, matching_rows, normalised_call, repository

SCHEMA = 1
POST_TIMEOUT = 2.0
RECORDS_PATH = "/doorway/records"
CLIENT = "claude-code"
RULES_MISSING = (
    "Bombos: your action rules are not loaded, so this session's commands are not checked "
    "against them."
)


def setting(option: str, env: str) -> str:
    return (os.environ.get(f"CLAUDE_PLUGIN_OPTION_{option}") or os.environ.get(env) or "").strip()


def data_dir() -> Path:
    """The plugin's data folder; a temp folder when Claude Code sets none (``--plugin-dir``)."""
    given = os.environ.get("CLAUDE_PLUGIN_DATA")
    return Path(given) if given else Path(tempfile.gettempdir()) / "bombos-plugin-data"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def table_path(token: str, remote: str | None) -> Path:
    return data_dir() / "action-rules" / f"{_sha(token)[:12]}-{_sha(remote or '')[:12]}.json"


def denied_path(session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c == "-") or "nosession"
    return data_dir() / "denied" / f"{safe}.json"


def write_json(path: Path, value: object) -> None:
    """Write through a temp file and a rename, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as out:
        json.dump(value, out)
    os.replace(temp, path)


def _warn_once(session_id: str) -> None:
    safe = "".join(c for c in session_id if c.isalnum() or c == "-") or "nosession"
    marker = Path(tempfile.gettempdir()) / f"bombos-hook-{safe}-rules"
    if marker.exists():
        return
    marker.touch()
    print(json.dumps({"systemMessage": RULES_MISSING}))


def _rows(token: str, remote: str | None) -> list[dict] | None:
    try:
        cached = json.loads(table_path(token, remote).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get("schema") != SCHEMA:
        return None
    rows = cached.get("rows")
    return rows if isinstance(rows, list) else None


def _post(payload: dict, url: str, token: str) -> None:
    """Tell Bombos the call was denied; never blocks the deny (fail open)."""
    request = urllib.request.Request(
        f"{url}{RECORDS_PATH}",
        data=json.dumps({"client": CLIENT, "event": payload}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with contextlib.suppress(urllib.error.URLError, TimeoutError, OSError):
        urllib.request.urlopen(request, timeout=POST_TIMEOUT).close()


def main() -> int:
    # Claude Code writes UTF-8 whatever the console's code page; Windows reads cp1252.
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    tool = str(payload.get("tool_name") or "")
    if tool not in GUARDED_TOOLS:
        return 0
    token = setting("TOKEN", "BOMBOS_TOKEN") or signin.stored_token(
        Path(os.environ["CLAUDE_PLUGIN_DATA"]) if os.environ.get("CLAUDE_PLUGIN_DATA") else None,
        setting("URL", "BOMBOS_URL").rstrip("/"),
    )
    if not token:
        return 0  # the hook script warns that the plugin is not set up
    session_id = str(payload.get("session_id") or "")
    root, remote = repository(str(payload.get("cwd") or ""))
    rows = _rows(token, remote)
    if rows is None:
        _warn_once(session_id)
        return 0
    tool_input = payload.get("tool_input") or {}
    matched = matching_rows(rows, tool, tool_input, root)
    if not matched:
        return 0
    call = normalised_call(tool, tool_input)
    keys = {_sha(f"{row['handle']}\0{call}") for row in matched}
    memory = denied_path(session_id)
    try:
        denied = set(json.loads(memory.read_text()))
    except (OSError, ValueError):
        denied = set()
    if keys <= denied:
        return 0
    write_json(memory, sorted(denied | keys))
    reasons = "\n".join(f'Bombos rule "{row["name"]}": {row["sentence"]}' for row in matched)
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"{reasons}\nIf it does not apply here, run the identical call again."
                    ),
                }
            }
        )
    )
    sys.stdout.flush()
    url = setting("URL", "BOMBOS_URL").rstrip("/")
    if url:
        payload["bombos"] = {
            "sent_at": datetime.now(UTC).isoformat(),
            "repo_remote": remote,
            "repo_root": root,
            "denied_by": [row["handle"] for row in matched],
        }
        _post(payload, url, token)
    return 0


if __name__ == "__main__":
    sys.exit(main())

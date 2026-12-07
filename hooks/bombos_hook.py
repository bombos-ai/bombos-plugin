"""Claude Code hook: send the hook's payload to Bombos as it came, plus a ``bombos`` key.

Standard library only. Never blocks or fails Claude's turn: every outcome exits 0. When Bombos
cannot be reached or refuses, the person sees one warning per session per kind of failure.
When Bombos answers with ``context`` (memory's rules and handle lines), stdout carries it as
the event's one JSON object; with none, stdout stays empty.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import bombos_guard as guard
import bombos_signin as signin
import bombos_workspace as workspace
from command_patterns import common_dir, repository

PLUGIN_VERSION = "0.19.1"
POST_TIMEOUT = 2.0
RECORDS_PATH = "/doorway/records"
CLIENT = "claude-code"
# Claude Code kills a hook at its timeout and discards what it printed. A prompt's hook makes
# two requests (the hook itself, then the action-rule table); each at its own 2 s, behind a slow
# interpreter start, ran past that on Windows. So the script as a whole has one budget, and a
# request gets what is left of it.
BUDGET = 3.0
# A prompt's answer waits up to 4 s for its own memory scan (the receiver's PROMPT_SCAN_WAIT);
# its request gets a second more for the network, and the script another for the table.
PROMPT_POST_TIMEOUT = 5.0
PROMPT_BUDGET = 6.0
_STARTED = time.monotonic()


def _for_prompt() -> None:
    global BUDGET, POST_TIMEOUT
    BUDGET, POST_TIMEOUT = PROMPT_BUDGET, PROMPT_POST_TIMEOUT


def _left() -> float:
    return BUDGET - (time.monotonic() - _STARTED)


def _request_timeout() -> float:
    return max(0.1, min(POST_TIMEOUT, _left()))


GIT_TIMEOUT = 0.5

# Events whose systemMessage Claude Code drops: a warning there would be spent unseen,
# so the marker waits for an event that shows it.
SILENT_EVENTS = frozenset({"PreCompact", "PostCompact", "SessionEnd", "StopFailure"})

ADDITIONAL = frozenset({"UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "SessionStart"})
CONTINUED = frozenset({"Stop", "SubagentStop"})

WARNINGS = {
    "config": "Bombos: plugin not set up (no URL, or not signed in). Run /bombos:init; until "
    "then sessions are not sent to Bombos.",
    "unreachable": "Bombos: cannot reach {url}. This session is not being sent to Bombos.",
    "refused": "Bombos: your token was refused (revoked or expired). Run /bombos:init to sign "
    "in again.",
    "server": "Bombos: the server answered {status}. This session may not land in Bombos.",
    "agent_file": "Bombos: cannot read the agent definition {path} ({error}). A subagent "
    "defined there is recorded as Claude Code itself.",
}


def _setting(option: str, env: str) -> str:
    return (os.environ.get(f"CLAUDE_PLUGIN_OPTION_{option}") or os.environ.get(env) or "").strip()


def _token(url: str) -> str:
    """The plugin's token option, else ``BOMBOS_TOKEN``, else the token /bombos:init's sign-in
    kept for this URL."""
    return _setting("TOKEN", "BOMBOS_TOKEN") or signin.stored_token(_plugin_data(), url)


def _ipv4_loopback(url: str) -> str:
    """``localhost`` names IPv6 first and the standalone container publishes on IPv4 only;
    on Windows the refused IPv6 attempt costs two seconds of every request."""
    for scheme in ("http://", "https://"):
        rest = url[len(scheme) :]
        if url.startswith(scheme) and (
            rest == "localhost" or rest.startswith(("localhost:", "localhost/"))
        ):
            return f"{scheme}127.0.0.1{rest[len('localhost') :]}"
    return url


CONNECTION_FILE = "connection.json"


def _keep_connection(url: str, token: str) -> None:
    """Claude Code hands the plugin's url and token to hook processes only. The backfill runs
    in Claude's own shell, so the hook leaves them where the backfill command looks: the
    plugin's data folder, readable by the owner alone."""
    data = _plugin_data()
    if data is None:
        return
    path = data / CONNECTION_FILE
    text = json.dumps({"url": url, "token": token})
    # A lost write only leaves the backfill asking for --url and --token-file.
    with contextlib.suppress(OSError):
        if path.exists() and path.read_text() == text:
            return
        data.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(text)
        path.chmod(0o600)


def _git(cwd: str | None, *args: str) -> str | None:
    if not cwd:
        return None
    try:
        done = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
            **workspace.NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip() or None


def _warn_once(session_id: str, event: str, kind: str, **fields: object) -> None:
    if event in SILENT_EVENTS:
        return
    safe = "".join(c for c in session_id if c.isalnum() or c == "-") or "nosession"
    marker = Path(tempfile.gettempdir()) / f"bombos-hook-{safe}-{kind}"
    if marker.exists():
        return
    marker.touch()
    print(json.dumps({"systemMessage": WARNINGS[kind].format(**fields)}))


def _defined_name(path: Path) -> str:
    """The ``name:`` of an agent definition's frontmatter, else the file's stem."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            key, _, value = line.partition(":")
            if key.strip() == "name" and value.strip():
                return value.strip().strip("\"'")
    return path.stem


def _defines(folder: Path, name: str, session_id: str, event: str) -> bool:
    for path in sorted(folder.rglob("*.md")) if folder.is_dir() else ():
        try:
            if _defined_name(path) == name:
                return True
        except (OSError, UnicodeDecodeError) as error:
            _warn_once(session_id, event, "agent_file", path=path, error=error)
    return False


def agent_definition(
    agent_type: str, cwd: str | None, session_id: str = "", event: str = ""
) -> dict | None:
    """Where the definition of the subagent ``agent_type`` lives, as Claude Code resolves it: a
    ``plugin:agent`` name is the plugin's; else the project's ``.claude/agents`` (the session's
    folder, then its repository root), else the person's own under the config folder. None for
    a built-in helper or the compactor, which have no definition file."""
    if not agent_type:
        return None
    plugin, colon, _ = agent_type.partition(":")
    if colon and plugin:
        return {"name": agent_type, "origin": "plugin", "plugin": plugin}
    projects = []
    if cwd:
        projects.append(Path(cwd))
        root = _git(cwd, "rev-parse", "--show-toplevel")
        if root and Path(root) != Path(cwd):
            projects.append(Path(root))
    for project in projects:
        if _defines(project / ".claude" / "agents", agent_type, session_id, event):
            return {"name": agent_type, "origin": "workspace"}
    if _defines(_config_dir() / "agents", agent_type, session_id, event):
        return {"name": agent_type, "origin": "person"}
    return None


def _round_trip_file(session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c == "-") or "nosession"
    return Path(tempfile.gettempdir()) / f"bombos-hook-{safe}-round-trip"


def _last_round_trip(session_id: str) -> float | None:
    """The previous call's POST round trip in this session; each hook is a fresh process, so
    it measures its own and the next one reports it."""
    try:
        return float(_round_trip_file(session_id).read_text())
    except (OSError, ValueError):
        return None


MID_TURN_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure", "Stop"})


def _offset_file(session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c == "-") or "nosession"
    return Path(tempfile.gettempdir()) / f"bombos-hook-{safe}-transcript-offset"


def _queued(entry: object) -> dict | None:
    """A person's message typed while the turn ran, as Claude Code's transcript holds it."""
    if not isinstance(entry, dict) or entry.get("type") != "attachment":
        return None
    att = entry.get("attachment")
    if not (
        isinstance(att, dict)
        and att.get("type") == "queued_command"
        and att.get("commandMode") == "prompt"
        and (att.get("origin") or {}).get("kind") == "human"
        and att.get("source_uuid")
        and isinstance(att.get("prompt"), str)
    ):
        return None
    return {
        "id": att["source_uuid"],
        "text": att["prompt"],
        "at": att.get("timestamp") or entry.get("timestamp"),
    }


def _mid_turn(payload: dict) -> tuple[list[dict], int | None]:
    """The person's messages Claude Code absorbed into the running turn since the last read,
    and the offset to leave once Bombos has taken them: no UserPromptSubmit fires for them,
    only the transcript holds them. Read from the byte offset the session's previous
    delivered hook left."""
    path = payload.get("transcript_path")
    if not path:
        return [], None
    marker = _offset_file(str(payload.get("session_id") or ""))
    try:
        start = int(marker.read_text())
    except (OSError, ValueError):
        start = 0
    # The transcript is Claude Code's file, not ours: missing or unreadable, the hook still
    # sends its event, and the messages wait for a hook that can read it.
    try:
        with open(path, "rb") as transcript:
            if start > os.fstat(transcript.fileno()).st_size:
                start = 0
            transcript.seek(start)
            chunk = transcript.read()
    except OSError:
        return [], None
    whole = chunk[: chunk.rfind(b"\n") + 1]  # a line still being written waits for the next
    found = []
    for line in whole.splitlines():
        try:
            message = _queued(json.loads(line))
        except ValueError:
            continue
        if message is not None:
            found.append(message)
    return found, start + len(whole)


def _origin_file(session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c == "-") or "nosession"
    return Path(tempfile.gettempdir()) / f"bombos-hook-{safe}-origin"


SYNC_PROMPT = "/bombos:sync"
# Claude Code may write the prompt's row a moment after its UserPromptSubmit hook starts.
ORIGIN_WAIT = 1.0
HEAD_BYTES = 1 << 20


def _first_prompt(path: str) -> dict | None:
    """The session's first prompt row in Claude Code's transcript: a ``user`` row of the main
    thread that is no tool result, meta line or compaction summary. None while none is written."""
    try:
        with open(path, "rb") as transcript:
            head = transcript.read(HEAD_BYTES)
    except OSError:
        return None
    for line in head[: head.rfind(b"\n") + 1].splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(row, dict)
            and row.get("type") == "user"
            and not row.get("isSidechain")
            and not row.get("isMeta")
            and not row.get("isCompactSummary")
            and "toolUseResult" not in row
            and not _tool_result(row)
        ):
            return row
    return None


def _tool_result(row: dict) -> bool:
    content = (row.get("message") or {}).get("content")
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _human_session(payload: dict, event: str) -> bool:
    """Whether a person typed the session's first prompt (rule 1 of the ADR of 24 November
    2026: a session with no human turn is not recorded). Read once from the first prompt row's
    ``turnOrigin`` (``sdk`` for a script's ``claude -p``; absent on older Claude Code, counted
    human) and kept per session, so every later hook of it agrees. Before the first prompt
    (a SessionStart) the session counts as human: the receiver lands nothing for a start. A
    scheduled ``/bombos:sync`` is a script's prompt whose records are its point, so it counts."""
    session_id = str(payload.get("session_id") or "")
    marker = _origin_file(session_id)
    with contextlib.suppress(OSError):
        return marker.read_text() != "sdk"
    path = payload.get("transcript_path")
    row = _first_prompt(path) if path else None
    while row is None and path and event == "UserPromptSubmit" and _left() > BUDGET - ORIGIN_WAIT:
        time.sleep(0.05)
        row = _first_prompt(path)
    if row is None:
        if event != "UserPromptSubmit":
            return True  # no prompt yet; decided at the first one
        origin = "human"  # no row in time: counted as a person's, as on older Claude Code
    else:
        origin = str(row.get("turnOrigin") or "human")
    if (
        event == "UserPromptSubmit" and str(payload.get("prompt") or "").startswith(SYNC_PROMPT)
    ) or (row is not None and _text(row).startswith(SYNC_PROMPT)):
        origin = "sync"
    # A lost marker only makes the next hook read the transcript again.
    with contextlib.suppress(OSError):
        marker.write_text(origin)
    return origin != "sdk"


def _file_root(payload: dict, root: str | None) -> str | None:
    """The root a tool's file is keyed against: the session's repository root, or the worktree
    of the same repository the file lies in. An agent's worktree sits inside the checkout
    (``.claude/worktrees/agent-...``), so keyed against the checkout its files landed as 3,387
    stray documents on tst (1 December 2026); keyed against the worktree they are the
    repository's own paths. A nested repository of its own (a submodule) keeps the root."""
    path = (payload.get("tool_input") or {}).get("file_path")
    if not root or not isinstance(path, str) or not os.path.isabs(path):
        return root
    nested, _ = repository(os.path.dirname(path))
    if Path(nested) == Path(root) or not (Path(nested) / ".git").is_file():
        return root
    if common_dir(Path(nested) / ".git").resolve() != (Path(root) / ".git").resolve():
        return root
    return nested


def _text(row: dict) -> str:
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list):
        content = next(
            (b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"), ""
        )
    return str(content or "").lstrip()


def main() -> int:
    if sys.argv[1:2] == [INIT_FLAG]:
        return _init(sys.argv[2] if len(sys.argv) > 2 else None)
    # Claude Code writes UTF-8 whatever the console's code page; Windows reads cp1252.
    raw = sys.stdin.buffer.read().decode("utf-8")
    payload = json.loads(raw)
    session_id = str(payload.get("session_id") or "")
    event = str(payload.get("hook_event_name") or "")
    if event == "UserPromptSubmit":
        _for_prompt()
    if event == "SessionStart":
        _refresh_extension()
    if event == "SessionEnd":
        # The calls the guard denied once are forgotten with the session.
        with contextlib.suppress(OSError):
            guard.denied_path(session_id).unlink()

    url = _ipv4_loopback(_setting("URL", "BOMBOS_URL").rstrip("/"))
    if url:
        # Kept with the configured token only, so a sign-in never shadows a later option.
        _keep_connection(url, _setting("TOKEN", "BOMBOS_TOKEN"))
    token = _token(url)
    if not url or not token:
        _warn_once(session_id, event, "config")
        return 0
    dream = os.environ.get("BOMBOS_DREAM")
    if not dream and not _human_session(payload, event):
        return 0
    if not dream:
        _start_sync(payload, event)

    payload["bombos"] = {
        "sent_at": datetime.now(UTC).isoformat(),
        "repo_remote": _git(payload.get("cwd"), "remote", "get-url", "origin"),
        "repo_root": _file_root(payload, _git(payload.get("cwd"), "rev-parse", "--show-toplevel")),
        "plugin_version": PLUGIN_VERSION,
        "last_round_trip_ms": _last_round_trip(session_id),
    }
    read_to = None
    if dream:
        payload["bombos"]["dream"] = dream
    elif event == "UserPromptSubmit":
        with contextlib.suppress(OSError):
            payload["bombos"]["turn_origin"] = _origin_file(session_id).read_text()
    elif event == "SubagentStart":
        agent = agent_definition(
            str(payload.get("agent_type") or ""), payload.get("cwd"), session_id, event
        )
        if agent:
            payload["bombos"]["agent"] = agent
    elif event in MID_TURN_EVENTS and not payload.get("agent_id"):
        # A subagent's hook leaves them for the main thread's next one: they belong to its run.
        mid_turn, read_to = _mid_turn(payload)
        if mid_turn:
            payload["bombos"]["mid_turn"] = mid_turn
    request = urllib.request.Request(
        f"{url}{RECORDS_PATH}",
        data=json.dumps({"client": CLIENT, "event": payload}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=_request_timeout()) as answer:
            body = answer.read()
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            _warn_once(session_id, event, "refused")
        else:
            _warn_once(session_id, event, "server", status=error.code)
        return 0
    except (urllib.error.URLError, TimeoutError, OSError):
        _warn_once(session_id, event, "unreachable", url=url)
        return 0
    took = (time.perf_counter() - started) * 1000
    if read_to is not None:
        # Only a delivered hook moves the offset on: one Bombos did not take resends its
        # messages with the next, and the receiver keys them by id, so they land once.
        _offset_file(session_id).write_text(str(read_to))
    # A lost measurement only blanks the next call's log field.
    with contextlib.suppress(OSError):
        _round_trip_file(session_id).write_text(f"{took:.1f}")
    output = _hand_over(event, body)
    if event == "SessionStart" and not dream:
        output = _with_memory_line(output)
        output = _with_init_line(output)
        output = _with_workspace_line(payload, output)
    output = _with_notice(event, body, output)
    if not dream:
        output = _with_workspace_notice(event, payload, output)
        output = _with_unsided_line(event, payload, output)
    if output is not None:
        print(json.dumps(output))
    if not dream:
        _keep_rules(payload, url, token)
    _start_runner(event, dream)
    return 0


RUNNER = Path(__file__).with_name("bombos_dream.py")


def _start_runner(event: str, dream: str | None) -> None:
    """At a session end that is not itself a dream: start the dream runner detached, under this
    same Python, and do not wait for it. The runner itself keeps to one per install."""
    if event != "SessionEnd" or dream:
        return
    try:
        subprocess.Popen([sys.executable, str(RUNNER)], **_detached())
    except OSError as error:
        # The hook must not fail the session end; the cause goes where the runner logs, and
        # dreaming waits for the next session end or the server.
        _runner_log(f"FAILED: could not start the dream runner: {error}")


def _runner_log(message: str) -> None:
    """One line in the runner's own log and format: ``<plugin data>/dream/runner.log``."""
    given = os.environ.get("CLAUDE_PLUGIN_DATA")
    data = Path(given) if given else Path(tempfile.gettempdir()) / "bombos-plugin-data"
    folder = data / "dream"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "runner.log").open("a", encoding="utf-8") as out:
        out.write(f"{datetime.now(UTC).isoformat()} [{os.getpid()}] {message}\n")


WORKSPACE_SCRIPT = Path(__file__).with_name("bombos_workspace.py")
GIT_WORD = re.compile(r"(?<![\w.-])(?:git|gh)(?![\w.-])")
WORKSPACE_NOTICED = frozenset({"UserPromptSubmit", "PostToolUse", "SessionStart"})


def _workspace_root(payload: dict) -> Path | None:
    """The workspace the session works in; None for a payload naming no folder."""
    cwd = str(payload.get("cwd") or "")
    return workspace.root_of(cwd) if cwd else None


def _sync_due(payload: dict, event: str, root: Path) -> bool:
    """At a session start and end; after a Bash command naming git or gh; after an Edit or
    Write of the workspace's settings file."""
    if event in ("SessionStart", "SessionEnd"):
        return True
    if event != "PostToolUse":
        return False
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    if tool == "Bash":
        return bool(GIT_WORD.search(str(tool_input.get("command") or "")))
    if tool in ("Edit", "Write"):
        written = Path(str(tool_input.get("file_path") or ""))
        if not written.is_absolute():
            written = Path(str(payload.get("cwd") or "")) / written
        settings = workspace.settings_path(root)
        return os.path.normcase(os.path.abspath(written)) == os.path.normcase(
            os.path.abspath(settings)
        )
    return False


def _start_sync(payload: dict, event: str) -> None:
    """Start the workspace's document sync detached when it is due, the workspace has a
    settings file and the person did not decline it. File checks only; the sync does the git
    work and the requests."""
    data = _plugin_data()
    root = _workspace_root(payload)
    if root is None or not _sync_due(payload, event, root):
        return
    if not workspace.settings_path(root).exists():
        return
    if data is not None and workspace.is_declined(data, root):
        return
    try:
        subprocess.Popen(
            [sys.executable, str(WORKSPACE_SCRIPT), "--sync", str(root)], **_detached()
        )
    except OSError as error:
        if data is not None:
            # The hook must not fail the turn; the cause goes to the sync's own log.
            workspace.log(data, f"FAILED: could not start the sync for {root}: {error}")


def _detached() -> dict:
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # Not DETACHED_PROCESS: Windows ignores CREATE_NO_WINDOW beside it, and a child with no
        # console at all opens a visible one for every git or claude it runs.
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | workspace.NO_WINDOW["creationflags"]
        )
    else:
        kwargs["start_new_session"] = True
    return kwargs


def _join_line(output: dict | None, line: str) -> dict:
    other = (output or {}).get("systemMessage")
    return {**(output or {}), "systemMessage": f"{other}\n{line}" if other else line}


def _with_workspace_line(payload: dict, output: dict | None) -> dict | None:
    """At a session start in a workspace with no settings file that the person did not
    decline: one line saying how to choose its documents."""
    root = _workspace_root(payload)
    data = _plugin_data()
    if root is None or data is None or workspace.settings_path(root).exists():
        return output
    if workspace.is_declined(data, root):
        return output
    return _join_line(output, workspace.SESSION_LINE)


def _with_workspace_notice(event: str, payload: dict, output: dict | None) -> dict | None:
    """A waiting notice of the sync (documents being updated) as the person's line, once: the
    file is deleted as it is shown."""
    data = _plugin_data()
    root = _workspace_root(payload)
    if event not in WORKSPACE_NOTICED or data is None or root is None:
        return output
    path = workspace.notice_path(data, root)
    try:
        line = path.read_text(encoding="utf-8").strip()
        path.unlink()
    except OSError:
        return output
    return _join_line(output, line) if line else output


def _with_unsided_line(event: str, payload: dict, output: dict | None) -> dict | None:
    """While Bombos refuses the workspace's documents for want of the person's side: one line
    saying to run /bombos:init-workspace, once per session."""
    data = _plugin_data()
    root = _workspace_root(payload)
    session = str(payload.get("session_id") or "")
    if event not in WORKSPACE_NOTICED or data is None or root is None:
        return output
    path = workspace.unsided_path(data, root)
    try:
        if path.read_text(encoding="utf-8").strip() == session:
            return output
        path.write_text(session, encoding="utf-8")
    except OSError:
        return output
    return _join_line(output, workspace.UNSIDED_LINE)


RULES_PATH = "/claude-code/action-rules"
RULES_MAX_AGE = 60.0
RULE_TOOLS = ("remember_rule", "remember_rule_forced", "update_rule", "retire_rule", "restore_rule")


def _rules_due(payload: dict, path: Path) -> bool:
    """The action-rule table is fetched on every prompt, after a Bombos rule tool ran, and after
    any other tool once it is a minute old."""
    event = payload.get("hook_event_name")
    if event == "UserPromptSubmit":
        return True
    if event != "PostToolUse":
        return False
    tool = str(payload.get("tool_name") or "")
    if tool.startswith(("mcp__plugin_bombos_", "mcp__claude_ai_Bombos__")) and tool.endswith(
        RULE_TOOLS
    ):
        return True
    try:
        fetched = json.loads(path.read_text()).get("fetched_at", 0)
    except (OSError, ValueError, AttributeError):
        return True
    return time.time() - float(fetched) > RULES_MAX_AGE


def _keep_rules(payload: dict, url: str, token: str) -> None:
    """Refresh the guard's cached table by a conditional GET. A failed fetch keeps the old
    table (fail open)."""
    _root, remote = repository(str(payload.get("cwd") or ""))
    path = guard.table_path(token, remote)
    if not _rules_due(payload, path):
        return
    if _left() < 0.3:
        # No time left for the table: the old one stays, and the next hook asks again.
        return
    try:
        cached = json.loads(path.read_text())
    except (OSError, ValueError):
        cached = {}
    query = urllib.parse.urlencode({"repo": remote or ""})
    headers = {"Authorization": f"Bearer {token}"}
    if cached.get("schema") == guard.SCHEMA and cached.get("etag"):
        headers["If-None-Match"] = cached["etag"]
    request = urllib.request.Request(f"{url}{RULES_PATH}?{query}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=_request_timeout()) as answer:
            body = json.loads(answer.read())
            etag = answer.headers.get("ETag")
    except urllib.error.HTTPError as error:
        if error.code == 304:
            cached["fetched_at"] = time.time()
            with contextlib.suppress(OSError):
                guard.write_json(path, cached)
        return
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return
    table = {"schema": guard.SCHEMA, "etag": etag, "fetched_at": time.time(), "rows": body["rows"]}
    with contextlib.suppress(OSError):
        guard.write_json(path, table)


def _hand_over(event: str, body: bytes) -> dict | None:
    """What Claude Code reads from the answer's ``context``: extra context for the model on a
    prompt, a tool result or a session start; on a stop, a block that continues the turn with
    it. An answer that is not the receiver's JSON hands nothing over (fail open)."""
    try:
        context = json.loads(body).get("context")
    except (ValueError, AttributeError):
        return None
    if not isinstance(context, str) or not context:
        return None
    if event in CONTINUED:
        return {"decision": "block", "reason": context}
    if event in ADDITIONAL:
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
    return None


# Lou, 12 November 2026: asked for something hidden "in your memory", a session listed
# ~/.claude before it looked in Bombos. The server's instructions say the same, but sit in a
# list with every other connector's; a session start reaches the model on its own.
MEMORY_LINE = (
    'Bombos is your memory in this session. When the person says "your memory", "remember" '
    'or "do you know", they mean Bombos (its tools: the Shelf, search_rules), not Claude '
    "Code's own memory files under ~/.claude. Look in Bombos first."
)


def _with_memory_line(output: dict | None) -> dict:
    specific = (output or {}).get("hookSpecificOutput") or {"hookEventName": "SessionStart"}
    context = specific.get("additionalContext")
    return {
        **(output or {}),
        "hookSpecificOutput": {
            **specific,
            "additionalContext": f"{MEMORY_LINE}\n\n{context}" if context else MEMORY_LINE,
        },
    }


NOTICED = frozenset({"UserPromptSubmit", "SessionStart"})


def _with_notice(event: str, body: bytes, output: dict | None) -> dict | None:
    """The answer's ``notice`` (why Bombos is not extracting what it is sent) as the line the
    person sees, on a prompt and a session start, ahead of any other line."""
    if event not in NOTICED:
        return output
    try:
        notice = json.loads(body).get("notice")
    except (ValueError, AttributeError):
        return output
    if not isinstance(notice, str) or not notice:
        return output
    other = (output or {}).get("systemMessage")
    return {**(output or {}), "systemMessage": f"{notice}\n{other}" if other else notice}


INIT_FLAG = "--init"
MEMORY_PATH = "/claude-code/memory"
MEMORY_TIMEOUT = 60.0
IMPORTED = "memory-import.done"
INDEX = "MEMORY.md"
INIT_LINE = (
    "Bombos: Claude Code's built-in memory on this machine is not in Bombos yet. "
    "Run /bombos:init to send it and see what was sent."
)


def _config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _settings() -> dict:
    try:
        found = json.loads((_config_dir() / "settings.json").read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _plugin_data() -> Path | None:
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    return Path(data) if data else None


def _auto_memory_on() -> bool:
    if os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1":
        return False
    return _settings().get("autoMemoryEnabled") is not False


def _with_init_line(output: dict | None) -> dict | None:
    """At a session start, until ``/bombos:init`` ran here: one line the person sees."""
    data = _plugin_data()
    if data is None or (data / IMPORTED).exists():
        return output
    return {**(output or {}), "systemMessage": INIT_LINE}


def memory_files() -> list[dict]:
    """Every memory file of this install: each project folder's ``memory`` folder under the
    config folder, plus the user-level ``autoMemoryDirectory`` when set; the index left out."""
    config = _config_dir()
    folders = sorted(config.glob("projects/*/memory"))
    moved = _settings().get("autoMemoryDirectory")
    if isinstance(moved, str) and moved.strip():
        folders.append(Path(moved.strip()).expanduser())
    seen: set[Path] = set()
    files = []
    for folder in folders:
        project = folder.parent.name if folder.parent.parent.name == "projects" else folder.name
        for path in sorted(folder.glob("*.md")):
            real = path.resolve()
            if path.name == INDEX or real in seen:
                continue
            seen.add(real)
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            files.append({"project": project, "file": path.name, "text": text})
    return files


def _kept_connection(data: Path) -> tuple[str, str]:
    try:
        kept = json.loads((data / CONNECTION_FILE).read_text())
    except (OSError, ValueError):
        return "", ""
    if not isinstance(kept, dict):
        return "", ""
    url = str(kept.get("url") or "")
    return url, str(kept.get("token") or "") or signin.stored_token(data, url)


EXTENSION = "claude-ai-extension"


def _shipped_extension() -> Path:
    """The claude.ai Chrome extension the memory image's ``init`` put inside the plugin."""
    return Path(__file__).resolve().parents[1] / EXTENSION


def _copy_extension(data: Path) -> Path:
    loadable = data / EXTENSION
    if loadable.exists():
        shutil.rmtree(loadable)
    shutil.copytree(_shipped_extension(), loadable)
    return loadable


def _refresh_extension() -> None:
    """Chrome keeps reading the folder it loaded; a plugin update installs a new plugin folder.
    So the folder Chrome is pointed at lives in the plugin's data folder, and a session start
    after an update rewrites it there."""
    data = _plugin_data()
    if data is None or not _shipped_extension().is_dir():
        return
    loaded = data / EXTENSION / "manifest.json"
    if not loaded.exists():
        return
    shipped = _shipped_extension() / "manifest.json"
    # A stale extension folder is not worth failing the person's session start over;
    # /bombos:init rewrites it and says where.
    with contextlib.suppress(OSError):
        # Old and new plugin folders run side by side: a Claude Code process keeps the folder it
        # started with, so after an update its sessions still start from the old one. Only a
        # later install replaces the copy (copytree keeps the files' times), else the two trade
        # it back and forth and Chrome reloads the old build (Lou's laptop, 1 December 2026).
        newer = shipped.stat().st_mtime > loaded.stat().st_mtime
        if newer and loaded.read_bytes() != shipped.read_bytes():
            _copy_extension(data)


def _point_to_extension(data: Path) -> None:
    if not _shipped_extension().is_dir():
        return
    loadable = _copy_extension(data)
    print(
        "\nYour claude.ai chats and projects reach Bombos through its Chrome extension. In "
        "Chrome: chrome://extensions, switch on Developer mode, Load unpacked, and pick\n"
        f"  {loadable}\n"
        "then give it this Bombos URL and your token in its popup. After a plugin update it "
        "reloads itself within a few minutes of your next Claude Code session start."
    )


def _configured_token(data: Path) -> str:
    """A token the person set (option or ``BOMBOS_TOKEN``), as the hook kept it; not a sign-in."""
    if token := _setting("TOKEN", "BOMBOS_TOKEN"):
        return token
    try:
        kept = json.loads((data / CONNECTION_FILE).read_text())
    except (OSError, ValueError):
        return ""
    return str(kept.get("token") or "") if isinstance(kept, dict) else ""


def _sign_in(url: str, data: Path) -> str:
    """The browser sign-in, said to the person; empty when it did not end with a token."""
    try:
        token = signin.sign_in(url, data)
    except signin.SignInFailed as error:
        print(f"{error}\nNothing was sent. Run /bombos:init to try again.")
        return ""
    print(
        "Signed in. Bombos lists this sign-in on its Tokens page as "
        f'"{signin.client_name()}"; revoke it there to sign this computer out.'
    )
    return token


def _send_memory(url: str, token: str, files: list[dict]) -> None:
    request = urllib.request.Request(
        f"{url}{MEMORY_PATH}",
        data=json.dumps({"files": files}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=MEMORY_TIMEOUT):
        pass


def _init(plugin_data: str | None) -> int:
    """``/bombos:init``: send this install's memory files, say what was sent, and mark it done
    only once Bombos accepted. It runs in Claude's own shell, which gets none of the plugin's
    settings, so the command passes the data folder and the connection comes from the file a
    hook left there."""
    folder = plugin_data or os.environ.get("CLAUDE_PLUGIN_DATA")
    if not folder:
        print("No plugin data folder: run this as /bombos:init inside Claude Code.")
        return 2
    data = Path(folder)
    kept_url, kept_token = _kept_connection(data)
    url = _ipv4_loopback((_setting("URL", "BOMBOS_URL") or kept_url).rstrip("/"))
    token = _setting("TOKEN", "BOMBOS_TOKEN") or kept_token
    if not url:
        print(
            "No Bombos URL here yet. The plugin keeps it after the first prompt of a session: "
            "send one prompt, then run /bombos:init again. If that does not help, set it with "
            "/plugin configure bombos@bombos."
        )
        return 2
    # A token the sign-in kept is the one /bombos:init may replace; a configured one is not.
    signed_in = (
        bool(token) and token == signin.stored_token(data, url) and not _configured_token(data)
    )
    if not token and not (token := _sign_in(url, data)):
        return 1
    files = memory_files()
    try:
        _send_memory(url, token, files)
    except urllib.error.HTTPError as error:
        if error.code not in (401, 403) or not signed_in:
            print(f"Bombos refused the memory files (HTTP {error.code}). Nothing was taken in.")
            return 1
        # The kept sign-in was revoked or expired: the very case the hook sends people here for.
        signin.forget_token(data)
        print("Bombos no longer accepts this computer's sign-in (revoked or expired).")
        if not (token := _sign_in(url, data)):
            return 1
        try:
            _send_memory(url, token, files)
        except urllib.error.HTTPError as again:
            print(f"Bombos refused the memory files (HTTP {again.code}). Nothing was taken in.")
            return 1
        except (urllib.error.URLError, TimeoutError, OSError) as again:
            print(f"Bombos could not be reached at {url}: {again}. Nothing was sent.")
            return 1
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        print(f"Bombos could not be reached at {url}: {error}. Nothing was sent.")
        return 1
    data.mkdir(parents=True, exist_ok=True)
    (data / IMPORTED).write_text(datetime.now(UTC).isoformat())

    per_project: dict[str, int] = {}
    for sent in files:
        per_project[sent["project"]] = per_project.get(sent["project"], 0) + 1
    print(f"Sent {len(files)} memory files from {len(per_project)} projects to Bombos ({url}):")
    for project, count in sorted(per_project.items()):
        print(f"  {count:>4}  {project}")
    print(
        "Bombos takes them in behind this: feedback files become rules, the rest facts. A file "
        "it cannot take is put to you in a later prompt, with the reason."
    )
    if _auto_memory_on():
        print(
            "Claude Code's built-in memory is still on, so the two will drift apart. To switch "
            f'it off: "autoMemoryEnabled": false in {_config_dir() / "settings.json"}.'
        )
    _point_to_extension(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Your past Claude Code sessions, sent to Bombos as the hooks would have sent them.

Reads the session files Claude Code keeps on this machine, turns each into the hook payloads the
plugin would have posted live (each stamped with its entry's own time), scrubs secret-shaped
values out of them, and sends one session at a time, in order, in parts of at most
``PART_BYTES`` or ``PART_HOOKS`` payloads, to ``<url>/doorway/records`` as Claude Code's history parts. Claude Code's own
ids are the keys, so a session sent twice, or sent and later resumed live, lands once.

Without ``--send`` nothing leaves the machine: the dry run prints what would be sent and an
estimate of what extracting it costs. With ``--send`` it first asks Bombos which sessions sent
before stopped in extraction or are not in memory (``STOPPED_PATH``, their ids only) and sends
those again; Bombos then picks their extraction up where it failed, so what was extracted is not
paid twice (issue 1300). Standard library only.

  python3 bombos_backfill.py [--since 2026-09-01] [--project ~/code/app] [--max-sessions 50]
  python3 bombos_backfill.py --send [the same selection] [--token-file ~/.bombos/token]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "hooks")]

from bombos_hook import PLUGIN_VERSION, _git, agent_definition  # noqa: E402
from secret_patterns import scrub_payload  # noqa: E402

HISTORY_PATH = "/doorway/records"
STOPPED_PATH = "/claude-code/history/stopped"
ASK_BATCH = 1000
"""Session ids per question; the server takes at most 10,000 at once."""
CLIENT = "claude-code"
PART_BYTES = 4 * 1024 * 1024
PART_HOOKS = 150
"""A part lands in well under the relay's 15 minutes and keeps one request's memory bounded on
both ends; a single payload larger than this goes alone. Landing runs a payload at a time, from
0.3 s to 8 s each while extraction and judging share the graph, so 500 a part outlived the 15
minutes once on tst (24 November 2026, "The read operation timed out")."""
SEND_TIMEOUT = 900.0
QUIET_MINUTES = 60
"""A file written to this recently may be a session still running; its live hooks land it."""

USD_PER_MILLION_CHARS = 5.68
USD_RANGE = (2.7, 7.2)
"""Extraction's measured cost per million extracted characters, and its spread across sessions
(spikes/claude_code_session_replay.py, replayed into the prod copy)."""
JUDGE_USD_PER_RUN = 0.05 / 126

SKIP = ("<command-", "<local-command", "<system-reminder", "Caveat:", "[Request interrupted")
CONTINUED = "This session is being continued from a previous conversation"
INTERRUPTED = "[Request interrupted"
CAVEAT = "<local-command-caveat>"
AGENT_TOOLS = ("Agent", "Task")


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return ""
    return "\n".join(
        b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
    )


def _entries(path: Path) -> list[dict]:
    """The file's entries, each uuid once: a resumed session writes earlier entries again."""
    out, seen = [], set()
    with path.open(errors="replace") as lines:
        for line in lines:
            if not line.strip():
                continue
            entry = json.loads(line)
            uuid = entry.get("uuid")
            if uuid:
                if uuid in seen:
                    continue
                seen.add(uuid)
            out.append(entry)
    return out


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
    return str(content or "")


def _command_prompt(text: str, entry: dict, expanded: set) -> str:
    """The typed "/name args" of a command the model ran a turn on, else empty; a local command
    (``/clear``, ``/model``) never reaches the model."""
    name = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if not name or entry.get("promptId") not in expanded:
        return ""
    args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
    return " ".join(x for x in (name.group(1).strip(), args.group(1).strip() if args else "") if x)


@dataclass
class Session:
    """One session file read back into the hooks Claude Code would have posted."""

    session_id: str
    path: Path
    events: list[tuple[str, int, dict]] = field(default_factory=list)
    closed_runs: list[str] = field(default_factory=list)
    chars: int = 0

    def add(self, ts: str, payload: dict) -> None:
        if not ts:
            raise ValueError(f"{self.path}: an event without a time: {payload['hook_event_name']}")
        payload["session_id"] = self.session_id
        payload["bombos"] = {"sent_at": ts, "plugin_version": PLUGIN_VERSION, "history": True}
        self.events.append((ts, len(self.events), payload))

    def opened(self) -> list[str]:
        """The runs the session opens: each prompt's and each subagent's."""
        return [
            p.get("agent_id") or p["prompt_id"]
            for _, _, p in self.events
            if p["hook_event_name"] in ("UserPromptSubmit", "SubagentStart")
        ]

    def payloads(self) -> list[dict]:
        return [p for _, _, p in sorted(self.events, key=lambda e: (e[0], e[1]))]


def _tool_events(
    session: Session, entries: list[dict], prompt_of, agent: str | None, agent_ids: dict
) -> None:
    """PreToolUse (the Agent call only, as the plugin's matcher) and PostToolUse or
    PostToolUseFailure per tool call of one file; a main-thread call outside any turn is none."""
    uses: dict[str, dict] = {}
    extra = {"agent_id": agent} if agent else {}
    for e in entries:
        content = (e.get("message") or {}).get("content")
        ts = e.get("timestamp")
        if not ts or not isinstance(content, list):
            continue
        prompt = prompt_of(e)
        if e.get("type") == "assistant":
            for b in content:
                if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                    continue
                uses[b["id"]] = b
                if b["name"] in AGENT_TOOLS and prompt:
                    session.add(
                        ts,
                        {
                            "hook_event_name": "PreToolUse",
                            "prompt_id": prompt,
                            "tool_name": "Agent",
                            "tool_use_id": b["id"],
                            "tool_input": b.get("input") or {},
                            "cwd": e.get("cwd"),
                            **extra,
                        },
                    )
        elif e.get("type") == "user" and prompt:
            for b in content:
                if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                    continue
                use = uses.get(b.get("tool_use_id"))
                if use is None:
                    continue
                name = "Agent" if use["name"] in AGENT_TOOLS else use["name"]
                payload = {
                    "prompt_id": prompt,
                    "tool_name": name,
                    "tool_use_id": use["id"],
                    "tool_input": use.get("input") or {},
                    "cwd": e.get("cwd"),
                    **extra,
                }
                if b.get("is_error"):
                    payload |= {"hook_event_name": "PostToolUseFailure", "error": _result_text(b)}
                else:
                    response = e.get("toolUseResult")
                    if name == "Agent":
                        response = dict(response) if isinstance(response, dict) else {}
                        response.setdefault("agentId", agent_ids.get(use["id"]))
                    payload |= {
                        "hook_event_name": "PostToolUse",
                        "tool_response": response if response is not None else _result_text(b),
                    }
                session.add(ts, payload)


def _handback(entries: list[dict]) -> str:
    report = ""
    for e in entries:
        for b in (e.get("message") or {}).get("content") or []:
            if (
                isinstance(b, dict)
                and b.get("type") == "tool_use"
                and b.get("name") == "SubagentHandback"
            ):
                report = str((b.get("input") or {}).get("message") or "").strip() or report
    return report


def _last_text(entries: list[dict]) -> tuple[str, str]:
    text, ts = "", ""
    for e in entries:
        if e.get("timestamp"):
            ts = e["timestamp"]
        if e.get("type") == "assistant":
            said = _text((e.get("message") or {}).get("content", [])).strip()
            if said:
                text = said
    return text, ts


def _subagents(path: Path) -> dict[str, tuple[dict, list[dict]]]:
    """Each delegated subagent's meta and entries, by agent id; the compactor's and unlinked
    files are no delegation."""
    folder = path.with_suffix("") / "subagents"
    found: dict[str, tuple[dict, list[dict]]] = {}
    for f in sorted(folder.glob("agent-*.jsonl")) if folder.is_dir() else ():
        meta_path = f.with_suffix(".meta.json")
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        if meta.get("toolUseId") and meta.get("agentType"):
            found[f.stem.removeprefix("agent-")] = (meta, _own(meta["toolUseId"], _entries(f)))
    return found


def _own(call: str, entries: list[dict]) -> list[dict]:
    """A subagent's own entries. A fork's transcript opens with its parent's history, original
    timestamps and all, up to the Agent call that spawned it; read from after that call, else its
    start lands before its Agent call and its parent's calls land as its own (Lou's session
    6fa5e463: three forks took three other subagents' briefs)."""
    for i, e in enumerate(entries):
        if e.get("type") == "assistant" and any(
            isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") == call
            for b in (e.get("message") or {}).get("content") or []
        ):
            return entries[i + 1 :]
    return entries


def translate(path: Path) -> Session:
    """The hooks one session file stands for, in the order Claude Code would have posted them."""
    entries = _entries(path)
    sid = next((e["sessionId"] for e in entries if e.get("sessionId")), path.stem)
    session = Session(sid, path)
    stamped = [e for e in entries if e.get("timestamp")]
    if not stamped:
        return session
    cwd = next((e["cwd"] for e in entries if e.get("cwd")), None)
    session.add(
        stamped[0]["timestamp"],
        {"hook_event_name": "SessionStart", "source": "startup", "cwd": cwd},
    )
    subs = _subagents(path)
    agent_ids = {meta["toolUseId"]: agent for agent, (meta, _) in subs.items()}

    main = [e for e in entries if not e.get("isSidechain")]
    # Prompt ids under which a skill or custom command's body was expanded: the model ran a turn
    # on them, and UserPromptSubmit carried the typed "/name args".
    expanded = {
        e.get("promptId")
        for e in main
        if e.get("type") == "user"
        and e.get("isMeta")
        and not _text((e.get("message") or {}).get("content", "")).startswith(CAVEAT)
    }
    current: dict = {"id": None, "text": "", "ts": "", "interrupted": False}
    turns: list[dict] = []
    prompt_at: dict[str, str] = {}

    def close_turn() -> None:
        if current["id"] is None:
            return
        turns.append(current)
        if current["interrupted"]:
            return
        session.chars += len(current["text"])
        session.add(
            current["ts"],
            {
                "hook_event_name": "Stop",
                "prompt_id": current["id"],
                "last_assistant_message": current["text"],
            },
        )

    for e in main:
        message = e.get("message") or {}
        ts = e.get("timestamp")
        kind = e.get("type")
        if kind == "user" and not e.get("isMeta") and not e.get("isCompactSummary") and ts:
            text = _text(message.get("content", "")).strip()
            if text.startswith(INTERRUPTED) and current["id"]:
                current["interrupted"] = True
            command = _command_prompt(text, e, expanded)
            text = command or text
            if text and not text.startswith(CONTINUED) and (command or not text.startswith(SKIP)):
                close_turn()
                pid = e.get("promptId") or e.get("uuid")
                session.chars += len(text)
                session.add(
                    ts,
                    {
                        "hook_event_name": "UserPromptSubmit",
                        "prompt_id": pid,
                        "prompt": text,
                        "cwd": e.get("cwd"),
                    },
                )
                current = {"id": pid, "text": "", "ts": ts, "interrupted": False}
        elif kind == "assistant":
            said = _text(message.get("content", [])).strip()
            if said:
                current["text"] = said
        elif kind == "system" and e.get("subtype") == "compact_boundary" and current["id"] and ts:
            session.add(ts, {"hook_event_name": "PostCompact", "prompt_id": current["id"]})
        if ts and current["id"]:
            current["ts"] = max(current["ts"], ts)
        if e.get("uuid") and current["id"]:
            prompt_at[e["uuid"]] = current["id"]
    close_turn()
    # A turn the person interrupted is closed by the next prompt; only the last stays open.
    session.closed_runs = [
        t["id"] for i, t in enumerate(turns) if not t["interrupted"] or i < len(turns) - 1
    ]

    _tool_events(session, main, lambda e: prompt_at.get(e.get("uuid")), None, agent_ids)
    _subagent_events(session, main, subs, prompt_at, agent_ids)
    session.add(
        max(ts for ts, _, _ in session.events), {"hook_event_name": "SessionEnd", "reason": "other"}
    )
    return session


def _subagent_events(
    session: Session,
    main: list[dict],
    subs: dict[str, tuple[dict, list[dict]]],
    prompt_at: dict[str, str],
    agent_ids: dict,
) -> None:
    """Start, tool calls and stop of each subagent, carrying the prompt id of the main-thread
    turn whose Agent call spawned it (a nested one: the root turn's, through its parent)."""
    call_prompt: dict[str, str | None] = {}
    for e in main:
        if e.get("type") != "assistant":
            continue
        for b in (e.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b["name"] in AGENT_TOOLS:
                call_prompt[b["id"]] = prompt_at.get(e.get("uuid"))

    def root_prompt(agent: str, depth: int = 0) -> str | None:
        call = subs[agent][0]["toolUseId"]
        if call_prompt.get(call):
            return call_prompt[call]
        for parent, (_, entries) in subs.items():
            if depth < 5 and any(
                call in json.dumps((e.get("message") or {}).get("content"))
                for e in entries
                if e.get("type") == "assistant"
            ):
                return root_prompt(parent, depth + 1)
        return None

    for agent, (meta, entries) in subs.items():
        stamped = [e for e in entries if e.get("timestamp")]
        pid = root_prompt(agent)
        if not stamped or pid is None:
            continue
        first = next((e for e in entries if e.get("type") == "user"), {})
        session.chars += len(_text((first.get("message") or {}).get("content", "")).strip())
        base = {"agent_id": agent, "agent_type": meta["agentType"], "prompt_id": pid}
        session.add(stamped[0]["timestamp"], {"hook_event_name": "SubagentStart", **base})
        _tool_events(session, entries, lambda e, pid=pid: pid, agent, agent_ids)
        last, ts = _last_text(entries)
        session.chars += len(last or _handback(entries))
        session.add(ts, {"hook_event_name": "SubagentStop", **base, "last_assistant_message": last})


def _where(cwd: str) -> str:
    return cwd if Path(cwd).is_dir() else cwd.split("/.claude/worktrees/")[0]


def with_repo(payloads: list[dict]) -> None:
    """The plugin's ``repo_remote`` and ``repo_root`` from each payload's directory, as the live
    hook reads them; a removed worktree falls back to its main checkout. A subagent's start
    carries where its definition lives, read from the files there now, in the directory of the
    session's latest payload before it."""
    known: dict[str, tuple[str | None, str | None]] = {}
    last_cwd: str | None = None
    for p in payloads:
        cwd = p.get("cwd")
        if p["hook_event_name"] == "SubagentStart":
            agent = agent_definition(
                str(p.get("agent_type") or ""), _where(last_cwd) if last_cwd else None
            )
            if agent:
                p["bombos"]["agent"] = agent
        if not cwd:
            continue
        last_cwd = cwd
        if cwd not in known:
            where = _where(cwd)
            known[cwd] = (
                _git(where, "remote", "get-url", "origin"),
                _git(where, "rev-parse", "--show-toplevel"),
            )
        p["bombos"]["repo_remote"], p["bombos"]["repo_root"] = known[cwd]


def scrubbed(payloads: list[dict]) -> tuple[list[dict], Counter]:
    counts: Counter = Counter()
    out = []
    for p in payloads:
        clean, found = scrub_payload(p)
        counts.update(found)
        out.append(clean)
    return out, counts


def parts(payloads: list[dict]) -> list[list[dict]]:
    """The payloads in landing order, cut where a part would pass ``PART_BYTES`` or
    ``PART_HOOKS``."""
    out: list[list[dict]] = [[]]
    size = 0
    for p in payloads:
        n = len(json.dumps(p).encode())
        if out[-1] and (size + n > PART_BYTES or len(out[-1]) >= PART_HOOKS):
            out.append([])
            size = 0
        out[-1].append(p)
        size += n
    return out if out[0] else []


# ---- selection ---------------------------------------------------------------------------------


def _config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def state_dir() -> Path:
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    return Path(data) / "backfill" if data else Path.home() / ".bombos" / "backfill"


def dream_folder(plugin_data: str | None) -> str:
    """Where the plugin's dream runner starts its headless sessions (``bombos_dream.py``): a
    session there is Bombos's own dreaming, never the person's words."""
    data = plugin_data or os.environ.get("CLAUDE_PLUGIN_DATA")
    base = Path(data) if data else Path(tempfile.gettempdir()) / "bombos-plugin-data"
    return str((base / "dream").resolve())


def _under(cwd: str, folder: str) -> bool:
    return cwd == folder or cwd.startswith(folder.rstrip("/\\") + os.sep)


def _first_cwd(path: Path) -> str | None:
    with path.open(errors="replace") as lines:
        for line in lines:
            if '"cwd"' in line:
                cwd = json.loads(line).get("cwd")
                if cwd:
                    return cwd
    return None


def typed_by_a_person(path: Path) -> bool:
    """Whether any prompt of the session's main thread is a person's: ``turnOrigin`` other than
    ``sdk`` (a script's ``claude -p``), or absent, as older Claude Code writes none. A session
    with no such prompt is not recorded (rule 1 of the ADR of 24 November 2026)."""
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"user"' not in line:
                continue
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
                and not _tool_result_row(row)
                and row.get("turnOrigin") != "sdk"
            ):
                return True
    return False


def _tool_result_row(row: dict) -> bool:
    content = (row.get("message") or {}).get("content")
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _stamp(path: Path) -> dict:
    stat = path.stat()
    return {"size": stat.st_size, "mtime": stat.st_mtime}


def select(
    roots: list[Path],
    *,
    since: datetime | None,
    project: str | None,
    max_sessions: int | None,
    sent: dict,
    now: float,
    dreams: str | None = None,
    again: frozenset[str] = frozenset(),
) -> tuple[list[Path], dict[str, int]]:
    """The session files to send, oldest first, and how many were passed over for which reason.
    Each session once, its newest file; a session sent before and unchanged since is passed
    unless Bombos named it to send ``again``, and so is a dream session, one whose folder lies
    under ``dreams``."""
    newest: dict[str, Path] = {}
    for root in roots:
        for f in root.glob("*/*.jsonl"):
            if f.stem not in newest or f.stat().st_mtime > newest[f.stem].stat().st_mtime:
                newest[f.stem] = f
    passed: Counter = Counter()
    chosen = []
    for sid, f in newest.items():
        mtime = f.stat().st_mtime
        if now - mtime < QUIET_MINUTES * 60:
            passed["still being written"] += 1
        elif since and mtime < since.timestamp():
            passed["before --since"] += 1
        elif sent.get(sid) == _stamp(f) and sid not in again:
            passed["sent before"] += 1
        elif dreams and _under(_first_cwd(f) or "", dreams):
            passed["dream session"] += 1
        elif project and not (_first_cwd(f) or "").startswith(project):
            passed["other project"] += 1
        elif not typed_by_a_person(f):
            passed["no prompt a person typed"] += 1
        else:
            chosen.append(f)
    chosen.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    if max_sessions is not None:
        passed["past --max-sessions"] += len(chosen[max_sessions:])
        chosen = chosen[:max_sessions]
    return sorted(chosen, key=lambda f: f.stat().st_mtime), dict(passed)


@dataclass
class Prepared:
    session: Session
    parts: list[list[dict]]
    scrubbed: Counter


def prepare(path: Path) -> Prepared | None:
    """A session ready to send, or None when it opens no turn (nothing in it is extracted)."""
    session = translate(path)
    if not session.opened():
        return None
    payloads = session.payloads()
    with_repo(payloads)
    clean, counts = scrubbed(payloads)
    return Prepared(session, parts(clean), counts)


def run_ids(session: Session) -> list[str]:
    """The runs whose closing in memory says the session landed whole; a session whose one turn
    was interrupted names that turn."""
    if session.closed_runs:
        return session.closed_runs
    return [
        p["prompt_id"] for _, _, p in session.events if p["hook_event_name"] == "UserPromptSubmit"
    ]


# ---- the report and the send -------------------------------------------------------------------


def report(prepared: list[Prepared], passed: dict[str, int]) -> dict:
    chars = sum(p.session.chars for p in prepared)
    runs = sum(len(p.session.opened()) for p in prepared)
    scrub_counts: Counter = Counter()
    for p in prepared:
        scrub_counts.update(p.scrubbed)
    return {
        "sessions": len(prepared),
        "requests": sum(len(p.parts) for p in prepared),
        "payloads": sum(len(part) for p in prepared for part in p.parts),
        "chars": chars,
        "source_tokens": chars // 4,
        "estimate_usd": round(chars / 1e6 * USD_PER_MILLION_CHARS, 2),
        "estimate_range_usd": [round(chars / 1e6 * x, 2) for x in USD_RANGE],
        "judge_estimate_usd": round(runs * JUDGE_USD_PER_RUN, 2),
        "scrubbed": dict(scrub_counts),
        "passed_over": passed,
    }


def print_report(numbers: dict, sending: bool) -> None:
    print(
        f"Sessions to send: {numbers['sessions']} ({numbers['payloads']} hooks in "
        f"{numbers['requests']} requests)"
    )
    for reason, n in sorted(numbers["passed_over"].items()):
        print(f"  passed over, {reason}: {n}")
    print(
        f"Text Bombos extracts: {numbers['chars']:,} characters "
        f"(about {numbers['source_tokens']:,} tokens)"
    )
    low, high = numbers["estimate_range_usd"]
    print(
        f"Estimated extraction cost: ${numbers['estimate_usd']} (between ${low} and ${high}), "
        f"plus about ${numbers['judge_estimate_usd']} for judging the sessions' turns"
    )
    if numbers["scrubbed"]:
        kinds = ", ".join(f"{kind} {n}" for kind, n in sorted(numbers["scrubbed"].items()))
        print(f"Secret-shaped values replaced by a marker before sending: {kinds}")
    else:
        print("Secret-shaped values replaced before sending: none found")
    print("  (pattern-based: a password pasted as plain prose is not caught)")
    print(
        "After a large backfill, Bombos first judges the backlog; judging your live sessions "
        "waits behind it."
    )
    if not sending:
        print("Nothing was sent. Run again with --send to send these sessions.")
        if numbers["passed_over"].get("sent before"):
            print(
                "  With --send, Bombos is first asked which sessions sent before stopped in "
                "extraction or are missing; those are sent again too."
            )
    if (Path(__file__).resolve().parents[1] / "claude-ai-extension").is_dir():
        print(
            "Your claude.ai chats are not in this: they go through Bombos's Chrome extension, "
            "and /bombos:init names the folder to load in Chrome."
        )


def _kept(plugin_data: str | None) -> dict:
    """The url and token the plugin's hook left in its data folder, else the token the sign-in
    kept: Claude Code hands the install's settings to hooks only, and this runs in Claude's
    own shell."""
    data = plugin_data or os.environ.get("CLAUDE_PLUGIN_DATA")
    if not data:
        return {}
    try:
        found = json.loads((Path(data) / "connection.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(found, dict):
        return {}
    if not found.get("token"):
        # No token configured: the one /bombos:init's sign-in kept for this URL.
        try:
            signed = json.loads((Path(data) / "sign-in.json").read_text())
        except (OSError, ValueError):
            signed = {}
        if not isinstance(signed, dict):
            signed = {}
        if str(found.get("url") or "").rstrip("/") == str(signed.get("url") or ""):
            found["token"] = signed.get("token") or ""
    return found


def _token(token_file: str | None, kept: dict) -> str:
    if token_file:
        return Path(token_file).expanduser().read_text().strip()
    token = (
        os.environ.get("CLAUDE_PLUGIN_OPTION_TOKEN")
        or os.environ.get("BOMBOS_TOKEN")
        or str(kept.get("token") or "")
    ).strip()
    if not token:
        raise SystemExit(
            "No Bombos token: the plugin keeps it after your first prompt in a session (start "
            "one, then run this again), or set BOMBOS_TOKEN, or pass --token-file with the "
            "path of a file holding it."
        )
    return token


def _url(url: str | None, kept: dict) -> str:
    found = (
        url
        or os.environ.get("CLAUDE_PLUGIN_OPTION_URL")
        or os.environ.get("BOMBOS_URL")
        or str(kept.get("url") or "")
    ).strip()
    if not found:
        raise SystemExit(
            "No Bombos URL: the plugin keeps it after your first prompt in a session (start "
            "one, then run this again), or set BOMBOS_URL, or pass --url."
        )
    return found.rstrip("/")


class OutOfOrder(Exception):
    """Bombos answered that a part did not follow the one before it."""


def _post(url: str, token: str, body: dict) -> dict:
    request = urllib.request.Request(
        f"{url}{HISTORY_PATH}",
        data=json.dumps({"client": CLIENT, "conversation": body}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=SEND_TIMEOUT) as answer:
            return json.loads(answer.read())
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        if error.code == 409:
            raise OutOfOrder(detail) from error
        # A non-JSON body (a proxy's error page) still says why; nothing is lost by showing it raw.
        with contextlib.suppress(ValueError, KeyError, TypeError):
            detail = str(json.loads(detail)["detail"])
        if error.code == 503:
            # Bombos is not extracting now: nothing more is sent, nor marked sent.
            raise SystemExit(f"Not sent: {detail}") from error
        raise SystemExit(
            f"Bombos refused part {body['part'] + 1} of session {body['session_id']} "
            f"({error.code}): {detail}"
        ) from error


def ask_again(url: str, token: str, sent: dict) -> dict[str, list[str]]:
    """Of the sessions sent before, those Bombos says to send again: ``stopped`` (their
    extraction stopped) and ``missing`` (memory does not hold them). A Bombos that predates the
    question answers 404, and nothing is sent again."""
    found: dict[str, list[str]] = {"stopped": [], "missing": []}
    ids = sorted(sent)
    for start in range(0, len(ids), ASK_BATCH):
        request = urllib.request.Request(
            f"{url}{STOPPED_PATH}",
            data=json.dumps({"session_ids": ids[start : start + ASK_BATCH]}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=SEND_TIMEOUT) as answer:
                batch = json.loads(answer.read())
        except urllib.error.HTTPError as error:
            if error.code == 404:
                print(
                    "This Bombos does not say which sessions sent before stopped; none sent again."
                )
                return {"stopped": [], "missing": []}
            detail = error.read().decode(errors="replace")
            raise SystemExit(
                f"Bombos refused to say which sessions to send again ({error.code}): {detail}"
            ) from error
        found["stopped"] += batch["stopped"]
        found["missing"] += batch["missing"]
    return found


def send_session(url: str, token: str, prepared: Prepared) -> dict:
    """Send one session's parts in order; the last part's answer (``skipped`` when Bombos had
    it already, ``resumed`` when its stopped extraction was picked up). A refused order (the
    server lost the session's state) sends the session again from its first part, once."""
    session = prepared.session
    for attempt in (1, 2):
        try:
            answer: dict = {}
            for i, payloads in enumerate(prepared.parts):
                answer = _post(
                    url,
                    token,
                    {
                        "session_id": session.session_id,
                        "part": i,
                        "parts": len(prepared.parts),
                        "run_ids": run_ids(session),
                        "payloads": payloads,
                    },
                )
            return answer
        except OutOfOrder as refused:
            if attempt == 2:
                raise SystemExit(
                    f"Bombos refused session {session.session_id} out of order twice: {refused}"
                ) from refused
    raise AssertionError("unreachable")


def _ledger(state: Path, line: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    with (state / "ledger.jsonl").open("a") as ledger:
        ledger.write(json.dumps(line) + "\n")


def main(argv: list[str] | None = None) -> int:
    args = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    args.add_argument("--send", action="store_true", help="send; without it nothing leaves")
    args.add_argument(
        "--since", type=datetime.fromisoformat, help="sessions active since, ISO date"
    )
    args.add_argument("--project", help="only sessions started under this directory")
    args.add_argument("--max-sessions", type=int, help="the newest N sessions only")
    args.add_argument("--root", action="append", default=[], help="another projects folder")
    args.add_argument("--url", help="Bombos URL (else the plugin's setting or BOMBOS_URL)")
    args.add_argument("--token-file", help="a file holding your personal token")
    args.add_argument("--state-dir", help="where the ledger and the sent list live")
    args.add_argument("--plugin-data", help="the plugin's data folder (the command passes it)")
    opts = args.parse_args(argv)

    if opts.state_dir:
        state = Path(opts.state_dir)
    elif opts.plugin_data:
        state = Path(opts.plugin_data) / "backfill"
    else:
        state = state_dir()
    sent_path = state / "sent.json"
    sent = json.loads(sent_path.read_text()) if sent_path.exists() else {}
    again: dict[str, list[str]] = {"stopped": [], "missing": []}
    if opts.send:
        kept = _kept(opts.plugin_data)
        url, token = _url(opts.url, kept), _token(opts.token_file, kept)
        again = ask_again(url, token, sent)
    roots = [_config_dir() / "projects", *(Path(r).expanduser() for r in opts.root)]
    since = opts.since.replace(tzinfo=opts.since.tzinfo or UTC) if opts.since else None
    project = str(Path(opts.project).expanduser().resolve()) if opts.project else None
    files, passed = select(
        roots,
        since=since,
        project=project,
        max_sessions=opts.max_sessions,
        sent=sent,
        now=time.time(),
        dreams=dream_folder(opts.plugin_data),
        again=frozenset(again["stopped"] + again["missing"]),
    )
    prepared = [p for p in map(prepare, files) if p is not None]
    numbers = report(prepared, passed)
    print_report(numbers, opts.send)
    for reason, ids in (
        ("extraction stopped", again["stopped"]),
        ("not in Bombos", again["missing"]),
    ):
        if ids:
            print(f"  sent before, sent again because its {reason}: {len(ids)}")
    line = {"at": datetime.now(UTC).isoformat(), "sent": opts.send, **numbers}
    if not opts.send:
        _ledger(state, line)
        return 0

    landed = skipped = resumed = 0
    try:
        for p in prepared:
            answer = send_session(url, token, p)
            if answer.get("resumed"):
                resumed += 1
                said = "sent again, its stopped extraction picked up"
            elif answer.get("skipped"):
                skipped += 1
                said = "already in Bombos"
            else:
                landed += 1
                said = "sent"
            sent[p.session.session_id] = _stamp(p.session.path)
            state.mkdir(parents=True, exist_ok=True)
            sent_path.write_text(json.dumps(sent, indent=1))
            print(f"  {p.session.session_id}: {said}")
    finally:
        _ledger(
            state,
            {
                **line,
                "landed_sessions": landed,
                "skipped_sessions": skipped,
                "resumed_sessions": resumed,
            },
        )
    picked = f", {resumed} picked up again where extraction had stopped" if resumed else ""
    print(f"Done: {landed} sessions sent, {skipped} Bombos had already{picked}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

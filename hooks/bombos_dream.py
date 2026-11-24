"""The plugin's dream runner: claims Bombos's dreaming work and runs it as headless Claude Code.

Standard library only; started detached by the SessionEnd hook (``bombos_hook.py``) under the
same Python. One runner per install at a time (a lock file in the plugin's data folder; a lock
whose runner died is taken over). It asks ``<url>/doorway/dreams/claim`` for an item, naming its client; for
one, it writes an MCP config naming the dream endpoint with the claim and runs
``claude -p`` on the person's own subscription with that endpoint's tools only. It claims again
until Bombos answers 204, at most three items per start. Every step goes to ``runner.log`` in
``<plugin data>/dream/``; a failure is logged with its cause and ends the runner.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from bombos_hook import _ipv4_loopback, _kept_connection, _setting
from bombos_workspace import NO_WINDOW

CLAIM_PATH = "/doorway/dreams/claim"
DREAM_MCP_PATH = "/doorway/dream/mcp"
CLIENT = "claude-code"
MODELS = {"large": "opus", "medium": "sonnet"}
"""Claude Code's model alias per reasoning tier a claim names."""
SERVER = "bombos_dream"
MAX_ITEMS = 3
CLAIM_TIMEOUT = 30.0
# A tidy session runs minutes; one that runs this long is stuck.
SESSION_TIMEOUT = float(os.environ.get("BOMBOS_DREAM_SESSION_TIMEOUT") or 45 * 60)
# A lock older than every item's session run back to back belongs to a runner that is gone.
LOCK_MAX_AGE = MAX_ITEMS * SESSION_TIMEOUT + 10 * 60


class RunnerError(Exception):
    """A failure that ends the runner; its message is the cause logged."""


def data_dir() -> Path:
    given = os.environ.get("CLAUDE_PLUGIN_DATA")
    return Path(given) if given else Path(tempfile.gettempdir()) / "bombos-plugin-data"


def dream_dir() -> Path:
    return data_dir() / "dream"


def log(message: str) -> None:
    folder = dream_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "runner.log").open("a", encoding="utf-8") as out:
        out.write(f"{datetime.now(UTC).isoformat()} [{os.getpid()}] {message}\n")


def connection() -> tuple[str, str]:
    """The URL and token as the hook script finds them: the plugin's options, the environment,
    else the connection file a hook left in the data folder."""
    url = _setting("URL", "BOMBOS_URL")
    token = _setting("TOKEN", "BOMBOS_TOKEN")
    if not (url and token):
        kept_url, kept_token = _kept_connection(data_dir())
        url, token = url or kept_url, token or kept_token
    return _ipv4_loopback(url.rstrip("/")), token


# ---- one runner per install ---------------------------------------------------------------------


def lock_path() -> Path:
    return dream_dir() / "runner.lock"


def _alive(pid: int) -> bool:
    """Whether a process lives; on Windows signal 0 would interrupt it, so there only the
    lock's age decides."""
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stale(path: Path) -> bool:
    try:
        age = time.time() - path.stat().st_mtime
        pid = int(json.loads(path.read_text()).get("pid"))
    except (OSError, ValueError, TypeError, AttributeError):
        return True
    return age > LOCK_MAX_AGE or not _alive(pid)


def take_lock() -> bool:
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if not _stale(path):
                return False
            log("a stale lock was left by a runner that is gone; taking it over")
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            continue
        with os.fdopen(fd, "w") as out:
            json.dump({"pid": os.getpid(), "started": datetime.now(UTC).isoformat()}, out)
        return True
    return False


def release_lock() -> None:
    with contextlib.suppress(FileNotFoundError):
        lock_path().unlink()


# ---- claim and run --------------------------------------------------------------------------------


def claim(url: str, token: str) -> dict | None:
    request = urllib.request.Request(
        f"{url}{CLAIM_PATH}",
        data=json.dumps({"client": CLIENT}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=CLAIM_TIMEOUT) as answer:
            if answer.status == 204:
                return None
            body = answer.read()
    except urllib.error.HTTPError as error:
        raise RunnerError(f"claim answered HTTP {error.code}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise RunnerError(f"claim could not reach {url}: {error}") from error
    try:
        item = json.loads(body)
    except ValueError as error:
        raise RunnerError(f"claim answered no JSON: {body[:200]!r}") from error
    missing = [
        key
        for key in ("claim", "session_id", "kind", "tier", "system_prompt", "opening")
        if not item.get(key)
    ]
    if missing:
        raise RunnerError(f"claim answered an item without {', '.join(missing)}")
    if item["tier"] not in MODELS:
        raise RunnerError(f"claim answered tier {item['tier']!r}, which no model here serves")
    return item


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(text)


def mcp_config(url: str, token: str, item: dict) -> dict:
    return {
        "mcpServers": {
            SERVER: {
                "type": "http",
                "url": f"{url}{DREAM_MCP_PATH}",
                "headers": {
                    "Authorization": f"Bearer {token}",
                    "X-Bombos-Dream": item["claim"],
                },
            }
        }
    }


def command(claude: str, item: dict, config: Path, system_prompt: Path) -> list[str]:
    """The headless session: the claimed model and prompt, the dream endpoint's tools only.
    The opening goes on stdin, so no variadic flag swallows it; the system prompt from a file,
    so a long one fits Windows' command line."""
    return [
        claude,
        "-p",
        "--session-id",
        item["session_id"],
        "--model",
        MODELS[item["tier"]],
        "--system-prompt-file",
        str(system_prompt),
        "--mcp-config",
        str(config),
        "--strict-mcp-config",
        "--tools",
        "",
        "--allowedTools",
        f"mcp__{SERVER}",
        "--permission-mode",
        "dontAsk",
    ]


# A hook runs inside the person's session, whose environment carries that session's own
# variables (its id, its host's sockets and tokens in the desktop app); a child that inherits
# them takes itself for a part of that session. Every ``CLAUDE*`` variable is dropped but the
# person's own choices of provider, account and config folder.
KEPT_CLAUDE_VARS = ("CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR")


def _parent_session_var(name: str) -> bool:
    return name.startswith("CLAUDE") and not name.startswith(KEPT_CLAUDE_VARS)


def child_env(claim: str) -> dict[str, str]:
    """The dream session's environment: this one without the parent session's variables, the
    claim, and auto-memory off."""
    env = {k: v for k, v in os.environ.items() if not _parent_session_var(k)}
    env["BOMBOS_DREAM"] = claim
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def run_item(url: str, token: str, item: dict) -> None:
    claude = shutil.which("claude")
    if claude is None:
        raise RunnerError("no `claude` on PATH")
    session = item["session_id"]
    folder = dream_dir() / "sessions" / session
    folder.mkdir(parents=True, exist_ok=True)
    config = dream_dir() / "mcp" / f"{session}.json"
    system_prompt = dream_dir() / "mcp" / f"{session}.prompt.md"
    _write_private(config, json.dumps(mcp_config(url, token, item)))
    _write_private(system_prompt, item["system_prompt"])
    env = child_env(item["claim"])
    argv = command(claude, item, config, system_prompt)
    log(f"running {item['kind']} session {session} on {MODELS[item['tier']]} in {folder}")
    started = time.monotonic()
    try:
        done = subprocess.run(
            argv,
            input=item["opening"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=folder,
            env=env,
            timeout=SESSION_TIMEOUT,
            check=False,
            **NO_WINDOW,
        )
    except subprocess.TimeoutExpired as error:
        raise RunnerError(f"session {session} ran past {SESSION_TIMEOUT:.0f} s; killed") from error
    except OSError as error:
        raise RunnerError(f"session {session} could not start: {error}") from error
    finally:
        with contextlib.suppress(OSError):
            config.unlink()
        with contextlib.suppress(OSError):
            system_prompt.unlink()
    took = time.monotonic() - started
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or "").strip()[-2000:]
        raise RunnerError(f"session {session} exited {done.returncode} after {took:.0f} s: {tail}")
    log(f"session {session} finished in {took:.0f} s")


def run() -> int:
    if not take_lock():
        log("another runner of this install is running; this one stops")
        return 0
    try:
        url, token = connection()
        if not url or not token:
            raise RunnerError("no Bombos URL or token")
        log("runner started")
        for _ in range(MAX_ITEMS):
            item = claim(url, token)
            if item is None:
                log("nothing to claim (204); runner ends")
                return 0
            log(f"claimed {item['kind']} item {item['claim']} (session {item['session_id']})")
            run_item(url, token, item)
        log(f"ran {MAX_ITEMS} items, the most per start; runner ends")
        return 0
    except RunnerError as error:
        log(f"FAILED: {error}; runner ends")
        return 1
    except Exception as error:
        log(f"FAILED unexpectedly: {error!r}; runner ends")
        raise
    finally:
        release_lock()


if __name__ == "__main__":
    sys.exit(run())

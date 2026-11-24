"""A workspace's selected documents to Bombos, from the version the team merged.

Standard library only. The selection is ``.bombos/settings.json`` at the workspace root (the git
top level, else the session's folder). A git workspace with ``origin`` is read from the remote's
default branch as last fetched, one without a remote from its local default branch, a folder
without git from disk; the working copy of a git workspace is never read and nothing is fetched.

Entry points: ``--propose``, ``--write``, ``--apply`` and ``--decline`` take the plugin's data
folder and act on the current directory's workspace; ``--sync <cwd>`` is started detached by the
hook script and finds the data folder in ``CLAUDE_PLUGIN_DATA``. Every sync outcome is one line
in ``<plugin data>/workspace/sync.log``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from command_patterns import repository

# Every child a hook or its detached work starts runs without a console window of its own. On
# Windows a console program (git, claude, python) started by a process with no console gets a
# fresh visible one; the session start and end hooks' git calls and detached sync and dream
# runner flashed a window each, a dozen per chat opened or closed in VS Code (Lou, 16 November
# 2026). CREATE_NO_WINDOW gives the child a hidden console, which its own children inherit.
NO_WINDOW: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}

SETTINGS = Path(".bombos") / "settings.json"
DEFAULT_INCLUDE = ["**/*.md", "**/*.mdx", "**/README*", "**/AGENTS.md", "**/*.txt", "**/*.rst"]
DEFAULT_EXCLUDE = [
    "**/CHANGELOG*",
    "**/LICENSE*",
    "**/node_modules/**",
    "**/vendor/**",
    "**/.git/**",
    "**/dist/**",
    "**/build/**",
    "**/.venv/**",
    "deprecated/**",
]
DEFAULT_MAX_KB = 200
PLAN_PATH = "/claude-code/documents/plan"
DOCUMENTS_PATH = "/claude-code/documents"
PLAN_TIMEOUT = 60.0
SEND_TIMEOUT = 300.0
GIT_TIMEOUT = 60.0
BATCH_BYTES = 1_000_000
# A sync runs seconds; a lock this old belongs to one that is gone.
LOCK_MAX_AGE = 15 * 60
# A send only queues the documents; whether they landed shows in the next plan. So a send is
# checked once more, after Bombos had time to land it, before the workspace counts as synced.
RECHECK_AFTER = 120.0
SESSION_LINE = (
    "Bombos: this workspace's documents are not in Bombos yet. "
    "Run /bombos:init-workspace to choose them."
)


UNSIDED_LINE = (
    "Bombos: you have not chosen whether this workspace's documents are private or public. "
    "Run /bombos:init-workspace to choose; nothing is sent until then."
)


class WorkspaceError(Exception):
    """A failure that stops a sync; its message is the reason logged or printed."""


class Unsided(WorkspaceError):
    """Bombos takes nothing of the workspace until this person chose its side (HTTP 409)."""


# ---- where things are -----------------------------------------------------------------------


def root_of(cwd: str) -> Path:
    return Path(repository(cwd)[0])


def settings_path(root: Path) -> Path:
    return root / SETTINGS


def _root_hash(root: Path) -> str:
    return hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]


def workspace_dir(data: Path) -> Path:
    return data / "workspace"


def notice_path(data: Path, root: Path) -> Path:
    return workspace_dir(data) / f"notice-{_root_hash(root)}.txt"


def unsided_path(data: Path, root: Path) -> Path:
    """Present while Bombos refuses the workspace for want of this person's side; holds the
    session id the hook last told it in."""
    return workspace_dir(data) / f"unsided-{_root_hash(root)}.txt"


def _state_path(data: Path, root: Path) -> Path:
    return workspace_dir(data) / f"state-{_root_hash(root)}.json"


def _declined_path(data: Path) -> Path:
    return workspace_dir(data) / "declined.json"


def declined(data: Path) -> list[str]:
    try:
        found = json.loads(_declined_path(data).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [str(r) for r in found] if isinstance(found, list) else []


def is_declined(data: Path, root: Path) -> bool:
    return str(root) in declined(data)


def log(data: Path, message: str) -> None:
    folder = workspace_dir(data)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "sync.log").open("a", encoding="utf-8") as out:
        now = datetime.now(timezone.utc).isoformat()  # noqa: UP017 - runs on Python 3.9
        out.write(f"{now} [{os.getpid()}] {message}\n")


def _connection(data: Path) -> tuple[str, str]:
    """The URL and token as the hook script finds them: the plugin's options, the environment,
    else the connection file a hook left in the data folder. Imported here, not at the top,
    because the hook script imports this module."""
    from bombos_hook import _ipv4_loopback, _kept_connection, _setting

    url = _setting("URL", "BOMBOS_URL")
    token = _setting("TOKEN", "BOMBOS_TOKEN")
    if not (url and token):
        kept_url, kept_token = _kept_connection(data)
        url, token = url or kept_url, token or kept_token
    return _ipv4_loopback(url.rstrip("/")), token


# ---- settings ---------------------------------------------------------------------------------


def defaults() -> dict:
    return {
        "workspace": str(uuid.uuid4()),
        "documents": {
            "include": list(DEFAULT_INCLUDE),
            "exclude": list(DEFAULT_EXCLUDE),
            "max_kb": DEFAULT_MAX_KB,
            "branch": None,
        },
    }


def read_settings(root: Path) -> dict | None:
    path = settings_path(root)
    if not path.exists():
        return None
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise WorkspaceError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(found, dict):
        raise WorkspaceError(f"{path} holds no JSON object")
    return found


def _selection(settings: dict | None) -> dict:
    documents = (settings or {}).get("documents") or {}
    exclude = documents.get("exclude")
    return {
        "include": list(documents.get("include") or DEFAULT_INCLUDE),
        "exclude": list(DEFAULT_EXCLUDE if exclude is None else exclude),
        "max_kb": float(documents.get("max_kb") or DEFAULT_MAX_KB),
        "branch": documents.get("branch") or None,
    }


def write_settings(root: Path) -> tuple[dict, bool]:
    """The settings file, written with the defaults when there is none, and given a workspace
    id when it has none; whether anything was written."""
    current = read_settings(root)
    if current is not None and current.get("workspace"):
        return current, False
    settings = defaults() if current is None else {**current, "workspace": str(uuid.uuid4())}
    path = settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return settings, True


def _glob(pattern: str) -> re.Pattern:
    """A glob over a ``/``-separated relative path: ``**`` any folders, ``*`` and ``?`` within
    one name."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def _matcher(patterns: list[str]):
    compiled = [_glob(p) for p in patterns]
    return lambda path: any(c.match(path) for c in compiled)


# ---- the repository key; mirrors src/learning_loop/claude_code/repo.py repo_key ----------------

_SCP = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>[^/].*)$")


def repo_key(remote: str | None) -> str | None:
    """The repository's record key for ``remote``; None when there is none or it names no
    host, owner and repository. Mirrors ``repo_key`` in ``src/learning_loop/claude_code/repo.py``,
    so a document lands under the key its Read and Edit steps reference."""
    remote = (remote or "").strip()
    if not remote:
        return None
    if "://" in remote:
        parts = urlsplit(remote)
        host, path = parts.hostname or "", parts.path
    else:
        match = _SCP.match(remote)
        if match is None:
            return None
        host, path = match["host"], match["path"]
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.strip("/")
    if not host or path.count("/") < 1:
        return None
    return f"{host.lower()}/{path}"


# ---- reading the workspace ----------------------------------------------------------------------


def _git(root: Path, *args: str, check: bool = True) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
            **NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"git {' '.join(args)} could not run: {error}") from error
    if done.returncode != 0:
        if check:
            stderr = done.stderr.decode("utf-8", "replace").strip()
            raise WorkspaceError(f"git {' '.join(args)} failed: {stderr}")
        return None
    return done.stdout.decode("utf-8", "replace").strip()


def _commit(root: Path, ref: str) -> str | None:
    return _git(root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False) or None


class Source:
    """Where the documents are read from, under which key they land, and the remote and folder
    the person's privacy setting for the workspace is kept under."""

    def __init__(
        self,
        kind: str,
        key: str,
        name: str,
        ref: str | None,
        commit: str | None,
        *,
        remote: str | None,
        folder: str,
    ):
        self.remote = remote
        self.folder = folder
        self.kind = kind
        self.key = key
        self.name = name
        self.ref = ref
        self.commit = commit


def source(root: Path, settings: dict | None) -> Source:
    """The table of the contract: origin's default branch under the repository key; a local
    default branch, or the files on disk, under ``workspace/<id>``."""
    selection = _selection(settings)
    workspace_key = f"workspace/{(settings or {}).get('workspace') or '<new id>'}"
    if not (root / ".git").exists():
        return Source("disk", workspace_key, root.name, None, None, remote=None, folder=str(root))
    remote = _git(root, "remote", "get-url", "origin", check=False)
    branch = selection["branch"]
    if remote:
        if branch:
            refs = [f"refs/remotes/origin/{branch}"]
        else:
            head = _git(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False)
            refs = [head] if head else []
            refs += ["refs/remotes/origin/main", "refs/remotes/origin/master"]
        for ref in refs:
            commit = _commit(root, ref)
            if commit:
                short = ref.replace("refs/remotes/", "", 1)
                key = repo_key(remote)
                # A remote naming no host and repository (a local path) has no repository key.
                name = key.rsplit("/", 1)[-1] if key else root.name
                return Source(
                    "remote",
                    key or workspace_key,
                    name,
                    short,
                    commit,
                    remote=remote,
                    folder=str(root),
                )
        raise WorkspaceError(
            f"origin has no default branch fetched here (tried {', '.join(refs)}); run git fetch"
        )
    if branch:
        refs = [f"refs/heads/{branch}"]
    else:
        configured = _git(root, "config", "--get", "init.defaultBranch", check=False)
        refs = [f"refs/heads/{configured}"] if configured else []
        refs += ["refs/heads/main", "refs/heads/master", "HEAD"]
    for ref in refs:
        commit = _commit(root, ref)
        if commit:
            short = ref.replace("refs/heads/", "", 1)
            return Source(
                "local", workspace_key, root.name, short, commit, remote=None, folder=str(root)
            )
    raise WorkspaceError("this repository has no commit to read from yet")


class Listing:
    """The selected files and what the selection left out. A file of a git tree is listed by
    its blob sha and size alone; its text is read only when it is sent (``with_text``)."""

    def __init__(self) -> None:
        self.files: list[dict] = []
        self.over_cap = 0
        self.not_text = 0
        self.bytes = 0


def _git_listing(root: Path, src: Source, selection: dict) -> Listing:
    included = _matcher(selection["include"])
    excluded = _matcher(selection["exclude"])
    cap = selection["max_kb"] * 1024
    listing = Listing()
    raw = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "-l", "-z", src.commit or ""],
        capture_output=True,
        timeout=GIT_TIMEOUT,
        check=False,
        **NO_WINDOW,
    )
    if raw.returncode != 0:
        stderr = raw.stderr.decode("utf-8", "replace").strip()
        raise WorkspaceError(f"git ls-tree {src.ref} failed: {stderr}")
    for entry in raw.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, path_bytes = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) != 4 or fields[1] != b"blob":
            continue
        path = path_bytes.decode("utf-8", "surrogateescape")
        if not included(path) or excluded(path):
            continue
        size = int(fields[3])
        if size > cap:
            listing.over_cap += 1
            continue
        try:
            path.encode("utf-8")
        except UnicodeError:
            listing.not_text += 1
            continue
        listing.files.append({"path": path, "signal": fields[2].decode("ascii"), "size": size})
        listing.bytes += size
    return listing


def with_text(root: Path, files: list[dict]) -> list[dict]:
    """``files`` as the send takes them, the text of a git blob read here. A blob that is not
    UTF-8 is sent with no text: Bombos then holds its version and nothing of it, so it is
    neither read nor planned again until it changes."""
    unread = [f for f in files if "text" not in f]
    blobs = dict(
        zip(  # noqa: B905 - runs on Python 3.9
            (f["path"] for f in unread), _cat_files(root, [f["signal"] for f in unread])
        )
    )
    out = []
    for f in files:
        text = f.get("text")
        if text is None:
            try:
                text = blobs[f["path"]].decode("utf-8")
            except UnicodeError:
                text = ""
        out.append({"path": f["path"], "signal": f["signal"], "text": text})
    return out


def _cat_files(root: Path, shas: list[str]) -> list[bytes]:
    """Each blob's bytes, by one ``git cat-file --batch``."""
    if not shas:
        return []
    done = subprocess.run(
        ["git", "-C", str(root), "cat-file", "--batch"],
        input="".join(f"{sha}\n" for sha in shas).encode("ascii"),
        capture_output=True,
        timeout=GIT_TIMEOUT,
        check=False,
        **NO_WINDOW,
    )
    if done.returncode != 0:
        raise WorkspaceError(f"git cat-file failed: {done.stderr.decode('utf-8', 'replace')}")
    out, at, bodies = done.stdout, 0, []
    for sha in shas:
        end = out.index(b"\n", at)
        header = out[at:end].split()
        if len(header) != 3:
            raise WorkspaceError(f"git cat-file gave no blob for {sha}")
        size = int(header[2])
        bodies.append(out[end + 1 : end + 1 + size])
        at = end + 1 + size + 1
    return bodies


def _disk_walk(root: Path, selection: dict):
    included = _matcher(selection["include"])
    excluded = _matcher(selection["exclude"])
    for folder, dirs, names in os.walk(root):
        relative_folder = Path(folder).relative_to(root).as_posix()
        prefix = "" if relative_folder == "." else f"{relative_folder}/"
        dirs[:] = sorted(d for d in dirs if d != ".git" and not excluded(f"{prefix}{d}/x"))
        for name in sorted(names):
            path = f"{prefix}{name}"
            if included(path) and not excluded(path):
                yield path, Path(folder) / name


def _disk_fingerprint(root: Path, selection: dict) -> str:
    """A cheap hash of the selected files' names, sizes and change times."""
    digest = hashlib.sha256()
    for path, full in _disk_walk(root, selection):
        stat = full.stat()
        digest.update(f"{path}\0{stat.st_size}\0{stat.st_mtime_ns}\n".encode("utf-8", "replace"))
    return digest.hexdigest()


def _disk_listing(root: Path, selection: dict) -> Listing:
    cap = selection["max_kb"] * 1024
    listing = Listing()
    for path, full in _disk_walk(root, selection):
        if full.stat().st_size > cap:
            listing.over_cap += 1
            continue
        body = full.read_bytes()
        try:
            path.encode("utf-8")
            text = body.decode("utf-8")
        except UnicodeError:
            listing.not_text += 1
            continue
        signal = hashlib.sha256(body).hexdigest()
        listing.files.append({"path": path, "signal": signal, "text": text})
        listing.bytes += len(body)
    return listing


def list_documents(root: Path, src: Source, selection: dict) -> Listing:
    if src.kind == "disk":
        return _disk_listing(root, selection)
    return _git_listing(root, src, selection)


# ---- the two routes -----------------------------------------------------------------------------


def _post(url: str, token: str, path: str, body: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        f"{url}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            raw = answer.read()
    except urllib.error.HTTPError as error:
        reason = error.read().decode("utf-8", "replace").strip()
        with contextlib.suppress(ValueError, AttributeError):
            found = json.loads(reason)
            reason = str(found.get("detail") or found.get("reason") or reason)
        kind = Unsided if error.code == 409 else WorkspaceError
        raise kind(f"{path} answered HTTP {error.code}: {reason}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise WorkspaceError(f"{path} could not reach {url}: {error}") from error
    try:
        found = json.loads(raw)
    except ValueError as error:
        raise WorkspaceError(f"{path} answered no JSON: {raw[:200]!r}") from error
    if not isinstance(found, dict):
        raise WorkspaceError(f"{path} answered no JSON object")
    return found


def _workspace_body(src: Source) -> dict:
    return {
        "key": src.key,
        "name": src.name,
        "commit": src.commit,
        "remote": src.remote,
        "folder": src.folder,
    }


def plan(url: str, token: str, src: Source, listing: Listing) -> dict:
    files = [
        {
            "path": f["path"],
            "signal": f["signal"],
            "characters": len(f["text"]) if "text" in f else f["size"],
        }
        for f in listing.files
    ]
    return _post(
        url, token, PLAN_PATH, {"workspace": _workspace_body(src), "files": files}, PLAN_TIMEOUT
    )


def batches(files: list[dict], gone: list[str]) -> list[dict]:
    """The send split into bodies of at most ``BATCH_BYTES`` of files each; ``gone`` and
    ``last`` ride the final one, which exists even when no file is sent."""
    out: list[list[dict]] = [[]]
    size = 0
    for entry in files:
        entry_size = len(json.dumps(entry).encode("utf-8"))
        if out[-1] and size + entry_size > BATCH_BYTES:
            out.append([])
            size = 0
        out[-1].append(entry)
        size += entry_size
    bodies = [{"files": chunk} for chunk in out]
    bodies[-1]["gone"] = list(gone)
    bodies[-1]["last"] = True
    return bodies


# ---- one sync -----------------------------------------------------------------------------------


def _ancestor(root: Path, older: str, newer: str) -> bool:
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", older, newer],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
            **NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"git merge-base could not run: {error}") from error
    return done.returncode == 0


def _held_here(root: Path, commit: str) -> bool:
    return _git(root, "cat-file", "-e", f"{commit}^{{commit}}", check=False) is not None


def behind(root: Path, src: Source, held_commit: str | None) -> bool:
    """A clone that is behind what Bombos holds sends nothing: the tip is an ancestor of the
    held commit, or the held commit is not in this clone (the usual case: a teammate merged
    and this clone has not fetched). Ahead or diverged sends. A clone cannot tell "not fetched
    yet" from "rewritten away by a force push", so after a force push only a clone that still
    holds the old commit moves Bombos on."""
    if src.kind != "remote" or not held_commit or held_commit == src.commit:
        return False
    if not _held_here(root, held_commit):
        return True
    return _ancestor(root, src.commit or "", held_commit)


def _settings_hash(root: Path) -> str:
    try:
        return hashlib.sha256(settings_path(root).read_bytes()).hexdigest()
    except OSError:
        return "none"


def _state(root: Path, src: Source, selection: dict) -> dict:
    state = {"commit": src.commit, "settings": _settings_hash(root)}
    if src.kind == "disk":
        state["listing"] = _disk_fingerprint(root, selection)
    return state


def _read_state(data: Path, root: Path) -> dict | None:
    try:
        return json.loads(_state_path(data, root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_state(data: Path, root: Path, state: dict) -> None:
    path = _state_path(data, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _write_notice(data: Path, root: Path, count: int, removed: int) -> None:
    if count:
        noun = "document is" if count == 1 else "documents are"
        line = f"Bombos: {count} {noun} being updated in Bombos"
        if removed:
            line += f", {removed} removed"
    else:
        noun = "document is" if removed == 1 else "documents are"
        line = f"Bombos: {removed} {noun} being removed from Bombos"
    path = notice_path(data, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(line + ".", encoding="utf-8")


class Outcome:
    def __init__(self, message: str, sent: int = 0, removed: int = 0):
        self.message = message
        self.sent = sent
        self.removed = removed


def sync(data: Path, root: Path, *, force: bool = False, notice: bool = True) -> Outcome:
    """List, plan, and send what the plan names; nothing when the state file says nothing
    changed (unless forced) or the clone is behind. ``notice`` is off for a command, which says
    what it sent itself. Raises WorkspaceError on a failure, with the state file left alone."""
    settings = read_settings(root)
    if settings is None:
        return Outcome("no settings file; nothing to do")
    if not settings.get("workspace"):
        raise WorkspaceError(f"{settings_path(root)} has no workspace id")
    selection = _selection(settings)
    src = source(root, settings)
    state = _state(root, src, selection)
    stored = _read_state(data, root) or {}
    sent_at = stored.pop("sent_at", None)
    if not force and stored == state:
        if sent_at is None:
            return Outcome("nothing changed since the last sync; no request")
        if time.time() - float(sent_at) < RECHECK_AFTER:
            return Outcome("sent moments ago; checked against Bombos at a later sync")
    url, token = _connection(data)
    if not url or not token:
        raise WorkspaceError("no Bombos URL or token here yet")
    listing = list_documents(root, src, selection)
    marker = unsided_path(data, root)
    try:
        answer = plan(url, token, src, listing)
    except Unsided:
        if not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("", encoding="utf-8")
        return Outcome("no side chosen for this workspace yet; sent nothing")
    marker.unlink(missing_ok=True)
    held_commit = answer.get("held_commit")
    if behind(root, src, held_commit):
        _write_state(data, root, state)
        return Outcome(f"behind what Bombos holds ({held_commit}); sent nothing")
    wanted = set(answer.get("send") or [])
    files = with_text(root, [f for f in listing.files if f["path"] in wanted])
    gone = list(answer.get("gone") or [])
    if not files and not gone and (src.commit is None or held_commit == src.commit):
        _write_state(data, root, state)
        return Outcome(f"up to date ({len(listing.files)} documents held); sent nothing")
    if notice and (files or gone):
        _write_notice(data, root, len(files), len(gone))
    taken = removed = 0
    for body in batches(files, gone):
        # A long send keeps the workspace's lock fresh, so no second sync takes it for abandoned.
        with contextlib.suppress(OSError):
            os.utime(_lock_path(data, root))
        body = {"workspace": _workspace_body(src), **body}
        result = _post(url, token, DOCUMENTS_PATH, body, SEND_TIMEOUT)
        taken += int(result.get("taken") or 0) + int(result.get("unchanged") or 0)
        removed += int(result.get("removed") or 0)
    _write_state(data, root, {**state, "sent_at": time.time()})
    return Outcome(
        f"sent {len(files)} documents of {src.key} at {src.commit}; {removed} removed",
        sent=len(files),
        removed=removed,
    )


# ---- the one sync per workspace -----------------------------------------------------------------


def _lock_path(data: Path, root: Path) -> Path:
    return workspace_dir(data) / f"sync-{_root_hash(root)}.lock"


def _take_lock(path: Path) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                continue
            if age < LOCK_MAX_AGE:
                return False
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            continue
        with os.fdopen(fd, "w") as out:
            out.write(str(os.getpid()))
        return True
    return False


def run_sync(cwd: str) -> int:
    """``--sync``: started detached by a hook, so there is no one to raise to. Every failure is
    logged with its cause and ends this sync; the next hook's sync tries again from the plan.
    A sync started while another runs for the same workspace leaves a mark, and the running one
    syncs once more after it."""
    given = os.environ.get("CLAUDE_PLUGIN_DATA")
    data = Path(given) if given else Path(tempfile.gettempdir()) / "bombos-plugin-data"
    try:
        root = root_of(cwd)
        if read_settings(root) is None or is_declined(data, root):
            return 0
        lock = _lock_path(data, root)
        again = lock.with_suffix(".again")
        if not _take_lock(lock):
            again.parent.mkdir(parents=True, exist_ok=True)
            again.touch()
            log(data, f"{root}: another sync of this workspace is running; it syncs again after")
            return 0
        try:
            for _ in range(2):
                with contextlib.suppress(FileNotFoundError):
                    again.unlink()
                outcome = sync(data, root)
                log(data, f"{root}: {outcome.message}")
                if not again.exists():
                    break
        finally:
            with contextlib.suppress(FileNotFoundError):
                lock.unlink()
    except WorkspaceError as error:
        log(data, f"FAILED {cwd}: {error}")
        return 1
    except Exception as error:
        log(data, f"FAILED unexpectedly {cwd}: {error!r}")
        return 1
    return 0


# ---- the commands ---------------------------------------------------------------------------------


def _kb(size: int) -> str:
    return f"{max(1, round(size / 1024)) if size else 0} KB"


def _tokens(tokens: float) -> str:
    return f"{tokens / 1000:.0f}k" if tokens >= 1000 else f"{tokens:.0f}"


def _exclude_words(selection: dict, listing: Listing) -> str:
    if selection["exclude"] == DEFAULT_EXCLUDE:
        words = "changelogs, licences, vendored and build folders"
    else:
        words = ", ".join(selection["exclude"]) or "nothing"
    cap = f"{selection['max_kb']:g}"
    if listing.over_cap:
        files = "file" if listing.over_cap == 1 else "files"
        words += f"; {listing.over_cap} {files} over {cap} KB left out"
    if listing.not_text:
        files = "file" if listing.not_text == 1 else "files"
        words += f"; {listing.not_text} {files} not readable as text left out"
    return words


def _when(src: Source) -> list[str]:
    if src.kind == "remote":
        return [
            f"Read from {src.ref}, the version your team merged. Updated when it changes: "
            "checked at",
            "session start and after a git command in a session.",
        ]
    if src.kind == "local":
        return [
            f"Read from {src.ref}, this repository's default branch (it has no remote). Updated "
            "when it",
            "changes: checked at session start and after a git command in a session.",
        ]
    return [
        "Read from the files on disk in this folder. Updated when they change: checked at",
        "session start and session end.",
    ]


def proposal(
    root: Path, settings: dict | None, src: Source, listing: Listing, answer: dict
) -> list[str]:
    selection = _selection(settings)
    count = len(listing.files)
    noun = "document" if count == 1 else "documents"
    usd = float(answer.get("usd") or 0)
    lines = [
        f"Bombos would keep {count} {noun} from this workspace for your team "
        f"({_kb(listing.bytes)}, about {_tokens(float(answer.get('tokens') or 0))} tokens, "
        f"est. ${usd:.2f}):",
        f"  include {', '.join(selection['include'])}",
        f"  exclude {_exclude_words(selection, listing)}",
    ]
    unchanged = int(answer.get("unchanged") or 0)
    gone = len(answer.get("gone") or [])
    if unchanged or gone:
        held = f"{unchanged} of them Bombos already holds unchanged; those cost nothing again"
        if gone:
            held += f"; {gone} it holds would be removed"
        lines.append(f"  {held}.")
    lines += _when(src)
    if settings is None:
        lines.append("Nothing is sent or written yet.")
    else:
        lines.append(f"Nothing is sent yet; the selection is {SETTINGS.as_posix()}.")
    return lines


def _command_data(argv: list[str]) -> Path | None:
    folder = argv[0] if argv else os.environ.get("CLAUDE_PLUGIN_DATA")
    return Path(folder) if folder else None


def propose(data: Path, root: Path) -> int:
    settings = read_settings(root)
    src = source(root, settings)
    listing = list_documents(root, src, _selection(settings))
    url, token = _connection(data)
    if not url or not token:
        raise WorkspaceError(
            "no Bombos URL or token here yet; send one prompt in this session, then run "
            "/bombos:init-workspace again"
        )
    answer = plan(url, token, src, listing)
    print("\n".join(proposal(root, settings, src, listing, answer)))
    return 0


def apply(data: Path, root: Path) -> int:
    write_settings(root)
    _undecline(data, root)
    outcome = sync(data, root, force=True, notice=False)
    log(data, f"{root}: {outcome.message}")
    if outcome.message.startswith("behind"):
        print(f"Nothing sent: this clone is {outcome.message}. Run git pull, then try again.")
        return 0
    print(f"Sent {outcome.sent} documents to Bombos; {outcome.removed} removed.")
    return 0


def write(root: Path) -> int:
    _, written = write_settings(root)
    path = settings_path(root)
    print(f"{'Wrote' if written else 'Kept'} {path}. Nothing is sent.")
    return 0


def decline(data: Path, root: Path) -> int:
    roots = declined(data)
    if str(root) not in roots:
        roots.append(str(root))
    path = _declined_path(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(roots, indent=2), encoding="utf-8")
    print(f"Bombos will not ask for this workspace's documents again ({root}).")
    return 0


def _undecline(data: Path, root: Path) -> None:
    roots = declined(data)
    if str(root) in roots:
        roots.remove(str(root))
        _declined_path(data).write_text(json.dumps(roots, indent=2), encoding="utf-8")


COMMANDS = ("--propose", "--write", "--apply", "--decline")


def main(argv: list[str]) -> int:
    if argv[:1] == ["--sync"]:
        return run_sync(argv[1] if len(argv) > 1 else os.getcwd())
    if argv[:1] not in [[c] for c in COMMANDS]:
        print(f"usage: bombos_workspace.py {{{'|'.join(COMMANDS)}}} <plugin data> | --sync <cwd>")
        return 2
    data = _command_data(argv[1:])
    if data is None:
        print("No plugin data folder: run this as /bombos:init-workspace inside Claude Code.")
        return 2
    root = root_of(os.getcwd())
    try:
        if argv[0] == "--propose":
            return propose(data, root)
        if argv[0] == "--write":
            return write(root)
        if argv[0] == "--apply":
            return apply(data, root)
        return decline(data, root)
    except WorkspaceError as error:
        log(data, f"FAILED {argv[0]} {root}: {error}")
        print(f"Bombos: {error}. Nothing more was sent.")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Command patterns: what a rule about an action matches in a Claude Code tool call, in code.

Standard library only: the plugin ships a byte-identical copy (``integrations/claude-code/hooks/
command_patterns.py``) that its pre-tool guard imports, and Bombos validates a derived pattern
with this one, so both read one grammar (a test holds the copies equal).

Two forms, no regex:

- ``bash: <words>`` matches a Bash call when the pattern's words (split like a shell does) stand
  as one contiguous run inside one simple command of the call; the call is cut into simple
  commands on ``;``, ``&&``, ``||``, ``|`` and newlines. The word ``…`` matches any run of words,
  none included. ``bash: git stash`` matches ``git status && git stash pop``; ``bash: git push …
  main`` matches ``git push -f origin main``.
- ``path: <glob>`` matches an Edit, Write, MultiEdit or NotebookEdit call whose file, relative to
  the repository root, matches the glob (``fnmatch``; ``*`` crosses ``/``).

A command a shell lexer cannot read is matched by nothing: the guard fails open.
"""

from __future__ import annotations

import configparser
import fnmatch
import shlex
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

ANY = "…"
BASH = "bash"
PATH = "path"
PATH_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
GUARDED_TOOLS = frozenset({"Bash", *PATH_TOOLS})
_CUT = frozenset(";&|\n")


class MalformedPattern(ValueError):
    """A pattern outside the grammar."""


def parse(pattern: str) -> tuple[str, tuple[str, ...] | str]:
    """``(BASH, words)`` or ``(PATH, glob)``; ``MalformedPattern`` for anything else."""
    kind, sep, body = pattern.partition(":")
    kind, body = kind.strip(), body.strip()
    if not sep or not body:
        raise MalformedPattern(f"{pattern!r} is not 'bash: <words>' or 'path: <glob>'")
    if kind == BASH:
        try:
            words = tuple(shlex.split(body))
        except ValueError as e:
            raise MalformedPattern(f"{pattern!r}: {e}") from e
        if not words or all(w == ANY for w in words):
            raise MalformedPattern(f"{pattern!r} names no word of a command")
        if any(set(w) <= _CUT for w in words):
            raise MalformedPattern(f"{pattern!r} holds a command separator; one command only")
        return BASH, words
    if kind == PATH:
        posix = PurePosixPath(body)
        if posix.is_absolute() or ".." in posix.parts:
            raise MalformedPattern(f"{pattern!r}: a path is relative to the repository root")
        return PATH, body
    raise MalformedPattern(f"{pattern!r} is not 'bash: <words>' or 'path: <glob>'")


def simple_commands(command: str) -> list[list[str]] | None:
    """The call's simple commands as word lists; None when a shell lexer cannot read it."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    commands: list[list[str]] = [[]]
    for token in tokens:
        if token and set(token) <= _CUT:
            commands.append([])
        else:
            commands[-1].append(token)
    return [c for c in commands if c]


def _run_at(words: Sequence[str], command: Sequence[str]) -> bool:
    """``words`` match a prefix of ``command``, ``…`` taking any run."""
    if not words:
        return True
    head, rest = words[0], words[1:]
    if head == ANY:
        return any(_run_at(rest, command[i:]) for i in range(len(command) + 1))
    return bool(command) and command[0] == head and _run_at(rest, command[1:])


def bash_matches(words: Sequence[str], command: str) -> bool:
    for simple in simple_commands(command) or []:
        if any(_run_at(words, simple[i:]) for i in range(len(simple))):
            return True
    return False


def call_path(tool_input: Mapping[str, object], root: str) -> str | None:
    """The file a path tool writes, relative to ``root`` as a POSIX path; None outside it."""
    raw = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(raw, str) or not raw:
        return None
    path = PurePosixPath(raw)
    if not path.is_absolute():
        path = PurePosixPath(root) / path
    try:
        relative = path.relative_to(PurePosixPath(root))
    except ValueError:
        return None
    if not relative.parts or ".." in relative.parts:
        return None
    return relative.as_posix()


def matches(pattern: str, tool: str, tool_input: Mapping[str, object], root: str) -> bool:
    """Whether a stored pattern matches one tool call; a pattern outside the grammar never does."""
    try:
        kind, body = parse(pattern)
    except MalformedPattern:
        return False
    if kind == BASH:
        command = tool_input.get("command")
        return tool == "Bash" and isinstance(command, str) and bash_matches(body, command)  # type: ignore[arg-type]
    if tool not in PATH_TOOLS:
        return False
    relative = call_path(tool_input, root)
    return relative is not None and fnmatch.fnmatchcase(relative, body)  # type: ignore[arg-type]


def matching_rows(
    rows: Iterable[Mapping[str, object]], tool: str, tool_input: Mapping[str, object], root: str
) -> list[Mapping[str, object]]:
    """The table rows (``patterns`` a list of patterns) any of whose patterns match the call."""
    return [
        row
        for row in rows
        if any(matches(str(p), tool, tool_input, root) for p in row.get("patterns") or ())  # type: ignore[union-attr]
    ]


def normalised_call(tool: str, tool_input: Mapping[str, object]) -> str:
    """One call as one string, so an identical retry reads identical: a Bash command with its
    whitespace collapsed, any other tool's input as sorted JSON."""
    import json

    if tool == "Bash":
        return f"Bash\0{' '.join(str(tool_input.get('command') or '').split())}"
    return f"{tool}\0{json.dumps(tool_input, sort_keys=True, ensure_ascii=False, default=str)}"


def repository(cwd: str) -> tuple[str, str | None]:
    """The repository root above ``cwd`` (``cwd`` itself when none) and its ``origin`` remote as
    ``.git/config`` holds it, read from the files with no subprocess; a worktree's ``.git`` file
    leads to its common git directory."""
    start = Path(cwd or ".")
    for folder in (start, *start.parents):
        dot = folder / ".git"
        if dot.is_dir():
            return str(folder), _remote(dot)
        if dot.is_file():
            return str(folder), _remote(_common_dir(dot))
    return str(start), None


def _common_dir(dot: Path) -> Path:
    try:
        gitdir = Path(dot.read_text().partition("gitdir:")[2].strip())
    except OSError:
        return dot
    if not gitdir.is_absolute():
        gitdir = dot.parent / gitdir
    try:
        common = (gitdir / "commondir").read_text().strip()
    except OSError:
        return gitdir
    return gitdir / common if not Path(common).is_absolute() else Path(common)


def _remote(gitdir: Path) -> str | None:
    config = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        config.read(gitdir / "config")
    except configparser.Error:
        return None
    return config.get('remote "origin"', "url", fallback=None) or None

"""Sign in to Bombos in the browser and keep the personal token it mints.

Standard library only. ``/bombos:init`` runs :func:`sign_in` when no token is configured: an
OAuth 2.1 public client (RFC 7591 registration, authorization code with PKCE S256, RFC 8252
loopback redirect on 127.0.0.1). The token lands in the plugin's data folder, owner-only, beside
the URL it belongs to. ``--headers <data folder>`` is the MCP servers' ``headersHelper``: it
prints the Authorization header the hooks would send, so the plugin's ``memory`` and ``library``
servers need no second sign-in, and no browser sign-in of Claude Code's own.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from pathlib import Path

SIGNED_IN_FILE = "sign-in.json"
CONNECTION_FILE = "connection.json"
OAUTH_PREFIX = "/doorway/oauth"
CALLBACK_PATH = "/callback"
# The plugin's MCP servers, as .mcp.json builds them from the Bombos URL.
DOORS = ("/doorway/mcp", "/doorway/library/mcp")
SIGN_IN_TIMEOUT = 300.0
REQUEST_TIMEOUT = 15.0
# As in bombos_workspace: a child of a hook opens no console window on Windows.
NO_WINDOW: dict = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


class SignInFailed(Exception):
    """The sign-in did not end with a token; the message says why, for the person."""


def client_name() -> str:
    """What the Tokens page lists the minted token as."""
    return f"Claude Code plugin on {socket.gethostname() or 'this computer'}"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(text)
    path.chmod(0o600)


def _read_json(path: Path) -> dict:
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _same(url: str) -> str:
    """A URL as compared: ``localhost`` and ``127.0.0.1`` name the same Bombos here."""
    return url.rstrip("/").replace("://localhost", "://127.0.0.1")


def stored_token(data: Path | None, url: str) -> str:
    """The signed-in token for ``url``; a sign-in to another Bombos does not count."""
    if data is None or not url:
        return ""
    kept = _read_json(data / SIGNED_IN_FILE)
    if _same(str(kept.get("url") or "")) != _same(url):
        return ""
    return str(kept.get("token") or "")


def keep_token(data: Path, url: str, token: str) -> None:
    _write_private(data / SIGNED_IN_FILE, json.dumps({"url": url.rstrip("/"), "token": token}))


def forget_token(data: Path) -> None:
    (data / SIGNED_IN_FILE).unlink(missing_ok=True)


def _opener(url: str) -> list[list[str]]:
    """Commands that open ``url`` in the person's browser, best first."""
    system = platform.system()
    if system == "Darwin":
        return [["open", url]]
    if system == "Windows":
        return []  # webbrowser uses os.startfile there
    if "microsoft" in platform.release().lower():  # WSL: the browser lives on Windows
        found = [["wslview", url]] if shutil.which("wslview") else []
        return [*found, ["powershell.exe", "-NoProfile", "-Command", f"Start-Process '{url}'"]]
    return [["xdg-open", url]] if shutil.which("xdg-open") else []


def open_browser(url: str) -> bool:
    for command in _opener(url):
        try:
            done = subprocess.run(
                command, capture_output=True, timeout=10, check=False, **NO_WINDOW
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0:
            return True
    try:
        return webbrowser.open(url)
    except webbrowser.Error:
        return False


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _post(url: str, body: bytes, content_type: str) -> dict:
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": content_type}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as answer:
            return json.loads(answer.read())
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        raise SignInFailed(
            f"Bombos refused the sign-in at {url} (HTTP {error.code}): {detail}"
        ) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise SignInFailed(f"Bombos could not be reached at {url}: {error}") from error


class _Callback(http.server.BaseHTTPRequestHandler):
    answer: dict[str, str] | None = None

    def do_GET(self) -> None:
        parts = urllib.parse.urlsplit(self.path)
        if parts.path != CALLBACK_PATH:
            self.send_error(404)
            return
        type(self).answer = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        ok = "code" in type(self).answer
        text = (
            "Signed in to Bombos. You can close this tab and go back to Claude Code."
            if ok
            else "Bombos did not sign you in. Go back to Claude Code for the reason."
        )
        body = f"<!doctype html><meta charset=utf-8><title>Bombos</title><p>{text}</p>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:  # the browser's requests are not the person's news
        return


def sign_in(
    url: str,
    data: Path,
    *,
    browse: Callable[[str], bool] = open_browser,
    timeout: float = SIGN_IN_TIMEOUT,
) -> str:
    """Sign the person in to the Bombos at ``url`` in their browser; keep and return the token."""
    url = url.rstrip("/")
    handler = type("Callback", (_Callback,), {"answer": None})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    try:
        redirect = f"http://127.0.0.1:{server.server_address[1]}{CALLBACK_PATH}"
        registered = _post(
            f"{url}{OAUTH_PREFIX}/register",
            json.dumps({"redirect_uris": [redirect], "client_name": client_name()}).encode(),
            "application/json",
        )
        client_id = str(registered["client_id"])
        verifier = _b64(secrets.token_bytes(32))
        state = secrets.token_urlsafe(16)
        authorize = f"{url}{OAUTH_PREFIX}/authorize?" + urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect,
                "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
                "code_challenge_method": "S256",
                "state": state,
            }
        )
        print(
            f"Sign in to Bombos in your browser. If it did not open, open this address:\n  {authorize}"
        )
        sys.stdout.flush()
        browse(authorize)
        server.timeout = timeout
        server.handle_request()  # one request, or none within the timeout
        answer = handler.answer
    finally:
        server.server_close()
    if answer is None:
        raise SignInFailed(f"No sign-in came back within {int(timeout)} seconds.")
    if answer.get("state") != state:
        raise SignInFailed("The sign-in came back for another request; run /bombos:init again.")
    if "code" not in answer:
        raise SignInFailed(
            f"Bombos did not sign you in: {answer.get('error_description') or answer.get('error')}"
        )
    tokens = _post(
        f"{url}{OAUTH_PREFIX}/token",
        urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": answer["code"],
                "client_id": client_id,
                "redirect_uri": redirect,
                "code_verifier": verifier,
            }
        ).encode(),
        "application/x-www-form-urlencoded",
    )
    token = str(tokens.get("access_token") or "")
    if not token:
        raise SignInFailed("Bombos answered the sign-in without a token.")
    keep_token(data, url, token)
    return token


def bombos_url(server_url: str) -> str:
    """The Bombos URL the plugin's MCP server ``server_url`` was built from (``.mcp.json``);
    empty for any other address."""
    for door in DOORS:
        if server_url.endswith(door):
            return server_url[: -len(door)]
    return ""


def headers(data: Path, server_url: str) -> dict[str, str]:
    """The MCP servers' headers: the token the hooks send, else none (Claude Code then signs
    the server in itself, which the desktop app refuses over http).

    Claude Code hands a plugin's helper no plugin options and no ``env`` block, and connects
    the servers before any hook ran on a fresh install (Claude Code 2.1.340, issue 1436). What
    it does hand over is the server's URL, so the Bombos URL comes from there and the sign-in
    kept for it is found without a hook. A configured token is known only from the connection
    file a hook keeps, so it counts once a session started, and only for the same Bombos."""
    kept = _read_json(data / CONNECTION_FILE)
    kept_url = str(kept.get("url") or "")
    url = bombos_url(server_url) or kept_url
    configured = str(kept.get("token") or "") if _same(kept_url) == _same(url) else ""
    # The hook sends the option, else BOMBOS_TOKEN, else the sign-in: the same order here.
    token = (configured or os.environ.get("BOMBOS_TOKEN") or stored_token(data, url)).strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--headers":
        print(
            json.dumps(headers(Path(sys.argv[2]), os.environ.get("CLAUDE_CODE_MCP_SERVER_URL", "")))
        )
        sys.exit(0)
    print("usage: bombos_signin.py --headers <plugin data folder>", file=sys.stderr)
    sys.exit(2)

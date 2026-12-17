"""A read-only live web view of the board (``openswarm board``).

Standard library only: a small ``ThreadingHTTPServer`` serves one static page
(``static/board.html``) and two JSON endpoints that the page polls.

- ``GET /``                        the page
- ``GET /api/swarms``              ``{"swarms": [...], "home": ...}`` newest first
- ``GET /api/swarm/<id>?since=N``  ``{"state": ..., "messages": [...]}``
- ``GET /api/swarm/<id>/member/<name>?turn=N``  a worker's turns and the steps of one
- ``GET /api/lessons``, ``POST /api/lessons``  the coordinator's lessons (``{"text"}``)
- ``POST /api/swarm/<id>/post``    the user's own post (``{"text", "channel"?}``)
- ``POST /api/swarm/<id>/preview`` who that post would wake, without posting it

Everything is read through :class:`openswarm.store.Swarm`. The server writes two
things, the lessons and the user's posts, and only for a page on this machine: the
board must listen on loopback and the request must carry the ``X-OpenSwarm``
header, which a page from another site cannot send.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import sys
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import lessons, progress, user
from .harnesses import labels
from .store import LIVE_STATES, Swarm, coordinator_waiting, home, mentions, unread_for_coordinator

BRIEF_LIMIT = 2000
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$")
_POST_RE = re.compile(r"^/api/swarm/([^/]+)/(post|preview)/?$")
_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}


def _static(name: str) -> bytes:
    return files("openswarm").joinpath("static", name).read_bytes()


def _is_loopback(host: str) -> bool:
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def swarm_payload(swarm_id: str, since: int = 0) -> dict[str, Any]:
    """The JSON body of ``/api/swarm/<id>``. Raises ``LookupError`` if unknown."""
    if not _ID_RE.match(swarm_id) or ".." in swarm_id:
        raise LookupError(f"no swarm matches {swarm_id!r}")
    swarm = Swarm.find(swarm_id)
    state = swarm.read_state()
    for name, member in (state.get("members") or {}).items():
        brief = member.get("brief")
        if isinstance(brief, str) and len(brief) > BRIEF_LIMIT:
            member["brief"] = brief[:BRIEF_LIMIT]
            member["brief_truncated"] = True
        if member.get("role") == "worker":
            activity = progress.current_activity(swarm.logs, name, member)
            if activity:
                member["activity"] = activity
    members = state.get("members") or {}
    coord = members.get("coordinator")
    live = any(m.get("role") == "worker" and m.get("state") in LIVE_STATES for m in members.values())
    if isinstance(coord, dict) and live:
        # posts for the coordinator that it has not read, and whether it is waiting to see them
        unread = unread_for_coordinator(coord, swarm.messages(coord.get("last_read_seq", 0)))
        state["coordinator_inbox"] = {"waiting": coordinator_waiting(coord),
                                      "unread": [m["seq"] for m in unread],
                                      "oldest": unread[0]["time"] if unread else None}
    messages = swarm.messages(since)
    for msg in messages:
        text = str(msg.get("text", ""))
        msg["mentions"] = sorted(mentions(text))
        fyi = mentions(text, fyi=True) - mentions(text)
        if fyi:
            msg["fyi"] = sorted(fyi)
    return {"state": state, "messages": messages, "harnesses": labels()}


def member_payload(swarm_id: str, name: str, turn: int | None = None) -> dict[str, Any]:
    """The JSON body of ``/api/swarm/<id>/member/<name>``. Raises ``LookupError`` if unknown."""
    if not _ID_RE.match(swarm_id) or ".." in swarm_id:
        raise LookupError(f"no swarm matches {swarm_id!r}")
    swarm = Swarm.find(swarm_id)
    member = (swarm.read_state().get("members") or {}).get(name)
    if not member or member.get("role") != "worker":
        raise LookupError(f"no worker named {name!r}")
    return progress.member_progress(swarm.logs, name, member, turn)


class _Handler(BaseHTTPRequestHandler):
    server_version = "OpenSwarmBoard"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass

    # ---- responses ------------------------------------------------------

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _host_ok(self) -> bool:
        """Refuse foreign Host headers on a loopback bind (DNS rebinding)."""
        if not getattr(self.server, "loopback_only", False):
            return True
        host = (self.headers.get("Host") or "").strip()
        if host.startswith("["):
            name = host[1:].split("]", 1)[0]
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        return not host or name.lower() in _LOOPBACK_NAMES

    # ---- routing --------------------------------------------------------

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        """The board writes two things, both only for a page on this machine: the
        coordinator's lessons and the user's own posts."""
        try:
            path = urlsplit(self.path).path
            match = _POST_RE.match(path)
            if not self._host_ok():
                self._error(HTTPStatus.FORBIDDEN, "forbidden host")
            elif path != "/api/lessons" and not match:
                self._error(HTTPStatus.NOT_FOUND, "not found")
            elif not getattr(self.server, "loopback_only", False) or self.headers.get("X-OpenSwarm") != "1":
                self._error(HTTPStatus.FORBIDDEN, "only the board on this machine can write")
            else:
                size = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(size, 4 * max(lessons.LIMIT, user.MAX_TEXT))) or b"{}")
                if not isinstance(data, dict) or not isinstance(data.get("text"), str):
                    self._error(HTTPStatus.BAD_REQUEST, "send {\"text\": \"...\"}")
                    return
                try:
                    if match:
                        swarm_id = unquote(match.group(1))
                        if not _ID_RE.match(swarm_id) or ".." in swarm_id:
                            raise LookupError(f"no swarm matches {swarm_id!r}")
                        swarm = Swarm.find(swarm_id)
                        out = (user.post(swarm, data["text"], str(data.get("channel") or "main"))
                               if match.group(2) == "post" else user.preview(swarm, data["text"]))
                    else:
                        out = {"text": lessons.write(data["text"]), "limit": lessons.LIMIT}
                except LookupError as exc:
                    self._error(HTTPStatus.NOT_FOUND, str(exc))
                    return
                except ValueError as exc:
                    self._error(HTTPStatus.BAD_REQUEST, str(exc))
                    return
                self._json(HTTPStatus.OK, out)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                self._error(HTTPStatus.BAD_REQUEST, f"{type(exc).__name__}: {exc}")
            except OSError:
                pass

    def do_GET(self) -> None:
        try:
            self._route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # never let one bad request take the board down
            try:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"{type(exc).__name__}: {exc}")
            except OSError:
                pass

    def _route(self) -> None:
        if not self._host_ok():
            self._error(HTTPStatus.FORBIDDEN, "forbidden host")
            return
        url = urlsplit(self.path)
        path = url.path
        if path in ("/", "/index.html"):
            self._send(HTTPStatus.OK, self.server.page, "text/html; charset=utf-8")
        elif path in ("/favicon.ico", "/favicon.png"):
            self._send(HTTPStatus.OK, self.server.icon, "image/png")
        elif path == "/api/lessons":
            self._json(HTTPStatus.OK, {"text": lessons.read().strip(), "limit": lessons.LIMIT,
                                       "editable": bool(getattr(self.server, "loopback_only", False))})
        elif path == "/api/swarms":
            self._json(HTTPStatus.OK, {"swarms": Swarm.list_all(), "home": str(home())})
        elif path.startswith("/api/swarm/") and "/member/" in path:
            swarm_id, _, name = path[len("/api/swarm/"):].partition("/member/")
            raw_turn = (parse_qs(url.query).get("turn") or [""])[0]
            try:
                turn = int(raw_turn) if raw_turn else None
                payload = member_payload(unquote(swarm_id), unquote(name).strip("/"), turn)
            except ValueError:
                self._error(HTTPStatus.BAD_REQUEST, f"bad turn: {raw_turn!r}")
                return
            except LookupError as exc:
                self._error(HTTPStatus.NOT_FOUND, str(exc))
                return
            except (OSError, KeyError, TypeError) as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"swarm unreadable: {exc}")
                return
            self._json(HTTPStatus.OK, payload)
        elif path.startswith("/api/swarm/"):
            swarm_id = unquote(path[len("/api/swarm/"):]).strip("/")
            raw_since = (parse_qs(url.query).get("since") or ["0"])[0]
            try:
                since = max(0, int(raw_since))
            except ValueError:
                self._error(HTTPStatus.BAD_REQUEST, f"bad since: {raw_since!r}")
                return
            try:
                payload = swarm_payload(swarm_id, since)
            except LookupError as exc:
                self._error(HTTPStatus.NOT_FOUND, str(exc))
                return
            except (OSError, ValueError, KeyError, TypeError) as exc:
                # state.json mid-rewrite or the swarm being removed: let the page retry
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"swarm unreadable: {exc}")
                return
            self._json(HTTPStatus.OK, payload)
        else:
            self._error(HTTPStatus.NOT_FOUND, "not found")


class BoardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    loopback_only = True
    # The page is read once, at start: it must match this process's API even after
    # an upgrade replaces the files on disk.
    page = b""
    icon = b""

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class _BoardServer6(BoardServer):
    address_family = socket.AF_INET6


def make_server(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """Bind the board server (``port=0`` picks a free port) without serving."""
    cls = _BoardServer6 if ":" in host else BoardServer
    server = cls((host, port), _Handler)
    server.loopback_only = _is_loopback(host)
    server.page = _static("board.html")
    server.icon = _static("favicon.png")
    return server


def board_url(server: ThreadingHTTPServer, swarm_id: str | None = None) -> str:
    host, port = server.server_address[:2]
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}/" + (f"#{swarm_id}" if swarm_id else "")


def serve(host: str = "127.0.0.1", port: int = 8765, swarm_id: str | None = None,
          open_browser: bool = True) -> None:
    """Serve the live board until interrupted (Ctrl-C)."""
    if swarm_id:
        try:
            swarm_id = Swarm.find(swarm_id).id
        except LookupError as exc:
            print(f"openswarm board: {exc}; showing the newest swarm instead", file=sys.stderr)
            swarm_id = None
    server = make_server(host, port)
    url = board_url(server, swarm_id)
    print(f"OpenSwarm board on {url}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

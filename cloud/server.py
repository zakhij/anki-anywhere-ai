"""MCP server (Streamable HTTP, stateless JSON) with a built-in single-user OAuth 2.1 server.

Standard library only, so it runs inside Anki's bundled Python (3.9+) without extra packages.
The Anki-specific work is done by a `bridge` object (see anki_bridge.py); this module never
imports aqt, which keeps it testable outside Anki.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
import unicodedata
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit

import study_settings

VERSION = "1.8.0"
SCOPE = "anki"
ACCESS_TTL = 60 * 60
REFRESH_TTL = 90 * 24 * 60 * 60
CODE_TTL = 5 * 60
PENDING_TTL = 10 * 60
MAX_BODY = 64 * 1024
MAX_CLIENTS = 20  # registered but not connected
CLAUDE_REDIRECTS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

INSTRUCTIONS = """\
You help the user study Anki cards, often in voice chat. Speak the user's language. Flow:
1. list_decks shows the decks with cards due today. Ask which deck if it is unclear.
2. start_review starts the review and returns the first card.
3. Read ONLY the front and wait for the answer. Do not reveal the back beforehand.
4. Then read the back briefly or compare it with the answer, suggest a rating and mention the
   button intervals when useful. If the user names a rating themselves (Again/Hard/Good/Easy or 1-4,
   or the equivalent in their language), use it.
   If the back only repeats the front, the card stores no answer: the front is a task (e.g. a sentence to
   translate or a question to answer). Judge the attempt yourself, at the level shown on the card if there is
   one: meaning first, then grammar, then naturalness. Name each real mistake with its fix, give a natural
   version, and suggest a rating (Easy = flawless, Good = minor slips, Hard = real errors, Again = wrong).
5. Call rate_card with the rating and the card_id; the result already contains the next card.
If the user wants to skip a card for today, use bury_card; if they never want to see it again, use
suspend_card (ask first if it is unclear which one they mean).
Read-only tools can be used freely. Before any tool marked WRITES other than rating, burying or
suspending during a review, say briefly what you will change and get the user's OK. delete_notes
needs an explicit yes from the user for exactly those notes. To add notes, check the field names with
get_note_types first. Most changes can be undone with undo_last_rating right afterwards. For study settings, read them with get_study_settings first, say what you will change
(and, for deck options, which decks share the preset or whether the whole collection is affected), and get
the user's OK. If a settings tool asks for confirm, explain what happens to the cards and set confirm only
after an explicit yes. When reading settings out, mention only what the user asked about.
search_cards finds cards on a topic (e.g. "are there other cards about this?"); it does not change
anything and does not disturb the running review. Summarise the hits briefly instead of reading them all.
edit_card changes the text of a card (e.g. to rename it or fix a mistake). Before calling it, tell
the user exactly which field you will change and the new wording, and only proceed once they agree.
reposition_new_cards brings a new card forward (or back) in line; list_new_cards shows the line. When the user
asks for a card to come sooner, that is their OK. Then say when it comes: if comes_up_today is false, today's
limit of new cards leaves it for a later study day (at place 1, the next one). add_note says at which place the new
card is.
For voice: no formatting, read lists as flowing speech, keep it short.
"""


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _is_loopback(url: str) -> bool:
    u = urlsplit(url)
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "::1", "localhost")


def redirect_ok(url: Any) -> bool:
    """May an app ask to be sent back here? https, this computer (desktop and command-line apps), or the app's own link
    type such as cursor://. Anybody may register, so the login page shows the address and the user decides."""
    if not isinstance(url, str) or len(url) > 500 or not re.fullmatch(r"[!-~]+", url) or re.search(r'[\\"<>#]', url):
        return False
    try:
        u = urlsplit(url)
        u.port  # raises on nonsense
    except ValueError:
        return False
    if "@" in u.netloc or not u.hostname or "://" not in url:
        return False
    if u.scheme == "http":
        return _is_loopback(url)
    return u.scheme not in ("javascript", "data", "vbscript", "file", "blob", "about", "ftp", "ws", "wss", "view-source")


def redirect_matches(asked: str, registered: List[str]) -> bool:
    """Exactly as registered; only on this computer the port may differ, as apps take a free one (RFC 8252, 7.3)."""
    if asked in registered:
        return True
    if not redirect_ok(asked) or not _is_loopback(asked):
        return False
    a = urlsplit(asked)
    return any(_is_loopback(r) and (a.hostname, a.path, a.query) == (urlsplit(r).hostname, urlsplit(r).path, urlsplit(r).query)
               for r in registered)


def redirect_with(url: str, params: Dict[str, Optional[str]]) -> str:
    return url + ("&" if "?" in url else "?") + urlencode({k: v for k, v in params.items() if v})


def new_passphrase() -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"  # no look-alikes (l, o, 0, 1)
    return "-".join("".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(5))  # 125 bits


# --------------------------------------------------------------------------- storage


class State:
    """JSON file with the passphrase, registered clients and hashed tokens (owner-readable only)."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.RLock()
        self.data: Dict[str, Any] = {"passphrase": None, "clients": {}, "access": {}, "refresh": {}}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.data.update(json.load(f))
        if not self.data.get("passphrase"):
            self.data["passphrase"] = new_passphrase()
            self.save()

    def save(self) -> None:
        with self.lock:
            now = time.time()
            for kind in ("access", "refresh"):
                self.data[kind] = {k: v for k, v in self.data[kind].items() if v["expires_at"] > now}
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)

    def reset_passphrase(self) -> str:
        """New passphrase; signs out every existing connection."""
        with self.lock:
            self.data.update(passphrase=new_passphrase(), clients={}, access={}, refresh={})
            self.save()
            return self.data["passphrase"]


# --------------------------------------------------------------------------- tools


def _tool(name: str, description: str, properties: Optional[dict] = None, required: Optional[list] = None) -> dict:
    schema: Dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    return {"name": name, "description": description, "inputSchema": schema}


_CID = {"type": "integer", "description": "card_id (from the current card or search_cards)"}
_CIDS = {"type": "array", "items": {"type": "integer"}, "description": "card_ids"}
_NIDS = {"type": "array", "items": {"type": "integer"}, "description": "note_ids (from search_cards or get_note)"}
_TAGS = {"type": "array", "items": {"type": "string"}, "description": "Tags, e.g. ['exam', 'OR::AT']"}
_GUARD = {"type": "integer", "description": "card_id of the current card (guards against acting on the wrong card)"}
_WHOLE = {"type": "boolean", "default": False, "description": "Also affect the note's other cards (e.g. reverse)"}
_CONFIRM = {"type": "boolean", "default": False,
            "description": "Only true after the user explicitly agreed to the effect on their cards"}
_NOTE = {"type": "object", "properties": {
    "deck": {"type": "string", "description": "Existing deck, e.g. 'Spanish::Verbs'"},
    "note_type": {"type": "string", "description": "Note type name from get_note_types, e.g. 'Basic', 'Cloze'"},
    "fields": {"type": "object", "additionalProperties": {"type": "string"},
               "description": "Field name -> content (HTML allowed; line breaks are kept)"},
    "tags": _TAGS}}

TOOLS = [
    # --- reviewing
    _tool("list_decks", "Read-only. Lists decks with today's due cards (new, learning, review).",
          {"only_due": {"type": "boolean", "default": True, "description": "Only decks with cards due today"}}),
    _tool("start_review", "Opens the review of a deck in Anki and returns the first card.",
          {"deck": {"type": "string", "description": "Deck name, e.g. 'Spanish::Verbs'"}}, ["deck"]),
    _tool("get_current_card", "Read-only. The card currently under review: front, back, button intervals."),
    _tool("rate_card", "WRITES: rates the current card (1 Again, 2 Hard, 3 Good, 4 Easy); returns the next card.",
          {"ease": {"type": "integer", "minimum": 1, "maximum": 4},
           "card_id": {"type": "integer", "description": "card_id of the card being rated (guards against rating "
                                                         "the wrong card)"}}, ["ease"]),
    _tool("bury_card", "WRITES: hides the current card until tomorrow (skip for today); returns the next card.",
          {"card_id": _GUARD, "whole_note": _WHOLE}),
    _tool("suspend_card", "WRITES: suspends the current card indefinitely (until unsuspend_card); returns the next card.",
          {"card_id": _GUARD, "whole_note": _WHOLE}),
    _tool("undo_last_rating", "WRITES: undoes the last change made in Anki (rating, bury, suspend, edit, add, "
          "move, reposition, tags, delete) and returns the current card."),
    _tool("end_review", "Closes the review and returns Anki to the deck list."),
    # --- finding and reading
    _tool("search_cards",
          "Read-only. Searches all cards; returns card_id, note_id, deck, front, back, status. Plain words "
          "(all must match, * as wildcard) or Anki syntax: 'deck:\"X\"', 'tag:exam', 'is:suspended', '\"exact phrase\"', 'a OR b'.",
          {"query": {"type": "string"}, "deck": {"type": "string", "description": "Optional: only this deck (partial name ok)"},
           "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50}}, ["query"]),
    _tool("get_note", "Read-only. Full content of a note: all fields (text and HTML), tags, note type, its cards.",
          {"note_id": {"type": "integer"}, "card_id": {"type": "integer", "description": "Alternative to note_id"}}),
    _tool("card_info", "Read-only. Statistics of a card: due date, interval, ease, reviews, lapses (times forgotten).",
          {"card_id": _CID}, ["card_id"]),
    _tool("get_study_stats",
          "Read-only. How much and how long the user studied: reviews, different cards, study time, "
          "Again/Hard/Good/Easy, first and last review; also per deck (subdecks listed separately, by the deck a "
          "card is in now) and, with days > 1, per day (days without reviews are left out). study_minutes is "
          "the study time without breaks: the time between two reviews counts in full, unless it is longer than "
          "break_minutes; then it was a break and only the answer time counts. When asked how long they studied, "
          "give only study_minutes, no second number. Its weakness: a single card that takes longer than "
          "break_minutes counts as a break. With days = 1 also sessions: the blocks of study between breaks, "
          "with start, end, study_minutes and reviews (with deck: only that deck's reviews).",
          {"deck": {"type": "string", "description": "Optional: only this deck and its subdecks (partial name ok)"},
           "days": {"type": "integer", "default": 1, "minimum": 1, "maximum": 365,
                    "description": "Number of study days including today; 1 = today. A day begins at Anki's "
                                   "'next day starts at' hour, not at midnight"},
           "break_minutes": {"type": "integer", "default": 5, "minimum": 1, "maximum": 60,
                             "description": "More than this many minutes between two reviews count as a break"}}),
    _tool("list_new_cards", "Read-only. The new cards of a deck (without subdecks) that are next in line, in order, and "
          "whether each comes up today. Only new cards; the ones due for review are not in this line.",
          {"deck": {"type": "string"}, "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50}}, ["deck"]),
    _tool("get_note_types", "Read-only. Lists note types with their field names; call before adding notes."),
    # --- changing the collection
    _tool("add_note", "WRITES: creates one note. Refuses (and reports) a duplicate instead of adding it.",
          _NOTE["properties"], ["deck", "note_type", "fields"]),
    _tool("add_notes", "WRITES: creates several notes at once (max 100); reports added/duplicate/error per note.",
          {"notes": {"type": "array", "items": _NOTE},
           "deck": {"type": "string", "description": "Default deck for notes without one"},
           "note_type": {"type": "string", "description": "Default note type for notes without one"}}, ["notes"]),
    _tool("edit_card", "WRITES: replaces the text of one field of a card's note (e.g. rename the front). Plain text.",
          {"card_id": _CID, "new_text": {"type": "string"},
           "field": {"type": "string", "description": "Field name; default: first field"}}, ["card_id", "new_text"]),
    _tool("create_deck", "WRITES: creates a deck; subdecks with '::', e.g. 'Law::Contracts'. Reports if it exists.",
          {"name": {"type": "string"}}, ["name"]),
    _tool("move_cards", "WRITES: moves cards to another existing deck.",
          {"card_ids": _CIDS, "deck": {"type": "string"}}, ["card_ids", "deck"]),
    _tool("reposition_new_cards",
          "WRITES: moves new cards to another place in their deck's line of new cards, e.g. to the front so that they come "
          "up next. Several cards end up one after the other, in the order given; the cards of one note move together. "
          "A new card the user is being asked right now stays first. Does not raise the daily limit of new cards: "
          "comes_up_today in the result says whether a card still comes today. Only cards that were never studied.",
          {"card_ids": _CIDS, "place": {"type": "integer", "default": 1, "minimum": 1, "description":
                                        "1 = next in line, 2 = second, ...; more than there are = the end"}}, ["card_ids"]),
    _tool("add_tags", "WRITES: adds tags to notes.", {"note_ids": _NIDS, "tags": _TAGS}, ["note_ids", "tags"]),
    _tool("remove_tags", "WRITES: removes tags from notes.", {"note_ids": _NIDS, "tags": _TAGS}, ["note_ids", "tags"]),
    _tool("unsuspend_card", "WRITES: unsuspends cards (find them with search_cards 'is:suspended').",
          {"card_ids": _CIDS}, ["card_ids"]),
    _tool("delete_notes", "WRITES, DESTRUCTIVE: deletes notes and all their cards. Refused unless confirm is true, "
          "which you may only set after the user explicitly agreed to delete these notes.",
          {"note_ids": _NIDS, "confirm": {"type": "boolean", "default": False}}, ["note_ids"]),
    _tool("sync", "WRITES: syncs the collection (as Anki's Sync button; the cloud version syncs with the user's own sync server, never AnkiWeb); waits until done."),
    # --- study settings
    _tool("get_study_settings",
          "Read-only. Anki's global study preferences, and with a deck: all its deck options (daily limits, new cards, "
          "lapses, display order, burying, timer, auto advance, audio, FSRS, easy days, advanced), which other decks "
          "share the preset, and which options apply to the whole collection.",
          {"deck": {"type": "string", "description": "Optional deck whose options to show"}}),
    _tool("set_preferences",
          "WRITES: changes Anki's global study preferences for the whole collection. The keys, ranges and meanings are "
          "in the schema of settings. If one value is invalid, nothing is changed. fsrs needs confirm: true. Returns "
          "old and new values.",
          {"settings": study_settings.schema(study_settings.PREFERENCES, '{"timebox_minutes": 20}'),
           "confirm": _CONFIRM}, ["settings"]),
    _tool("set_deck_options",
          "WRITES: changes a deck's options, e.g. maximum_answer_seconds. The keys, ranges and meanings are in the "
          "schema of settings. If one value is invalid, nothing is changed. Most options belong to a preset that "
          "several decks can share: check with get_study_settings first and, if it is shared, ask whether to change "
          "all of them or only this deck (only_this_deck: true). Keys with _this_deck or _today_only affect just this "
          "deck. These apply to the WHOLE COLLECTION, even with only_this_deck: "
          + ", ".join(s.key for s in study_settings.DECK_OPTIONS
                      if s.scope == study_settings.COLLECTION and not s.readonly)
          + ". Refused without confirm: true, because they affect existing cards: "
          + ", ".join(s.key for s in study_settings.DECK_OPTIONS if s.confirm)
          + ". Cards are never rescheduled unless reschedule_cards_on_change is set in the same call. Returns old and "
          "new values.",
          {"deck": {"type": "string"},
           "settings": study_settings.schema(study_settings.DECK_OPTIONS, '{"maximum_answer_seconds": 120}'),
           "only_this_deck": {"type": "boolean", "default": False,
                              "description": "Give this deck its own copy of the preset first"},
           "confirm": _CONFIRM},
          ["deck", "settings"]),
]


# --------------------------------------------------------------------------- server


class ConnectorServer:
    def __init__(self, bridge: Any, state_path: str, port: int, log: Callable[[str], None] = lambda m: None,
                 bind: str = "127.0.0.1", allowed_hosts: tuple = (), extra_routes: Optional[dict] = None):
        # bind/allowed_hosts/extra_routes/prefix_routes are used by the cloud version (cloud/cloud_app.py).
        self.bind = bind
        self.allowed_hosts = tuple(h.lower() for h in allowed_hosts)
        self.extra_routes = extra_routes or {}
        self.passphrase_hint = "Use the connector passphrase you saved when you set up this server."
        # path prefix -> handler(request); called before the body is read, so it may stream large bodies
        self.prefix_routes: Dict[str, Callable[[Any], None]] = {}
        self.bridge = bridge
        self.state = State(state_path)
        self.port = port
        self.log = log
        self.pending: Dict[str, dict] = {}
        self.codes: Dict[str, dict] = {}
        self.failures: List[float] = []
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    # ---- lifecycle
    def start(self) -> None:
        server = self

        class Handler(_Handler):
            connector = server

        self.httpd = ThreadingHTTPServer((self.bind, self.port), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="claude-connector", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    # ---- OAuth helpers
    def _client(self, client_id: str) -> Optional[dict]:
        return self.state.data["clients"].get(client_id)

    def _issue(self, client_id: str, resource: Optional[str]) -> dict:
        now = time.time()
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        with self.state.lock:
            self.state.data["access"][_h(access)] = {"client_id": client_id, "expires_at": now + ACCESS_TTL,
                                                     "refresh": _h(refresh), "resource": resource}
            self.state.data["refresh"][_h(refresh)] = {"client_id": client_id, "expires_at": now + REFRESH_TTL,
                                                       "resource": resource}
            self.state.save()
        return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
                "refresh_token": refresh, "scope": SCOPE}

    def valid_access(self, token: str) -> bool:
        raw = self.state.data["access"].get(_h(token))
        return bool(raw and raw["expires_at"] > time.time())

    def too_many_failures(self) -> bool:
        now = time.time()
        self.failures = [t for t in self.failures if t > now - 15 * 60]
        return len(self.failures) >= 5


class _Handler(BaseHTTPRequestHandler):
    connector: ConnectorServer
    server_version = "AnkiClaudeConnector/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # keep Anki's console quiet
        self.connector.log("%s %s" % (self.address_string(), fmt % args))

    # ---- plumbing
    @property
    def host(self) -> str:
        return (self.headers.get("Host") or "").strip().lower()

    def host_allowed(self) -> bool:
        h = self.host.rsplit(":", 1)[0] if not self.host.startswith("[") else self.host
        return h in ("127.0.0.1", "localhost", "[::1]") or h.endswith(".ts.net") or h in self.connector.allowed_hosts

    @property
    def base(self) -> str:
        local = self.host.startswith(("127.0.0.1", "localhost", "[::1]"))
        return ("http://" if local else "https://") + self.host

    def body(self) -> bytes:
        return self._body

    def _read_body(self) -> None:
        # Always consume the whole request body, even if we answer with an error. Tailscale's proxy
        # reuses connections, and unread bytes would be parsed as the next request (-> 400, dropped call).
        self._body = b""
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            self.close_connection = True
            raise ValueError("chunked bodies are not supported")
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            self.close_connection = True
            raise ValueError("body too large")
        self._body = self.rfile.read(n) if n else b""

    def send(self, status: int, payload: Any = None, ctype: str = "application/json",
             headers: Optional[Dict[str, str]] = None) -> None:
        if payload is None:
            data = b""
        elif isinstance(payload, (bytes, str)):
            data = payload.encode() if isinstance(payload, str) else payload
        else:
            data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        if data:
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "charset" not in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def oauth_error(self, error: str, desc: str = "", status: int = 400) -> None:
        self.send(status, {"error": error, "error_description": desc})

    # ---- dispatch
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        try:
            self._read_body()
        except ValueError:
            pass
        self.send(204, headers={"Allow": "GET, POST, OPTIONS"})

    def _dispatch(self, method: str) -> None:
        try:
            path = urlparse(self.path).path
            for prefix, raw in self.connector.prefix_routes.items():
                if path.startswith(prefix):
                    if not self.host_allowed():
                        self.close_connection = True
                        return self.send(421, {"error": "misdirected_request"})
                    return raw(self)
            self._read_body()
            if not self.host_allowed():
                return self.send(421, {"error": "misdirected_request"})
            routes = {
                ("GET", "/health"): self.health,
                ("GET", "/.well-known/oauth-protected-resource"): self.resource_metadata,
                ("GET", "/.well-known/oauth-protected-resource/mcp"): self.resource_metadata,
                ("GET", "/.well-known/oauth-authorization-server"): self.as_metadata,
                ("GET", "/.well-known/oauth-authorization-server/mcp"): self.as_metadata,
                ("POST", "/register"): self.register,
                ("GET", "/authorize"): self.authorize,
                ("POST", "/login"): self.login,
                ("POST", "/token"): self.token,
                ("POST", "/revoke"): self.revoke,
                ("POST", "/mcp"): self.mcp,
            }
            handler = routes.get((method, path))
            if not handler and (method, path) in self.connector.extra_routes:
                extra = self.connector.extra_routes[(method, path)]
                handler = lambda: extra(self)  # noqa: E731
            if handler:
                return handler()
            if path == "/mcp":
                return self.send(405, {"error": "method not allowed"}, headers={"Allow": "POST"})
            self.send(404, {"error": "not found"})
        except ValueError as e:
            self.send(400, {"error": "invalid_request", "error_description": str(e)})
        except Exception as e:  # never leak a traceback to the network
            self.connector.log("error: %r" % (e,))
            self.send(500, {"error": "server_error"})

    # ---- endpoints
    def health(self) -> None:
        ok = self.connector.bridge.anki_ready()
        self.send(200 if ok else 503, {"ok": True, "anki": ok})

    def resource_metadata(self) -> None:
        self.send(200, {"resource": self.base + "/mcp", "authorization_servers": [self.base],
                        "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"]})

    def as_metadata(self) -> None:
        b = self.base
        self.send(200, {
            "issuer": b,
            "authorization_endpoint": b + "/authorize",
            "token_endpoint": b + "/token",
            "registration_endpoint": b + "/register",
            "revocation_endpoint": b + "/revoke",
            "scopes_supported": [SCOPE],
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic", "none"],
        })

    def register(self) -> None:
        try:
            meta = json.loads(self.body() or b"{}")
        except json.JSONDecodeError:
            return self.oauth_error("invalid_client_metadata", "body must be JSON")
        if not isinstance(meta, dict):
            return self.oauth_error("invalid_client_metadata", "body must be a JSON object")
        uris = meta.get("redirect_uris")
        if not isinstance(uris, list) or not 1 <= len(uris) <= 10 or not all(redirect_ok(u) for u in uris):
            return self.oauth_error("invalid_redirect_uri",
                                    "redirect_uris must be https, http on localhost, or the app's own link type")
        method = meta.get("token_endpoint_auth_method") or "client_secret_post"
        if method not in ("client_secret_post", "client_secret_basic", "none"):
            return self.oauth_error("invalid_client_metadata", "unsupported token_endpoint_auth_method")
        st = self.connector.state
        with st.lock:
            # Anybody may register, so only apps that never got the passphrase (or whose login expired) make room.
            connected = {r["client_id"] for r in st.data["refresh"].values() if r["expires_at"] > time.time()}
            waiting = sorted((v["client_id_issued_at"], k) for k, v in st.data["clients"].items() if k not in connected)
            for _, old in waiting[:max(0, len(waiting) - MAX_CLIENTS + 1)]:
                del st.data["clients"][old]
            client = {
                "client_id": str(uuid.uuid4()),
                "client_id_issued_at": int(time.time()),
                "redirect_uris": uris,
                "token_endpoint_auth_method": method,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": _clean_name(meta.get("client_name")),
                "scope": SCOPE,
            }
            if method != "none":
                client["client_secret"] = secrets.token_hex(32)
                client["client_secret_expires_at"] = 0
            st.data["clients"][client["client_id"]] = client
            st.save()
        self.send(201, client)

    def authorize(self) -> None:
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        client = self.connector._client(q.get("client_id", ""))
        redirect = q.get("redirect_uri") or (client["redirect_uris"][0] if client and len(client["redirect_uris"]) == 1 else "")
        if not client or not redirect_matches(redirect, client["redirect_uris"]):
            return self._send_page(400, "Unknown app or return address. Please start the connection in the app again.")

        def back(error: str) -> None:
            if redirect not in CLAUDE_REDIRECTS and not _is_loopback(redirect):
                # never send a visitor on to an address that nobody has approved yet
                return self._send_page(400, "The app sent an incomplete request (%s)." % error)
            self.send(302, headers={"Location": redirect_with(redirect, {"error": error, "state": q.get("state")})})

        if q.get("response_type") != "code":
            return back("unsupported_response_type")
        if not q.get("code_challenge") or q.get("code_challenge_method") != "S256":
            return back("invalid_request")
        c = self.connector
        now = time.time()
        c.pending = {k: v for k, v in c.pending.items() if v["expires_at"] > now}
        req = secrets.token_urlsafe(24)
        c.pending[req] = {"client_id": client["client_id"], "redirect_uri": redirect, "state": q.get("state"),
                          "code_challenge": q["code_challenge"], "resource": q.get("resource"),
                          "expires_at": now + PENDING_TTL}
        self._send_page(200, req=req)

    def _send_page(self, status: int, message: str = "", req: str = "") -> None:
        """The login page; with req, it says which app asks and where the access goes."""
        c = self.connector
        p = c.pending.get(req)
        client = c._client(p["client_id"]) if p else None
        page = _page(message, req, client.get("client_name", ""), p["redirect_uri"], c.passphrase_hint) \
            if p and client else _page(message)
        # not inside another site's page, where the warning could be covered up
        self.send(status, page, "text/html", {"Content-Security-Policy": "frame-ancestors 'none'",
                                              "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})

    def login(self) -> None:
        form = {k: v[0] for k, v in parse_qs(self.body().decode()).items()}
        c = self.connector
        p = c.pending.get(form.get("req", ""))
        if not p or p["expires_at"] < time.time():
            return self._send_page(400, "This link has expired. Please start the connection in the app again.")
        if c.too_many_failures():
            return self._send_page(429, "Too many failed attempts. Please wait 15 minutes.")
        given = form.get("passphrase", "").strip().lower()
        if not hmac.compare_digest(given.encode(), c.state.data["passphrase"].encode()):
            c.failures.append(time.time())
            return self._send_page(401, "Wrong passphrase.", form["req"])
        del c.pending[form["req"]]
        code = secrets.token_urlsafe(32)
        c.codes[code] = {**p, "expires_at": time.time() + CODE_TTL}
        self.send(302, headers={"Location": redirect_with(p["redirect_uri"], {"code": code, "state": p["state"]})})

    def _authenticate_client(self, form: Dict[str, str]) -> Optional[dict]:
        cid, secret = form.get("client_id"), form.get("client_secret")
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("basic "):
            try:
                cid, secret = base64.b64decode(auth[6:]).decode().split(":", 1)
            except Exception:
                return None
        client = self.connector._client(cid or "")
        if not client:
            return None
        if client["token_endpoint_auth_method"] == "none":
            return client
        if secret and hmac.compare_digest(secret, client.get("client_secret", "")):
            return client
        return None

    def token(self) -> None:
        form = {k: v[0] for k, v in parse_qs(self.body().decode()).items()}
        client = self._authenticate_client(form)
        if not client:
            return self.oauth_error("invalid_client", "client authentication failed", 401)
        c, grant = self.connector, form.get("grant_type")
        if grant == "authorization_code":
            code = c.codes.pop(form.get("code", ""), None)
            if not code or code["expires_at"] < time.time() or code["client_id"] != client["client_id"]:
                return self.oauth_error("invalid_grant", "invalid or expired code")
            if form.get("redirect_uri") and form["redirect_uri"] != code["redirect_uri"]:
                return self.oauth_error("invalid_grant", "redirect_uri mismatch")
            verifier = form.get("code_verifier", "")
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if not verifier or not hmac.compare_digest(challenge, code["code_challenge"]):
                return self.oauth_error("invalid_grant", "PKCE verification failed")
            return self.send(200, c._issue(client["client_id"], code.get("resource")))
        if grant == "refresh_token":
            st, h = c.state, _h(form.get("refresh_token", ""))
            with st.lock:
                raw = st.data["refresh"].pop(h, None)
                if not raw or raw["expires_at"] < time.time() or raw["client_id"] != client["client_id"]:
                    st.save()
                    return self.oauth_error("invalid_grant", "invalid refresh token")
                st.data["access"] = {k: v for k, v in st.data["access"].items() if v.get("refresh") != h}
            return self.send(200, c._issue(client["client_id"], raw.get("resource")))
        self.oauth_error("unsupported_grant_type")

    def revoke(self) -> None:
        form = {k: v[0] for k, v in parse_qs(self.body().decode()).items()}
        if not self._authenticate_client(form):
            return self.oauth_error("invalid_client", "client authentication failed", 401)
        st, h = self.connector.state, _h(form.get("token", ""))
        with st.lock:
            raw = st.data["access"].pop(h, None)
            if raw:
                st.data["refresh"].pop(raw.get("refresh"), None)
            if st.data["refresh"].pop(h, None):
                st.data["access"] = {k: v for k, v in st.data["access"].items() if v.get("refresh") != h}
            st.save()
        self.send(200, {})

    # ---- MCP
    def mcp(self) -> None:
        auth = self.headers.get("Authorization") or ""
        if not (auth.lower().startswith("bearer ") and self.connector.valid_access(auth[7:].strip())):
            meta = self.base + "/.well-known/oauth-protected-resource/mcp"
            return self.send(401, {"error": "invalid_token"}, headers={
                "WWW-Authenticate": 'Bearer error="invalid_token", resource_metadata="%s", scope="%s"' % (meta, SCOPE)})
        try:
            msg = json.loads(self.body())
        except json.JSONDecodeError:
            return self.send(400, _rpc_error(None, -32700, "Parse error"))
        batch = isinstance(msg, list)
        replies = [r for r in (self.rpc(m) for m in (msg if batch else [msg])) if r is not None]
        if not replies:
            return self.send(202)
        self.send(200, replies if batch else replies[0])

    def rpc(self, m: Any) -> Optional[dict]:
        if not isinstance(m, dict) or m.get("jsonrpc") != "2.0" or "method" not in m:
            return _rpc_error(m.get("id") if isinstance(m, dict) else None, -32600, "Invalid Request")
        mid, method, params = m.get("id"), m["method"], m.get("params") or {}
        if "id" not in m:  # notification
            return None
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _rpc_ok(mid, {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "Anki", "version": VERSION},
                "instructions": INSTRUCTIONS,
            })
        if method == "ping":
            return _rpc_ok(mid, {})
        if method == "tools/list":
            return _rpc_ok(mid, {"tools": TOOLS})
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            fn = getattr(self.connector.bridge, "tool_" + str(name), None)
            if not fn or name not in {t["name"] for t in TOOLS}:
                return _rpc_error(mid, -32602, "Unknown tool: %s" % name)
            t0 = time.time()
            try:
                result = fn(**args)
                is_error = isinstance(result, dict) and "error" in result
            except TypeError as e:
                result, is_error = {"error": "Invalid arguments: %s" % e}, True
            except Exception as e:
                result, is_error = {"error": str(e)}, True
            self.connector.log("tool %s %.2fs%s" % (name, time.time() - t0, " ERROR" if is_error else ""))
            return _rpc_ok(mid, {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}],
                                 "structuredContent": result, "isError": is_error})
        return _rpc_error(mid, -32601, "Method not found: %s" % method)


def _rpc_ok(mid: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _rpc_error(mid: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _clean_name(name: Any) -> str:
    """The app chose this name itself: one short line, without invisible or direction-changing characters."""
    text = "".join(ch for ch in str(name or "") if unicodedata.category(ch)[0] != "C" and unicodedata.category(ch) not in ("Zl", "Zp"))
    return " ".join(text.split())[:60]


def _who(name: str, redirect: str) -> str:
    """Which app asks and where the access goes, as HTML."""
    u = urlsplit(redirect)
    if redirect in CLAUDE_REDIRECTS:
        return "<p><b>Claude</b> wants to access your Anki cards. Access goes to <b>%s</b>.</p>" % html.escape(u.hostname or "")
    if _is_loopback(redirect):
        place = "an app on <b>this computer</b>"
    elif u.scheme == "https":
        place = "<b>%s</b>" % html.escape(u.netloc.lower())
    else:
        place = "the app on this device that opens <b>%s://</b> links" % html.escape(u.scheme)
    asks = "An app that calls itself <b>%s</b>" % html.escape(name) if name else "An app that gives no name"
    return ("<p>%s wants to read and change your Anki cards.</p><p>Access goes to %s.</p>"
            '<p class="msg">Continue only if you started this yourself just now and that is the app you are connecting. '
            "Any app can choose its own name; the address is what counts.</p>" % (asks, place))


def _page(message: str = "", form: str = "", name: str = "", redirect: str = "", hint: str = "") -> str:
    msg = '<p class="msg">%s</p>' % html.escape(message) if message else ""
    body = ""
    if form:
        body = """%s
<p>%s</p>%s
<form method="post" action="/login">
  <input type="hidden" name="req" value="%s">
  <label for="p">Passphrase</label>
  <input id="p" type="password" name="passphrase" autocomplete="current-password" autocapitalize="none" autofocus required>
  <button type="submit">Allow access</button>
</form>""" % (_who(name, redirect), html.escape(hint), msg, html.escape(form))
        msg = ""
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Anki connector</title>
<style>
:root{color-scheme:light dark}body{font:16px system-ui,sans-serif;max-width:26rem;margin:12vh auto;padding:0 16px;overflow-wrap:anywhere}
h1{font-size:1.3rem}label{display:block;margin:1rem 0 .3rem}input[type=password]{width:100%%;padding:.6rem;font-size:1rem;box-sizing:border-box}
button{margin-top:1rem;width:100%%;padding:.7rem;font-size:1rem;cursor:pointer}.msg{color:#c33}
</style></head><body><h1>Anki connector</h1>%s%s</body></html>""" % (msg, body)

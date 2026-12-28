"""Cloud version of the Claude Connector: runs on a small server (e.g. Fly.io) without Anki desktop.

It keeps its own copy of the collection, so the user's computer can stay off. The cards reach the
user's devices through Anki's own sync server (`python -m anki.syncserver`), which runs next to the
connector on the same machine; the user points Anki desktop and the phone apps at it instead of
AnkiWeb. This server never talks to AnkiWeb: AnkiWeb's terms allow only the official clients.

The MCP/OAuth server is in server.py, most tools are in anki_bridge.py and study_settings.py. They come from an Anki
add-on, so parts of anki_bridge.py expect Anki's window; this file replaces those with a review flow without a window,
and adds the sync server and syncing.

Environment:
  DATA_DIR              where the collection and state live (a persistent volume), default ./data
  PORT                  listening port, default 8080
  PUBLIC_HOST           public host name, e.g. my-anki.fly.dev (requests for other hosts are refused)
  CONNECTOR_PASSPHRASE  passphrase for logging in from Claude
  SYNC_USER             "username:password" for the sync server (what the user enters in Anki). Optional: without it
                        there is no sync server, and this server holds the only copy of the cards
  BACKUP_REPO, BACKUP_REPO_ID  optional, "owner/name" and number of the private GitHub repository whose workflow may
                        export the collection for the nightly backup; no key is needed (github_identity.py)
  BACKUP_TOKEN          optional key that can only export the collection, for backups from elsewhere
  SYNC_SERVER_PORT      local port of the sync server, default 8081 (only reachable via the proxy)

Requests to /sync/... and /msync/... are passed on to the sync server, so devices use the
connector's own address (https://<PUBLIC_HOST>/) as their sync server. /transfer (transfer.py) imports and
exports the collection as a file.

Safety rule: the connector's copy never replaces what is on the sync server. If the sync server asks
for a full sync, the connector downloads; if the sync server is empty, it does nothing and reports
it (upload from Anki desktop first).
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from anki.collection import Collection  # noqa: E402  (must come before other anki imports)
from anki.cards import Card  # noqa: E402

import anki_bridge  # noqa: E402
import server  # noqa: E402
import transfer  # noqa: E402
from anki._backend import RustBackend  # noqa: E402
from anki.collection import ImportAnkiPackageOptions, ImportAnkiPackageRequest  # noqa: E402
from anki_bridge import EASE_NAMES, AnkiBridge, back_text, front_text  # noqa: E402

BACKUP_WARNING_AFTER = 2 * 86400  # seconds; the job runs twice a day, and GitHub may start it many hours late
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(HERE, "data")
# Seconds after the last change before syncing in the background. A sync clears Anki's undo history, so this
# is also how long undo_last_rating can take a change back.
SYNC_DELAY = 300
STALE_AFTER = 60  # sync before starting a review if the last sync is older than this
SYNC_PREFIXES = ("/sync/", "/msync/")
# Anki's own clients only use plain method names (hostKey, applyChanges, sanityCheck2, ...). Anything else, e.g.
# percent-encoding, would reach the sync server under a name the lockout below does not recognise.
SYNC_PATH = re.compile(r"/(?:sync|msync)/[A-Za-z0-9]+")
MAX_SYNC_BODY = 300 * 1024 * 1024  # the sync server itself limits uploads (MAX_SYNC_PAYLOAD_MEGS)
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "transfer-encoding", "upgrade", "host"}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


class Settings:
    """Small JSON file with the deck under review and the cards shown but not yet rated."""

    def __init__(self, path: str):
        self.path = path
        self.data: Dict[str, Any] = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)

    def save(self) -> None:
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)


class CloudBridge(AnkiBridge):
    def __init__(self, data_dir: str, sync_endpoint: Optional[str] = None, sync_user: Optional[str] = None):
        """sync_endpoint: base URL of the sync server (e.g. http://127.0.0.1:8081/); sync_user: "name:password"."""
        super().__init__(mw=None)
        os.makedirs(data_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.settings = Settings(os.path.join(data_dir, "cloud.json"))
        self.warn_about_backups = False
        if self.settings.data.pop("auth", None) is not None:
            # Earlier versions synced with AnkiWeb and kept its access key here. Forget it.
            self.settings.save()
            log("removed the stored AnkiWeb access key (AnkiWeb sync is no longer used)")
        self.sync_endpoint = sync_endpoint
        self.sync_user = sync_user
        self._sync_auth: Optional[Any] = None
        self.data_dir = data_dir
        self.col = Collection(os.path.join(data_dir, "collection.anki2"))
        self.dirty_since: Optional[float] = None  # first change that is not synced yet
        self.last_change = 0.0
        self.last_sync = 0.0
        self.last_sync_result = "never synced"
        # card_id -> when it was first returned; until it is rated. Kept on disk, because the machine
        # may stop while the user is still thinking about a card.
        self.shown: Dict[int, float] = {int(k): v for k, v in self.settings.data.get("shown", {}).items()}
        self.stopping = False
        threading.Thread(target=self._sync_loop, name="sync", daemon=True).start()

    # ---- AnkiBridge plumbing: one lock instead of Qt's main thread
    def on_main(self, fn, timeout: float = 20):
        with self.lock:
            return fn()

    def anki_ready(self) -> bool:
        return self.col is not None and self.col.db is not None

    def _col(self) -> Any:
        if self.col is None or self.col.db is None:
            raise RuntimeError("The collection is not open (a full sync may be running).")
        return self.col

    def _reviewer(self) -> Any:
        return None  # no Anki window here; the review is driven by the queue below

    def _notify(self, changes: Any) -> None:
        self.last_change = time.time()
        if self.dirty_since is None:
            self.dirty_since = self.last_change

    # ---- syncing (with the local sync server, never AnkiWeb)
    def _auth(self) -> Optional[Any]:
        if not (self.sync_endpoint and self.sync_user and ":" in self.sync_user):
            return None
        if self._sync_auth is None:
            name, password = self.sync_user.split(":", 1)
            self._sync_auth = self._col().sync_login(name, password, self.sync_endpoint)
        return self._sync_auth

    def sync(self) -> str:
        """Normal sync; on a full-sync request only ever download. Returns a short status."""
        with self.lock:
            auth = self._auth()
            if not auth:
                self.dirty_since = None  # nothing to hand over
                return "not needed: this server holds the only copy of the cards"
            col = self._col()
            out = col.sync_collection(auth, sync_media=False)
            if out.required in (out.NO_CHANGES, out.NORMAL_SYNC):
                result = "synced"
            elif out.required == out.FULL_UPLOAD:
                # The sync server is empty. The user's devices hold the real collection, so refuse.
                result = ("the sync server has no cards yet; nothing was uploaded. Sync from Anki on your "
                          "computer first and choose Upload")
            else:  # FULL_SYNC (conflict) or FULL_DOWNLOAD: take the sync server's version
                col.close_for_full_sync()
                try:
                    col.full_upload_or_download(auth=auth, server_usn=None, upload=False)
                finally:
                    col.reopen(after_full_sync=True)
                result = "downloaded the collection from the sync server (full sync)"
            self.dirty_since = None
            self.last_sync = time.time()
            self.last_sync_result = result
            log("sync: " + result)
            return result

    def _sync_due(self) -> bool:
        return bool(self.dirty_since) and time.time() - self.last_change > SYNC_DELAY

    def sync_if_stale(self, keep_undo: bool = False) -> None:
        """keep_undo: leave recent changes unsynced, because a sync would make them impossible to undo."""
        if keep_undo and self.dirty_since and not self._sync_due():
            return
        if self.sync_endpoint and self.sync_user and (self.dirty_since or time.time() - self.last_sync > STALE_AFTER):
            try:
                self.sync()
            except Exception as e:
                log("sync failed: %r" % (e,))

    def device_syncs(self) -> None:
        """A device starts a sync: hand over what Claude changed first, so the device gets it now and not only
        after SYNC_DELAY."""
        if self.dirty_since:
            try:
                self.sync()
            except Exception as e:
                log("sync before a device's sync failed: %r" % (e,))

    def _sync_loop(self) -> None:
        while not self.stopping:
            time.sleep(2)
            if self._sync_due():
                try:
                    self.sync()
                except Exception as e:
                    log("background sync failed: %r" % (e,))
                    self.last_change = time.time()  # try again later

    def shutdown(self) -> None:
        self.stopping = True
        with self.lock:
            if self.dirty_since:
                try:
                    self.sync()
                except Exception as e:
                    log("final sync failed: %r" % (e,))
            if self.col:
                self.col.close()
                self.col = None

    # ---- import and export (transfer.py)
    def _sync_media(self, timeout: float = 600) -> None:
        """The normal sync leaves out images and audio, because Claude does not use them. Get (and hand over)
        them when the collection leaves or enters as a file."""
        auth, col, end = self._auth(), self._col(), time.time() + timeout
        if not auth:
            return
        col.sync_media(auth)
        while col.media_sync_status().active:  # raises if the media sync failed
            if time.time() > end:
                raise RuntimeError("Syncing the images and audio took too long.")
            time.sleep(0.2)

    def transfer_status(self) -> Dict[str, Any]:
        with self.lock:
            col = self._col()
            decks = sum(1 for d in col.decks.all_names_and_ids(skip_empty_default=True))
            return {"cards": col.card_count(), "decks": decks if col.card_count() else 0, "sync": bool(self.sync_user)}

    def export_package(self, path: str, include_media: bool = True) -> None:
        with self.lock:
            if self.sync_user:
                self.sync()  # raises: rather no backup than an old one that looks new
                if include_media:
                    self._sync_media()
            col = self._col()
            try:
                col.export_collection_package(path, include_media=include_media, legacy=False)
            finally:
                if col.db is None:
                    col.reopen()

    def watch_backups(self) -> None:
        """Backups are set up: from now on, warn when none was taken for a while. The backup job cannot do that itself,
        because GitHub reports a run that fails, but not one that it never started."""
        self.warn_about_backups = True
        if not self.settings.data.get("last_backup"):
            self.backup_taken()  # count from today

    def backup_taken(self) -> None:
        with self.lock:
            self.settings.data["last_backup"] = time.time()
            self.settings.save()

    def _backup_warning(self) -> Dict[str, str]:
        age = time.time() - (self.settings.data.get("last_backup") or 0)
        if not self.warn_about_backups or age < BACKUP_WARNING_AFTER:
            return {}
        return {"backup_warning": "Tell the user first: the last backup of these cards was %d days ago. They should check "
                                  "the backup job on GitHub (Actions). Reviews still work." % (age // 86400)}

    def check_replaceable(self, replace: bool) -> None:
        with self.lock:
            if self.sync_user:
                raise transfer.Refused("This server syncs with your devices. To replace all cards, sync from Anki on "
                                       "your computer and choose Upload. Single decks (.apkg) can be imported here.")
            if self._col().card_count() and not replace:
                raise transfer.Refused("There are already cards on this server. To replace all of them, tick the box.")

    def import_collection(self, path: str, tmp: str, replace: bool = False) -> Dict[str, Any]:
        """Replace the collection with the one in a .colpkg file. It is unpacked and checked first; the old one
        stays in place until then, and a copy of it in before-import.colpkg."""
        new, media = os.path.join(tmp, "collection.anki2"), os.path.join(tmp, "collection.media")
        os.mkdir(media)
        try:
            RustBackend().import_collection_package(col_path=new, backup_path=path, media_folder=media,
                                                    media_db=os.path.join(tmp, "collection.media.db2"))
            check = Collection(new)
            try:
                if check.db.scalar("pragma integrity_check") != "ok":
                    raise ValueError("damaged")
                cards = check.card_count()
            finally:
                check.close()
        except Exception as e:
            raise transfer.Refused("Anki cannot read this file (%s). Nothing was changed." % e)
        if not cards:
            raise transfer.Refused("There are no cards in this file. Nothing was changed.")
        with self.lock:
            self.check_replaceable(replace)
            col = self._col()
            had_cards = col.card_count()
            if had_cards:
                self.export_package(os.path.join(tmp, "old.colpkg"), include_media=False)
                os.replace(os.path.join(tmp, "old.colpkg"), os.path.join(self.data_dir, "before-import.colpkg"))
            col.close()  # also folds the write-ahead log into the file
            try:
                os.replace(new, col.path)
                target = os.path.join(self.data_dir, "collection.media")
                for name in os.listdir(media):  # added to the old ones, so that before-import.colpkg stays complete
                    os.replace(os.path.join(media, name), os.path.join(target, name))
            finally:
                self.col = Collection(os.path.join(self.data_dir, "collection.anki2"))
            self.settings.data.pop("deck", None)
            self.shown.clear()
            self._save_shown()
            self.dirty_since = None
            return {"cards": self.col.card_count()}

    def import_decks(self, path: str) -> Dict[str, Any]:
        """Add the decks of an .apkg file. Cards that are already here keep their progress."""
        with self.lock:
            if self.sync_user:
                self.sync()  # so that the import builds on what the devices have
            col = self._col()
            before = col.card_count()
            try:
                col.import_anki_package(ImportAnkiPackageRequest(package_path=path, options=ImportAnkiPackageOptions(
                    with_scheduling=True, with_deck_configs=True)))
            except Exception as e:
                raise transfer.Refused("Anki cannot read this file (%s). Nothing was changed." % e)
            self._notify(None)
            if self.sync_user:
                self.sync()
                self._sync_media()
            return {"cards_added": col.card_count() - before, "cards": col.card_count()}

    # ---- review flow without a window: the current card is the head of the deck's queue
    def _deck(self) -> Optional[str]:
        return self.settings.data.get("deck")

    def _head(self) -> Optional[Tuple[Any, Any]]:
        col = self._col()
        name = self._deck()
        if not name:
            return None
        did = self._deck_id(name)
        if did is None:
            return None
        col.decks.select(did)
        q = col.sched.get_queued_cards(fetch_limit=1)
        if not q.cards:
            return None
        qc = q.cards[0]
        return Card(col, backend_card=qc.card), qc.states

    def _save_shown(self) -> None:
        self.settings.data["shown"] = {str(k): v for k, v in self.shown.items()}
        self.settings.save()

    def _summary(self, card: Any, states: Any) -> Dict[str, Any]:
        col = self._col()
        labels = list(col.sched.describe_next_states(states))
        if card.id not in self.shown:
            self.shown[card.id] = time.time()
            self._save_shown()
        try:
            note_type = card.note_type()["name"]
        except Exception:
            note_type = None
        return {
            "card_id": card.id,
            "note_id": card.nid,
            "fields": self._field_names(card),
            "deck": col.decks.name(card.odid or card.did),
            "note_type": note_type,
            "front": front_text(card),
            "back": back_text(card),
            "buttons": {"%d %s" % (i + 1, EASE_NAMES[i + 1]): anki_bridge._ISOLATE.sub("", labels[i] or "")
                        for i in range(min(4, len(labels)))},
        }

    def _current(self) -> Optional[Dict[str, Any]]:
        head = self._head()
        return self._summary(*head) if head else None

    def _next_card(self, previous_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        return self.on_main(self._current)

    def _target(self, card_id: Optional[int]) -> Tuple[Optional[Tuple[Any, Any]], bool, Optional[dict]]:
        """The card to act on, whether it is no longer the head of the queue, and an error if refused."""
        head = self._head()
        if not head:
            return None, False, {"error": "No review is active (or nothing is due). Call start_review first."}
        if card_id is None or head[0].id == int(card_id):
            return head, False, None
        displaced = self._displaced(int(card_id))
        if displaced:
            return displaced, True, None
        return None, False, {"error": "The current card is not the one given.", "current_card": self._summary(*head)}

    # ---- tools
    def tool_list_decks(self, only_due: bool = True) -> Dict[str, Any]:
        self.sync_if_stale(keep_undo=True)
        return super().tool_list_decks(only_due)

    def tool_get_study_stats(self, deck: Optional[str] = None, days: int = 1,
                             break_minutes: int = 5) -> Dict[str, Any]:
        self.sync_if_stale(keep_undo=True)  # count reviews done on the user's devices too
        return super().tool_get_study_stats(deck, days, break_minutes)

    def tool_start_review(self, deck: str) -> Dict[str, Any]:
        self.sync_if_stale()

        def work() -> Dict[str, Any]:
            col = self._col()
            names = [d.name for d in col.decks.all_names_and_ids()]
            name = deck
            if name not in names:
                matches = [n for n in names if deck.lower() in n.lower()]
                if len(matches) != 1:
                    return {"error": "Deck not found", "candidates": matches[:15]}
                name = matches[0]
            self.settings.data["deck"] = name
            self.settings.save()
            card = self._current()
            if card is None:
                return {"deck": name, "done": True, "message": "Nothing else is due in this deck today.",
                        **self._backup_warning()}
            return {"deck": name, "card": card, **self._backup_warning()}

        return self.on_main(work)

    def tool_rate_card(self, ease: int, card_id: Optional[int] = None) -> Dict[str, Any]:
        ease = int(ease)
        if ease not in EASE_NAMES:
            return {"error": "ease must be 1, 2, 3 or 4"}

        def work() -> Dict[str, Any]:
            target, displaced, err = self._target(card_id)
            if err:
                return err
            card, states = target
            self._answer(card, states, ease, displaced)
            self._save_shown()
            self._notify(None)
            out: Dict[str, Any] = {"rated": {"card_id": card.id, "ease": ease, "label": EASE_NAMES[ease]}}
            nxt = self._current()
            if nxt is None:
                out.update(done=True, message="Done – nothing else is due in this deck today.")
            else:
                out["next_card"] = nxt
            return out

        return self.on_main(work)

    def _hide_current(self, kind: str, card_id: Optional[int], whole_note: bool) -> Dict[str, Any]:
        def work() -> Dict[str, Any]:
            target, _, err = self._target(card_id)
            if err:
                return err
            card = target[0]
            sched = self._col().sched
            if kind == "suspend":
                sched.suspend_notes([card.nid]) if whole_note else sched.suspend_cards([card.id])
            else:
                sched.bury_notes([card.nid]) if whole_note else sched.bury_cards([card.id], manual=True)
            self._notify(None)
            done = "suspended" if kind == "suspend" else "buried"
            out: Dict[str, Any] = {done: {"card_id": card.id, "front": front_text(card),
                                          "scope": "whole note" if whole_note else "card"}}
            nxt = self._current()
            if nxt is None:
                out.update(done=True, message="Nothing else is due in this deck today.")
            else:
                out["next_card"] = nxt
            return out

        return self.on_main(work)

    def tool_undo_last_rating(self) -> Dict[str, Any]:
        def work() -> Dict[str, Any]:
            col = self._col()
            try:
                col.undo()
            except Exception as e:
                return {"error": "Nothing to undo (%s)" % e}
            self._notify(None)
            return {"undone": True, "card": self._current()}

        return self.on_main(work)

    def tool_end_review(self) -> Dict[str, str]:
        with self.lock:
            self.settings.data.pop("deck", None)
            self.shown.clear()
            self._save_shown()
        try:
            self.sync()
        except Exception as e:
            log("sync at end failed: %r" % (e,))
        return {"status": "ended"}

    def tool_sync(self) -> Dict[str, Any]:
        try:
            return {"status": self.sync()}
        except Exception as e:
            return {"error": "Sync failed: %s" % e}


# --------------------------------------------------------------------------- sync server


class SyncServer:
    """Anki's own sync server as a child process, listening on localhost only."""

    def __init__(self, data_dir: str, user: str, port: int):
        self.port = port
        self.endpoint = "http://127.0.0.1:%d/" % port
        env = {k: v for k, v in os.environ.items()
               if k not in ("CONNECTOR_PASSPHRASE", "SYNC_USER") and not k.startswith("SYNC_USER")}
        env.update(SYNC_USER1=user, SYNC_BASE=os.path.join(data_dir, "syncserver"),
                   SYNC_HOST="127.0.0.1", SYNC_PORT=str(port))
        # Own session: a Ctrl-C/SIGINT for the connector must not stop the sync server before the
        # connector's final sync; stop() ends it afterwards.
        self.proc = subprocess.Popen([sys.executable, "-m", "anki.syncserver"], env=env, start_new_session=True)

    def wait_ready(self, timeout: float = 30) -> None:
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("the sync server exited (code %s)" % self.proc.returncode)
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("the sync server did not start")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def _read_chunks(f: Any):
    """Yield the data of a chunked request body (RFC 9112 7.1), skipping extensions and trailers."""
    while True:
        line = f.readline(1024)
        if not line:
            raise ConnectionError("client closed the connection")
        size = int(line.split(b";", 1)[0].strip() or b"0", 16)
        if size == 0:
            while f.readline(1024).strip():
                pass
            return
        data = f.read(size)
        if len(data) != size:
            raise ConnectionError("client closed the connection")
        f.readline(1024)  # CRLF after the chunk
        yield data


def make_sync_proxy(port: int, connector: server.ConnectorServer, on_device_sync: Optional[Any] = None):
    """Handler that streams /sync/... and /msync/... requests to the local sync server.

    Wrong logins (/sync/hostKey answered with 403) count towards the connector's lockout: after 5
    wrong passphrases or sync passwords in 15 minutes, both are refused for a while.
    on_device_sync: called before the first request of a device's collection sync (/sync/meta) is passed on."""

    def proxy(h: Any) -> None:
        keep = not h.close_connection  # what the client asked for
        h.close_connection = True  # unless request and answer both went through completely (see below)
        chunked = (h.headers.get("Transfer-Encoding") or "").lower() == "chunked"  # Anki sends chunked
        n = int(h.headers.get("Content-Length") or 0)
        if n > MAX_SYNC_BODY:
            return h.send(413, {"error": "too large"})
        path = h.path.split("?", 1)[0]
        if not SYNC_PATH.fullmatch(path):
            return h.send(404, {"error": "not_found"})
        login = path.endswith("/hostKey")
        if login and connector.too_many_failures():
            return h.send(429, {"error": "too many wrong attempts; try again in 15 minutes"})
        if on_device_sync and path == "/sync/meta":
            on_device_sync()
        up = http.client.HTTPConnection("127.0.0.1", port, timeout=600)
        try:
            up.putrequest(h.command, h.path, skip_host=True, skip_accept_encoding=True)
            up.putheader("Host", "127.0.0.1:%d" % port)
            for k, v in h.headers.items():
                if k.lower() not in HOP_BY_HOP and k.lower() != "content-length":
                    up.putheader(k, v)
            up.putheader("Transfer-Encoding" if chunked else "Content-Length", "chunked" if chunked else str(n))
            up.endheaders()
            answered_early = False

            def forward(data: bytes) -> None:
                # The sync server may refuse a request before it has read all of it, and close. Then only read
                # the rest from the client, and pass on the server's answer instead of a 502.
                nonlocal answered_early
                if not answered_early:
                    try:
                        up.send(data)
                    except (BrokenPipeError, ConnectionResetError):
                        answered_early = True

            if chunked:
                total = 0
                for chunk in _read_chunks(h.rfile):
                    total += len(chunk)
                    if total > MAX_SYNC_BODY:
                        raise ValueError("body too large")
                    forward(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                forward(b"0\r\n\r\n")
            else:
                left = n
                while left:
                    chunk = h.rfile.read(min(left, 64 * 1024))
                    if not chunk:
                        raise ConnectionError("client closed the connection")
                    forward(chunk)
                    left -= len(chunk)
            resp = up.getresponse()
        except Exception as e:
            log("sync proxy: %r" % (e,))
            up.close()
            return h.send(502, {"error": "sync server unavailable"})
        if login and resp.status == 403:
            connector.failures.append(time.time())
        h.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() not in HOP_BY_HOP:
                h.send_header(k, v)
        # Say where the answer ends. Without a length or chunks, an answer that is cut short on the way
        # looks complete to the client (seen with media downloads behind Fly.io's proxy).
        framed = resp.getheader("Content-Length") is None and h.request_version == "HTTP/1.1"
        if framed:
            h.send_header("Transfer-Encoding", "chunked")
        # Keep the connection open afterwards. Behind Fly.io's proxy, long answers were cut short when this
        # side closed right after sending them.
        keep = keep and (framed or resp.getheader("Content-Length") is not None)
        if not keep:
            h.send_header("Connection", "close")
        h.end_headers()
        try:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                h.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk) if framed else chunk)
            if framed:
                h.wfile.write(b"0\r\n\r\n")
            h.wfile.flush()
            h.close_connection = not keep
        finally:
            up.close()

    return proxy


# --------------------------------------------------------------------------- main


def main() -> None:
    if not os.environ.get("TZ"):
        log("TZ is not set: Anki's day changes on this server's clock (usually UTC), not on yours")
    port = int(os.environ.get("PORT", "8080"))
    host = (os.environ.get("PUBLIC_HOST") or "").strip().lower()
    sync_user = (os.environ.get("SYNC_USER") or "").strip()
    sync_port = int(os.environ.get("SYNC_SERVER_PORT", "8081"))
    sync_server = None
    if ":" in sync_user:
        sync_server = SyncServer(DATA_DIR, sync_user, sync_port)
        sync_server.wait_ready()
        log("sync server running; devices sync with https://%s/" % (host or "localhost"))
    else:
        log("SYNC_USER is not set: no sync server, this server holds the only copy of the cards")
    bridge = CloudBridge(DATA_DIR, sync_endpoint=sync_server.endpoint if sync_server else None,
                         sync_user=sync_user if sync_server else None)
    state_path = os.path.join(DATA_DIR, "state.json")
    connector = server.ConnectorServer(bridge, state_path, port, log=log, bind="0.0.0.0",
                                       allowed_hosts=(host,) if host else ())
    if sync_server:
        proxy = make_sync_proxy(sync_port, connector, bridge.device_syncs)
        for prefix in SYNC_PREFIXES:
            connector.prefix_routes[prefix] = proxy
    github = None
    if os.environ.get("BACKUP_REPO"):
        import github_identity
        try:
            github = github_identity.make_verifier(os.environ["BACKUP_REPO"].strip(),
                                                   (os.environ.get("BACKUP_REPO_ID") or "").strip(),
                                                   "https://" + host if host else "")
            log("backups: exports allowed for the workflow of %s" % os.environ["BACKUP_REPO"])
        except ValueError as e:  # reviews go on without backups; the backup job then fails and GitHub sends a mail
            log("backups are off: %s" % e)
    if os.environ.get("BACKUP_REPO") or os.environ.get("BACKUP_TOKEN"):
        bridge.watch_backups()
    connector.prefix_routes[transfer.PREFIX] = transfer.make_transfer(
        bridge, connector, DATA_DIR, os.environ.get("BACKUP_TOKEN") or "", log, github)
    wanted = (os.environ.get("CONNECTOR_PASSPHRASE") or "").strip().lower()
    st = connector.state
    if wanted and st.data.get("passphrase") != wanted:  # new passphrase: sign everyone out
        with st.lock:
            st.data.update(passphrase=wanted, clients={}, access={}, refresh={})
            st.save()
    connector.start()
    log("listening on :%d for %s (%d cards)" % (port, host or "localhost", bridge.col.card_count()))

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    log("stopping")
    connector.stop()
    bridge.shutdown()  # final sync, while the sync server still runs
    if sync_server:
        sync_server.stop()
    log("stopped")


if __name__ == "__main__":
    main()

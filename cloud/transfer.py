"""Import and export of the whole collection over HTTPS, as the files Anki itself reads and writes.

  GET  /transfer                 a page for both, for people
  GET  /transfer/status          what is on the server
  GET  /transfer/export          the collection as .colpkg (?media=0 leaves out images and audio)
  POST /transfer/import.colpkg   body: the file. Fills an empty server; replaces a filled one only with ?replace=1
  POST /transfer/import.apkg     body: the file. Adds decks, with their progress and settings

Everything but the page needs "Authorization: Bearer <key>": the connector passphrase, or for status and export
also BACKUP_TOKEN or the identity of the GitHub backup job (github_identity.py), which can only read. A header, not a
cookie or a form field, so other websites cannot send it.
Wrong keys count towards the same lockout as wrong passphrases and sync passwords.
"""

from __future__ import annotations

import hmac
import os
import shutil
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlparse

PREFIX = "/transfer"
MAX_UPLOAD = 300 * 1024 * 1024
TMP = "transfer-"  # working folders; on the volume, because the rest of the machine's disk is small
MIN_TOKEN = 20  # a shorter BACKUP_TOKEN is ignored


class Refused(Exception):
    """The request is fine, but the collection stays as it is. Its text is shown to the user."""


def make_transfer(bridge: Any, connector: Any, tmp_dir: str, backup_token: str = "",
                  log: Callable[[str], None] = lambda m: None,
                  github: Optional[Callable[[str], bool]] = None) -> Callable[[Any], None]:
    one_at_a_time = threading.Lock()
    for name in os.listdir(tmp_dir):  # left over when the machine was killed during a transfer
        if name.startswith(TMP):
            shutil.rmtree(os.path.join(tmp_dir, name), ignore_errors=True)
    backup_token = backup_token.strip() if len(backup_token.strip()) >= MIN_TOKEN else ""

    def allowed(h: Any, may_write: bool) -> str:
        """Whose key it is, "owner" or "backup"; empty if refused, and then the refusal is already sent."""
        if connector.too_many_failures():
            h.send(429, {"error": "Too many wrong attempts. Try again in 15 minutes."})
            return ""
        auth = h.headers.get("Authorization") or ""
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        # like the connector's login page: upper and lower case do not matter in the passphrase
        full = hmac.compare_digest(given.lower().encode(), connector.state.data["passphrase"].encode())
        read = bool(backup_token) and hmac.compare_digest(given.encode(), backup_token.encode())
        if not full and not read and github and given.count(".") == 2:  # looks like a signed token
            try:
                read = github(given)
            except Exception as e:  # GitHub is unreachable: not the caller's fault, so it does not count
                log("transfer: %r" % (e,))
                h.send(503, {"error": "The identity cannot be checked right now."})
                return ""
        if full:
            return "owner"
        if read and not may_write:
            return "backup"
        if read:
            h.send(403, {"error": "The backup can only export."})
            return ""
        if given:
            connector.failures.append(time.time())
        h.send(401, {"error": "Wrong passphrase."}, headers={"WWW-Authenticate": "Bearer"})
        return ""

    def export(h: Any, query: Dict[str, str]) -> None:
        with tempfile.TemporaryDirectory(dir=tmp_dir, prefix=TMP) as tmp:
            path = os.path.join(tmp, "export.colpkg")
            bridge.export_package(path, include_media=query.get("media") != "0")
            size = os.path.getsize(path)
            h.send_response(200)
            h.send_header("Content-Type", "application/octet-stream")
            h.send_header("Content-Length", str(size))  # a download that is cut short is noticed
            h.send_header("Content-Disposition",
                          'attachment; filename="anki-%s.colpkg"' % time.strftime("%Y-%m-%d"))
            h.send_header("Cache-Control", "no-store")
            h.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, h.wfile, 64 * 1024)
            h.wfile.flush()
        log("transfer: exported %.1f MB" % (size / 1e6))

    def receive(h: Any, path: str) -> None:
        left = int(h.headers.get("Content-Length") or 0)
        if left <= 0:
            raise Refused("The file is empty, or its size is not given.")
        if left > MAX_UPLOAD:
            raise Refused("The file is larger than %d MB." % (MAX_UPLOAD // 1024 // 1024))
        # the upload, the unpacked collection and Anki's own working copy
        if shutil.disk_usage(tmp_dir).free < 3 * left + 50 * 1024 * 1024:
            raise Refused("There is not enough space on the server for this file. Enlarge its volume first.")
        with open(path, "wb") as f:
            while left:
                chunk = h.rfile.read(min(left, 64 * 1024))
                if not chunk:
                    raise ConnectionError("client closed the connection")
                f.write(chunk)
                left -= len(chunk)

    def import_(h: Any, kind: str, query: Dict[str, str]) -> None:
        replace = query.get("replace") == "1"
        with tempfile.TemporaryDirectory(dir=tmp_dir, prefix=TMP) as tmp:
            path = os.path.join(tmp, "upload." + kind)
            receive(h, path)  # first, because a browser shows no answer that comes in the middle of an upload
            if kind == "colpkg":
                bridge.check_replaceable(replace)
            result = bridge.import_collection(path, tmp, replace) if kind == "colpkg" else bridge.import_decks(path)
        log("transfer: imported a .%s file: %s" % (kind, result))
        h.send(200, result)

    def handle(h: Any) -> None:
        h.close_connection = True  # a refused upload is not read to its end
        url = urlparse(h.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        action = (h.command, url.path)
        if action == ("GET", PREFIX):
            return h.send(200, PAGE, "text/html", headers={
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                           "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                "Referrer-Policy": "no-referrer"})
        if action == ("GET", PREFIX + "/status"):
            return h.send(200, bridge.transfer_status()) if allowed(h, may_write=False) else None
        kinds = {PREFIX + "/import.colpkg": "colpkg", PREFIX + "/import.apkg": "apkg"}
        exporting = action == ("GET", PREFIX + "/export")
        if not exporting and not (h.command == "POST" and url.path in kinds):
            return h.send(404, {"error": "not_found"})
        who = allowed(h, may_write=not exporting)
        if not who:
            return None
        if not one_at_a_time.acquire(blocking=False):
            return h.send(409, {"error": "Another import or export is running. Try again in a moment."})
        try:
            if not exporting:
                return import_(h, kinds[url.path], query)
            export(h, query)
            if who == "backup":
                bridge.backup_taken()
            return None
        except Refused as e:
            return h.send(409, {"error": str(e)})
        except ConnectionError as e:
            log("transfer: %r" % (e,))
        finally:
            one_at_a_time.release()

    return handle


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Anki: import and export</title>
<style>
:root{color-scheme:light dark}body{font:16px/1.45 system-ui,sans-serif;max-width:32rem;margin:8vh auto;padding:0 16px}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:2rem}label{display:block;margin:1rem 0 .3rem}
input[type=password],input[type=file]{width:100%;padding:.6rem;font-size:1rem;box-sizing:border-box}
button{margin-top:.8rem;padding:.7rem 1rem;font-size:1rem;cursor:pointer}small{opacity:.75}
#msg{margin-top:1.5rem;padding:.8rem;border:1px solid;border-radius:6px;white-space:pre-line}[hidden]{display:none!important}
</style></head><body>
<h1>Import and export your Anki cards</h1>
<form id="login"><label for="p">Connector passphrase</label>
<input id="p" type="password" autocomplete="current-password" autocapitalize="none" autofocus required>
<button>Continue</button></form>
<main hidden>
<p id="status"></p>
<h2>Import</h2>
<p>In Anki on your computer: File &rarr; Export.<br>
<b>Everything:</b> &ldquo;Anki Collection Package (.colpkg)&rdquo;.<br>
<b>Single decks:</b> &ldquo;Anki Deck Package (.apkg)&rdquo;, with scheduling and deck presets included.</p>
<label for="f">File</label><input id="f" type="file" accept=".colpkg,.apkg">
<label id="r" hidden><input type="checkbox" id="replace"> Replace all cards on this server with a .colpkg file</label>
<button id="import">Import</button>
<h2>Export</h2>
<p>All cards, your progress, images and audio, as a .colpkg file that Anki can open.</p>
<button id="export">Download</button>
</main>
<div id="msg" role="status" hidden></div>
<script>
const $ = id => document.getElementById(id), main = document.querySelector("main");
const say = t => { $("msg").hidden = !t; $("msg").textContent = t || ""; };
const call = async (path, options = {}) => {
  const r = await fetch("/transfer/" + path, {...options, headers: {Authorization: "Bearer " + $("p").value.trim()}});
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || "Something went wrong (" + r.status + ").");
  return r;
};
let s;
const status = async () => {
  s = await (await call("status")).json();
  $("status").textContent = s.cards ? "On this server: " + s.cards + " cards in " + s.decks + " decks."
                                    : "This server has no cards yet.";
  $("r").hidden = !s.cards || s.sync;
};
const run = (button, busy, work) => async e => {
  e.preventDefault(); button.disabled = true; say(busy);
  try { say(await work()); } catch (err) { say(err.message); } finally { button.disabled = false; }
};
$("login").onsubmit = run($("login").querySelector("button"), "Connecting\\u2026", async () => {
  await status(); $("login").hidden = true; main.hidden = false; });
$("import").onclick = run($("import"), "Importing. This can take a minute\\u2026", async () => {
  const file = $("f").files[0], kind = file && (file.name.match(/\\.(colpkg|apkg)$/i) || [])[1];
  if (!kind) throw new Error("Choose a .colpkg or .apkg file first.");
  if (file.size > MAX_UPLOAD) throw new Error("This file is larger than 300 MB.");
  if (kind.toLowerCase() == "colpkg" && s.sync) throw new Error("This server syncs with your devices. To replace all " +
    "cards, sync from Anki on your computer and choose Upload. Single decks (.apkg) can be imported here.");
  if (kind.toLowerCase() == "colpkg" && s.cards && !$("replace").checked) throw new Error(
    "There are already cards on this server. To replace all of them, tick the box.");
  const r = await (await call("import." + kind.toLowerCase() + ($("replace").checked ? "?replace=1" : ""),
                              {method: "POST", body: file})).json();
  $("replace").checked = false; await status();
  return "Done: " + (r.cards_added ?? r.cards) + " cards imported.";
});
$("export").onclick = run($("export"), "Preparing the file\\u2026", async () => {
  const r = await call("export"), a = document.createElement("a");
  a.href = URL.createObjectURL(await r.blob());
  a.download = r.headers.get("Content-Disposition").match(/filename="(.+)"/)[1];
  a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 60000);
  return "Downloaded " + a.download + ".";
});
</script></body></html>""".replace("MAX_UPLOAD", str(MAX_UPLOAD))

"""Back up the collection on the server to the releases of a private GitHub repository.

Downloads the server's export (/transfer/export): the whole collection with its media as a .colpkg file, which
Anki and the server's import page can read. It works with and without the sync server. The run proves
who it is with GitHub's own signed identity, so no key is stored, and it can only export. The file is restored once as a check before it is uploaded. Old backups are thinned
out: the newest 7 days, the newest of each of the last 4 weeks and of the last 12 months are kept.

Run by the workflow in cloud/backup-workflow.yml.example, inside the private repository's checkout.
Never point GH_REPO at a public repository: its releases can be downloaded by anyone (refused below).

Environment:
  SERVER_URL    address of the server, e.g. https://my-anki.fly.dev/
  BACKUP_TOKEN  only outside GitHub: the same value as the server's BACKUP_TOKEN
  GH_REPO       owner/name of the private repository; GH_TOKEN: a token that may write its releases
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from typing import Iterable, List, Set, Tuple
from urllib.parse import quote, urlparse

from anki.collection import Collection
from anki._backend import RustBackend

PREFIX = "anki-"
DAYS, WEEKS, MONTHS = 7, 4, 12


def identity(url: str) -> str:
    """A token that says which workflow run this is, signed by GitHub and valid only for this server."""
    ask = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    if not ask:
        sys.exit("No identity: the workflow needs 'permissions: id-token: write'. Elsewhere, set BACKUP_TOKEN.")
    audience = "https://" + (urlparse(url).hostname or "")
    req = urllib.request.Request(ask + "&audience=" + quote(audience, safe=""), headers={
        "Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["value"]


def download(url: str, token: str, path: str, timeout: float = 600) -> None:
    """Fetch the server's export (see transfer.py) into the file at path."""
    u = urlparse(url)
    if u.scheme != "https" and u.hostname not in ("127.0.0.1", "localhost"):
        sys.exit("Refused: SERVER_URL must start with https://, or the token could be read on the way.")
    kind = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = kind(u.netloc, timeout=timeout)  # http.client follows no redirects, so the token goes nowhere else
    try:
        conn.request("GET", "/transfer/export", headers={"Authorization": "Bearer " + token})
        r = conn.getresponse()
        if r.status != 200:
            raise RuntimeError("The server refused the export (%d): %s" % (r.status, r.read(500).decode(errors="replace")))
        want, got = int(r.headers["Content-Length"]), 0
        with open(path, "wb") as f:
            while chunk := r.read(64 * 1024):
                f.write(chunk)
                got += len(chunk)
        if got != want:
            raise RuntimeError("The download was cut short (%d of %d bytes)." % (got, want))
    finally:
        conn.close()


def check(path: str) -> Tuple[int, int]:
    """Restore the backup into a scratch folder; returns its number of cards and media files."""
    with tempfile.TemporaryDirectory() as tmp:
        target, media = os.path.join(tmp, "collection.anki2"), os.path.join(tmp, "collection.media")
        os.mkdir(media)
        RustBackend().import_collection_package(col_path=target, backup_path=path, media_folder=media,
                                                media_db=os.path.join(tmp, "collection.media.db2"))
        col = Collection(target)
        try:
            if col.db.scalar("pragma integrity_check") != "ok":
                raise RuntimeError("The downloaded collection is damaged.")
            return col.card_count(), len(os.listdir(media))
        finally:
            col.close()


def to_keep(dates: Iterable[dt.date]) -> Set[dt.date]:
    newest_first = sorted(set(dates), reverse=True)
    keep = set(newest_first[:DAYS])
    for count, period in ((WEEKS, lambda d: tuple(d.isocalendar())[:2]), (MONTHS, lambda d: (d.year, d.month))):
        seen: List[tuple] = []
        for d in newest_first:
            if period(d) not in seen:
                seen.append(period(d))
                if len(seen) <= count:
                    keep.add(d)
    return keep


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, stdout=subprocess.PIPE, text=True).stdout


def backups() -> List[Tuple[dt.date, int]]:
    """Existing backups as (date, number of cards), newest first. Other releases are left alone."""
    out = []
    for r in json.loads(gh("release", "list", "--limit", "200", "--json", "tagName,name")):
        try:
            date = dt.date.fromisoformat(r["tagName"][len(PREFIX):])
            cards = int(r["name"].split("(")[1].split()[0])
        except (ValueError, IndexError):
            continue
        if r["tagName"].startswith(PREFIX):
            out.append((date, cards))
    return sorted(out, reverse=True)


def main() -> None:
    if json.loads(gh("repo", "view", os.environ["GH_REPO"], "--json", "isPrivate"))["isPrivate"] is not True:
        sys.exit("Refused: the backup repository is not private.")
    today = dt.datetime.now(dt.timezone.utc).date()
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "backup.colpkg")
        url = os.environ["SERVER_URL"]
        download(url, os.environ.get("BACKUP_TOKEN") or identity(url), path)
        cards, media = check(path)
        if not cards:
            raise RuntimeError("The server has no cards; nothing was backed up.")
        old = backups()
        tag = PREFIX + today.isoformat()
        final = os.path.join(tmp, tag + ".colpkg")
        os.rename(path, final)
        shrunk = bool(old) and cards < old[0][1] / 2
        if today in [d for d, _ in old]:
            if shrunk:
                sys.exit("Today's backup has %d cards, now there are only %d: kept the earlier one." % (old[0][1], cards))
            gh("release", "delete", tag, "--yes", "--cleanup-tag")
        gh("release", "create", tag, final, "--title", "%s (%d cards)" % (today, cards),
           "--notes", "%d cards, %d media files. Restore: File > Import in Anki." % (cards, media))
        print("saved %s: %d cards, %d media files, %.1f MB" % (tag, cards, media, os.path.getsize(final) / 1e6))
    if shrunk:
        # Probably an accident on the server. Keep every old backup and make the run fail, so GitHub sends a mail.
        sys.exit("Warning: only %d cards, the previous backup had %d. No old backups were deleted." % (cards, old[0][1]))
    dates = [d for d, _ in old] + [today]
    for d in sorted(set(dates) - to_keep(dates)):
        gh("release", "delete", PREFIX + d.isoformat(), "--yes", "--cleanup-tag")
        print("deleted", d)


if __name__ == "__main__":
    main()

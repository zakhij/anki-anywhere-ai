# Setup and operation (Fly.io)

The connector runs on a small server, so your computer does not have to be on. The server keeps its own copy of your collection and runs **Anki's own
sync server** next to the connector. You point Anki on your computer and phone at that sync server instead
of AnkiWeb, so all your devices and Claude see the same cards.

> **Earlier versions synced with AnkiWeb. That is not allowed:** AnkiWeb's terms permit only the official
> Anki apps to sync with it, and Anki support confirmed that this connector counts as a third-party client.
> If you set up the cloud version before December 2026, follow [Moving from AnkiWeb](#moving-from-ankiweb).

Cost: about $1–2 per month on [Fly.io](https://fly.io) (the server stops when idle and starts in a few
seconds when Claude or one of your devices calls it; 1 GB of storage is about $0.15). Fly.io needs a credit card.

## How it behaves

- Your devices sync with `https://<APP>.fly.dev/` (same address as the connector; Fly.io provides HTTPS).
- The connector's copy syncs with the sync server when you start a review or list your decks, about
  5 minutes after the last change, when a review ends, when one of your devices syncs, and before the server
  stops.
- A sync clears Anki's undo history: Claude can take back a rating or a deletion until the next sync.
- Sync Anki on your computer **before** you change a note type or a card template there. Such a change makes
  Anki ask for a full sync, and choosing Upload replaces the server's collection, reviews included.
- Anki's day changes on the server's clock. Set `TZ` in `fly.toml` to your time zone; without it the
  server uses UTC and tomorrow's cards appear at the wrong hour.
- The connector **never uploads a whole collection**. If the sync server asks for a full sync, the
  connector downloads; if the sync server is still empty, it does nothing and tells you to upload from
  your computer first.
- AnkiWeb is not used at all: no reviewing on ankiweb.net and no AnkiWeb copy. Anki's automatic backups
  on your computer still run. Shared decks from ankiweb.net download as before.
- Anki's messages still say "AnkiWeb" when it syncs with your server; that is normal.
- **Import and export:** `https://<APP>.fly.dev/transfer`, with the connector passphrase. See
  [Files in and out](#files-in-and-out).
- Pictures and audio: your devices sync them to the server (they take space on the Fly.io volume; enlarge
  it with `flyctl volumes extend` if needed). Claude does not read them out (it says "[image]").
- Five wrong connector passphrases, sync passwords or import/export keys within 15 minutes lock both for 15 minutes.

## Setup

You need: a Fly.io account with a card, Claude with custom connectors, and Anki 2.1.66 or newer on your
devices (AnkiMobile and AnkiDroid: a current version).

```bash
brew install flyctl          # or: curl -L https://fly.io/install.sh | sh
flyctl auth login
git clone https://github.com/zakhij/anki-anywhere-ai && cd anki-anywhere-ai
cloud/setup-fly.sh           # region San Jose; another one: REGION=fra cloud/setup-fly.sh
```

The script creates the app, a 1 GB volume and random passwords, deploys, and prints what to enter where.
Put the passwords in your password manager. `CLAUDE_ONLY=1 cloud/setup-fly.sh` sets it up
[without the sync server](#claude-only-without-the-sync-server).

Then connect your devices, **computer first** (Claude only: do just step 3, then import your cards):

1. **Anki on your computer:** Preferences → Syncing → *Self-hosted sync server*: enter
   `https://<APP>.fly.dev/`. If you are logged in to AnkiWeb, log out there. Press Sync, log in with
   user `anki` and your sync password, and choose **Upload** when Anki asks. Your collection is now on
   your server.
2. **Phone or tablet** (AnkiMobile: Settings → Syncing; AnkiDroid: Settings → Sync → Custom sync
   server): enter the same address, log out of AnkiWeb, sync, log in with the same user and password, and
   choose **Download**.
3. **Claude:** Settings → Connectors → Add custom connector, URL `https://<APP>.fly.dev/mcp`, then
   Connect and enter the connector passphrase.
4. **Other MCP apps** (ChatGPT, Cursor, Claude Code and so on), if you like: add the same URL there. The login page
   shows which app asks and where the access goes; enter the passphrase only if that is the app you are connecting.
   The review instructions come with the server, but skills made for Claude do not.

Update later with `flyctl deploy --remote-only --ha=false` from the repository. Logs:
`flyctl logs --app <APP>`.

### Updates with GitHub Actions

`.github/workflows/deploy-cloud.yml` deploys `main` when you start it by hand, after the tests pass. It keeps
the app's current Fly configuration. To set it up (once, after the first deploy):

1. Create a token that can only manage this app, valid for one year:
   `flyctl tokens create deploy --app <APP> --name github-actions --expiry 8760h`
2. In the GitHub repository, Settings → Secrets and variables → Actions → New repository secret:
   `FLY_API_TOKEN` (the whole output, including `FlyV1`) and `FLY_APP` (the app's name).
3. Actions → *Deploy cloud version* → Run workflow.

Without these secrets the workflow only runs the tests.

## Files in and out

`https://<APP>.fly.dev/transfer` asks for the connector passphrase and then offers:

| | File | What happens |
|---|---|---|
| Import everything | `.colpkg` | Fills an empty server: cards, progress, settings, images and audio, exactly as in Anki. Only without the sync server; with it, use Upload in Anki instead. |
| Import decks | `.apkg` | Adds the decks. In Anki's export window, include scheduling information and deck presets. Cards that are already on the server keep their progress. Whether FSRS is on is a setting of the whole collection, so it is not in this file. |
| Export | `.colpkg` | Everything, for a backup or to go back to Anki (File → Import). |

If the server already has cards, a `.colpkg` replaces them only after you tick the box. The old cards are then in
`/data/before-import.colpkg` on the volume. A file may have up to 300 MB, and the volume needs about three times its
size free. An export also ends the chance to undo the last rating.

For scripts: `GET /transfer/export`, `POST /transfer/import.colpkg` and `POST /transfer/import.apkg` with the header
`Authorization: Bearer <passphrase>`. The optional secret `BACKUP_TOKEN` (at least 20 characters) can only export.

## Claude only, without the sync server

If you never open the Anki app, the sync server is not needed. Without `SYNC_USER` it does not start, and there is
one copy of the cards instead of two. You then see your cards only through Claude or in an export, so **set up the
[nightly backup](#nightly-backup)**.

To switch an existing server over:

1. Sync Anki on all your devices one last time.
2. Download an export from `/transfer` and keep it. This step is not optional: it also fetches the images and audio,
   which until then only the sync server has.
3. Actions → *Deploy cloud version* → Run workflow with *remove_sync_server* ticked, or
   `flyctl secrets unset SYNC_USER --app <APP>`. Your devices can no longer sync; do not review in Anki any more.

To go back: download an export, open it in Anki, delete `/data/syncserver` on the server (it is out of date), set
`SYNC_USER` again, then sync from Anki and choose **Upload**.

## Nightly backup

`cloud/backup.py` keeps copies of the collection, media included, outside Fly.io: in the releases of a
**private** GitHub repository. It downloads the server's export and can only read, so it works with and without
the sync server. Each backup is restored once as a check. It keeps the newest 7 days, 4 weeks and 12 months,
so there are never more than 23 files. If the collection suddenly has less than half its cards, it deletes nothing
and the run fails, so GitHub sends you a mail.

1. Create a private GitHub repository, e.g. `anki-backup`, copy
   [`backup-workflow.yml.example`](backup-workflow.yml.example) to `.github/workflows/backup.yml` in it, and fill in
   your server's address.
2. Tell the server which repository it is: Actions → *Deploy cloud version* → Run workflow, with the repository's name
   and number. Or by hand: `flyctl deploy --remote-only --ha=false --env BACKUP_REPO=<owner>/anki-backup --env
   BACKUP_REPO_ID=<number>`. The number: `gh api repos/<owner>/anki-backup --jq .id`.
3. In the backup repository: Actions → *Anki backup* → Run workflow, to try it.

The job runs twice a day, because GitHub may start a run hours late or skip it, and says nothing when it skips one. So
the server remembers when the job last fetched the cards, and the app tells you at the start of a review if that was more
than two days ago.

There is no key to store: GitHub signs who the run is, and the server accepts only the main branch of that one private
repository, only for exports ([`github_identity.py`](github_identity.py)). For backups from anywhere else, set the
secret `BACKUP_TOKEN` on the server and use it as the bearer key.

**Restore:** download the newest `.colpkg` from the repository's releases and open it in Anki on your
computer (File → Import). It replaces the collection there. At the next sync, choose **Upload**.
Without the sync server: import it at `/transfer` instead and tick the box.

## Moving from AnkiWeb

If your server was set up with the old `/ankiweb` page, it still syncs with AnkiWeb until you update it.

1. **Stop it syncing with AnkiWeb now**, before anything else: `flyctl scale count 0 --app <APP>`.
2. **Sync Anki on your computer** with AnkiWeb one last time (the official app may do that), so it has
   everything, including reviews you did with Claude.
3. **Update** from the repository: `git pull`, then set the sync password and deploy:
   ```bash
   SYNC_PASSWORD=$(openssl rand -base64 18 | tr -d '/+=')
   echo "user: anki   password: $SYNC_PASSWORD"   # write this down
   flyctl secrets set --app <APP> --stage SYNC_USER="anki:$SYNC_PASSWORD"
   flyctl deploy --remote-only --ha=false
   ```
   On start, the new version deletes the AnkiWeb access key the old one stored. Your connector login in
   Claude keeps working.
4. **Connect your devices** as in steps 1–2 of the setup above (computer: Upload; phone: Download). The
   connector then downloads from your server on its next sync.
5. Optionally change your AnkiWeb password, so no old access key works anymore.

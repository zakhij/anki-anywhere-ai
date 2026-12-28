# Anki Anywhere AI

Study your Anki cards with Claude, or any other app that supports MCP, **with your computer off**. Works in voice
chat on the phone too: the app reads you the front, waits for your answer, tells you the back and rates the card.
It can also search your cards, create and edit notes, manage tags and decks and change your study settings:
26 tools in all.

```
Claude, ChatGPT, Cursor, ... ──HTTPS──> your server at Fly.io (login, tools, your collection) ──nightly──> private GitHub repository
```

- **Runs on** one small server at Fly.io that sleeps when idle, for about $1–2 a month.
- **Your cards** are on that server. If you also want to review in the Anki apps, it can run Anki's own sync server
  for them. It never talks to AnkiWeb, whose terms allow only the official apps.
- **Backups** go to a private GitHub repository of yours every night, without a stored key.

Start here: **[setup and operation](cloud/README.md)**. All tools and settings: [docs/tools.md](docs/tools.md).

## Tools

| Group | Tools |
|---|---|
| Reviewing | `list_decks`, `start_review`, `get_current_card`, `rate_card`, `bury_card`, `suspend_card`, `undo_last_rating`, `end_review` |
| Finding | `search_cards`, `get_note`, `card_info`, `get_study_stats`, `get_note_types` |
| Changing | `add_note`, `add_notes`, `edit_card`, `create_deck`, `move_cards`, `add_tags`, `remove_tags`, `unsuspend_card`, `delete_notes`, `sync` |
| Settings | `get_study_settings`, `set_preferences`, `set_deck_options` |

Tools that change the collection are marked as writing, and the app is told to ask before using them (except rating,
burying and suspending during a review). `delete_notes` is refused without an explicit confirmation; so are settings
that affect existing cards (switching FSRS, FSRS parameters, reordering new cards, rescheduling).

## Security

- Login with **OAuth 2.1** (dynamic client registration, PKCE). Any MCP app can ask to connect; the login page shows
  which app asks and where the access goes.
- Nobody gets in without the **passphrase**; 5 wrong attempts lock the login for 15 minutes.
- Access tokens last 1 hour; refresh tokens rotate on every use; tokens are stored only as hashes.
- The backup job can only export, and only from the one private repository you name.
- With the sync server: it is only reachable through the same HTTPS address, wrong sync passwords count towards the
  same lockout, and the connector never uploads a whole collection to it.

## Repository

| Where | What |
|---|---|
| `cloud/server.py` | MCP and the login |
| `cloud/anki_bridge.py`, `cloud/study_settings.py` | the tools and the settings table |
| `cloud/cloud_app.py` | the program that runs on the server: reviews, syncing |
| `cloud/transfer.py`, `cloud/github_identity.py`, `cloud/backup.py` | import, export and the nightly backup |
| `cloud/Dockerfile`, `cloud/setup-fly.sh`, `.github/workflows/` | setup, tests and deploys |
| `src/`, `deploy/`, [`docs/legacy-self-hosted.md`](docs/legacy-self-hosted.md) | the first version of the original project (retired) |

Tests: `uv run --python 3.13 --with-requirements cloud/requirements.txt python -m unittest discover -s cloud`

## Development: never open the live collection directly

This is about Anki on your computer, not the server, which has its own collection. While Anki is running, **never open
`Anki2/<profile>/collection.anki2` with anything but Anki itself**: not with the `sqlite3` CLI (not even `.backup`,
`PRAGMA quick_check` or `-readonly`), not with a second `anki.collection.Collection`, not with any other SQLite tool.

Why: Anki opens the collection with `locking_mode=exclusive` and a WAL journal. It keeps the WAL
index in its own memory instead of the shared `-shm` file, so another process that opens the file
cannot see Anki's state, and the two corrupt each other. On 2 Dec 2026 a single
`sqlite3 collection.anki2 ".backup …"` run while Anki was open (to get test data for the cloud
version) left the collection with zeroed pages and "database disk image is malformed". Anki kept
working from memory for hours and only failed when the profile was reopened; the backups it made
in the meantime were broken too.

To get a copy of the collection for testing:

- take the newest backup from `Anki2/<profile>/backups/*.colpkg` and restore it into a scratch
  folder with `anki._backend.RustBackend().import_collection_package(...)`, or
- quit Anki completely first, then copy `collection.anki2` together with its `-wal` file.

## License and origin

Based on [noamschank/anki-mcp](https://github.com/noamschank/anki-mcp), Copyright (C) 2026 Noam Schank. Changed since
December 2026 by [zakhij](https://github.com/zakhij): cloud only, open to any MCP app, import and export, nightly
backups, deploys from GitHub. The original also has an Anki add-on that runs on your own computer; this version does not.

This program is free software: you can redistribute it and/or modify it under the terms of the
[GNU Affero General Public License](LICENSE) as published by the Free Software Foundation, either version 3 of the
License, or (at your option) any later version. It builds on [Anki](https://github.com/ankitects/anki), which is
licensed under the AGPL-3.0 or later. This project is not affiliated with or endorsed by Ankitects or Anthropic.

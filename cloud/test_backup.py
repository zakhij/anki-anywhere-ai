"""Backup from a real local server, with a stand-in for the gh command.
Run: uv run --python 3.13 --with anki==26.9.5 python -m unittest discover -s cloud -p test_backup.py"""

import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "anki-addon", "claude_connector"))
sys.path.insert(0, HERE)
import backup  # noqa: E402
import cloud_app  # noqa: E402
import transfer  # noqa: E402
from test_cloud import free_port  # noqa: E402


class RotationTest(unittest.TestCase):
    def test_two_years_of_daily_backups_stay_few(self):
        dates, start = [], dt.date(2026, 1, 1)
        for i in range(730):
            dates.append(start + dt.timedelta(days=i))
            dates = sorted(backup.to_keep(dates))
            self.assertLessEqual(len(dates), 7 + 4 + 12)
        self.assertEqual(dates[-7:], [start + dt.timedelta(days=i) for i in range(723, 730)])
        self.assertEqual(len({(d.year, d.month) for d in dates}), 12)


class FakeGitHub:
    def __init__(self):
        self.releases, self.files, self.private = {}, {}, True

    def __call__(self, *args):
        if args[:2] == ("repo", "view"):
            return json.dumps({"isPrivate": self.private})
        if args[:2] == ("release", "list"):
            return json.dumps([{"tagName": t, "name": n} for t, n in self.releases.items()])
        if args[:2] == ("release", "create"):
            self.releases[args[2]] = args[args.index("--title") + 1]
            with open(args[3], "rb") as f:
                self.files[args[2]] = f.read()
        if args[:2] == ("release", "delete"):
            del self.releases[args[2]]
        return ""


class BackupTest(unittest.TestCase):
    """Against a server without a sync server; test_transfer.py covers the export of one with it."""

    TOKEN = "backup-token-0123456789"

    def setUp(self):
        import server
        self.dir = tempfile.mkdtemp()
        self.b = cloud_app.CloudBridge(self.dir)
        self.connector = server.ConnectorServer(self.b, os.path.join(self.dir, "state.json"), free_port())
        self.connector.prefix_routes[transfer.PREFIX] = transfer.make_transfer(self.b, self.connector, self.dir, self.TOKEN)
        self.connector.start()
        self.github = FakeGitHub()
        env = {"SERVER_URL": "http://127.0.0.1:%d/" % self.connector.port, "BACKUP_TOKEN": self.TOKEN,
               "GH_REPO": "me/private"}
        for p in (mock.patch.object(backup, "gh", self.github), mock.patch.dict(os.environ, env)):
            p.start()
            self.addCleanup(p.stop)
        self.today = backup.PREFIX + dt.datetime.now(dt.timezone.utc).date().isoformat()

    def tearDown(self):
        self.connector.stop()
        self.b.shutdown()
        shutil.rmtree(self.dir, ignore_errors=True)

    def fill_server(self):
        name = self.b.col.media.write_data("picture.png", b"not really a picture")
        for i in range(3):
            self.b.tool_add_note("Default", "Basic", {"Front": "Q%d <img src='%s'>" % (i, name), "Back": "A"})

    def test_backup_can_be_restored_and_leaves_the_server_alone(self):
        self.fill_server()
        self.github.releases = {"v1.0": "something else", "anki-2020-01-01": "2020-01-01 (3 cards)"}
        backup.main()
        backup.main()  # twice on one day: replaced, not stacked
        self.assertIn("(3 cards)", self.github.releases[self.today])
        self.assertIn("v1.0", self.github.releases)
        path = os.path.join(self.dir, "restored.colpkg")
        with open(path, "wb") as f:
            f.write(self.github.files[self.today])
        self.assertEqual(backup.check(path), (3, 1))
        self.assertEqual(self.b.col.card_count(), 3)

    def test_wrong_token_and_plain_http_are_refused(self):
        self.fill_server()
        with mock.patch.dict(os.environ, {"BACKUP_TOKEN": "x" * 30}), self.assertRaises(RuntimeError):
            backup.main()
        with self.assertRaises(SystemExit):
            backup.download("http://anki.example/", self.TOKEN, os.path.join(self.dir, "x"))
        self.assertEqual(self.github.releases, {})

    def test_identity_is_asked_for_this_server(self):
        asked = []

        def urlopen(req, timeout):
            asked.append((req.full_url, req.get_header("Authorization")))
            return io.BytesIO(b'{"value": "a.b.c"}')

        env = {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://github.example/token?x=1", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "t"}
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", urlopen):
            self.assertEqual(backup.identity("https://my-anki.fly.dev/"), "a.b.c")
        self.assertEqual(asked, [("https://github.example/token?x=1&audience=https%3A%2F%2Fmy-anki.fly.dev", "Bearer t")])
        with self.assertRaises(SystemExit):  # outside GitHub
            backup.identity("https://my-anki.fly.dev/")

    def test_shrunken_collection_deletes_nothing(self):
        self.fill_server()
        self.github.releases = {"anki-2020-01-%02d" % d: "x (5000 cards)" for d in range(1, 31)}
        with self.assertRaises(SystemExit):
            backup.main()
        self.assertEqual(len(self.github.releases), 31)

    def test_empty_server_and_public_repository_are_refused(self):
        with self.assertRaises(RuntimeError):
            backup.main()
        self.github.private = False
        with self.assertRaises(SystemExit):
            backup.main()
        self.assertEqual(self.github.releases, {})


if __name__ == "__main__":
    unittest.main()

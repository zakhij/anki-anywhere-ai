"""Import and export over HTTP, on collections in a temp folder (never a real one).
Run: uv run --python 3.13 --with anki==26.9.5 python -m unittest discover -s cloud -p test_transfer.py"""

import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cloud_app  # noqa: E402
import server  # noqa: E402
import transfer  # noqa: E402
from anki.collection import Collection, DeckIdLimit, ExportAnkiPackageOptions  # noqa: E402
from backup import check  # noqa: E402
from test_cloud import free_port  # noqa: E402

TOKEN = "backup-token-0123456789"


class Base(unittest.TestCase):
    USER = None

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.data = os.path.join(self.dir, "data")
        os.mkdir(self.data)
        self.sync = None
        if self.USER:
            self.sync = cloud_app.SyncServer(self.data, self.USER, free_port())
            self.sync.wait_ready()
        self.start(self.sync.endpoint if self.sync else None)
        # The user's computer: two decks, reviews, an image, an own deck preset, and FSRS switched on
        self.mac = Collection(os.path.join(self.dir, "mac.anki2"))
        self.mac.media.write_data("chat.png", b"not really a picture")
        for deck in ("Français", "SWE"):
            did = self.mac.decks.id(deck)
            preset = self.mac.decks.add_config("Preset " + deck)
            preset["new"]["perDay"] = 7
            self.mac.decks.update_config(preset)
            d = self.mac.decks.get(did)
            d["conf"] = preset["id"]
            self.mac.decks.save(d)
            for i in range(3):
                n = self.mac.new_note(self.mac.models.by_name("Basic"))
                n["Front"], n["Back"] = "%s %d" % (deck, i), "<img src='chat.png'>" if deck == "Français" else "x"
                self.mac.add_note(n, did)
            self.mac.decks.select(did)
            head = self.mac.sched.get_queued_cards().cards[0]
            card = self.mac.get_card(head.card.id)
            card.start_timer()
            self.mac.sched.answer_card(self.mac.sched.build_answer(card=card, states=head.states, rating=3))  # Easy
        self.mac.set_config("fsrs", True)
        self.mac.set_config("rollover", 5)

    def start(self, endpoint):
        self.b = cloud_app.CloudBridge(self.data, endpoint, self.USER)
        self.connector = server.ConnectorServer(self.b, os.path.join(self.data, "state.json"), free_port())
        self.connector.prefix_routes[transfer.PREFIX] = transfer.make_transfer(self.b, self.connector, self.data, TOKEN)
        self.connector.start()

    def tearDown(self):
        if self.mac:
            self.mac.close()
        self.connector.stop()
        self.b.shutdown()
        if self.sync:
            self.sync.stop()

    def request(self, method, path, body=None, key="passphrase"):
        key = self.connector.state.data["passphrase"] if key == "passphrase" else key
        c = http.client.HTTPConnection("127.0.0.1", self.connector.port, timeout=30)
        c.request(method, path, body, {"Authorization": "Bearer " + key} if key else {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if "json" in (r.getheader("Content-Type") or "") else data

    def colpkg(self):
        path = os.path.join(self.dir, "mac.colpkg")
        self.mac.export_collection_package(path, include_media=True, legacy=False)
        self.mac.reopen()
        with open(path, "rb") as f:
            return f.read()

    def apkg(self, deck):
        path = os.path.join(self.dir, "deck.apkg")
        self.mac.export_anki_package(
            out_path=path, limit=DeckIdLimit(self.mac.decks.id(deck)), options=ExportAnkiPackageOptions(
                with_scheduling=True, with_deck_configs=True, with_media=True, legacy=False))
        with open(path, "rb") as f:
            return f.read()

    def cards(self, col, deck):
        """Everything the scheduler goes by."""
        return col.db.all("select id, nid, due, ivl, factor, reps, lapses, type, queue, data from cards "
                          "where did = ? order by id", col.decks.id(deck))

    def reviews(self, col):
        return col.db.all("select id, cid, ease, ivl, time from revlog order by id")

    def left_behind(self):
        return [n for n in os.listdir(self.data) if n.startswith(transfer.TMP)]


class BackupWarningTest(Base):
    def warning(self):
        return self.b.tool_start_review("Default").get("backup_warning")

    def test_warns_only_when_the_backup_job_is_overdue(self):
        long_ago = time.time() - 3.5 * 86400
        self.b.settings.data["last_backup"] = long_ago
        self.assertIsNone(self.warning())  # no backups set up
        del self.b.settings.data["last_backup"]
        self.b.watch_backups()
        self.assertIsNone(self.warning())  # just set up
        self.b.settings.data["last_backup"] = long_ago
        self.b.watch_backups()  # a restart does not hide an old backup
        self.assertIn("3 days ago", self.warning())
        self.assertEqual(self.request("GET", "/transfer/export", key="wrong")[0], 401)
        self.assertEqual(self.request("GET", "/transfer/export")[0], 200)  # a download by hand is no backup job
        self.assertEqual(self.request("GET", "/transfer/status", key=TOKEN)[0], 200)
        self.assertIn("3 days ago", self.warning())
        self.assertEqual(self.request("GET", "/transfer/export", key=TOKEN)[0], 200)
        for _ in range(50):  # the server notes it just after the client has the whole file
            if not self.warning():
                break
            time.sleep(0.1)
        self.assertIsNone(self.warning())
        saved = cloud_app.Settings(self.b.settings.path).data["last_backup"]  # survives a restart
        self.assertGreater(saved, long_ago + 86400)


class ClaudeOnlyTest(Base):
    def test_whole_collection_moves_in_and_out_unchanged(self):
        status, r = self.request("POST", "/transfer/import.colpkg", self.colpkg())
        self.assertEqual((status, r), (200, {"cards": 6}))
        for deck in ("Français", "SWE"):
            self.assertEqual(self.cards(self.b.col, deck), self.cards(self.mac, deck))
        self.assertEqual(self.reviews(self.b.col), self.reviews(self.mac))
        s = self.b.tool_get_study_settings("SWE")
        self.assertEqual((s["preferences"]["fsrs"], s["preferences"]["next_day_starts_at_hour"], s["preset"],
                          s["deck_options"]["new_cards_per_day"]), (True, 5, "Preset SWE", 7))
        self.assertTrue(os.path.exists(os.path.join(self.data, "collection.media", "chat.png")))
        # a review with Claude, then everything goes back to Anki
        card = self.b.tool_start_review("SWE")["card"]
        self.b.tool_rate_card(3, card_id=card["card_id"])
        status, data = self.request("GET", "/transfer/export", key=TOKEN)
        path = os.path.join(self.dir, "out.colpkg")
        with open(path, "wb") as f:
            f.write(data)
        self.assertEqual((status, check(path)), (200, (6, 1)))
        self.assertEqual(self.b.tool_card_info(card["card_id"])["reviews"], 1)  # still open and working
        self.assertEqual(self.left_behind(), [])

    def test_single_deck_with_progress_and_settings(self):
        self.assertEqual(self.request("POST", "/transfer/import.apkg", self.apkg("Français"))[1]["cards_added"], 3)
        self.assertEqual(self.request("POST", "/transfer/import.apkg", self.apkg("SWE"))[1],
                         {"cards_added": 3, "cards": 6})
        self.assertEqual(self.b.tool_get_study_settings("SWE")["preset"], "Preset SWE")
        self.assertEqual(len(self.reviews(self.b.col)), 2)
        done = self.b.tool_search_cards("deck:SWE is:review")["cards"][0]["card_id"]
        self.b.col.db.execute("update cards set ivl = 99 where id = ?", done)
        self.assertEqual(self.request("POST", "/transfer/import.apkg", self.apkg("SWE"))[1]["cards_added"], 0)
        self.assertEqual(self.b.col.get_card(done).ivl, 99)  # a second import does not undo later progress

    def test_filled_server_is_replaced_only_on_request(self):
        self.b.tool_add_note("Default", "Basic", {"Front": "only here", "Back": "x"})
        file = self.colpkg()
        status, r = self.request("POST", "/transfer/import.colpkg", file)
        self.assertEqual((status, self.b.col.card_count()), (409, 1), r)
        self.assertEqual(self.request("POST", "/transfer/import.colpkg?replace=1", file)[0], 200)
        self.assertEqual(self.b.col.card_count(), 6)
        self.assertEqual(check(os.path.join(self.data, "before-import.colpkg"))[0], 1)
        self.connector.stop()
        self.b.shutdown()
        self.start(None)  # and it is still there after a restart
        self.assertEqual(self.b.col.card_count(), 6)

    def test_broken_files_change_nothing(self):
        self.request("POST", "/transfer/import.colpkg", self.colpkg())
        for path in ("import.colpkg?replace=1", "import.apkg"):
            for body in (b"no zip file", self.colpkg()[:-400], b""):
                status, r = self.request("POST", "/transfer/" + path, body)
                self.assertEqual(status, 409, (path, r))
        self.assertEqual((self.b.col.card_count(), self.left_behind()), (6, []))
        self.assertEqual(self.b.col.db.scalar("pragma integrity_check"), "ok")

    def test_keys(self):
        self.b.tool_add_note("Default", "Basic", {"Front": "a", "Back": "x"})
        self.assertEqual(self.request("GET", "/transfer/status", key=TOKEN), (200, {"cards": 1, "decks": 1, "sync": False}))
        self.assertEqual(self.request("POST", "/transfer/import.apkg", b"x", key=TOKEN)[0], 403)
        self.assertEqual(self.request("GET", "/transfer/export", key=None)[0], 401)
        self.assertEqual(self.connector.failures, [])  # only wrong keys count
        self.assertEqual(self.request("GET", "/transfer", key=None)[0], 200)
        self.assertEqual(self.request("GET", "/transfer/other", key=None)[0], 404)
        for _ in range(5):
            self.assertEqual(self.request("GET", "/transfer/export", key="wrong")[0], 401)
        self.assertEqual(self.request("GET", "/transfer/export")[0], 429)  # now even the right one

    def test_short_backup_token_is_ignored(self):
        self.connector.prefix_routes[transfer.PREFIX] = transfer.make_transfer(self.b, self.connector, self.data, "short")
        self.assertEqual(self.request("GET", "/transfer/export", key="short")[0], 401)

    def test_leftovers_of_a_killed_transfer_are_removed(self):
        os.mkdir(os.path.join(self.data, transfer.TMP + "x"))
        transfer.make_transfer(self.b, self.connector, self.data)
        self.assertEqual(self.left_behind(), [])


class WithSyncServerTest(Base):
    USER = "me:correct-horse"

    def mac_sync(self, upload=False):
        auth = self.mac.sync_login("me", "correct-horse", self.sync.endpoint)
        out = self.mac.sync_collection(auth, sync_media=False)
        if out.required not in (out.NO_CHANGES, out.NORMAL_SYNC):
            self.assertTrue(upload, "an unexpected full sync")
            self.mac.close_for_full_sync()
            self.mac.full_upload_or_download(auth=auth, server_usn=None, upload=True)
            self.mac.reopen(after_full_sync=True)
        self.mac.sync_media(auth)
        while self.mac.media_sync_status().active:
            time.sleep(0.1)

    def test_export_has_the_media_that_only_the_sync_server_holds(self):
        self.mac_sync(upload=True)
        self.assertEqual(self.request("GET", "/transfer/status")[1]["sync"], True)
        status, data = self.request("GET", "/transfer/export", key=TOKEN)
        path = os.path.join(self.dir, "out.colpkg")
        with open(path, "wb") as f:
            f.write(data)
        self.assertEqual((status, check(path)), (200, (6, 1)))

    def test_imported_deck_reaches_the_devices(self):
        self.mac_sync(upload=True)
        self.b.tool_sync()
        other = Collection(os.path.join(self.dir, "other.anki2"))
        other.media.write_data("new.png", b"new")
        n = other.new_note(other.models.by_name("Basic"))
        n["Front"], n["Back"] = "neuf", "<img src='new.png'>"
        other.add_note(n, other.decks.id("Nouveau"))
        mac, self.mac = self.mac, other
        file = self.apkg("Nouveau")
        self.mac = mac
        other.close()
        self.assertEqual(self.request("POST", "/transfer/import.apkg", file)[1]["cards_added"], 1)
        self.mac_sync()
        self.assertEqual(len(self.mac.find_cards("deck:Nouveau")), 1)
        self.assertTrue(self.mac.media.have("new.png"))

    def test_whole_collection_is_refused(self):
        self.mac_sync(upload=True)
        status, r = self.request("POST", "/transfer/import.colpkg?replace=1", self.colpkg())
        self.assertEqual(status, 409, r)

    def test_the_sync_server_can_be_dropped_later(self):
        self.mac_sync(upload=True)
        card = self.b.tool_start_review("SWE")["card"]
        self.b.tool_rate_card(4, card_id=card["card_id"])
        self.request("GET", "/transfer/export")  # fetches the media
        self.connector.stop()
        self.b.shutdown()
        self.sync.stop()
        self.sync = self.USER = None
        self.start(None)
        self.assertEqual((self.b.col.card_count(), self.b.tool_card_info(card["card_id"])["reviews"]), (6, 1))
        self.assertTrue(self.b.col.media.have("chat.png"))
        self.assertFalse(self.request("GET", "/transfer/status")[1]["sync"])


if __name__ == "__main__":
    unittest.main()

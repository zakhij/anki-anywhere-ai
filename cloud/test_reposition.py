"""Order of the new cards (list_new_cards, reposition_new_cards) on a fresh collection in a temp folder (never a real one).
Run: uv run --python 3.13 --with-requirements cloud/requirements.txt python -m unittest discover -s cloud"""

import os
import random
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cloud_app  # noqa: E402

REVERSED = "Basic (and reversed card)"


class RepositionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.b = cloud_app.CloudBridge(self.dir)
        self.col = self.b.col
        for deck in ("A", "B"):
            self.b.tool_create_deck(deck)
        self.a = self.add("A", 6)
        self.other = self.add("B", 3)
        self.b.tool_set_deck_options("A", {"new_cards_per_day": 100}, only_this_deck=True)

    def tearDown(self):
        self.b.stopping = True
        self.b.shutdown()
        shutil.rmtree(self.dir, ignore_errors=True)

    def add(self, deck, n, note_type="Basic"):
        """Returns the first card of each note."""
        res = self.b.tool_add_notes([{"fields": {"Front": "%s %s %d" % (deck, note_type, i), "Back": "x"}} for i in range(n)],
                                    deck=deck, note_type=note_type)
        return [r["card_ids"][0] for r in res["results"]]

    def limit(self, n):
        self.b.tool_set_deck_options("A", {"new_cards_per_day": n})

    def line(self, deck="A"):
        """The order Anki itself uses, not the one the tool reports; both must agree."""
        self.col.decks.select(self.col.decks.id(deck))
        notes = [self.col.get_card(q.card.id).nid for q in self.col.sched.get_queued_cards(fetch_limit=9999).cards]
        anki = [self.col.get_note(n).card_ids()[0] for n in dict.fromkeys(notes)]
        told = [self.col.get_card(c["card_id"]).note().card_ids()[0] for c in self.b.tool_list_new_cards(deck, 50)["next"]]
        self.assertEqual(anki, told)
        return anki

    def due(self, cid):
        return self.col.get_card(cid).due

    def test_list(self):
        self.limit(2)
        r = self.b.tool_list_new_cards("A", 3)
        self.assertEqual((r["deck"], r["new_cards_waiting"]), ("A", 6))
        self.assertEqual([c["card_id"] for c in r["next"]], self.a[:3])
        self.assertEqual([c["place"] for c in r["next"]], [1, 2, 3])
        self.assertEqual([c["comes_up_today"] for c in r["next"]], [True, True, False])
        self.assertNotIn("back", r["next"][0])
        self.assertIn("error", self.b.tool_list_new_cards("nope"))

    def test_front_and_undo(self):
        a = self.a
        r = self.b.tool_reposition_new_cards([a[4]])
        self.assertEqual((r["moved"][0]["place"], r["moved"][0]["comes_up_today"]), (1, True))
        self.assertEqual(self.line(), [a[4], a[0], a[1], a[2], a[3], a[5]])
        self.assertEqual(self.line("B"), self.other)
        self.b.tool_reposition_new_cards([a[5]])
        self.assertTrue(self.b.tool_undo_last_rating()["undone"])
        self.assertEqual(self.line(), [a[4], a[0], a[1], a[2], a[3], a[5]])

    def test_every_place(self):
        for place in range(1, 9):
            for i in range(6):
                with self.subTest(place=place, card=i):
                    before = self.line()
                    r = self.b.tool_reposition_new_cards(before[i], place)
                    rest = before[:i] + before[i + 1:]
                    self.assertEqual(self.line(), rest[:place - 1] + [before[i]] + rest[place - 1:])
                    self.assertEqual(r["moved"][0]["place"], min(place, 6))
                    self.assertEqual(self.line("B"), self.other)

    def test_several_cards_keep_the_given_order(self):
        a = self.a
        self.b.tool_reposition_new_cards([a[5], a[1], a[3], a[5]], place=2)
        self.assertEqual(self.line(), [a[0], a[5], a[1], a[3], a[2], a[4]])
        self.b.tool_reposition_new_cards(list(reversed(a)))  # all of them
        self.assertEqual(self.line(), list(reversed(a)))

    def test_cards_with_the_same_position(self):
        self.col.sched.reposition_new_cards(self.a, starting_from=5, step_size=0, randomize=False, shift_existing=False)
        before = self.line()
        self.b.tool_reposition_new_cards([before[4]], place=3)
        self.assertEqual(self.line(), before[:2] + [before[4], before[2], before[3], before[5]])

    def test_random_moves(self):
        rnd, want = random.Random(1), self.line()
        for _ in range(60):
            some, place = rnd.sample(want, rnd.randint(1, 4)), rnd.randint(1, 8)
            rest = [c for c in want if c not in some]
            want = rest[:place - 1] + some + rest[place - 1:]
            self.b.tool_reposition_new_cards(some, place)
            self.assertEqual(self.line(), want)
        self.assertEqual(self.line("B"), self.other)

    def test_leaves_other_cards_alone_when_there_is_room_in_front(self):
        self.col.sched.reposition_new_cards(self.a, starting_from=60, step_size=1, randomize=False, shift_existing=False)
        others = [c for c in self.a + self.other if c != self.a[5]]
        before = [self.due(c) for c in others]
        self.b.tool_reposition_new_cards([self.a[5]])
        self.assertEqual([self.due(c) for c in others], before)
        self.assertEqual(self.line()[0], self.a[5])

    def test_cards_of_a_note_move_together(self):
        pair = self.add("A", 2, REVERSED)
        second = self.col.get_card(pair[1]).note().card_ids()[1]
        self.b.tool_reposition_new_cards([second], place=2)
        self.assertEqual(self.line(), [self.a[0], pair[1]] + self.a[1:] + [pair[0]])
        self.assertEqual(self.due(second), self.due(pair[1]))

    def test_suspended_and_buried_cards(self):
        a = self.a
        self.col.sched.suspend_cards([a[1], a[4]])
        r = self.b.tool_reposition_new_cards([a[5]], place=2)  # the suspended one does not count
        self.assertEqual(self.line(), [a[0], a[5], a[2], a[3]])
        self.assertEqual(r["new_cards_waiting"], 4)
        r = self.b.tool_reposition_new_cards([a[4]])
        self.assertEqual((r["moved"][0]["status"], r["moved"][0]["place"], r["moved"][0]["comes_up_today"]),
                         ("suspended", None, False))
        self.b.tool_unsuspend_card([a[4]])
        self.assertEqual(self.line()[0], a[4])
        self.col.sched.bury_cards([a[3]])
        r = self.b.tool_reposition_new_cards([a[3]])
        self.assertEqual((r["moved"][0]["status"], r["moved"][0]["place"], r["moved"][0]["comes_up_today"]),
                         ("buried", 1, False))

    def test_card_being_asked_stays_first_and_can_be_rated(self):
        """With one new card a day, a card put in front of it would push it out of today's queue."""
        self.limit(1)
        asked = self.b.tool_start_review("A")["card"]["card_id"]
        r = self.b.tool_reposition_new_cards([self.a[4]])
        self.assertIn("note", r)
        self.assertEqual((r["moved"][0]["place"], r["moved"][0]["comes_up_today"]), (2, False))
        self.assertEqual(self.b.tool_get_current_card()["card"]["card_id"], asked)
        self.assertEqual(self.b.tool_rate_card(4, card_id=asked)["rated"]["card_id"], asked)
        r = self.b.tool_list_new_cards("A")
        self.assertEqual((r["next"][0]["card_id"], r["next"][0]["comes_up_today"]), (self.a[4], False))
        self.limit(2)
        self.assertEqual(self.b.tool_start_review("A")["card"]["card_id"], self.a[4])

    def test_card_that_fell_out_of_todays_queue_does_not_stay_first(self):
        self.b.tool_start_review("A")
        self.b.tool_reposition_new_cards([self.a[0]], place=9)
        self.limit(1)
        self.assertEqual(self.b.tool_get_current_card()["card"]["card_id"], self.a[1])
        self.b.tool_reposition_new_cards([self.a[3]])  # a[1] is asked now, a[0] only was
        self.assertEqual(self.b.tool_list_new_cards("A")["next"][0]["card_id"], self.a[1])
        self.b.tool_end_review()
        self.assertNotIn("note", self.b.tool_reposition_new_cards([self.a[2]]))
        self.assertEqual(self.b.tool_list_new_cards("A")["next"][0]["card_id"], self.a[2])

    def test_does_not_disturb_the_review_of_another_deck(self):
        asked = self.b.tool_start_review("B")["card"]["card_id"]
        selected = self.col.decks.get_current_id()
        r = self.b.tool_reposition_new_cards([self.a[4]])
        self.assertTrue(r["moved"][0]["comes_up_today"])
        self.assertEqual(self.col.decks.get_current_id(), selected)
        self.assertEqual(self.b.tool_get_current_card()["card"]["card_id"], asked)
        self.b.tool_undo_last_rating()  # looking at the other deck's queue must not end the undo history
        self.assertEqual(self.line(), self.a)

    def test_looking_keeps_the_last_rating_undoable(self):
        asked = self.b.tool_start_review("B")["card"]["card_id"]
        self.b.tool_rate_card(4, card_id=asked)
        self.b.tool_list_new_cards("A")
        self.b.tool_add_note("A", "Basic", {"Front": "x", "Back": "x"})
        self.b.tool_undo_last_rating()  # the note
        self.assertEqual(self.b.tool_list_new_cards("A")["new_cards_waiting"], 6)
        self.b.tool_undo_last_rating()  # the rating
        self.assertEqual(self.b.tool_card_info(asked)["reviews"], 0)

    def test_refused(self):
        done = self.b.tool_start_review("A")["card"]["card_id"]
        self.b.tool_rate_card(4, card_id=done)
        before = self.line()
        for ids in ([], [1], [self.a[3], done], [self.a[3], self.other[0]]):
            with self.subTest(ids=ids):
                self.assertIn("error", self.b.tool_reposition_new_cards(ids))
        for place in (0, -1, "x"):
            with self.assertRaises(ValueError):  # server.py turns it into an error
                self.b.tool_reposition_new_cards([self.a[3]], place)
        self.assertEqual(self.b.tool_list_new_cards("A")["next"][0]["card_id"], before[0])
        self.b.tool_set_deck_options("A", {"new_card_gather_order": "random_cards", "new_card_sort_order": "order_gathered"})
        self.assertIn("random_cards", self.b.tool_reposition_new_cards([self.a[3]])["error"])
        self.assertIn("random_cards", self.b.tool_list_new_cards("A")["error"])
        self.assertNotIn("place", self.b.tool_add_note("A", "Basic", {"Front": "no order", "Back": "x"}))

    def test_add_note_tells_the_place(self):
        """Older cards can have higher numbers than Anki gives to the next new one, e.g. after an import."""
        r = self.b.tool_add_note("A", "Basic", {"Front": "last", "Back": "x"})
        self.assertEqual(r["place"], "7 of 7 new cards")
        self.col.sched.reposition_new_cards(self.a, starting_from=500, step_size=1, randomize=False, shift_existing=False)
        r = self.b.tool_add_note("A", "Basic", {"Front": "early", "Back": "x"})
        self.assertEqual(r["place"], "2 of 8 new cards")
        self.assertEqual(self.line()[1], r["card_ids"][0])


if __name__ == "__main__":
    unittest.main()

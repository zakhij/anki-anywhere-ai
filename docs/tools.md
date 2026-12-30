# Tools and settings

What Claude, or another MCP app, can do with your cards.

| Tool | Writes? | Purpose |
|---|---|---|
| `list_decks` | – | Decks with cards due today |
| `start_review(deck)` | – | Open the review of a deck; returns the first card |
| `get_current_card` | – | Front and back separately, plus the intervals of the four buttons |
| `rate_card(ease, card_id)` | yes | 1 Again, 2 Hard, 3 Good, 4 Easy; returns the next card |
| `bury_card(card_id, whole_note)` | yes | Hide the card until tomorrow; returns the next card |
| `suspend_card(card_id, whole_note)` | yes | Suspend the card until it is unsuspended; returns the next card |
| `undo_last_rating` | yes | Undo the last change (rating, bury, suspend, edit, add, move, reposition, tags, delete) |
| `end_review` | – | Back to the deck list |
| `search_cards(query, deck, limit)` | – | Search the whole collection (plain words or Anki search syntax) |
| `get_note(note_id or card_id)` | – | All fields, tags, note type and cards of a note |
| `card_info(card_id)` | – | Due date, interval, ease, reviews, lapses of a card |
| `get_study_stats(deck, days, break_minutes)` | – | Reviews, cards, study time without breaks and ratings, in total, per deck and per day; for a single day also the study sessions. More than `break_minutes` (default 5) between two reviews count as a break |
| `list_new_cards(deck, limit)` | – | The new cards that are next in line, and whether they come up today |
| `get_note_types` | – | Note types and their field names |
| `add_note(deck, note_type, fields, tags)` | yes | Create a note; a duplicate is reported instead of added. Returns the place in line |
| `add_notes(notes, deck, note_type)` | yes | Create up to 100 notes; result per note (added / duplicate / error) |
| `edit_card(card_id, new_text, field)` | yes | Replace the text of one field, e.g. rename the front |
| `create_deck(name)` | yes | Create a deck or subdeck (`Parent::Child`) |
| `move_cards(card_ids, deck)` | yes | Move cards to another deck |
| `reposition_new_cards(card_ids, place)` | yes | Move new cards in line: `place` 1 = next, a high number = the end. The daily limit still applies |
| `add_tags(note_ids, tags)` / `remove_tags(...)` | yes | Add or remove tags |
| `unsuspend_card(card_ids)` | yes | Unsuspend cards |
| `delete_notes(note_ids, confirm)` | yes | Delete notes and their cards; refused without `confirm: true` |
| `sync` | yes | Sync with your own sync server, if there is one |
| `get_study_settings(deck)` | – | Global preferences and all options of a deck (and which decks share its preset) |
| `set_preferences(settings, confirm)` | yes | Change global preferences ([all keys](#settings)) |
| `set_deck_options(deck, settings, only_this_deck, confirm)` | yes | Change a deck's options ([all keys](#settings)) |

## Settings

`set_deck_options` covers Anki's deck options screen, `set_preferences` the study part of Anki's preferences.
Ranges are those of Anki 26.9.5; an older Anki reports options it does not have.

- One invalid value or unknown key refuses the whole call; nothing is rounded or clamped.
- Most deck options belong to a **preset**, which several decks can share. `only_this_deck: true` gives the deck
  its own copy first. "this deck" in the table means the option never affects other decks.
- "whole collection" options affect every deck, also with `only_this_deck`; the result says so.
- Options with an entry under `confirm` affect existing cards and are refused without `confirm: true`. Due dates
  only change with `reschedule_cards_on_change`, which counts for that one call.
- `undo_last_rating` right afterwards takes a change back, except `spacebar_rates_card` and `answer_keys`.
- `custom_scheduling` can only be read: it is code that Anki runs, so change it in Anki itself.

The tables are generated: `python cloud/study_settings.py`.

### `set_deck_options`

| Group | Key | Allowed | Meaning | Applies to | `confirm` |
|---|---|---|---|---|---|
| Daily limits | `new_cards_per_day` | 0-9999 | new cards per day | preset |  |
| Daily limits | `maximum_reviews_per_day` | 0-9999 | maximum reviews per day | preset |  |
| Daily limits | `new_cards_per_day_this_deck` | 0-9999 or null (= off) | new cards per day for this deck only, instead of the preset's limit | this deck |  |
| Daily limits | `maximum_reviews_per_day_this_deck` | 0-9999 or null (= off) | maximum reviews per day for this deck only, instead of the preset's limit | this deck |  |
| Daily limits | `new_cards_today_only` | 0-9999 or null (= off) | new card limit of this deck for today only | this deck |  |
| Daily limits | `maximum_reviews_today_only` | 0-9999 or null (= off) | review limit of this deck for today only | this deck |  |
| Daily limits | `new_cards_ignore_review_limit` | true/false | show new cards even when the review limit is reached | whole collection |  |
| Daily limits | `limits_start_from_top` | true/false | also apply the limits of parent decks when studying a subdeck | whole collection |  |
| New cards | `learning_steps` | numbers with s, m, h or d | learning steps, e.g. ['1m', '10m', '1d'] | preset |  |
| New cards | `graduating_interval_days` | 1-9999 | interval after the last learning step (Good) | preset |  |
| New cards | `easy_interval_days` | 1-9999 | interval when pressing Easy on a new card; not below graduating_interval_days | preset |  |
| New cards | `new_card_insertion_order` | sequential, random | position given to new cards | preset | yes: reorders all existing new cards of the preset |
| Lapses | `relearning_steps` | numbers with s, m, h or d | relearning steps after a lapse, e.g. ['10m'] | preset |  |
| Lapses | `minimum_interval_days` | 1-9999 | shortest interval after a lapse | preset |  |
| Lapses | `leech_threshold` | 1-9999 | lapses before a card is a leech | preset |  |
| Lapses | `leech_action` | suspend, tag_only | what happens to a leech | preset |  |
| Display order | `new_card_gather_order` | deck, deck_then_random_notes, ascending_position, descending_position, random_notes, random_cards | which new cards are picked first | preset |  |
| Display order | `new_card_sort_order` | card_type, order_gathered, card_type_then_random, random_note_then_card_type, random | how the picked new cards are sorted; some choices do not fit a random gather order | preset |  |
| Display order | `new_cards_order` | mixed, after_reviews, before_reviews | new cards relative to reviews | preset |  |
| Display order | `interday_learning_order` | mixed, after_reviews, before_reviews | learning cards with steps of a day or more relative to reviews | preset |  |
| Display order | `review_sort_order` | due_date, due_date_then_deck, deck_then_due_date, ascending_intervals, descending_intervals, ascending_ease, descending_ease, ascending_retrievability, descending_retrievability, relative_overdueness, random, order_added, reverse_order_added | order of reviews (ease means difficulty with FSRS, where low ease is high difficulty; retrievability needs FSRS) | preset |  |
| Burying | `bury_new_siblings` | true/false | bury new siblings until the next day | preset |  |
| Burying | `bury_review_siblings` | true/false | bury review siblings until the next day | preset |  |
| Burying | `bury_interday_learning_siblings` | true/false | bury interday learning siblings | preset |  |
| Timer | `maximum_answer_seconds` | 1-7200 | longest answer time that is recorded per review | preset |  |
| Timer | `show_answer_timer` | true/false | show a timer during review | preset |  |
| Timer | `stop_timer_on_answer` | true/false | stop the timer on screen when the answer is shown | preset |  |
| Auto advance | `seconds_to_show_question` | 0-9999 | auto advance: seconds on the question (0 = off) | preset |  |
| Auto advance | `seconds_to_show_answer` | 0-9999 | auto advance: seconds on the answer (0 = off) | preset |  |
| Auto advance | `wait_for_audio` | true/false | auto advance: wait until audio has finished | preset |  |
| Auto advance | `question_action` | show_answer, show_reminder | auto advance: after the question time | preset |  |
| Auto advance | `answer_action` | bury_card, answer_again, answer_good, answer_hard, show_reminder | auto advance: after the answer time | preset |  |
| Audio | `disable_autoplay` | true/false | do not play audio automatically | preset |  |
| Audio | `skip_question_when_replaying_answer` | true/false | replaying on the answer side plays only the answer's audio | preset |  |
| FSRS | `fsrs` | true/false | use the FSRS scheduler instead of SM-2 | whole collection | yes: switches the scheduler of the whole collection and recalculates the memory state of all cards; all future intervals change (due dates stay, unless reschedule_cards_on_change is set too) |
| FSRS | `desired_retention` | 0.7-0.99 | FSRS target recall probability | preset |  |
| FSRS | `desired_retention_this_deck` | 0.7-0.99 or null (= off) | FSRS target recall probability for this deck only, instead of the preset's | this deck |  |
| FSRS | `fsrs_parameters` | list of numbers | FSRS model parameters, as a list of numbers; [] = Anki's defaults | preset | yes: recalculates the memory state of all cards of the preset; their future intervals change |
| FSRS | `fsrs_optimization_search` | Anki search | search for the cards used when optimizing the parameters; '' = the preset's cards | preset |  |
| FSRS | `fsrs_health_check` | true/false | check the fit when optimizing (slower) | whole collection |  |
| FSRS | `reschedule_cards_on_change` | true/false | for this one call only, always false when read: also reschedule existing cards. Needs FSRS and a change of fsrs, desired_retention, desired_retention_this_deck, fsrs_parameters or easy_days in the same call | whole collection | yes: changes the due dates of many existing cards |
| Easy days | `easy_days` | minimum, reduced, normal | review load per weekday, e.g. {'saturday': 'reduced', 'sunday': 'minimum'}; other days stay as they are | preset |  |
| Advanced | `maximum_interval_days` | 1-36500 | longest interval allowed | preset |  |
| Advanced | `starting_ease` | 1.31-5 | SM-2: ease of a new card | preset |  |
| Advanced | `easy_bonus` | 1-5 | SM-2: extra factor for Easy | preset |  |
| Advanced | `interval_modifier` | 0.5-2 | SM-2: factor for all intervals | preset |  |
| Advanced | `hard_interval` | 0.5-1.3 | SM-2: factor for Hard | preset |  |
| Advanced | `new_interval` | 0-1 | SM-2: factor for the interval after a lapse | preset |  |
| Advanced | `historical_retention` | 0.7-0.97 | FSRS: assumed retention where the review history is missing | preset |  |
| Advanced | `ignore_reviews_before` | date or '' | FSRS: ignore cards reviewed before this date when optimizing (YYYY-MM-DD); '' = off | preset |  |
| Advanced | `custom_scheduling` | read-only | read-only: JavaScript that Anki runs during reviews; change it in Anki | whole collection |  |

### `set_preferences`

| Group | Key | Allowed | Meaning | Applies to | `confirm` |
|---|---|---|---|---|---|
| Scheduler | `next_day_starts_at_hour` | 0-23 | hour when a new study day begins | whole collection |  |
| Scheduler | `learn_ahead_limit_minutes` | 0-999 | show learning cards this many minutes early when nothing else is due | whole collection |  |
| Scheduler | `timebox_minutes` | 0-9999 | break reminder after this many minutes (0 = off) | whole collection |  |
| Review | `show_remaining_due_counts` | true/false | show the due counts during review | whole collection |  |
| Review | `show_intervals_on_buttons` | true/false | show the next interval above the answer buttons | whole collection |  |
| Review | `show_audio_play_buttons` | true/false | show play buttons on cards with audio | whole collection |  |
| Review | `interrupt_audio_when_answering` | true/false | stop audio when answering | whole collection |  |
| Review | `render_latex` | true/false | generate LaTeX images (only safe with decks you trust) | whole collection |  |
| Hidden in Anki | `load_balancer` | true/false | spread reviews evenly over days | whole collection |  |
| Hidden in Anki | `fsrs_short_term_with_steps` | true/false | let FSRS schedule within a day even when learning steps are set | whole collection |  |
| FSRS | `fsrs` | true/false | use the FSRS scheduler instead of SM-2 | whole collection | yes: switches the scheduler of the whole collection and recalculates the memory state of all cards; all future intervals change (due dates stay, unless reschedule_cards_on_change is set too) |
| Review | `spacebar_rates_card` | true/false | the space bar also rates the card (computer only, not the cloud version) | this computer |  |
| Review | `answer_keys` | key per button (again, hard, good, easy) | extra keys for the answer buttons, e.g. {'again': '1', 'good': 'g'}; other buttons stay as they are (computer only, not the cloud version) | this computer |  |

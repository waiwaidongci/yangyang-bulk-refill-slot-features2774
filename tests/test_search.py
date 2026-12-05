import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import search, workflow
from service.errors import ServiceError


def households(*terms):
    """Build a household-to-terms map from named cohorts."""
    values = {}
    for name, members in terms:
        for household in members:
            values.setdefault(household, []).append(name)
    return values


def open_database(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    return db


class WeeklySearchPrefixes(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        search.configure(self.db)

    def load(self, data):
        return search.record(self.db, data)

    def sealed(self, rows, week=1):
        return search.record(self.db, {"week": week, "households": rows, "seal": True})

    def test_week_must_be_sealed_before_suggestions(self):
        self.load({"week": 1, "household": "h1", "term": "amber"})
        with self.assertRaises(ServiceError) as error:
            search.suggest(self.db, {"week": 1, "prefix": "a"})
        self.assertEqual(error.exception.code, "week_not_sealed")
        search.seal(self.db, {"week": 1})
        self.assertEqual(search.suggest(self.db, {"week": 1, "prefix": "a"})["suggestions"], [])

    def test_unknown_week_is_reported_as_missing(self):
        with self.assertRaises(ServiceError) as error:
            search.suggest(self.db, {"week": 7, "prefix": "a"})
        self.assertEqual(error.exception.status, 404)

    def test_replaying_records_into_a_sealed_week_is_idempotent(self):
        data = {"week": 1, "households": households(("amber", [f"h{i}" for i in range(1, 6)]))}
        first = search.record(self.db, data | {"seal": True})
        again = search.record(self.db, data | {"seal": True})
        self.assertEqual((first["inserted"], first["changed"]), (5, True))
        self.assertEqual((again["inserted"], again["changed"]), (0, False))
        self.assertTrue(again["sealed"])

    def test_sealed_week_rejects_new_records(self):
        self.sealed(households(("amber", [f"h{i}" for i in range(1, 6)])))
        with self.assertRaises(ServiceError) as error:
            self.load({"week": 1, "household": "late", "term": "amber"})
        self.assertEqual(error.exception.code, "week_sealed")

    def test_orders_by_households_then_name_and_caps_at_ten(self):
        self.sealed(households(
            ("amber", [f"a{i}" for i in range(7)]),
            ("apex", [f"p{i}" for i in range(6)]),
            ("angle", [f"g{i}" for i in range(5)]),
            ("anchor", [f"n{i}" for i in range(5)]),
            ("unused", [f"z{i}" for i in range(4)]),
        ))
        result = search.suggest(self.db, {"week": 1, "prefix": "a"})
        self.assertEqual(result["suggestions"], [
            {"term": "amber", "count": 7}, {"term": "apex", "count": 6},
            {"term": "anchor", "count": 5}, {"term": "angle", "count": 5},
        ])
        self.assertEqual(result["published"], ["amber", "apex", "anchor", "angle"])

    def test_a_term_needs_five_households_to_become_public(self):
        self.sealed(households(
            ("rare", [f"r{i}" for i in range(4)]),
            ("common", [f"c{i}" for i in range(5)]),
        ))
        self.assertEqual(search.suggest(self.db, {"week": 1, "prefix": "r"})["suggestions"], [])
        result = search.suggest(self.db, {"week": 1, "prefix": "c"})
        self.assertEqual(result["suggestions"], [{"term": "common", "count": 5}])
        self.assertEqual(search.publications(self.db, {"week": 1})["terms"],
                         [{"term": "common", "count": 5}])

    def test_shared_cohort_cannot_be_split_into_four_households(self):
        self.sealed(households(
            ("avocado", [f"h{i}" for i in range(1, 7)]),
            ("berry", ["h1", "h2", "h3", "h4", "h7", "h8"]),
            ("bloom", [f"h{i}" for i in range(1, 7)]),
        ))
        first = search.suggest(self.db, {"week": 1, "prefix": "av"})
        self.assertEqual(first["suggestions"], [{"term": "avocado", "count": 6}])
        later = search.suggest(self.db, {"week": 1, "prefix": "b"})
        # berry has enough households on its own, but adding it splits the
        # avocado cohort and leaves four, so bloom is selected instead.
        self.assertEqual(later["suggestions"], [{"term": "bloom", "count": 6}])
        self.assertEqual(later["published"], ["bloom"])

    def test_maximum_ten_terms_are_returned(self):
        rows = {}
        for number in range(1, 13):
            rows |= households((f"t{number:02d}", [f"h{number:02d}-{i}" for i in range(5)]))
        self.sealed(rows)
        result = search.suggest(self.db, {"week": 1, "prefix": "t"})
        self.assertEqual([item["term"] for item in result["suggestions"]],
                         [f"t{number:02d}" for number in range(1, 11)])
        self.assertEqual(len(result["published"]), 10)

    def test_retry_reads_the_first_answer_without_publishing_again(self):
        self.sealed(households(("amber", [f"h{i}" for i in range(1, 8)])))
        first = search.suggest(self.db, {"week": 1, "prefix": "am"})
        again = search.suggest(self.db, {"week": 1, "prefix": "am"})
        self.assertEqual(first, again)
        publication = search.publications(self.db, {"week": 1})
        self.assertEqual(len(publication["answers"]), 1)
        self.assertEqual(len(publication["terms"]), 1)

    def test_a_narrower_prefix_reuses_public_terms_without_new_publication(self):
        self.sealed(households(("amber", [f"h{i}" for i in range(1, 8)])))
        search.suggest(self.db, {"week": 1, "prefix": "am"})
        result = search.suggest(self.db, {"week": 1, "prefix": "amb"})
        self.assertEqual(result["suggestions"], [{"term": "amber", "count": 7}])
        self.assertEqual(result["published"], [])


class ConcurrentPrefixRequests(unittest.TestCase):
    """A later prefix must re-select when both answers would isolate four households."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "concurrent.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.app.dispatch("record-search", {"week": 9, "households": households(
            ("bottle", [f"h{i}" for i in range(1, 11)]),
            ("berry", [f"h{i}" for i in range(1, 5)] + [f"h{i}" for i in range(11, 15)]),
            ("beet", [f"h{i}" for i in range(21, 28)]),
        ), "seal": True})

    def test_later_prefix_reselects_when_four_households_would_be_isolated(self):
        first, _ = self.app.dispatch("suggest-search-terms", {"week": 9, "prefix": "bo"})
        # The first answer publishes bottle.  The later prefix "be" matches berry
        # and beet; berry shares four of bottle's households and would isolate
        # them, so the later request re-selects beet instead.
        second, _ = self.app.dispatch("suggest-search-terms", {"week": 9, "prefix": "be"})
        self.assertEqual(first["published"], ["bottle"])
        self.assertEqual(second["suggestions"], [{"term": "beet", "count": 7}])
        self.assertEqual(second["published"], ["beet"])
        with open_database(self.path) as db:
            by_term, by_household = search._history(db, 9)
        self.assertTrue(search._groups_are_safe(by_household, {"bottle", "beet"}))
        self.assertFalse(search._groups_are_safe(by_household, {"bottle", "berry"}))
        public, _ = self.app.dispatch("search-publications", {"week": 9})
        self.assertEqual([term["term"] for term in public["terms"]], ["beet", "bottle"])

    def test_identical_prefix_requests_share_one_stored_answer(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch("suggest-search-terms", {"week": 9, "prefix": "bo"})[0],
                range(8),
            ))
        self.assertEqual(len({search.encode(result) for result in results}), 1)
        public, _ = self.app.dispatch("search-publications", {"week": 9})
        self.assertEqual(len(public["answers"]), 1)
        self.assertEqual(public["terms"], [{"term": "bottle", "count": 10}])

    def test_parallel_overlapping_prefixes_never_isolate_four_households(self):
        prefixes = ["bo", "be", "bo", "be", "bot", "be", "bo", "ber"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda prefix: self.app.dispatch("suggest-search-terms",
                                                 {"week": 9, "prefix": prefix})[0],
                prefixes,
            ))
        for answer in results:
            self.assertIsInstance(answer["published"], list)
        with open_database(self.path) as db:
            by_term, by_household = search._history(db, 9)
            public = set(search._public_terms(db, 9))
        self.assertTrue(search._groups_are_safe(by_household, public))

    def test_sealed_week_is_immutable_through_the_action_boundary(self):
        with self.assertRaises(ServiceError) as error:
            self.app.dispatch("record-search", {"week": 9, "household": "late", "term": "amber"})
        self.assertEqual(error.exception.code, "week_sealed")

    def test_search_scenario_replays_publication_and_retry(self):
        from service.scenario import load_steps, play

        steps = load_steps(Path(__file__).resolve().parent.parent / "fixtures/search.json")
        fresh = Application(Path(self.path.parent) / "scenario.sqlite3",
                            workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        result = play(fresh, steps)
        self.assertEqual(result["passed"], len(steps))
        self.assertEqual([step.action for step in steps], [
            "record-search", "suggest-search-terms", "suggest-search-terms",
            "suggest-search-terms", "search-publications",
        ])

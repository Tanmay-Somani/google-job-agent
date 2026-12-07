"""Offline tests for board health: outcome tracking and the one-shot check.

No network: the "dead" boards raise inside a fake client, which is the same
thing an HTTP 404 does inside the real ``Client``.
"""

import csv
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from cache_db import StateStore  # noqa: E402


def bare_client() -> main.Client:
    """A Client with just the board-outcome state, no HTTP or files."""
    client = object.__new__(main.Client)
    client._board_ctx = threading.local()
    client.board_outcomes = {}
    client._outcomes_lock = threading.Lock()
    return client


class BoardOutcomeTests(unittest.TestCase):
    def test_unknown_board_is_not_failed(self):
        self.assertEqual(bare_client().board_outcome("greenhouse", "acme"), (False, ""))

    def test_only_failures_means_dead(self):
        client = bare_client()
        client.begin_board("greenhouse", "dead")
        client.note_board_result(False, "404 Client Error")
        self.assertEqual(
            client.board_outcome("greenhouse", "dead"),
            (True, "404 Client Error"),
        )

    def test_one_success_keeps_a_flaky_board_alive(self):
        client = bare_client()
        client.begin_board("workday", "acme.wd1/External")
        client.note_board_result(True)
        client.note_board_result(False, "500 Server Error")
        failed, _ = client.board_outcome("workday", "acme.wd1/External")
        self.assertFalse(failed)

    def test_outcomes_are_keyed_per_board(self):
        client = bare_client()
        client.begin_board("greenhouse", "dead")
        client.note_board_result(False, "404")
        client.begin_board("greenhouse", "alive")
        client.note_board_result(True)
        self.assertTrue(client.board_outcome("greenhouse", "dead")[0])
        self.assertFalse(client.board_outcome("greenhouse", "alive")[0])


class CheckAllBoardsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.tmp.name) / "results"
        self.store = StateStore(Path(self.tmp.name) / "state.db", hours=24)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_check_disables_404_but_keeps_a_live_board(self):
        class FakeClient:
            def __init__(self, store):
                self.store = store
                self.cfg = SimpleNamespace(workers=4)
                self._ctx = threading.local()

            def begin_board(self, site, board):
                self._ctx.site = site
                self._ctx.board = board

            def _maybe_fail(self):
                if self._ctx.board == "dead":
                    raise requests.HTTPError("404 Client Error: Not Found")

            def get(self, url, **kwargs):
                self._maybe_fail()

            def post_json(self, url, payload, **kwargs):
                self._maybe_fail()

        boards = {"greenhouse": ["alive", "dead"]}
        path, results = main.check_all_boards(
            FakeClient(self.store), boards, self.out_dir
        )

        status = {board: state for _, board, state, _ in results}
        self.assertEqual(status, {"alive": "ok", "dead": "dead"})

        meta = self.store.board_meta("greenhouse")
        self.assertEqual(meta["alive"]["enabled"], 1)
        self.assertEqual(meta["dead"]["enabled"], 0)
        self.assertTrue(self.store.is_due("greenhouse", "alive"))
        self.assertFalse(self.store.is_due("greenhouse", "dead"))

        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        dead_row = next(row for row in rows if row["BOARD"] == "dead")
        self.assertEqual(dead_row["STATUS"], "dead")
        self.assertIn("404", dead_row["ERROR"])

    def test_a_disabled_board_stays_disabled_after_a_seed_reload(self):
        self.store.upsert_board("lever", "dead", source="seed")
        self.store.record_board_result("lever", "dead", False, error="404")
        self.store.upsert_boards(
            {"lever": ["dead"]}, source="seed", reenable=False
        )
        self.assertFalse(self.store.is_due("lever", "dead"))


if __name__ == "__main__":
    unittest.main()

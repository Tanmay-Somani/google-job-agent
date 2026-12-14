"""Offline tests for the 0-100 job scoring."""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scoring import DEFAULT_WEIGHTS, score_job  # noqa: E402


def make_job(posted: str | None) -> dict[str, str]:
    job = {
        "ROLE": "Junior Machine Learning Engineer",
        "LEVEL": "Junior",
        "CITY": "Bengaluru",
        "COUNTRY": "India",
        "APPLY URL": "https://example.com/apply",
        "DESCRIPTION": "Python, SQL, PyTorch and machine learning.",
    }
    if posted is not None:
        job["POSTED"] = posted
    return job


class DailyPenaltyTests(unittest.TestCase):
    def setUp(self):
        self.today = datetime.now(timezone.utc).date()

    def day(self, days_ago: int) -> str:
        return (self.today - timedelta(days=days_ago)).isoformat()

    def test_yesterday_is_five_points_lower(self):
        fresh = score_job(make_job(self.day(0)))
        older = score_job(make_job(self.day(1)))
        self.assertEqual(round(fresh - older, 1), 5.0)
        self.assertGreater(fresh, older)

    def test_every_extra_day_costs_five_more_points(self):
        scores = [score_job(make_job(self.day(offset))) for offset in range(5)]
        differences = [round(a - b, 1) for a, b in zip(scores, scores[1:])]
        self.assertEqual(differences, [5.0, 5.0, 5.0, 5.0])

    def test_undated_job_is_treated_as_yesterday(self):
        undated = score_job(make_job(None))
        yesterday = score_job(make_job(self.day(1)))
        self.assertEqual(undated, yesterday)

    def test_stale_jobs_are_floored_but_keep_relative_order(self):
        older = score_job(make_job(self.day(20)))
        newer = score_job(make_job(self.day(10)))
        floor = DEFAULT_WEIGHTS["stale_score"]
        self.assertGreaterEqual(older, floor)
        self.assertGreaterEqual(newer, floor)
        # Both are stale, but the 10-day-old posting must still rank above the
        # 20-day-old one instead of tying on a single flat score.
        self.assertGreater(newer, older)

    def test_score_stays_bounded(self):
        for offset in range(-2, 16):
            score = score_job(make_job(self.day(offset)))
            self.assertGreaterEqual(score, 0.0)
            self.assertLessEqual(score, 100.0)

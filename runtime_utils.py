#!/usr/bin/env python3
"""Run history / ETA helpers (Phase 1 split)."""
from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from typing import Any

from rich.progress import ProgressColumn, TextColumn
from rich.text import Text

from models import *  # noqa: F401,F403

def format_duration(seconds: float) -> str:
    """Human readable duration, e.g. '2m 14s'."""
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = (len(sorted_values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[int(position)]
    weight = position - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * weight


def robust_average(values: list[float]) -> tuple[float, int, int]:
    """Average that ignores outliers.

    Returns (average, samples_used, outliers_removed).  Outliers are anything
    outside the 1.5 x IQR fence, which keeps a single stalled or interrupted
    run from skewing the estimate.  With fewer than four samples there is not
    enough spread to detect outliers, so everything is used.
    """
    numbers = [float(value) for value in values if value is not None]
    if not numbers:
        return 0.0, 0, 0
    if len(numbers) < 4:
        return sum(numbers) / len(numbers), len(numbers), 0
    ordered = sorted(numbers)
    q1 = percentile(ordered, 0.25)
    q3 = percentile(ordered, 0.75)
    iqr = q3 - q1
    low, high = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    kept = [number for number in numbers if low <= number <= high]
    removed = len(numbers) - len(kept)
    if not kept:
        return sum(numbers) / len(numbers), len(numbers), 0
    return sum(kept) / len(kept), len(kept), removed


class RunHistory:
    """Keeps the duration of previous runs so the next run can estimate its own."""

    def __init__(self, path: Path, max_entries: int = 60) -> None:
        self.path = path
        self.max_entries = max_entries
        self.entries: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            entries = data.get("runs")
            if isinstance(entries, list):
                self.entries = [entry for entry in entries if isinstance(entry, dict)]

    def record(self, entry: dict[str, Any]) -> None:
        self.entries.append(entry)
        self.entries = self.entries[-self.max_entries:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated_at": iso_utc(now_utc()), "runs": self.entries}
        self.path.write_text(json.dumps(payload, indent=1), encoding="utf-8")

    @property
    def runs(self) -> list[dict[str, Any]]:
        return self.entries


class RunEstimator:
    """Estimates how long the run will take and how much is left.

    The estimate is seeded from previous runs - the average of the previous
    durations with outliers removed - and then refined live from the rate
    actually observed during this run.

    A short test run and a full run are not comparable, so runs whose board
    count is far from this run's are only used for the per-board rate, not for
    the raw duration average.
    """

    def __init__(self, runs: list[dict[str, Any]], total_units: int) -> None:
        self.total_units = max(1, total_units)
        self.units_done = 0
        self.started = time.monotonic()
        self.elapsed = 0.0

        durations = [
            float(run["duration_seconds"])
            for run in runs
            if run.get("duration_seconds")
        ]
        self.previous_run_count = len(durations)

        tolerance = max(1.0, self.total_units * 0.5)
        comparable = [
            float(run["duration_seconds"])
            for run in runs
            if run.get("duration_seconds")
            and run.get("board_count")
            and abs(float(run["board_count"]) - self.total_units) <= tolerance
        ]
        if len(comparable) >= 2:
            source = comparable
            self.scope = "comparable runs"
        else:
            source = durations
            self.scope = "all runs"
        self.avg_run_seconds, self.samples_used, self.outliers_removed = robust_average(source)

        rates = [
            float(run["duration_seconds"]) / float(run["board_count"])
            for run in runs
            if run.get("duration_seconds") and run.get("board_count")
        ]
        self.rate, self.rate_samples, self.rate_outliers = robust_average(rates)
        if self.rate_samples:
            overheads = [
                max(
                    0.0,
                    float(run["duration_seconds"]) - self.rate * float(run["board_count"]),
                )
                for run in runs
                if run.get("duration_seconds") and run.get("board_count")
            ]
            self.overhead, _, _ = robust_average(overheads)
        else:
            self.overhead = 0.0

        self.historical_total = self.rate * self.total_units + self.overhead

    def advance(self, units: int = 1) -> None:
        self.units_done += units
        self.elapsed = time.monotonic() - self.started

    def observed_total(self) -> float | None:
        if self.units_done < 2 or self.elapsed <= 0:
            return None
        return (self.elapsed / self.units_done) * self.total_units

    def expected_total(self) -> float:
        observed = self.observed_total()
        if self.samples_used == 0:
            return observed or 0.0
        if observed is None:
            return self.historical_total
        # Blend the live observation with the historical prior.
        return 0.6 * observed + 0.4 * self.historical_total

    def remaining(self) -> float:
        return max(0.0, self.expected_total() - self.elapsed)


class EstimateColumn(ProgressColumn):
    """Rich column showing the estimated time remaining."""

    def __init__(self, estimator: RunEstimator) -> None:
        super().__init__()
        self.estimator = estimator

    def render(self, task: Any) -> Any:
        from rich.text import Text

        remaining = self.estimator.remaining()
        if self.estimator.samples_used == 0 and self.estimator.observed_total() is None:
            return Text("-", style="dim")
        return Text(f"~{format_duration(remaining)} left", style="cyan")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

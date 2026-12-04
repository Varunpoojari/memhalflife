"""Measured acquisition latency: record samples, then fit an SLA profile.

Samples live in a CSV (one row per acquisition or drill):

    profile,minutes,recorded_utc,source,note

`memhalflife lab run` appends a row for every image it takes (source=lab);
`memhalflife latency drill` times a human runbook (source=drill).
`memhalflife latency fit` turns the samples into a `[profile.<id>]` block with
`assumed = false`, ready to paste into profiles/latency.toml.
"""

from __future__ import annotations

import csv
import datetime as _dt
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

FIELDS = ["profile", "minutes", "recorded_utc", "source", "note"]


def _utc_now() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")


def append_sample(csv_path: str | Path, profile: str, minutes: float, source: str, note: str = "") -> None:
    p = Path(csv_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.is_file() or p.stat().st_size == 0
    with p.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow({"profile": profile, "minutes": f"{minutes:.3f}", "recorded_utc": _utc_now(),
                    "source": source, "note": note})


def read_samples(csv_path: str | Path, profile: str | None = None) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    with Path(csv_path).open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if profile and row["profile"] != profile:
                continue
            out.setdefault(row["profile"], []).append(float(row["minutes"]))
    return out


def percentile(values: list[float], q: float) -> float:
    """Linear-interpolated percentile (same definition as numpy's default)."""
    if not values:
        raise ValueError("no samples")
    xs = sorted(values)
    pos = (len(xs) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


@dataclass(frozen=True)
class FittedProfile:
    id: str
    n: int
    median_min: float
    p95_min: float
    min_min: float
    max_min: float

    def toml(self, description: str = "") -> str:
        desc = description or f"Measured: {self.n} samples"
        return (
            f"[profile.{self.id}]\n"
            f'description = "{desc}"\n'
            f"median_min = {self.median_min:.2f}\n"
            f"p95_min = {self.p95_min:.2f}\n"
            f"assumed = false\n"
            f"# n = {self.n}, range {self.min_min:.2f}-{self.max_min:.2f} min, fitted {_utc_now()}\n"
        )


def fit(profile: str, values: list[float]) -> FittedProfile:
    med = percentile(values, 0.5)
    p95 = max(percentile(values, 0.95), med)
    return FittedProfile(profile, len(values), med, p95, min(values), max(values))


def drill(
    csv_path: str | Path,
    profile: str,
    note: str = "",
    ask: Callable[[str], str] = input,
    clock: Callable[[], float] = time.monotonic,
) -> float:
    """Interactive stopwatch for a human runbook: decision -> image written and hashed."""
    ask("Press Enter at the moment you DECIDE to acquire memory... ")
    start = clock()
    ask("Run your runbook. Press Enter when the image is WRITTEN and HASHED... ")
    minutes = (clock() - start) / 60.0
    append_sample(csv_path, profile, minutes, "drill", note)
    return minutes

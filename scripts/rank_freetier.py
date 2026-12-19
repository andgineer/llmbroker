"""Recompute free model membership from reviewed public benchmarks, entirely offline."""

import argparse
import csv
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from statistics import mean, median

PANEL = Path(__file__).resolve().parents[1] / "specs/reference/freetier-benchmarks.csv"
_FIELDS = ["name", "api_key_ref", "capacity", "median_s", "reference_s"]
_CORE_SIZE = 3
_MIN_PROVIDERS = 2


@dataclass(frozen=True)
class Route:
    name: str
    provider: str
    capacity: str
    quality: Fraction
    speed: Fraction


def midrank(value: Fraction, column: list[Fraction]) -> Fraction:
    """One-based average rank for ties, smallest value first."""
    return sum(x < value for x in column) + Fraction(column.count(value) + 1, 2)


def rank(path: Path) -> list[Route]:
    """Read one complete panel. All task columns score higher for better answers."""
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream)
        header = next(reader, [])
        rows = list(reader)
    if (
        header[: len(_FIELDS)] != _FIELDS
        or len(header) <= len(_FIELDS)
        or len(set(header)) != len(header)
        or any(not name.strip() for name in header)
    ):
        raise ValueError("expected route fields followed by distinct quality tasks")
    if not rows or any(
        len(row) != len(header) or any(not x or x.strip() != x for x in row) for row in rows
    ):
        raise ValueError("expected complete benchmark rows")
    if len({row[0] for row in rows}) != len(rows):
        raise ValueError("duplicate route name")
    times, references, *tasks = [
        [Fraction(x) for x in col] for col in list(zip(*rows, strict=True))[3:]
    ]
    if min(times + references) <= 0:
        raise ValueError("completion medians must be positive")
    ratios = [t / ref for t, ref in zip(times, references, strict=True)]
    return [
        Route(
            name,
            provider,
            capacity,
            mean(len(rows) + 1 - midrank(task[i], task) for task in tasks),
            midrank(ratios[i], ratios),
        )
        for i, (name, provider, capacity, *_) in enumerate(rows)
    ]


def select(routes: list[Route], *, representatives_only: bool = False) -> dict[str, list[Route]]:
    """Select providers before extras so a second model never displaces a core provider."""
    speed = median(r.speed for r in routes)
    quality = median(r.quality for r in routes)
    balanced = sorted(
        routes,
        key=lambda r: (max(r.quality, r.speed), r.quality + r.speed, r.speed, r.name),
    )
    fast = sorted(
        (r for r in routes if r.speed < speed),
        key=lambda r: (r.speed, r.quality, r.name),
    )
    best_quality = sorted(
        (r for r in routes if r.quality < quality),
        key=lambda r: (r.quality, r.speed, r.name),
    )
    leaders: dict[str, Route] = {}
    for route in balanced:
        leaders.setdefault(route.provider, route)
    core = list(leaders.values())[:_CORE_SIZE]
    views = {
        "balanced": core + [r for r in balanced if r.speed < speed],
        "fast": fast,
        "quality": best_quality,
    }
    for name, candidates in views.items():
        unique: dict[tuple[str, str], Route] = {}
        for r in candidates:
            group = (r.provider, "" if representatives_only else r.capacity)
            unique.setdefault(group, r)
        views[name] = list(unique.values())
    return views


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path, nargs="?", default=PANEL)
    routes = rank(parser.parse_args().panel)
    views = select(routes)
    print("Route,Quality rank,Speed rank,Views")
    for r in sorted(routes, key=lambda r: r.name):
        membership = " ".join(key for key, rows in views.items() if r in rows)
        print(f"{r.name},{r.quality},{r.speed},{membership}")
    for label, selection in [
        ("Representatives", select(routes, representatives_only=True)),
        ("All eligible", views),
    ]:
        print(label)
        for name, rows in selection.items():
            count = len({r.provider for r in rows})
            if rows:
                q = mean(r.quality for r in rows)
                s = mean(r.speed for r in rows)
                print(
                    f"{name}: {len(rows)} models, {count} providers, "
                    f"mean Q/S {float(q):.2f}/{float(s):.2f}",
                )
                print("  " + ", ".join(row.name for row in rows))
            else:
                print(f"{name}: empty")
    if any(len({r.provider for r in rows}) < _MIN_PROVIDERS for rows in views.values()):
        raise SystemExit("Hold refresh because a view has fewer than two providers")


if __name__ == "__main__":
    main()

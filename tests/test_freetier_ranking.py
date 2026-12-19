"""A refresh must account for every qualifying route, including overlaps across views."""

import sys
import tomllib
from fractions import Fraction
from pathlib import Path

import pytest

from scripts.rank_freetier import PANEL, Route, main, rank, select


def test_current_catalog_matches_the_reviewed_panel():
    path = Path("src/llmbroker/presets/freetier.gen2.toml")
    catalog = tomllib.loads(path.read_text())["llms"]
    expected = select(rank(PANEL))
    assert {row["name"] for row in catalog} == {r.name for rows in expected.values() for r in rows}
    for name, rows in expected.items():
        assert {(row["name"], row["api_key_ref"]) for row in catalog if name in row["presets"]} == {
            (r.name, r.provider) for r in rows
        }


def test_core_reserves_providers_before_adding_all_faster_capacity():
    # Five distinct buckets on A qualify. The sixth route shares the first bucket.
    routes = [
        Route(str(i), "A" if i <= 6 else f"P{i}", str(i if i != 6 else 1), Fraction(i), Fraction(i))
        for i in range(1, 14)
    ]
    views = select(routes)
    assert [r.name for r in views["balanced"]] == ["1", "7", "8", "2", "3", "4", "5"]
    assert [r.name for r in views["fast"]] == ["1", "2", "3", "4", "5"]
    assert views["quality"] == views["fast"]
    assert select(routes, representatives_only=True)["balanced"] == routes[:1] + routes[6:8]
    assert select(routes[::-1]) == views


def test_matched_times_and_tied_ranks_are_independent_of_row_order(tmp_path):
    data = tmp_path / "scores.csv"
    data.write_text(
        "name,api_key_ref,capacity,median_s,reference_s,first,second\n"
        "b,K,B,1,2,90,80\n"
        "a,K,A,5,10,80,90\n"
        "c,L,C,1,1,70,70\n"
        "d,M,D,3,1,70,70\n"
    )
    rows = rank(data)
    assert rows[0].quality == rows[0].speed == Fraction(3, 2)
    assert rows[2].quality == Fraction(7, 2)
    assert [r.name for r in select(rows)["fast"]] == ["a", "b"]


@pytest.mark.parametrize(
    "bad",
    [
        "name,api_key_ref,capacity,median_s,reference_s",
        "name,api_key_ref,capacity,median_s,reference_s,task,task",
        "name,api_key_ref,capacity,median_s,reference_s,task\na,K,,1,1,1",
        "name,api_key_ref,capacity,median_s,reference_s,task\na,K,A,1,0,1",
        "name,api_key_ref,capacity,median_s,reference_s,task\na,K,A,1,1,1\na,K,A,2,1,1",
    ],
)
def test_invalid_panel_is_refused(tmp_path, bad):
    path = tmp_path / "invalid.csv"
    path.write_text(bad)
    with pytest.raises(ValueError):
        rank(path)


def test_report_distinguishes_models_from_providers(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(sys, "argv", ["rank_freetier.py"])
    main()
    output = capsys.readouterr().out
    assert "Representatives" in output and "All eligible" in output
    path = tmp_path / "one.csv"
    path.write_text("name,api_key_ref,capacity,median_s,reference_s,task\na,K,A,1,1,1\n")
    monkeypatch.setattr(sys, "argv", ["rank_freetier.py", str(path)])
    with pytest.raises(SystemExit, match="Hold refresh"):
        main()
    assert "fast: empty" in capsys.readouterr().out

"""Each curated file is read at a generation fixed in code, and an older generation's file
stays readable by the releases that read it."""

import tomllib
from pathlib import Path

import pytest

from llmbroker.broker.curated import models_from
from llmbroker.broker.presets import (
    PAID_CATALOG,
    POOL_PRESET,
    PresetSource,
    bundled_preset_text,
    fetch_preset_text,
    preset_file_name,
)

_PRESETS = Path("src/llmbroker/presets")

# Each file has its own generations. Older readers may silently ignore unknown fields.
_GEN1_PAID_TOP = {"provider"}
_GEN1_PAID_PROVIDER = {"id", "label", "base_url", "api_key_ref", "key_help", "models"}
_GEN1_PAID_MODEL = {"alias", "model", "label", "verified", "tool_params"}
_GEN1_POOL_TOP = {"llms", "keys"}
_GEN1_POOL_ENTRY = {"name", "base_url", "model", "api_key_ref", "parallel", "weight"}


def _load(file: str) -> dict:
    return tomllib.loads((_PRESETS / file).read_text(encoding="utf-8"))


def test_this_release_reads_the_paid_catalog_and_freetier_at_generation_2():
    assert preset_file_name(PAID_CATALOG) == "paid-catalog.gen2.toml"
    assert preset_file_name(POOL_PRESET) == "freetier.gen2.toml"
    assert preset_file_name("my-own-list") == "my-own-list.toml"


def test_the_wheel_ships_the_generation_this_release_reads():
    assert bundled_preset_text(PAID_CATALOG) == (_PRESETS / "paid-catalog.gen2.toml").read_text(
        encoding="utf-8",
    )
    assert bundled_preset_text(POOL_PRESET) == (_PRESETS / "freetier.gen2.toml").read_text(
        encoding="utf-8",
    )


def test_the_fetch_asks_for_the_generations_file(monkeypatch):
    urls: list[str] = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"[[provider]]\n"

    def urlopen(url, timeout):
        urls.append(url)
        return _Response()

    monkeypatch.setattr("llmbroker.broker.presets.urllib.request.urlopen", urlopen)
    fetch_preset_text(PAID_CATALOG)
    assert urls[0].endswith("/src/llmbroker/presets/paid-catalog.gen2.toml")
    fetch_preset_text(POOL_PRESET)
    assert urls[1].endswith("/src/llmbroker/presets/freetier.gen2.toml")


def test_flat_pool_tracks_balanced_without_pulling_in_specialists():
    flat = _load("freetier.toml")
    views = _load("freetier.gen2.toml")
    by_name = {row["name"]: row for row in flat["llms"]}
    assert len(by_name) == len(flat["llms"])
    for row in views["llms"]:
        if "balanced" not in row["presets"]:
            assert row["name"] not in by_name
            continue
        assert by_name[row["name"]] == {k: v for k, v in row.items() if k != "presets"}
        key = row["api_key_ref"]
        assert flat["keys"][key] == views["keys"][key]


def test_flat_pool_keeps_only_useful_single_key_fallbacks_outside_balanced():
    flat = _load("freetier.toml")
    views = _load("freetier.gen2.toml")
    balanced = {row["name"] for row in views["llms"] if "balanced" in row["presets"]}
    rows = flat["llms"]
    refs = [row["api_key_ref"] for row in rows]
    assert set(flat["keys"]) == set(refs)
    assert len({(row["base_url"], row["model"]) for row in rows}) == len(rows)
    for row in rows:
        assert 0 < row["weight"] <= 1
        assert flat["keys"][row["api_key_ref"]]["help"].strip()
        if row["name"] not in balanced:
            assert refs.count(row["api_key_ref"]) == 1
    for file in ("paid-catalog.toml", "paid-catalog.gen2.toml"):
        paid = models_from(_load(file))
        assert {row["name"] for row in rows}.isdisjoint(model.name for model in paid)


def test_free_refresh_ignores_and_preserves_generation_one_cache(tmp_path, monkeypatch):
    legacy = tmp_path / "presets" / "freetier.toml"
    legacy.parent.mkdir()
    legacy.write_bytes((_PRESETS / legacy.name).read_bytes())
    source = PresetSource(tmp_path)
    with pytest.raises(ValueError, match="not on this machine"):
        source.text(POOL_PRESET, fetch=False, floor=False)
    monkeypatch.setattr("llmbroker.broker.presets.fetch_preset_text", lambda name: "fresh")
    source.refresh(POOL_PRESET)
    assert source.text(POOL_PRESET, fetch=False, floor=False) == "fresh"
    assert (legacy.parent / "freetier.gen2.toml").read_text() == "fresh"
    assert legacy.read_bytes() == (_PRESETS / legacy.name).read_bytes()


def test_the_cache_keeps_the_generations_file(tmp_path, monkeypatch):
    monkeypatch.setattr("llmbroker.broker.presets.fetch_preset_text", lambda name: "fresh")
    PresetSource(tmp_path).refresh(PAID_CATALOG)
    assert (tmp_path / "presets" / "paid-catalog.gen2.toml").read_text() == "fresh"
    assert not (tmp_path / "presets" / "paid-catalog.toml").exists()


def test_the_generation_1_paid_catalog_holds_only_keys_its_readers_know():
    data = _load("paid-catalog.toml")
    assert set(data) <= _GEN1_PAID_TOP
    for provider in data["provider"]:
        assert set(provider) <= _GEN1_PAID_PROVIDER, provider["id"]
        for model in provider.get("models", []):
            assert set(model) <= _GEN1_PAID_MODEL, model["model"]


def test_freetier_holds_only_keys_its_generation_1_readers_know():
    data = _load("freetier.toml")
    assert set(data) <= _GEN1_POOL_TOP
    for entry in data["llms"]:
        assert set(entry) <= _GEN1_POOL_ENTRY, entry["name"]


@pytest.mark.parametrize("file", ["paid-catalog.toml", "paid-catalog.gen2.toml"])
def test_both_generations_carry_the_same_aliases(file):
    aliases = {row.alias for row in models_from(_load(file)) if row.alias}
    assert aliases == {
        row.alias for row in models_from(_load("paid-catalog.gen2.toml")) if row.alias
    }

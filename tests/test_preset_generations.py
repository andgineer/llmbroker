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

# What the readers of generation 1 (every release up to 135242965) know. A key outside
# these sets is one an installed release would silently ignore or misread.
_GEN1_PAID_TOP = {"provider"}
_GEN1_PAID_PROVIDER = {"id", "label", "base_url", "api_key_ref", "key_help", "models"}
_GEN1_PAID_MODEL = {"alias", "model", "label", "verified", "tool_params"}
_GEN1_POOL_TOP = {"llms", "keys"}
_GEN1_POOL_ENTRY = {"name", "base_url", "model", "api_key_ref", "parallel", "weight"}


def _load(file: str) -> dict:
    return tomllib.loads((_PRESETS / file).read_text(encoding="utf-8"))


def test_this_release_reads_the_paid_catalog_at_generation_2_and_freetier_at_1():
    assert preset_file_name(PAID_CATALOG) == "paid-catalog.gen2.toml"
    assert preset_file_name(POOL_PRESET) == "freetier.toml"
    assert preset_file_name("my-own-list") == "my-own-list.toml"


def test_the_wheel_ships_the_generation_this_release_reads():
    assert bundled_preset_text(PAID_CATALOG) == (_PRESETS / "paid-catalog.gen2.toml").read_text(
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

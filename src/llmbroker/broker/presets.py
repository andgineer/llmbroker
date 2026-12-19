"""Where a curated model list text comes from: the network, this machine's cache, the wheel.

Every network read in the library goes through here. See
``specs/reference/rules/model-list.md`` for the precedence and why it is that way.
"""

import logging
import re
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPException
from importlib import resources
from pathlib import Path

from llmbroker.util.atomic import write_atomic

logger = logging.getLogger("llmbroker.broker")

PRESET_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
PAID_CATALOG = "paid-catalog"
POOL_PRESET = "freetier"
_PRESET_URL = (
    "https://raw.githubusercontent.com/andgineer/llmbroker/main/src/llmbroker/presets/{file}"
)
# The generation of each curated file this release reads; an unlisted name is generation 1.
_GENERATIONS = {PAID_CATALOG: 2, POOL_PRESET: 2}


def preset_file_name(name: str) -> str:
    """The file a preset is kept in — remotely, in the wheel and in the cache — at the
    generation this release reads.

    >>> preset_file_name("paid-catalog"), preset_file_name("freetier")
    ('paid-catalog.gen2.toml', 'freetier.gen2.toml')
    """
    generation = _GENERATIONS.get(name, 1)
    return f"{name}.toml" if generation == 1 else f"{name}.gen{generation}.toml"


_FETCH_TIMEOUT = 10


def fetch_preset_text(name: str) -> str:
    """Download the preset's file from the catalog.

    Every failure is a ``ValueError`` carrying an admin-readable message: nothing
    has been touched yet, so the sync simply does not happen.
    """
    if not PRESET_NAME_RE.match(name):
        raise ValueError(
            f"invalid preset name '{name}' (use letters, digits, hyphens, underscores)",
        )
    url = _PRESET_URL.format(file=preset_file_name(name))
    # Read and decode share the connect phase's try: a body dying mid-stream raises
    # TimeoutError/IncompleteRead, and best-effort callers catch ValueError only.
    try:
        with urllib.request.urlopen(url, timeout=_FETCH_TIMEOUT) as resp:  # noqa: S310 - validated
            text = resp.read().decode()
    except urllib.error.HTTPError as exc:
        if exc.code == HTTPStatus.NOT_FOUND:
            raise ValueError(f"preset '{name}' not found in catalog") from exc
        raise ValueError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(str(exc.reason)) from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"downloaded content for '{name}' is not valid UTF-8") from exc
    except (OSError, HTTPException) as exc:
        raise ValueError(f"failed reading {url}: {exc!r}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"downloaded content for '{name}' is not valid TOML") from exc
    _check_fetched_urls(name, data)
    return text


def _check_fetched_urls(name: str, data: dict) -> None:
    """A fetched model list decides where this installation's keys are sent, so the whole
    file is refused before any merge sees it. Not a defence against a compromised
    catalog — it removes plaintext key transmission as an accident."""
    for section in ("llms", "provider"):
        for entry in data.get(section, []):
            url = entry.get("base_url") if isinstance(entry, dict) else None
            if url is not None and not str(url).startswith("https://"):
                raise ValueError(
                    f"preset '{name}' carries a non-https base_url ({url})"
                    " — refusing the whole file",
                )


def bundled_preset_text(name: str) -> str | None:
    """The copy shipped in the wheel — the floor under the chain, so a first run with
    no network and a cold cache still has a model list to start from."""
    resource = resources.files("llmbroker").joinpath("presets", preset_file_name(name))
    try:
        return resource.read_text(encoding="utf-8")
    except (OSError, ModuleNotFoundError):
        return None


@dataclass(frozen=True, slots=True)
class PresetSource:
    """The three copies of a curated text, and one precedence over them.

    ``cache_dir`` is this installation's home; ``None`` means nowhere is writable,
    and then only the network and the wheel are left.
    """

    cache_dir: Path | None = None

    def text(
        self,
        name: str,
        *,
        prefer_cache: bool = False,
        floor: bool = True,
        fetch: bool = True,
    ) -> str:
        """A curated text, by the precedence the caller's decision needs:
        ``prefer_cache`` for a read on the request path, ``floor=False`` to drop the
        wheel's copy, ``fetch=False`` to stay off the network. See ``rules/model-list.md``."""
        if prefer_cache or not fetch:
            cached = self._cached(name)
            if cached is not None:
                return cached
        if not fetch:
            return self._local_only(name, floor=floor)
        try:
            text = fetch_preset_text(name)
        except ValueError as exc:
            cached = self._cached(name)
            if cached is not None:
                logger.debug("preset %s: %s — falling back to the cached copy", name, exc)
                return cached
            bundled = bundled_preset_text(name) if floor else None
            if bundled is None:
                raise
            # Louder than the cached fallback: the wheel's copy is frozen at the
            # installed release, and seeds a model list that runs until the next one.
            logger.warning(
                "preset %s: %s — falling back to the bundled copy, frozen at this"
                " llmbroker release and possibly older than the curated one",
                name,
                exc,
            )
            return bundled
        self._write_cache(name, text)
        return text

    def text_for_help(self, name: str) -> str | None:
        """The copy on this machine, the wheel's under it, or ``None``. Key help decides
        nothing an installation runs on, so this read never fetches and never reports
        the floor — it repeats on every rebuild that finds a key missing."""
        cached = self._cached(name)
        return cached if cached is not None else bundled_preset_text(name)

    def _local_only(self, name: str, *, floor: bool) -> str:
        """What is on this machine already, for a caller that may not go to the
        network at all."""
        bundled = bundled_preset_text(name) if floor else None
        if bundled is None:
            raise ValueError(
                f"preset '{name}' is not on this machine and this installation fetches"
                " nothing on its own — run `await broker.sync()` where it is deployed",
            )
        logger.warning(
            "preset %s: nothing cached and nothing is fetched automatically — falling"
            " back to the bundled copy, frozen at this llmbroker release",
            name,
        )
        return bundled

    def refresh(self, name: str) -> None:
        """Pull a fresh copy into the cache. Raises when the fetch fails, and before
        it when there is no cache to pull into — the caller decides whether the copy
        already here is good enough."""
        if self.cache_dir is None:
            raise ValueError(
                f"no writable home directory, so a fresh '{name}' has nowhere to be"
                " kept — point $LLMBROKER_HOME (or home=) at a writable directory, or,"
                " where this was the automatic refresh, stop it with sync_interval=None"
                " and keep to the copy already in use",
            )
        self._write_cache(name, fetch_preset_text(name))

    def _path(self, name: str) -> Path | None:
        return (
            None if self.cache_dir is None else self.cache_dir / "presets" / preset_file_name(name)
        )

    def _cached(self, name: str) -> str | None:
        path = self._path(name)
        if path is None:
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None

    def _write_cache(self, name: str, text: str) -> None:
        path = self._path(name)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, text)
        except OSError as exc:
            logger.debug("preset %s: cannot cache into %s (%s)", name, path, exc)

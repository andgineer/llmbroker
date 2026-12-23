# Plan — an installed release is told when only an upgrade helps

**Status: source-bound on the released provider APIs.** Version 1.12 already reads each curated file at a generation fixed in code
(`preset_file_name` in `broker/presets.py`; the paid catalog is at generation 2), and
`decisions.md#a-curated-file-per-reader-generation` records why. This plan adds what a
generation cannot do on its own.

## The defect

An older generation's file keeps every installed release on current models for as long as
some model works under what that release understands. When none does, the release has no
way to learn it: it calls a model that refuses it, and the host sees a provider's 400 with
nothing saying "upgrade". A generation-1 reader cannot be taught this after the fact. So
the sooner a release carries a reader for the notice, the fewer installs are left that can
never receive one.

There is also no check that a generation's file still loads under the releases that read
it. Batch 3 of provider-apis did that by hand, in throwaway venvs.

## The rule this plan establishes

1. **The curated file can say "upgrade", and the release passes that on.** There are two
   levels:
   - **Advance notice.** A line that still serves a model, but whose generation is about to
     lose it, carries an `upgrade` text. Every resolution of that alias logs the text at
     warning level.
   - **Upgrade required.** A line with an `upgrade` text and no `model` means nothing in
     this generation works. A call naming the alias raises `UpgradeRequiredError` carrying
     the text, which names the first llmbroker release that serves it. The model served
     before is not kept, because the curator found that nothing works.

   A file-level `[notice] upgrade = "..."` is logged at warning level on every read for use.
   It covers the free-tier pool, whose entries are never named by a caller.
2. **A generation's file is checked against its released readers before it is pushed.**
   A new generation is tested with its first reader in the working tree.
3. **A generation is retired only by notice.** Its file gets a file-level notice and keeps
   its last working lines. When its last model stops working, keep the final notice at the published URL.
   Deleting it would make a refresh fall back to the stale cache or bundled file.

## Work order

### Batch 1 — the compatibility check

1. In `tasks.py`, add `invoke catalog-compat`. For every generation with a released reader:
   - install the newest PyPI release that reads that generation into a throwaway venv,
     using a table in `tasks.py` from generation to release;
   - stage the candidate file under its generation filename in a clean temporary home and
     load it through that release's `curated_paid()` / `curated_pool()`;
   - check the expected aliases and targets and report them. A file that fails to load or
     a silently skipped row must fail the check.

   The task makes no provider calls.
2. Tell the paid and free-tier refresh prompts to update every live generation in one
   pass and run `invoke catalog-compat` before pushing.
3. Exercise the task with a temporary generation file that fails to load. The task
   must fail and name the file.

Gate: `invoke pre`, `invoke test`, `invoke catalog-compat`.

### Batch 2 — upgrade notices

1. `exceptions.py`: `UpgradeRequiredError(UnknownModelError)`, re-exported from
   `llmbroker/__init__.py`. A host that already catches an unresolved alias keeps catching
   it.
2. Bump the paid catalog to generation 3 in `_GENERATIONS`, and add
   `presets/paid-catalog.gen3.toml`, a copy of generation 2. Generation-2 readers ignore
   `upgrade`, so a notice written into gen 2 would be silently dropped. The reader has to
   arrive with a new generation. The generation-2 file stays and is maintained like
   generation 1.
3. `broker/curated.py`:
   - a model row carries `upgrade: str = ""`;
   - a row with `upgrade` and no `model` is kept as a notice row (today it is skipped);
   - `catalog_alias_targets` returns notice rows alongside targets.
4. `broker/aliases.py`, in `_each_declaration`:
   - a notice row's alias goes into `unresolved` with its text, marked so that the raise
     site raises `UpgradeRequiredError` and not the plain unresolved error. This applies
     even where `previous` served the alias. Follow `DeclaredModels.unresolved` to the raise
     site;
   - a row with a model and an `upgrade` text resolves as usual and logs the text at warning
     level on every resolution.
5. File-level notice: log it wherever a file is parsed for use, meaning `_catalog_targets`
   for the paid catalog and the model-list read in the refresher and sync. Not on the
   key-help read.
6. For free-tier notices use the next unused generation. Generation 2 carries
   [routing views](freetier-speed.md), so a release adding notices after that
   needs generation 3. Keep both earlier files current for their readers.

7. Update both refresh prompts with the notice and retirement rules. Extend
   `invoke catalog-compat` to check notice rows once a released reader supports them.
   Until that release, cover the new files with the current reader's tests and keep
   running the compatibility check for earlier generations.

Gate: `invoke pre`, `invoke test`, `invoke catalog-compat`, `invoke downstream`.

## Upgrade notice tests

- `curated.py`: a notice-only row is kept, and a row with both a model and `upgrade`
  carries the text. The doctests are updated.
- A retired generation remains fetchable on a fresh install and replaces an old cached target
  with the final notice on refresh.
- Alias resolution, on the fixtures `test_direct_declaration.py` uses:
  - notice-only → `UpgradeRequiredError` with the text, and also when the alias was served
    before;
  - model plus `upgrade` → resolves, with one warning record per resolution;
  - a file-level notice → a warning on the paid read and on the pool read.
- `except UnknownModelError` catches `UpgradeRequiredError`.
- `test_preset_generations.py`: the new generation's file name, the wheel copy, and the key
  guard extended so that each older generation holds only its readers' keys.

## What moves into the specs

- `mission.md`, requirements: "An installed release keeps running on current models without
  upgrading for as long as the curated files can serve it in a form it understands. When
  they cannot, a call that depends on it says to upgrade, instead of failing with a
  provider's error."
- `rules/model-list.md`, "Preset distribution": the two levels of notice, and retiring a
  generation.
- `rules/direct-by-name.md`: an alias whose line says upgrade raises `UpgradeRequiredError`
  and does not fall back to the model served before.
- `decisions.md`: extend `a-curated-file-per-reader-generation` with one sentence. Where no
  model works under a generation, its file says so, in words its reader passes to the caller,
  so the only forced upgrade is one the curation could not avoid.

## Not in this plan

- Notices for a change a host has to make that is not an upgrade, such as a model that
  refuses a parameter value the previous one took. This is a provider's 400 today.
- Notices for generation-1 readers, or for generation-2 paid-catalog readers. They cannot
  be taught after the fact.

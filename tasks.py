import os
import shlex
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

from invoke import task, Context, Collection
import time

from llmbroker.version import __version__


DOCS_PATH = Path("docs")
DOCS_SRC_PATH = DOCS_PATH / 'src'


def get_allowed_doc_languages():
    """Detect languages as subfolders in docs/src/

    Ensure `en` is always first.
    """
    return ['en'] + [f.name for f in DOCS_SRC_PATH.iterdir() if f.is_dir() and f.name != "en"]


ALLOWED_DOC_LANGUAGES = get_allowed_doc_languages()
ALLOWED_VERSION_TYPES = ["release", "bug", "feature"]



@task
def version(_c: Context):
    """Show the current version."""
    print(__version__)


def ver_task_factory(version_type: str):
    @task
    def ver(c: Context, dry_run=False):
        """Tag the current commit as the next version; --dry-run only previews it."""
        suffix = " --dry-run" if dry_run else ""
        c.run(f"python scripts/release.py {version_type}{suffix}")

    return ver


@task
def reqs(c: Context):
    """Upgrade requirements including pre-commit."""
    c.run("pre-commit autoupdate")
    c.run("uv lock --upgrade")
    

@contextmanager
def docs_rendered(language: str):
    """Render docs sources for language specified.

    Copy language agnostic assets from en to non-en folders.
    Substitute language and site dir in config copy.

    Returns config copy path.
    """
    config_template_path = DOCS_PATH / "mkdocs.yml"
    common_path = DOCS_PATH / "common"
    src_path = DOCS_SRC_PATH / language

    build_docs_path = Path('build') / "docs"
    build_config_path = build_docs_path / "mkdocs.yml"
    build_src_path = build_docs_path / "src" / language
    site_dir = Path("site") if language == "en" else Path("site") / language

    config = config_template_path.read_text()
    config = config.replace("LANGUAGE", language)
    config = config.replace("SITE_DIR", str(site_dir))

    build_docs_path.mkdir(parents=True, exist_ok=True)
    build_config_path.write_text(config)
    shutil.rmtree(build_src_path, ignore_errors=True)
    shutil.copytree(src_path, build_src_path)
    if common_path.is_dir():
        shutil.copytree(common_path, build_src_path, dirs_exist_ok=True)
    yield build_config_path


def docs_task_factory(language: str):
    @task
    def docs(c: Context):
        """Docs preview for the language specified."""
        with docs_rendered(language) as config_copy_path:
            port = 8001
            c.run(f"open -a 'Google Chrome' http://127.0.0.1:{port}")
            c.run(f"zensical serve --config-file {config_copy_path} --dev-addr localhost:{port}")
    return docs


@task
def build_docs(c: Context):
    """Build docs in docs/site/."""
    for language in ALLOWED_DOC_LANGUAGES:
        with docs_rendered(language) as config_copy_path:
            c.run(f"zensical build --config-file {config_copy_path}")


@task
def uv(c: Context):
    """Install or upgrade uv."""
    c.run("curl -LsSf https://astral.sh/uv/install.sh | sh")


@task
def pre(c):
    """Run pre-commit checks"""
    c.run("pre-commit run --verbose --all-files")


@task
def test(c: Context):
    """Run the suite on this platform's clock, then again on a coarse Windows one."""
    c.run("python -m pytest")
    c.run(
        'python -m pytest -p coarse_clock -m "not docker"',
        env={"PYTHONPATH": "tests"},
    )


@task(
    help={
        "host": "Run only this host from downstream.toml (default: every host).",
        "source": "local: clone the sibling checkout's HEAD (default); github: clone the host from GitHub.",
        "working-copy": "With --source local, copy the sibling checkout's uncommitted files instead.",
        "baseline-ref": "llmbroker before the change, exported with git archive (default: HEAD).",
        "baseline-published": "Use the newest llmbroker release on PyPI as the baseline, as CI does.",
        "keep": "Keep the temporary directories and print where they are.",
    },
)
def downstream(
    c: Context,
    host: str = "",
    source: str = "local",
    working_copy: bool = False,
    baseline_ref: str = "",
    baseline_published: bool = False,
    keep: bool = False,
):
    """Run the downstream hosts' suites and type checks on llmbroker before and after the change."""
    args = ["python", "scripts/downstream.py", "--source", source]
    if baseline_ref:
        args += ["--baseline-ref", baseline_ref]
    if baseline_published:
        args.append("--baseline-published")
    if host:
        args += ["--host", host]
    if working_copy:
        args.append("--working-copy")
    if keep:
        args.append("--keep")
    c.run(shlex.join(args))


@task
def catalog_refresh(c: Context):
    """Print the freetier preset refresh prompt for handing to a maintainer or an agent."""
    prompt_path = Path("src/llmbroker/presets/freetier-refresh-prompt.md")
    print(prompt_path.read_text())



namespace = Collection.from_module(sys.modules[__name__])
for name in ALLOWED_VERSION_TYPES:
    namespace.add_task(ver_task_factory(name), name=f"ver-{name}")  # type: ignore[bad-argument-type]
for name in ALLOWED_DOC_LANGUAGES:
    namespace.add_task(docs_task_factory(name), name=f"docs-{name}")  # type: ignore[bad-argument-type]


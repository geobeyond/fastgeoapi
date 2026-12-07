"""Nox sessions."""

import os
import shutil
import subprocess
from pathlib import Path
from textwrap import dedent

import nox

# Using standard nox with UV instead of nox-poetry
from nox import Session

session = nox.session


package = "app"
python_versions = ["3.12"]
nox.needs_version = ">= 2022.11.21"
# Use uv as the default venv backend for faster environment creation
nox.options.default_venv_backend = "uv"


def _get_current_branch() -> str:
    """Get the current git branch name."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        branch = result.stdout.strip()
        # Detached HEAD: for `pull_request` events GitHub checks out a
        # merge commit, so the event's refs are the only source of truth.
        #
        # What decides is where the work is *going*. A pull request into
        # develop is development and must resolve from `uv.lock`; one into
        # main is release validation and should resolve from PyPI.
        #
        # This condition used to read `github_base_ref == "main"`, i.e.
        # exactly backwards, and it held only because every open PR
        # happened to target main. Retargeting one to develop flipped a
        # whole suite from locked to unlocked dependencies, and the
        # resulting failure looked like a defect in the change under
        # review rather than in the branch detection.
        if branch == "HEAD":
            github_head_ref = os.environ.get("GITHUB_HEAD_REF", "")
            github_base_ref = os.environ.get("GITHUB_BASE_REF", "")
            if github_head_ref == "develop" or github_base_ref == "develop":
                return "develop"
            return "main"
        return branch
    except subprocess.CalledProcessError:
        return "main"


def _is_develop_branch() -> bool:
    """Check if we're on the develop branch."""
    return _get_current_branch() == "develop"


def _install_project(session: Session) -> None:
    """Install project respecting branch-specific dependencies.

    On develop branch: uses uv sync to respect uv.lock with git sources
    On main/other branches: uses pip install for release (PyPI versions)

    Both install the package of the HTML pages from the workspace: the
    tests read its templates and catalogs, and no lane should wait for a
    release of it on PyPI.
    """
    if _is_develop_branch():
        # Use uv sync to respect uv.lock with git sources (e.g., pygeoapi from master)
        session.run_install(
            "uv",
            "sync",
            "--extra",
            "html",
            "--extra",
            "portolan",
            # Without the xpublish-edr provider, ty cannot resolve its
            # imports and its contract cases are skipped.
            "--extra",
            "edr-xpublish",
            env={"UV_PROJECT_ENVIRONMENT": session.virtualenv.location},
        )
    else:
        # Use pip install for release (PyPI versions)
        session.install(".", "./packages/fastgeoapi-html", "./packages/fastgeoapi-portolan")


nox.options.sessions = [
    "pre-commit",
    "safety",
    "bandit",
    "ty",
    "tests",
    "typeguard",
    "xdoctest",
    "docs-build",
]


def activate_virtualenv_in_precommit_hooks(session: Session) -> None:
    """Activate virtualenv in hooks installed by pre-commit.

    This function patches git hooks installed by pre-commit to activate the
    session's virtual environment. This allows pre-commit to locate hooks in
    that environment when invoked from git.

    Args:
        session: The NoxPoetrySession object.
    """
    assert session.bin is not None

    virtualenv = session.env.get("VIRTUAL_ENV")
    if virtualenv is None:
        return

    hookdir = Path(".git") / "hooks"
    if not hookdir.is_dir():
        return

    for hook in hookdir.iterdir():
        if hook.name.endswith(".sample") or not hook.is_file():
            continue

        text = hook.read_text()
        bindir = repr(session.bin)[1:-1]  # strip quotes
        if not ((Path("A") == Path("a") and bindir.lower() in text.lower()) or bindir in text):
            continue

        lines = text.splitlines()
        if not (lines[0].startswith("#!") and "python" in lines[0].lower()):
            continue

        header = dedent(
            f"""\
            import os
            os.environ["VIRTUAL_ENV"] = {virtualenv!r}
            os.environ["PATH"] = os.pathsep.join((
                {session.bin!r},
                os.environ.get("PATH", ""),
            ))
            """
        )

        lines.insert(1, header)
        hook.write_text("\n".join(lines))


@session(name="pre-commit", python="3.12")
def precommit(session: Session) -> None:
    """Lint using pre-commit."""
    args = session.posargs or ["run", "--all-files", "--show-diff-on-failure"]
    session.install(
        "ruff",
        "pre-commit",
        "pre-commit-hooks",
    )
    session.run("pre-commit", "clean")
    session.run("pre-commit", *args)
    if args and args[0] == "install":
        activate_virtualenv_in_precommit_hooks(session)


@session(python="3.12")
def safety(session: Session) -> None:
    """Scan dependencies for insecure packages.

    Requires SAFETY_API_KEY environment variable to be set.
    Get a free API key at https://safetycli.com
    """
    # Empty on pull requests from forks, which GitHub gives no secrets: skip
    # before installing anything, as safety would only stop at a login prompt
    key = os.environ.get("SAFETY_API_KEY")
    if not key:
        session.skip("SAFETY_API_KEY is not set: skipping safety scan")
    _install_project(session)
    # safety is deliberately NOT in the dev dependency-group: inside the
    # project's resolution universe its typer caps (3.3+ wants
    # >=0.16,<0.26 while the app ships 0.27+) silently freeze it at an
    # ancient capless release (3.2.11) whose CLI crashes on any modern
    # typer. Install it here with explicit floors instead: the tool venv
    # gets a current safety plus the newest typer it supports; only this
    # venv sees the downgraded typer, the scanned project keeps the lock.
    # authlib 1.8.0 (2026-08-30) routes its httpx integration through
    # httpx2 whenever httpx2 is importable — and it is, because the
    # scanned project depends on it. safety 3.8.x still hands that client
    # an old-httpx `Timeout`, which httpx2 passes down to the socket as-is:
    #   TypeError: 'Timeout' object cannot be interpreted as an integer
    # The lock pins authlib 1.7.2, so the locked lanes never see it; this
    # unlocked venv does. Pin here, in the tool venv only, until safety
    # moves to httpx2 (tracked in .claude/TODO.md).
    session.install("safety>=3.8,<4", "typer>=0.16,<0.26", "authlib<1.8")
    cmd = ["safety", "--key", key]
    # Use explicit `--output screen` (a string from the CLI Choice) instead of
    # `--detailed-output`. `--detailed-output` leaves `--output` at its enum
    # default `ScanOutput.SCREEN`, which safety 3.8.x then fails to validate
    # at report-rendering time (after a successful auth) with:
    #   Invalid value for '--output': <ScanOutput.SCREEN: 'screen'> is not one of ...
    # Passing the string explicitly avoids the enum-default code path.
    cmd.extend(["scan", "--output", "screen"])
    # nltk 3.10.1 (pulled in by safety's typosquatting protection) ships
    # an import guard (nltk/inisec.py) that blocks any nltk-initiated
    # import RESOLVING to a path under the current working directory —
    # which false-positives on virtualenvs nested inside the project
    # (our `.nox/safety` env: regex loads from .nox/.../site-packages,
    # a CWD subdirectory) and aborts the CLI at startup. PYTHONSAFEPATH
    # does NOT help (verified: the guard checks the resolved location,
    # not sys.path). Use the documented kill switch; the CWD here is
    # our own repo, not untrusted input. Upstream report tracked in
    # .claude/TODO.md.
    session.run(*cmd, env={"NLTK_DISABLE_IMPORT_SECURITY": "1"})


@session(name="models", python="3.12")
def models(session: Session) -> None:
    """Regenerate the Pydantic models for pygeoapi's config schema.

    The generator lives only in this venv, like `safety`: it pulls in
    black and isort, which the test environment has no use for, and a
    generator upgrade would otherwise turn the suite red for a reason
    that has nothing to do with our code.

    `-- --check` fails when the committed files are stale, which is the
    stronger guard: it catches a hand-edit of the generated module, not
    only a schema change.
    """
    # Pin one exact version, the same as `models-check`: a generator release
    # can write the same models in another form, which would fail the check
    # on branches that change nothing of the kind. Upgrade it on purpose,
    # with the regenerated module in the same change.
    session.install("datamodel-code-generator==0.87.0")
    session.install(".")
    session.run("python", "scripts/generate_config_models.py", *session.posargs)


@session(name="models-check", python="3.12")
def models_check(session: Session) -> None:
    """Fail when the committed models no longer match the schema.

    A separate session rather than a flag on `models`, because CI picks
    the session by name through NOXSESSION and has no way to pass
    posargs: wiring `models` into the matrix would *regenerate* in CI
    and report success on a working tree nobody sees.

    Stronger than the digest test in the suite: this also catches a
    hand-edit of the generated module, which no fingerprint of the
    schema could notice.
    """
    # The version `models` pins: see the comment there.
    session.install("datamodel-code-generator==0.87.0")
    session.install(".")
    session.run("python", "scripts/generate_config_models.py", "--check")


@session(name="portolan-types", python="3.12")
def portolan_types(session: Session) -> None:
    """Regenerate the document types of the Portolan reader from its bundled schemas.

    The `http` extra resolves the draft-07 meta-schema the STAC schemas
    reference; only generation goes to the network, the reader never does.
    """
    # The version `models` pins: see the comment there.
    session.install("datamodel-code-generator[http]==0.87.0")
    session.run("python", "packages/fastgeoapi-portolan/scripts/generate_types.py")


@session(name="portolan-types-check", python="3.12")
def portolan_types_check(session: Session) -> None:
    """Fail when the committed types of the Portolan reader no longer match its schemas."""
    session.install("datamodel-code-generator[http]==0.87.0")
    session.run("python", "packages/fastgeoapi-portolan/scripts/generate_types.py", "--check")


@session(python=python_versions)
def bandit(session: Session) -> None:
    """Scan code for vulnerabilities."""
    args = session.posargs or ["-r", "app", "-v"]
    session.install("bandit")
    session.run("bandit", *args)


@session(python=python_versions)
def ty(session: Session) -> None:
    """Type-check using ty (Astral's type checker)."""
    args = session.posargs or ["check", "app", "tests"]
    _install_project(session)
    session.install(
        # The OGC conformance validator for `tests/test_ogc_conformance_local.py`
        # in the `dev` group, which these sessions do not install.
        "ogcapi-registry==0.6.1",
        # The generator that tests/test_generate_api_reference.py imports.
        "mkdocs-openapi>=0.3.3",
        # ty as locked in uv.lock: some of its rules changed name after the 1.0.0 release
        "ty==0.0.94",
        "pytest",
        "schemathesis>=4.26",
        "pytest-asyncio",
        # Mirror the `tests` session test deps so ty can resolve imports
        # in tests/test_mcp_oauth_e2e.py (pytest-iam pulls in portpicker).
        "pytest-iam",
        "faker",
        # The `geoparquet` extra: the suite imports the provider directly,
        # so both lanes need the engine and obstore's fsspec layer (the
        # bridge DuckDB reads bucket URLs through).
        "duckdb>=2.1.0.dev0,<3",
        # obstore ships the fsspec adapter module but declares neither an
        # `fsspec` extra nor the dependency, so name it explicitly.
        "fsspec>=2024.6",
        # The pmtiles extra (ADR-0011): pure Python, named for the unlocked lanes.
        "pmtiles>=3.7,<4",
        # The edr-xpublish extra, pinned as in pyproject.toml.
        "xpublish-edr==0.12.1",
        "xarray>=2025.8",
        # Pillow decodes PNGs in the map tests; the locked lanes get it from the dev group.
        "pillow>=11",
        # The bucket end-to-end tests import boto3 against a local S3
        # (ministack). Both live in the `dev` group, which the locked
        # install brings along and this unlocked list did not — so `ty`
        # resolved on develop and failed everywhere else.
        "ministack>=1.5,<2",
        "boto3>=1.35",
        # The blocking-call guard (ADR-0010) lives in the `dev` group;
        # the unlocked lanes need it by name.
        "blockbuster>=1.5,<2",
        # The mapli extra: app/provider/mapli.py imports mapli at module level.
        # ty only reads its stubs, so the EGL it loads at runtime is not needed.
        "mapli>=0.5.0; sys_platform == 'linux'",
    )
    session.run("ty", *args)


@session(python=python_versions)
def tests(session: Session) -> None:
    """Run the test suite."""
    _install_project(session)
    session.install(
        # The OGC conformance validator for `tests/test_ogc_conformance_local.py`
        # in the `dev` group, which these sessions do not install.
        "ogcapi-registry==0.6.1",
        # The generator that tests/test_generate_api_reference.py imports.
        "mkdocs-openapi>=0.3.3",
        "coverage[toml]",
        "pytest",
        "pygments",
        "schemathesis>=4.26",
        "pytest-asyncio",
        "pytest-iam",
        "faker",
        # The `geoparquet` extra: the suite imports the provider directly,
        # so both lanes need the engine and obstore's fsspec layer (the
        # bridge DuckDB reads bucket URLs through).
        "duckdb>=2.1.0.dev0,<3",
        # obstore ships the fsspec adapter module but declares neither an
        # `fsspec` extra nor the dependency, so name it explicitly.
        "fsspec>=2024.6",
        # The pmtiles extra (ADR-0011): pure Python, named for the unlocked lanes.
        "pmtiles>=3.7,<4",
        # The edr-xpublish extra, pinned as in pyproject.toml.
        "xpublish-edr==0.12.1",
        "xarray>=2025.8",
        # Pillow decodes PNGs in the map tests; the locked lanes get it from the dev group.
        "pillow>=11",
        # Local S3 for the bucket end-to-end tests (see the `dev` group);
        # without these the unlocked lane silently skips them.
        "ministack>=1.5,<2",
        "boto3>=1.35",
        # The blocking-call guard (ADR-0010) lives in the `dev` group;
        # the unlocked lanes need it by name.
        "blockbuster>=1.5,<2",
        # The mapli extra: the demo configuration has a mapli collection, so
        # building its OpenAPI document imports mapli. Where EGL can draw, the
        # mapli renderer tests run too.
        "mapli>=0.5.0; sys_platform == 'linux'",
    )
    try:
        session.run("coverage", "run", "--parallel", "-m", "pytest", *session.posargs)
    finally:
        if session.interactive:
            session.notify("coverage", posargs=[])


@session
def coverage(session: Session) -> None:
    """Produce the coverage report."""
    args = session.posargs or ["report"]

    session.install("coverage[toml]")

    if not session.posargs and any(Path().glob(".coverage.*")):
        session.run("coverage", "combine")

    session.run("coverage", *args)


@session(python=python_versions)
def typeguard(session: Session) -> None:
    """Runtime type checking using Typeguard."""
    _install_project(session)
    session.install(
        # The OGC conformance validator for `tests/test_ogc_conformance_local.py`
        # in the `dev` group, which these sessions do not install.
        "ogcapi-registry==0.6.1",
        # The generator that tests/test_generate_api_reference.py imports.
        "mkdocs-openapi>=0.3.3",
        "pytest",
        "typeguard",
        "pygments",
        "schemathesis>=4.26",
        "pytest-asyncio",
        "pytest-iam",
        "faker",
        # The `geoparquet` extra: the suite imports the provider directly,
        # so both lanes need the engine and obstore's fsspec layer (the
        # bridge DuckDB reads bucket URLs through).
        "duckdb>=2.1.0.dev0,<3",
        # obstore ships the fsspec adapter module but declares neither an
        # `fsspec` extra nor the dependency, so name it explicitly.
        "fsspec>=2024.6",
        # The pmtiles extra (ADR-0011): pure Python, named for the unlocked lanes.
        "pmtiles>=3.7,<4",
        # The edr-xpublish extra, pinned as in pyproject.toml.
        "xpublish-edr==0.12.1",
        "xarray>=2025.8",
        # Pillow decodes PNGs in the map tests; the locked lanes get it from the dev group.
        "pillow>=11",
        # Local S3 for the bucket end-to-end tests (see the `dev` group);
        # without these the unlocked lane silently skips them.
        "ministack>=1.5,<2",
        "boto3>=1.35",
        # The blocking-call guard (ADR-0010) lives in the `dev` group;
        # the unlocked lanes need it by name.
        "blockbuster>=1.5,<2",
        # The mapli extra: the demo configuration has a mapli collection, so
        # building its OpenAPI document imports mapli. Where EGL can draw, the
        # mapli renderer tests run too.
        "mapli>=0.5.0; sys_platform == 'linux'",
    )
    session.run("pytest", f"--typeguard-packages={package}", *session.posargs)


@session(python=python_versions)
def maps(session: Session) -> None:
    """Run the tests that draw with MapLibre Native, through mlnative and mapli (Linux)."""
    session.run_install(
        "uv",
        "sync",
        "--group",
        "maps",
        "--extra",
        "pmtiles",
        "--extra",
        "mapli",
        env={"UV_PROJECT_ENVIRONMENT": session.virtualenv.location},
    )
    session.run("pytest", "-m", "renderer", "-rs", *session.posargs)


@session(python=python_versions)
def conformance(session: Session) -> None:
    """Validate the responses against the official OGC schemas."""
    # The demo configuration names the GeoParquet, PMTiles and mapli
    # providers, and its OpenAPI document cannot be built without them.
    session.run_install(
        "uv",
        "sync",
        "--group",
        "conformance",
        "--extra",
        "geoparquet",
        "--extra",
        "pmtiles",
        "--extra",
        "mapli",
        env={"UV_PROJECT_ENVIRONMENT": session.virtualenv.location},
    )
    session.run("pytest", "tests/conformance", "-rs", *session.posargs)


@session(python=["3.11", "3.12"])
def portolan(session: Session) -> None:
    """Run the tests of the package that ingests Portolan catalogs."""
    # The package supports Python 3.11 for the users of portolan-cli, so its
    # lane runs there as well; fastgeoapi itself needs 3.12.
    session.install(
        # With its Pydantic models, so their round trip runs on both Pythons.
        "./packages/fastgeoapi-portolan[models]",
        # The plugin tests run the command through portolan-cli. Its command
        # plugins exist only on its main branch, so the session installs a
        # commit from there until a release ships them.
        "portolan-cli @ git+https://github.com/portolan-sdi/portolan-cli@eaca65b1576b7a1f1808a6d0c5b5a7ac1bdbd3c7",
        "pytest",
        "pytest-asyncio",
        "ministack>=1.5,<2",
        "boto3>=1.35",
        "duckdb>=1.5,<2",
        # The reference reader reads back the file index the ingest writes.
        "stac-geoparquet>=0.8,<0.9",
        "pyarrow>=17",
    )
    session.chdir("packages/fastgeoapi-portolan")
    session.run("pytest", *session.posargs)


@session(name="portolan-rashid", python=["3.11", "3.12"])
def portolan_rashid(session: Session) -> None:
    """Check the conformance kit against rashid, the Portolan validator."""
    # portolan-cli 0.8 pins rashid below 0.2, and the schemas come from 0.4,
    # so the comparison runs without portolan-cli.
    session.install(
        "./packages/fastgeoapi-portolan", "rashid>=0.4,<0.5", "pytest", "pytest-asyncio"
    )
    session.chdir("packages/fastgeoapi-portolan")
    session.run("pytest", "tests/test_rashid_agreement.py", *session.posargs)


@session(python=python_versions)
def xdoctest(session: Session) -> None:
    """Run examples with xdoctest."""
    if session.posargs:
        args = [package, *session.posargs]
    else:
        args = [f"--modname={package}", "--command=all"]
        if "FORCE_COLOR" in os.environ:
            args.append("--colored=1")

    _install_project(session)
    session.install("xdoctest[colors]")
    session.run("python", "-m", "xdoctest", *args)


#: What the documentation needs, beyond the project itself. Zensical
#: replaced Material for MkDocs and most of its plugins with settings of
#: its own; what is left is the API reference handler and the terminal
#: animation, both of which it reads as extensions.
DOCS_DEPENDENCIES = (
    "zensical>=0.0.58",
    "mkdocstrings-python",
    "termynal",
    # Its generator writes the API reference pages; Zensical does not run it as a plugin.
    "mkdocs-openapi>=0.3.3",
)


@session(name="docs-build", python="3.12")
def docs_build(session: Session) -> None:
    """Build the documentation."""
    # `--strict` makes a warning a failure. The site builds clean, so
    # the only thing this can catch is something newly broken — a link
    # that no longer resolves being the usual one.
    args = session.posargs or ["--strict"]

    _install_project(session)
    session.install(*DOCS_DEPENDENCIES)

    build_dir = Path("docs_build", "site")
    if build_dir.exists():
        shutil.rmtree(build_dir)

    session.run("python", "scripts/generate_api_reference.py")
    session.run("python", "-m", "zensical", "build", *args)


@session(python="3.12")
def docs(session: Session) -> None:
    """Build and serve the documentation with live reloading on file changes."""
    args = session.posargs
    _install_project(session)
    session.install(*DOCS_DEPENDENCIES)

    build_dir = Path("docs_build", "site")
    if build_dir.exists():
        shutil.rmtree(build_dir)

    session.run("python", "scripts/generate_api_reference.py")
    session.run("python", "-m", "zensical", "serve", *args)

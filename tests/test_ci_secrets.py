"""The workflows hand a credential only to the steps that use it."""

from pathlib import Path

import pytest
import yaml

_WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"

# The release job pushes its tag with the token the checkout leaves behind.
_PUSHES_WITH_GIT = {("release.yml", "release")}


def _read_checkouts() -> list[tuple[str, str, dict]]:
    """Return the file, the job and the options of every checkout step."""
    return [
        (path.name, job_id, step.get("with", {}))
        for path in sorted(_WORKFLOWS.glob("*.y*ml"))
        for job_id, job in yaml.safe_load(path.read_text())["jobs"].items()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("actions/checkout@")
    ]


_CHECKOUTS = _read_checkouts()


def test_only_the_safety_session_sees_its_api_key():
    # Every session installs packages from PyPI, and a bad one must not read the key.
    workflow = yaml.safe_load((_WORKFLOWS / "tests.yml").read_text())

    assert workflow["jobs"]["tests"]["env"]["SAFETY_API_KEY"] == (
        "${{ matrix.session == 'safety' && secrets.SAFETY_API_KEY || '' }}"
    )


@pytest.mark.parametrize(
    ("workflow", "job", "options"), _CHECKOUTS, ids=[f"{name}-{job}" for name, job, _ in _CHECKOUTS]
)
def test_a_checkout_keeps_the_token_only_to_push(workflow, job, options):
    # By default the checkout leaves the job's token where every later step can read it.
    keeps_the_token = options.get("persist-credentials", True)

    assert keeps_the_token is ((workflow, job) in _PUSHES_WITH_GIT)

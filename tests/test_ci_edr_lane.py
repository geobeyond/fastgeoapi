"""The nox sessions that check the code install the xpublish-edr provider's extra."""

import tomllib
from pathlib import Path

import pytest

from tests.noxfile_source import read_literal_arguments


def _read_extra() -> list[str]:
    document = tomllib.loads(Path("pyproject.toml").read_text())
    return document["project"]["optional-dependencies"]["edr-xpublish"]


def test_the_locked_install_syncs_the_edr_xpublish_extra():
    assert "edr-xpublish" in read_literal_arguments("_install_project", "session.run_install")


@pytest.mark.parametrize("session", ["ty", "tests", "typeguard"])
def test_the_unlocked_sessions_install_the_extra_as_pinned(session):
    installed = read_literal_arguments(session, "session.install")

    assert set(_read_extra()) <= set(installed)

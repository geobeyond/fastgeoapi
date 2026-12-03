"""The nox sessions that check the code install the xpublish-edr provider's extra."""

import ast
from pathlib import Path

import pytest


def _read_function(name: str) -> str:
    # Parsed, not run: running the noxfile imports nox, which the unlocked
    # lanes on main do not install.
    source = Path("noxfile.py").read_text()
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"noxfile.py has no function {name}")


def test_the_locked_install_syncs_the_edr_xpublish_extra():
    assert '"edr-xpublish"' in _read_function("_install_project")


@pytest.mark.parametrize("session", ["ty", "tests", "typeguard"])
def test_the_unlocked_sessions_install_xpublish_edr_and_xarray(session):
    body = _read_function(session)

    assert '"xpublish-edr==' in body
    assert '"xarray>=' in body

"""Test that every OWASP check the CI relaxes is explained to operators."""

import ast
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parent.parent
_PAGE = _ROOT / "docs" / "operators" / "explanation" / "security-model.md"


def _read_ignored_zap_rules() -> list[str]:
    """Return the ids of the ZAP rules the scan ignores."""
    lines = (_ROOT / ".zap" / "rules.tsv").read_text().splitlines()
    return [line.split("\t")[0] for line in lines if line.strip()]


def _read_relaxed_openlint_rules() -> list[str]:
    """Return the OWASP rules the document lint turns into warnings."""
    config = yaml.safe_load((_ROOT / ".openlint.owasp-top-10.yaml").read_text())
    return list(config["rules"])


def _read_accepted_openlint_errors() -> list[str]:
    """Return the OWASP errors the document gate accepts."""
    tree = ast.parse((_ROOT / ".github" / "scripts" / "owasp_gate.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "ACCEPTED":
            return [key.value for key in node.value.keys]
    raise AssertionError("owasp_gate.py has no ACCEPTED mapping")


_RELAXED = (
    _read_ignored_zap_rules() + _read_relaxed_openlint_rules() + _read_accepted_openlint_errors()
)


@pytest.mark.parametrize("rule", _RELAXED)
def test_a_relaxed_rule_is_explained(rule: str) -> None:
    """A rule the CI no longer enforces has its reason on the security page."""
    assert f"`{rule}`" in _PAGE.read_text()

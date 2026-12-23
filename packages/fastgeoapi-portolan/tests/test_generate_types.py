"""The type generator reads every remote ``$ref`` of the bundled schemas from a local copy."""

import importlib.util
import json
import re
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts" / "generate_types.py"
SCHEMAS = Path(__file__).parent.parent / "fastgeoapi_portolan" / "catalog" / "schemas"
REMOTE = re.compile(r"^https?://(?P<path>[^#]+)")


def _load_script():
    spec = importlib.util.spec_from_file_location("generate_types", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _remote_refs(node) -> set[str]:
    if isinstance(node, dict):
        found = {
            match["path"]
            for key, value in node.items()
            if key == "$ref" and isinstance(value, str) and (match := REMOTE.match(value))
        }
        return found.union(*(_remote_refs(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(_remote_refs(value) for value in node))
    return set()


def test_every_remote_ref_of_the_bundle_has_a_local_copy(tmp_path):
    generate_types = _load_script()
    generate_types.copy_local_refs(tmp_path)

    refs = set().union(
        *(_remote_refs(json.loads(path.read_text())) for path in SCHEMAS.rglob("*.json"))
    )

    assert refs
    missing = [
        ref
        for ref in sorted(refs)
        if not (tmp_path / ref).is_file() and not (tmp_path / f"{ref}.json").is_file()
    ]
    assert not missing, missing

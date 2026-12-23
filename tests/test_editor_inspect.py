"""What the editor can tell an operator about a configuration.

Three questions, three answers, all without HTTP so they can be tested
and reused (the CLI and a CI check want them too):

- is the document I am editing well formed?
- is what will actually run well formed?
- does it build?

The distinction between the first two is not pedantry. The document an
operator edits carries `${VAR}` placeholders; the one that runs has them
resolved. `port: ${PORT}` is a string where the schema wants an integer,
so validating the source as if it were the effective form would report a
false error on a perfectly good deployment — and push whoever reads it
to hardcode what was parameterised on purpose.
"""

from pathlib import Path

import pytest
import yaml

from fastgeoapi.editor.inspect import (
    dry_run,
    validate_effective,
    validate_source,
    validation_problems,
)

SOURCE = Path("pygeoapi-config.yml").read_text()
TEST_SOURCE = Path("tests/data/pygeoapi-config.yml").read_text()


def test_source_validation_accepts_placeholders():
    """The shipped document validates as a source, placeholders and all."""
    outcome = validate_source(SOURCE)

    assert outcome.ok, outcome.problems


def test_source_validation_still_catches_real_mistakes():
    """Forgiving placeholders must not mean forgiving everything."""
    broken = SOURCE.replace("resources:", "resources: [oops]\nunused:", 1)

    outcome = validate_source(broken)

    assert not outcome.ok
    assert any("resources" in problem for problem in outcome.problems), outcome.problems


def test_effective_validation_reports_the_variables_it_used(monkeypatch):
    """An outcome nobody can reproduce is not an outcome.

    The effective form depends on the environment doing the resolving —
    the editor's, not the deployment's. Saying which values were
    substituted is what lets a reader tell the two apart.
    """
    monkeypatch.setenv("PORT", "5000")

    outcome = validate_effective(SOURCE)

    assert outcome.ok, outcome.problems
    assert outcome.variables.get("PORT") == "5000", outcome.variables


def test_effective_validation_names_the_missing_variable(monkeypatch):
    """A placeholder with nothing behind it is a configuration problem."""
    monkeypatch.delenv("PORT", raising=False)

    outcome = validate_effective(SOURCE)

    assert not outcome.ok
    assert any("PORT" in problem for problem in outcome.problems), outcome.problems


def test_dry_run_reports_what_was_built():
    """Green has to say what it means: which collections stood up."""
    outcome = dry_run(TEST_SOURCE)

    assert outcome.ok, outcome.problems
    assert {"obs", "lakes"} <= set(outcome.collections), outcome.collections


def test_dry_run_names_the_provider_that_fails():
    """The message an operator can act on names the resource, not the trace.

    A provider pointing at something unreadable is the most common way a
    configuration that validates still does not work — and the reason a
    dry-run earns its place beside validation.
    """
    broken = TEST_SOURCE.replace(
        "data: tests/data/ne_110m_lakes.geojson",
        "data: tests/data/does-not-exist.geojson",
        1,
    )

    outcome = dry_run(broken)

    assert not outcome.ok
    assert any("lakes" in problem for problem in outcome.problems), outcome.problems


def test_dry_run_says_which_environment_it_used():
    """It answers "does this build here", never "will this work there".

    The build uses the editor's environment and credentials, not the
    deployment's. An outcome that hides that invites reading a green as
    a guarantee it cannot give.
    """
    outcome = dry_run(TEST_SOURCE)

    assert outcome.variables, "the substituted variables belong in the outcome"


@pytest.mark.parametrize("bad", ["resources: [", "\tnot yaml at all"])
def test_unparseable_input_is_a_problem_not_a_crash(bad):
    """Someone is editing: half-written documents are the normal case."""
    outcome = validate_source(bad)

    assert not outcome.ok
    assert outcome.problems


def _with_view(view) -> str:
    document = yaml.safe_load(SOURCE)
    name = next(
        name
        for name, resource in document["resources"].items()
        if resource.get("type") == "collection"
    )
    document["resources"][name]["view"] = view
    return yaml.safe_dump(document, sort_keys=False)


def test_a_view_off_the_map_is_refused_in_the_source_and_in_what_runs(monkeypatch):
    monkeypatch.setenv("PORT", "5000")
    text = _with_view({"center": [200, 0], "zoom": 3})

    for outcome in (validate_source(text), validate_effective(text)):
        assert not outcome.ok
        assert any(".view.center.0" in problem for problem in outcome.problems), outcome.problems


def test_a_view_zoom_left_to_a_placeholder_is_fine_in_the_source():
    outcome = validate_source(_with_view({"center": [12.5, 41.9], "zoom": "${ZOOM}"}))

    assert outcome.ok, outcome.problems


def _with_map_queue(tmp_path, queue) -> str:
    from tests.maps_fixtures import map_provider
    from tests.pmtiles_fixtures import TILE_BYTES, write_archive
    from tests.test_tiles_async_route import _collection

    archive = write_archive(tmp_path / "roads.pmtiles", {(0, 0, 0): TILE_BYTES(0, 0, 0)})
    document = yaml.safe_load(SOURCE)
    document["resources"]["roads"] = _collection("Roads", [map_provider(archive, queue=queue)])
    return yaml.safe_dump(document, sort_keys=False)


def test_a_map_option_left_to_a_placeholder_is_fine_in_the_source_and_resolved(
    monkeypatch, tmp_path
):
    """A native map provider is built to check it, so it must not see ``${VAR}``."""
    text = _with_map_queue(tmp_path, "${MAP_QUEUE}")
    monkeypatch.setenv("PORT", "5000")
    monkeypatch.setenv("MAP_QUEUE", "4")

    for outcome in (validate_source(text), validate_effective(text)):
        assert outcome.ok, outcome.problems


def test_a_map_provider_that_cannot_be_built_is_a_problem(tmp_path):
    outcome = validate_source(_with_map_queue(tmp_path, "many"))

    assert not outcome.ok
    assert any("resources.roads.providers.0" in p for p in outcome.problems), outcome.problems


def test_a_map_provider_under_the_old_package_name_is_checked_too(tmp_path):
    text = _with_map_queue(tmp_path, "many").replace(
        "fastgeoapi.provider.maplibre.MapLibreMapProvider",
        "app.provider.maplibre.MapLibreMapProvider",
    )

    outcome = validate_source(text)

    assert not outcome.ok
    assert any("resources.roads.providers.0" in p for p in outcome.problems), outcome.problems


def test_validation_problems_are_those_of_the_first_failing_check(monkeypatch):
    """The editor's save rule, for the commands that write a document."""
    monkeypatch.setenv("PORT", "5000")
    monkeypatch.delenv("FASTGEOAPI_TEST_UNSET", raising=False)
    unset = SOURCE.replace("${PORT}", "${FASTGEOAPI_TEST_UNSET}", 1)
    # Broken as written and unresolvable: the source check speaks first.
    broken = unset.replace("resources:", "resources: [oops]\nunused:", 1)

    assert validation_problems(broken) == validate_source(broken).problems
    assert any("resources" in problem for problem in validation_problems(broken))
    assert validation_problems(unset) == [
        "${FASTGEOAPI_TEST_UNSET} has no value in this environment"
    ]
    assert validation_problems(SOURCE) == []

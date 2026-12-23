"""The configuration reference page the model generator writes."""

from scripts.generate_config_models import _render_reference


def test_the_reference_page_keeps_its_icon():
    page = _render_reference({"properties": {}}, "0.0.0")

    assert page.startswith("---\nicon: material/format-list-bulleted-type\n---\n\n")
    assert "# :material-format-list-bulleted-type: Configuration reference\n" in page

"""The sessions that generate and check the config models pin one exact generator.

The check exists to notice a change in pygeoapi's schema. With a range, a
generator release that only rewrites the same models in another form fails
it as well, on branches that touch nothing of the kind.
"""

import re

from tests.noxfile_source import read_literal_arguments

GENERATOR = re.compile(r"^datamodel-code-generator==\d+\.\d+\.\d+$")


def test_both_sessions_pin_the_same_exact_generator():
    pins = [
        requirement
        for session in ("models", "models_check")
        for requirement in read_literal_arguments(session, "session.install")
        if requirement.startswith("datamodel-code-generator")
    ]

    assert len(pins) == 2, pins
    assert all(GENERATOR.match(pin) for pin in pins), pins
    assert pins[0] == pins[1], pins

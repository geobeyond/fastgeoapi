"""The parts of a ``WWW-Authenticate`` challenge the schemes share."""


def format_realm(realm: str) -> str:
    """Format the ``realm`` parameter of a challenge.

    Parameters
    ----------
    realm
        The protection space, usually a URL.

    Returns
    -------
    str
        ``realm="<realm>"`` without the quotes and backslashes of the
        value, which a quoted string may not hold unescaped (RFC 9110,
        section 5.6.4).
    """
    return f'realm="{realm.translate({34: None, 92: None})}"'

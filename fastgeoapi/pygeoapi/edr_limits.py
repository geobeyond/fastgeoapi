"""The server's limit on the values of an EDR answer.

The server's limit comes from the settings. A collection's provider may
lower it, never raise it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pygeoapi import plugin as pygeoapi_plugin
from pygeoapi.provider.base import ProviderGenericError, ProviderTypeError

from fastgeoapi.config.logging import create_logger
from fastgeoapi.interfaces.providers import EdrCapabilities, EdrLimits
from fastgeoapi.pygeoapi.edr_contract import iter_native_edr_definitions

if TYPE_CHECKING:
    from fastgeoapi.config.app import DevConfig, ProdConfig

logger = create_logger(__name__)

# The default of FASTGEOAPI_EDR_MAX_VALUES, for when fastgeoapi's settings
# cannot be built.
_DEFAULT_SERVER_EDR_MAX_VALUES = 1_000_000


def get_server_edr_limit(settings: DevConfig | ProdConfig | None) -> int:
    """Get the server's largest answer from fastgeoapi's settings.

    Parameters
    ----------
    settings
        fastgeoapi's settings; None takes those of the running server, or
        their defaults when they cannot be built.

    Returns
    -------
    int
        The most values one EDR query may return.
    """
    if settings is None:
        # Imported here: building the settings needs a configured fastgeoapi,
        # and the document is also built by tools that only have pygeoapi.
        try:
            from fastgeoapi.config.app import configuration
        except (ImportError, ValueError):
            return _DEFAULT_SERVER_EDR_MAX_VALUES
        if configuration is None:
            return _DEFAULT_SERVER_EDR_MAX_VALUES
        settings = configuration
    return settings.FASTGEOAPI_EDR_MAX_VALUES


def clamp_edr_limit(provider_limits: EdrLimits, max_values: int) -> int:
    """Clamp a provider's limit to the server's.

    Parameters
    ----------
    provider_limits
        The limit the collection's provider declares.
    max_values
        The server's limit.

    Returns
    -------
    int
        The smaller of the two; the server's when the provider sets none.
    """
    if provider_limits.max_values is None:
        return max_values
    return min(provider_limits.max_values, max_values)


def collect_native_edr_capabilities(config: dict[str, Any]) -> dict[str, EdrCapabilities]:
    """Collect the capabilities of every native EDR provider.

    Parameters
    ----------
    config
        The pygeoapi configuration.

    Returns
    -------
    dict of str to EdrCapabilities
        The capabilities by collection name. A provider that does not load,
        or does not declare capabilities, is left out.
    """
    found: dict[str, EdrCapabilities] = {}
    for name, _, definition, _ in iter_native_edr_definitions(config):
        try:
            provider = pygeoapi_plugin.load_plugin("provider", definition)
        except (KeyError, ProviderTypeError, ProviderGenericError):
            continue
        capabilities = getattr(provider, "capabilities", None)
        if isinstance(capabilities, EdrCapabilities):
            found[name] = capabilities
    return found


def collect_native_edr_limits(config: dict[str, Any], max_values: int) -> dict[str, int]:
    """Collect the limit of every native EDR provider, clamped to the server's.

    A collection whose provider asks for more than the server allows is
    logged once, with what it asked and what it gets.

    Parameters
    ----------
    config
        The pygeoapi configuration.
    max_values
        The server's limit on the values of an answer.

    Returns
    -------
    dict of str to int
        The most values one query may return, by collection name. A provider
        that does not load is left out.
    """
    limits: dict[str, int] = {}
    for name, _, definition, _ in iter_native_edr_definitions(config):
        try:
            provider = pygeoapi_plugin.load_plugin("provider", definition)
        except (KeyError, ProviderTypeError, ProviderGenericError):
            continue
        own = getattr(provider, "limits", None)
        if not isinstance(own, EdrLimits):
            continue
        cut = clamp_edr_limit(own, max_values)
        if own.max_values is not None and cut != own.max_values:
            logger.warning(f"{name}: answers up to {own.max_values} values asked, {cut} served")
        limits[name] = cut
    return limits

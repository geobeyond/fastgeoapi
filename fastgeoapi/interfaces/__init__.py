"""Interfaces module for fastgeoapi.

This module contains Protocol definitions for dependency injection
and loose coupling throughout the application.
"""

from fastgeoapi.interfaces.conformance import (
    FeatureRecordConformance,
    GenericConformance,
)
from fastgeoapi.interfaces.http_client import AsyncHTTPClient
from fastgeoapi.interfaces.providers import (
    AsyncFeatureProvider,
    AsyncMapProvider,
    AsyncTileProvider,
    MapFormat,
)

__all__ = [
    "AsyncFeatureProvider",
    "AsyncHTTPClient",
    "AsyncMapProvider",
    "AsyncTileProvider",
    "FeatureRecordConformance",
    "GenericConformance",
    "MapFormat",
]

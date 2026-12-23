"""App exceptions for frontend module."""

from fastgeoapi.config.logging import create_logger
from fastgeoapi.utils.app_exceptions import AppException

logger = create_logger(__name__)


logger.debug([e for e in dir(AppException) if "__" not in e])

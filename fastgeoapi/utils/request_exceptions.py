"""Request exceptions module."""

from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.status import HTTP_422_UNPROCESSABLE_CONTENT


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Answer an HTTP exception with its detail as JSON.

    The response keeps the headers the exception carries, such as the
    ``Allow`` of a 405 (RFC 9110, section 15.5.6).

    Parameters
    ----------
    request
        The request that raised the exception.
    exc
        The exception to answer.

    Returns
    -------
    JSONResponse
        ``{"detail": ...}`` with the status and the headers of ``exc``.
    """
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


async def request_validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Handle validation exception result."""
    return JSONResponse(
        status_code=HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": jsonable_encoder(exc.errors())},
    )

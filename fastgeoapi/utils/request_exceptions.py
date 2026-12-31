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
    """Answer a request that fails validation with its errors as JSON.

    Parameters
    ----------
    request
        The request that failed validation.
    exc
        The validation error with the list of failures.

    Returns
    -------
    JSONResponse
        A 422 with ``{"detail": [...]}``, one entry per failure. The
        entries leave out the submitted value, so a secret sent in the
        wrong field is not echoed back.
    """
    errors = [
        {key: value for key, value in error.items() if key != "input"} for error in exc.errors()
    ]
    return JSONResponse(
        status_code=HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": jsonable_encoder(errors)},
    )

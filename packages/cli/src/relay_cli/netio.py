"""HTTP calls to the sign-in service: no redirects, and a cap on how much is read."""

import httpx2

TIMEOUT_SECONDS = 10
MAX_BODY_BYTES = 65536


class TooLargeError(ValueError):
    """The response body went past the cap."""


def request(
    method: str, url: str, form: dict[str, str] | None = None, limit: int = MAX_BODY_BYTES
) -> tuple[int, bytes]:
    """Send one request and return the status and body; raises ConnectionError or TooLargeError."""
    try:
        with httpx2.stream(
            method,
            url,
            data=form,
            headers={"Accept": "application/json"},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as response:
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > limit:
                    raise TooLargeError(f"the response from {url} is larger than {limit} bytes")
            return response.status_code, bytes(body)
    except (httpx2.HTTPError, httpx2.InvalidURL) as error:
        raise ConnectionError(str(error)) from None

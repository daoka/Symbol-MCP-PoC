"""Bounded HTTP I/O shared by Symbol REST and Vault."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from .policy import Rejected, check

HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)
REQUEST_TIMEOUT = 10.0
MAX_RESPONSE_BYTES = 1024 * 1024


class _RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


def cookie_jar():
    return CookieJar(policy=_RejectCookies())


@asynccontextmanager
async def stream(client, method, path, *, deadline=None, **kwargs):
    loop = asyncio.get_running_loop()
    end = loop.time() + REQUEST_TIMEOUT
    if deadline is not None:
        end = min(end, deadline)
    async with asyncio.timeout_at(end):
        if loop.time() >= end:
            raise TimeoutError
        async with client.stream(
            method, path, headers={"Accept-Encoding": "identity"}, follow_redirects=False, **kwargs
        ) as response:
            if loop.time() >= end:
                raise TimeoutError
            yield response
        # Buffered data and synchronous decoding need not yield to the timeout callback.
        if loop.time() >= end:
            raise TimeoutError


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        check(key not in result, "Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise Rejected("Invalid JSON constant")


async def read_json(response, error="Invalid JSON response"):
    encoding = response.headers.get("content-encoding", "identity")
    check(encoding.lower() == "identity", "Unsupported response encoding")
    length = response.headers.get("content-length")
    if length is not None:
        check(re.fullmatch("[0-9]{1,20}", length), "Invalid Content-Length")
        check(int(length) <= MAX_RESPONSE_BYTES, "Response too large")

    content = bytearray()
    async for chunk in response.aiter_raw():
        check(len(chunk) <= MAX_RESPONSE_BYTES - len(content), "Response too large")
        content.extend(chunk)
    try:
        return json.loads(
            content.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except Rejected:
        raise
    except (ValueError, RecursionError):
        raise Rejected(error) from None

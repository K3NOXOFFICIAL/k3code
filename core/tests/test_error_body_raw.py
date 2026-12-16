"""#505: a non-JSON error body (HTML or plain text from a relay) survives as the message + body["raw"]."""

from __future__ import annotations

import httpx
import pytest

from k3code.providers.anthropic import _error_from_response as anthropic_error
from k3code.providers.base import strip_html
from k3code.providers.openai_compat import _error_from_response as openai_error

_HTML_502 = (
    "<html><head><title>502 Bad Gateway</title></head><body><h1>Bad Gateway</h1><p>upstream down</p></body></html>"
)


@pytest.mark.parametrize("error", (anthropic_error, openai_error))
@pytest.mark.asyncio
async def test_a_plain_text_body_becomes_the_message(error) -> None:
    response = httpx.Response(502, text="upstream connect error\n")
    err = await error(response)
    assert err.status_code == 502
    assert err.message == "upstream connect error"
    assert err.body["raw"] == "upstream connect error\n"


@pytest.mark.parametrize("error", (anthropic_error, openai_error))
@pytest.mark.asyncio
async def test_an_html_body_is_stripped_into_the_message(error) -> None:
    response = httpx.Response(504, text=_HTML_502)
    err = await error(response)
    assert err.status_code == 504
    assert "Bad Gateway" in err.message and "<" not in err.message
    assert err.body["raw"] == _HTML_502


@pytest.mark.parametrize("error", (anthropic_error, openai_error))
@pytest.mark.asyncio
async def test_a_json_body_keeps_working(error) -> None:
    response = httpx.Response(401, text='{"error":{"message":"invalid key","type":"auth"}}')
    err = await error(response)
    assert err.status_code == 401
    assert "invalid key" in err.message
    assert "raw" not in err.body


def test_strip_html_removes_script_bodies() -> None:
    assert strip_html("<html><script>var x=1<2</script> hello <b>world</b></html>") == "hello world"

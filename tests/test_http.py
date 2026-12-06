"""SafeHttp guardrails: SSRF, robots.txt, access refusals, bot challenges, limits, retries."""

from __future__ import annotations

import httpx
import pytest

from agentplat.core.errors import FetchBlocked, FetchError
from agentplat.core.http import SafeHttp
from agentplat.core.observability import Metrics


def client(handler, **kw) -> SafeHttp:  # type: ignore[no-untyped-def]
    c = SafeHttp(Metrics(), transport=httpx.MockTransport(handler), min_host_interval_s=0, **kw)
    return c


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://10.20.30.40:3001/api",
        "http://10.0.0.5/",
        "http://169.254.169.254/latest",
        "http://[::1]/",
        "file:///etc/passwd",
        "ftp://example.com/x",
    ],
)
def test_ssrf_and_scheme_guard(url: str) -> None:
    c = client(lambda r: httpx.Response(200, text="ok"))
    with pytest.raises(FetchBlocked):
        c.get(url)


def test_private_host_allowlist() -> None:
    c = client(lambda r: httpx.Response(200, text="ok"), allow_private_hosts={"10.20.30.40"})
    assert c.get("http://10.20.30.40:3001/api/agent/portfolio").status == 200


def test_robots_disallow_is_respected() -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /p/\n")
        return httpx.Response(200, text="page")

    c = client(handler)
    with pytest.raises(FetchBlocked) as e:
        c.get("https://shop.example/p/123", respect_robots=True)
    assert e.value.reason == "robots"
    assert c.get("https://shop.example/about", respect_robots=True).text == "page"


@pytest.mark.parametrize("code", [401, 403])
def test_access_refusal_blocks_without_retry(code: int) -> None:
    calls = []

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        return httpx.Response(code)

    with pytest.raises(FetchBlocked):
        client(handler).get("https://site.example/x")
    assert len(calls) == 1


def test_captcha_page_is_not_bypassed() -> None:
    c = client(lambda r: httpx.Response(200, text="<html>Please complete the CAPTCHA to continue</html>"))
    with pytest.raises(FetchBlocked) as e:
        c.get("https://shop.example/p", detect_captcha=True)
    assert e.value.reason == "captcha"


def test_429_without_short_retry_after_fails_fast() -> None:
    with pytest.raises(FetchError) as e:
        client(lambda r: httpx.Response(429, headers={"retry-after": "3600"})).get("https://x.example/")
    assert e.value.status == 429


def test_5xx_retried_then_succeeds() -> None:
    n = {"i": 0}

    def handler(r: httpx.Request) -> httpx.Response:
        n["i"] += 1
        return httpx.Response(503) if n["i"] < 3 else httpx.Response(200, text="ok")

    assert client(handler).get("https://x.example/").text == "ok"
    assert n["i"] == 3


def test_response_size_cap() -> None:
    with pytest.raises(FetchError, match="exceeds"):
        client(lambda r: httpx.Response(200, content=b"x" * 5000), max_bytes=1000).get("https://x.example/")


def test_redirect_to_private_address_is_blocked_before_request() -> None:
    seen: list[str] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r.url.host)
        if r.url.host == "x.example":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
        return httpx.Response(200, text="secret")

    with pytest.raises(FetchBlocked):
        client(handler).get("https://x.example/")
    assert seen == ["x.example"]  # the private target was never contacted


def test_public_redirect_is_followed() -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new"})
        return httpx.Response(200, text="moved")

    res = client(handler).get("https://x.example/old")
    assert res.text == "moved" and res.url.endswith("/new")

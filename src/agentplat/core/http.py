"""Outbound HTTP with the platform's guardrails built in.

* http(s) only, response size cap, connect/read timeouts.
* SSRF guard: hostnames resolving to private, loopback or link-local
  addresses are refused unless explicitly allow-listed (e.g. the Money app).
  This matters because ``/watch <url>`` lets a Slack user name a URL.
* robots.txt honoured when ``respect_robots`` is set (product pages).
* 401/403/CAPTCHA pages raise ``FetchBlocked`` and are never retried or
  worked around. 429 honours Retry-After only up to a short cap; otherwise
  the source is skipped this run.
* Polite per-host spacing and an honest User-Agent.
* Every call is a trace event and a Prometheus sample.
"""

from __future__ import annotations

import ipaddress
import random
import socket
import threading
import time
import urllib.robotparser
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from agentplat.core.errors import FetchBlocked, FetchError
from agentplat.core.observability import Metrics

if TYPE_CHECKING:
    from agentplat.core.agent import AgentContext

USER_AGENT = "agentplat/0.1 (personal, non-commercial; +https://github.com/abhigyanverma)"
CAPTCHA_MARKERS = ("captcha", "are you a robot", "unusual traffic", "cf-chl-", "verify you are human")


@dataclass
class FetchResult:
    url: str
    status: int
    text: str
    headers: dict[str, str]
    elapsed_ms: int

    def json(self) -> Any:
        import json

        return json.loads(self.text)


class SafeHttp:
    def __init__(
        self,
        metrics: Metrics,
        *,
        timeout_s: float = 20.0,
        max_bytes: int = 3_000_000,
        min_host_interval_s: float = 1.0,
        allow_private_hosts: set[str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.metrics = metrics
        self.max_bytes = max_bytes
        self.min_interval = min_host_interval_s
        self.allow_private = {h.lower() for h in (allow_private_hosts or set())}
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_s, connect=10.0),
            follow_redirects=False,  # redirects are followed manually so every hop is SSRF-checked
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-IN,en;q=0.8"},
            transport=transport,
        )
        self._last_hit: dict[str, float] = {}
        self._robots: dict[str, tuple[float, urllib.robotparser.RobotFileParser | None]] = {}
        self._lock = threading.Lock()
        # Tests run against mocked hosts; DNS checks are skipped when a transport is injected.
        self._check_dns = transport is None

    def close(self) -> None:
        self._client.close()

    # ---------------------------------------------------------------- guards
    def check_url(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FetchBlocked(f"refusing non-http(s) URL: {url[:100]}", "scheme")
        host = parts.hostname.lower()
        if host in self.allow_private:
            return host
        try:
            literal = ipaddress.ip_address(host)
            addrs = [literal]
        except ValueError:
            if not self._check_dns:
                return host
            try:
                infos = socket.getaddrinfo(host, None)
            except socket.gaierror as e:
                raise FetchError(f"DNS lookup failed for {host}: {e}") from e
            addrs = [ipaddress.ip_address(i[4][0]) for i in infos]
        for a in addrs:
            if a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast:
                raise FetchBlocked(f"{host} resolves to a non-public address", "ssrf")
        return host

    def robots_allows(self, url: str) -> bool:
        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        now = time.time()
        cached = self._robots.get(base)
        if not cached or now - cached[0] > 86400:
            rp: urllib.robotparser.RobotFileParser | None = urllib.robotparser.RobotFileParser()
            try:
                status, body, _, _ = self._fetch_following(base + "/robots.txt", None, None, parts.netloc)
                if status >= 400:
                    rp = None  # no robots.txt (or unreadable) -> allowed, per convention
                else:
                    assert rp is not None
                    rp.parse(body.splitlines())
            except (httpx.HTTPError, FetchError, FetchBlocked):
                rp = None
            self._robots[base] = (now, rp)
            cached = self._robots[base]
        parser = cached[1]
        return True if parser is None else parser.can_fetch(USER_AGENT, url)

    def _space(self, host: str) -> None:
        with self._lock:
            wait = self._last_hit.get(host, 0) + self.min_interval - time.monotonic()
            self._last_hit[host] = time.monotonic() + max(wait, 0)
        if wait > 0:
            time.sleep(wait)

    # ---------------------------------------------------------------- fetch
    def get(
        self,
        url: str,
        *,
        ctx: AgentContext | None = None,
        tool: str = "http",
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        respect_robots: bool = False,
        detect_captcha: bool = False,
        attempts: int = 3,
    ) -> FetchResult:
        host = self.check_url(url)
        if respect_robots and not self.robots_allows(url):
            self._record(ctx, tool, host, url, "robots", 0)
            raise FetchBlocked(f"robots.txt disallows {url}", "robots")
        last_err: Exception | None = None
        for attempt in range(1, attempts + 1):
            if ctx:
                ctx.check_deadline()
            self._space(host)
            start = time.monotonic()
            try:
                status, text, hdrs, final_url = self._fetch_following(url, params, headers, host)
            except httpx.TimeoutException as e:
                last_err = FetchError(f"timeout fetching {host}: {e}")
                self._record(ctx, tool, host, url, "timeout", int((time.monotonic() - start) * 1000))
                self._backoff(attempt)
                continue
            except httpx.HTTPError as e:
                last_err = FetchError(f"error fetching {host}: {e}")
                self._record(ctx, tool, host, url, "error", int((time.monotonic() - start) * 1000))
                self._backoff(attempt)
                continue
            elapsed = int((time.monotonic() - start) * 1000)
            self._record(ctx, tool, host, url, str(status), elapsed)
            if status in (401, 403):
                raise FetchBlocked(f"{host} refused access ({status})", f"http_{status}")
            if status == 429:
                retry_after = _retry_after(hdrs.get("retry-after"))
                if retry_after is not None and retry_after <= 10 and attempt < attempts:
                    time.sleep(retry_after)
                    continue
                raise FetchError(f"{host} rate-limited this client (429)", 429)
            if status >= 500:
                last_err = FetchError(f"{host} returned {status}", status)
                self._backoff(attempt)
                continue
            if status >= 400:
                raise FetchError(f"{host} returned {status}", status)
            if detect_captcha and any(m in text[:20000].lower() for m in CAPTCHA_MARKERS):
                raise FetchBlocked(f"{host} served a bot challenge; not bypassing", "captcha")
            if ctx:
                ctx.note_source(final_url)
            return FetchResult(final_url, status, text, hdrs, elapsed)
        assert last_err is not None
        raise last_err

    def _fetch_following(
        self, url: str, params: dict[str, Any] | None, headers: dict[str, str] | None, host: str
    ) -> tuple[int, str, dict[str, str], str]:
        current, hop_params = url, params
        for _ in range(6):
            with self._client.stream("GET", current, params=hop_params, headers=headers) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    nxt = str(resp.url.join(resp.headers["location"]))
                    self.check_url(nxt)  # validated BEFORE it is requested
                    current, hop_params = nxt, None
                    continue
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body.extend(chunk)
                    if len(body) > self.max_bytes:
                        raise FetchError(f"response from {host} exceeds {self.max_bytes} bytes")
                text = body.decode(resp.encoding or "utf-8", errors="replace")
                return resp.status_code, text, {k.lower(): v for k, v in resp.headers.items()}, str(resp.url)
        raise FetchError(f"too many redirects from {host}")

    def _backoff(self, attempt: int) -> None:
        time.sleep(min(8.0, 0.5 * 2 ** (attempt - 1)) * (0.5 + random.random()))

    def _record(
        self, ctx: AgentContext | None, tool: str, host: str, url: str, status: str, elapsed_ms: int
    ) -> None:
        self.metrics.http_requests.labels(tool, host, status).inc()
        if ctx:
            ctx.event(
                "http",
                f"GET {host}",
                "ok" if status.isdigit() and int(status) < 400 else "error",
                elapsed_ms,
                url=url[:500],
                http_status=status,
                tool=tool,
            )


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None

"""Network connectivity state machine for offline pause/resume.

States and their meaning (M2 task spec):

- ``ONLINE``: internet and all registered providers respond normally.
- ``DEGRADED``: internet responds but slowly (or the generic probe was flaky).
- ``PROVIDER_DOWN``: the internet works, but registered provider endpoints do
  not. One provider being down does NOT mean offline — it means "fail over".
- ``CAPTIVE``: an HTTP probe was redirected to a captive portal page.
- ``OFFLINE``: no usable internet connectivity: the generic probe fails and no provider endpoint answers its own
  probe (a provider that does answer, say on loopback or the LAN, keeps the state ``ONLINE``).

Signals: NetworkManager over ``nmcli`` (subprocess, degrade gracefully when
absent), a per-endpoint HTTP probe per registered provider base URL, and a
generic internet probe (HTTP 204 endpoint + TCP connect fallback), both
configurable. Polling uses backoff while unhealthy (5 s up to 60 s); a change
reported by NetworkManager triggers an immediate re-probe.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)


class NetState(Enum):
    """Network connectivity states."""

    ONLINE = "online"
    DEGRADED = "degraded"
    PROVIDER_DOWN = "provider_down"
    CAPTIVE = "captive"
    OFFLINE = "offline"

    @property
    def usable_for_llm(self) -> bool:
        """Whether provider traffic may sensibly go out in this state."""
        return self in (NetState.ONLINE, NetState.DEGRADED, NetState.PROVIDER_DOWN)


@dataclass
class ProviderProbeState:
    """Per-provider endpoint probe bookkeeping."""

    name: str
    base_url: str
    state: NetState = NetState.ONLINE
    last_ok: float = 0.0
    last_fail: float = 0.0
    consecutive_fails: int = 0
    #: The most recent probe got an answer (``state`` only turns PROVIDER_DOWN after several fails).
    answering: bool = False


@dataclass
class NetWatchConfig:
    """Knobs for the probes and the polling loop."""

    # Generic internet probes
    http_probe_url: str = "https://www.gstatic.com/generate_204"
    tcp_probe_host: str = "1.1.1.1"
    tcp_probe_port: int = 443

    http_timeout: float = 5.0
    tcp_timeout: float = 3.0

    # Polling: 60 s while healthy (#109: an idle daemon probed the internet and every provider each 5 s); an outage
    # is watched from 5 s, backing off toward 60 s while it lasts.
    base_interval: float = 5.0
    max_interval: float = 60.0
    backoff_factor: float = 2.0
    healthy_interval: float = 60.0

    # Per-provider probe: HEAD/GET against base_url + path with a short timeout.
    provider_probe_path: str = "/v1/models"
    provider_probe_timeout: float = 5.0
    provider_fail_threshold: int = 3  # consecutive fails → PROVIDER_DOWN

    # Latency above which the generic probe counts as DEGRADED.
    degraded_threshold_ms: float = 2000.0

    # NetworkManager polling (nmcli subprocess, lowest-cost signal source).
    nm_poll_interval: float = 2.0


# ── Probe secrets (injected; tests replace these with fakes) ─────────────


class InternetProbeResult:
    """Result of the generic internet probe."""

    __slots__ = ("ok", "latency_ms", "captive")

    def __init__(self, ok: bool, latency_ms: float | None = None, captive: bool = False) -> None:
        self.ok = ok
        self.latency_ms = latency_ms
        self.captive = captive


class HTTPProbe(Protocol):
    async def __call__(self, url: str, timeout: float) -> tuple[int, str, str]: ...


class ProviderHTTPProbe(Protocol):
    """Returns (status_code, body, final_url) or raises on transport failure."""

    async def __call__(self, base_url: str, timeout: float) -> tuple[int, str, str]: ...


ProbeHTTPStatus = tuple[int, str, str]


async def http_probe(url: str, timeout: float) -> ProbeHTTPStatus:
    """Default HTTP probe: GET with redirects followed, returns (status, body, final_url)."""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.get(url)
    return resp.status_code, resp.text, str(resp.url)


async def _tcp_probe(host: str, port: int, timeout: float) -> None:
    """Raw TCP connect check, used when HTTP is unreachable."""
    _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


# ── NetworkManager signal ────────────────────────────────────────────────


async def nmcli_state(timeout: float = 2.0) -> str | None:
    """Read NetworkManager's state via ``nmcli -t -f STATE general``; None if unavailable."""
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "nmcli",
            "-t",
            "-f",
            "STATE",
            "general",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode == 0:
            return stdout.decode().strip() or None
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001 - degrade gracefully
        logger.debug("nmcli probe failed: %s", e)
        return None
    finally:  # a timed-out or cancelled probe must not leave nmcli running
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 1.0)
    return None


# nmcli levels that mean "not connected" (from nmcli general state vocabulary)
_NM_BAD_LEAVE = {"disconnected", "asleep", "connecting", "connecting (deactivating)", "deactivating"}
_NM_PORTAL = {"portal", "limited"}


def _nm_verdict(state: str | None) -> str:
    """Collapse an nmcli state into ok / portal / bad / unknown."""
    if state is None:
        return "unknown"
    s = state.strip().lower()
    if s in _NM_BAD_LEAVE:
        return "bad"
    if s in _NM_PORTAL:
        return "portal"
    return "ok"


# ── NetWatch ─────────────────────────────────────────────────────────────


@dataclass
class _Probes:
    """Injectable probe functions, for tests."""

    internet: Callable[[NetWatchConfig], Awaitable[InternetProbeResult]]
    provider: Callable[[str, float], Awaitable[ProbeHTTPStatus]]
    nm_state: Callable[[], Awaitable[str | None]]


async def default_internet_probe(config: NetWatchConfig) -> InternetProbeResult:
    """Generic HTTP probe, falling back to a raw TCP connect.

    Captive-portal detection: the 204 endpoint must answer bare (204/empty).
    A redirect away from it, or a 200 with body content, or a portal keyword
    in the body all mean we are behind a captive portal.
    """
    start = time.monotonic()
    try:
        status, body, final_url = await http_probe(config.http_probe_url, config.http_timeout)
        latency = (time.monotonic() - start) * 1000
        redirected = final_url.rstrip("/") != config.http_probe_url.rstrip("/")
        # A 204 endpoint answering 200 with content, or bouncing elsewhere, is a portal.
        is_204_endpoint = "generate_204" in config.http_probe_url.lower()
        captive = (
            (redirected and is_204_endpoint)
            or (is_204_endpoint and status == 200 and body.strip())
            or any(k in body.lower() for k in ("captive portal", "wifi login", "sign in to"))
        )
        if captive:
            return InternetProbeResult(ok=False, latency_ms=latency, captive=True)
        return InternetProbeResult(ok=status < 500, latency_ms=latency, captive=False)
    except Exception:
        pass
    # HTTP failed: try raw TCP
    try:
        await _tcp_probe(config.tcp_probe_host, config.tcp_probe_port, config.tcp_timeout)
        return InternetProbeResult(ok=True, latency_ms=(time.monotonic() - start) * 1000)
    except Exception:
        return InternetProbeResult(ok=False)


def _default_provider_probe(base_url: str, timeout: float, path: str = "/v1/models") -> Awaitable[ProbeHTTPStatus]:
    base = base_url.rstrip("/")
    suffix = path if path.startswith("/") else "/" + path
    # A base URL usually already carries the API version (…/v1): appending the full "/v1/models" would double it.
    # Append only the part of the path the base does not already end with (longest base-suffix that is a path prefix).
    overlap = 0
    for i in range(1, len(suffix)):
        if base.endswith(suffix[:i]):
            overlap = i
    return http_probe(base + suffix[overlap:], timeout)


async def default_nm_probe() -> str | None:
    return await nmcli_state()


def _raise_if_cancelled() -> None:
    """Re-raise a cancellation that something swallowed on its way up to this task.

    A background loop that wraps its work in ``except Exception`` is only as cancellable as every library below it:
    httpcore/anyio park inside a shielded checkpoint, a ``task.cancel()`` landing there can come back out as an
    ordinary error (a ProxyError, say) or as a normal return, and the loop then runs on with the cancel forgotten.
    The task still counts the request (``cancelling()``), so check that at the top of each round. Without this the
    event-loop teardown of a test (``asyncio.Runner.close``) waits for the loop for ever.
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


class NetWatch:
    """Async connectivity monitor with an injectable probe set.

    Usage::

        nw = NetWatch()
        nw.add_provider("omniroute", "https://api.example.com/v1")
        await nw.start()
        state = await nw.wait_until_usable("omniroute")
    """

    def __init__(
        self,
        config: NetWatchConfig | None = None,
        *,
        internet_probe: Callable[[NetWatchConfig], Awaitable[InternetProbeResult]] | None = None,
        provider_probe: Callable[[str, float], Awaitable[ProbeHTTPStatus]] | None = None,
        nm_probe: Callable[[], Awaitable[str | None]] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config or NetWatchConfig()
        self._sleep = sleep or asyncio.sleep
        # The provider probe honours config.provider_probe_path: a relay that lists models under a different path
        # (or a provider whose probe endpoint is not /v1/models) is reachable, so probing a fixed path would mark
        # a working provider down. A closure binds the configured path; an injected probe keeps its own behaviour.
        if provider_probe is not None:
            default_provider: Callable[[str, float], Awaitable[ProbeHTTPStatus]] = provider_probe
        else:
            path = self.config.provider_probe_path

            def default_provider(base_url: str, timeout: float) -> Awaitable[ProbeHTTPStatus]:
                return _default_provider_probe(base_url, timeout, path)

        self._probes = _Probes(
            internet=internet_probe or default_internet_probe,
            provider=default_provider,
            nm_state=nm_probe or default_nm_probe,
        )
        self._state = NetState.ONLINE
        self._providers: dict[str, ProviderProbeState] = {}
        self._callbacks: list[Callable[[NetState, NetState], Any]] = []
        #: how many times connectivity came back (OFFLINE/CAPTIVE/PROVIDER_DOWN -> ONLINE/DEGRADED)
        self.recoveries = 0
        self._running = False
        self._tasks: list[asyncio.Task[None]] = []
        self._interval = self.config.base_interval
        self._last_nm_verdict: str = "unknown"
        self._wakeup: asyncio.Event | None = None  # kicks the monitor loop
        self._nm_wakeup: asyncio.Event | None = None  # the NM poll loop's own (stop only): a shared one lost kicks
        #: Reference count for the shared-per-process instance (#109): :meth:`acquire` starts it on the first holder,
        #: :meth:`release` stops it after the last one leaves. One monitor loop and one nmcli poll serve every session.
        self._refs = 0

    # ── public API ──

    @property
    def state(self) -> NetState:
        return self._state

    def add_provider(self, name: str, base_url: str) -> None:
        base_url = base_url.rstrip("/")
        prev = self._providers.get(name)
        if prev is not None and prev.base_url == base_url:
            return  # same endpoint already registered (every session registers its chain): keep its probe state
        self._providers[name] = ProviderProbeState(name=name, base_url=base_url)
        self._kick()  # re-probe promptly with the new provider

    def remove_provider(self, name: str) -> None:
        self._providers.pop(name, None)

    def provider_state(self, name: str) -> NetState | None:
        p = self._providers.get(name)
        return p.state if p else None

    def all_providers_down(self) -> bool:
        """True when every registered provider's endpoint is left as PROVIDER_DOWN."""
        probes = self._providers.values()
        if not probes:
            return False
        return all(p.state == NetState.PROVIDER_DOWN for p in probes)

    def subscribe(self, callback: Callable[[NetState, NetState], Any]) -> None:
        """Subscribe to (old_state, new_state) changes."""
        self._callbacks.append(callback)

    def unsubscribe(self, callback: Callable[[NetState, NetState], Any]) -> None:
        """Drop a subscription added with :meth:`subscribe` (a session leaving the shared instance). Silent if absent;
        removes the first matching entry so an accidental double-subscribe still leaves one."""
        with contextlib.suppress(ValueError):
            self._callbacks.remove(callback)

    async def acquire(self) -> None:
        """Add a reference to this shared instance and start it on the first one (#109: one monitor per process)."""
        self._refs += 1
        if self._refs == 1:
            await self.start()

    async def release(self) -> None:
        """Drop a reference; stop the instance once the last holder leaves. A release without a matching acquire (the
        count already 0) is a no-op, so an idle sweep that releases twice never drives it negative or stops it early."""
        if self._refs == 0:
            return
        self._refs -= 1
        if self._refs == 0:
            await self.stop()

    @property
    def refcount(self) -> int:
        return self._refs

    def next_interval(self) -> float:
        return self._interval

    async def wait_until_usable(self, provider: str | None = None) -> NetState:
        """Wait until the network is usable for the given provider (or generally).

        - provider=None: usable means not OFFLINE/CAPTIVE.
        - provider named: usable when that provider's endpoint is up, or when
          global connectivity is fine (the *router* handles provider failover).
        PROVIDER_DOWN for one provider never means OFFLINE — it means "fail over".
        """
        if self._wakeup is not None:
            self._wakeup.set()  # kick a fresh probe on first waiter
        while True:
            if provider is not None:
                prov = self._providers.get(provider)
                if prov is not None and prov.state in (NetState.ONLINE, NetState.DEGRADED):
                    return self._state
            if self._state.usable_for_llm:
                return self._state
            await self._sleep(self._interval)

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self._wakeup is None:
            self._wakeup = asyncio.Event()
        if self._nm_wakeup is None:
            self._nm_wakeup = asyncio.Event()
        # Immediate initial probe (synchronous, but fast).
        self._tasks.append(asyncio.create_task(self._monitor_loop()))
        self._tasks.append(asyncio.create_task(self._nm_watch_loop()))

    async def stop(self) -> None:
        self._running = False
        for ev in (self._wakeup, self._nm_wakeup):
            if ev:
                ev.set()
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks.clear()

    async def re_probe(self) -> None:
        """Force a full probe cycle now (also triggered by NM state changes)."""
        if self._wakeup:
            self._wakeup.set()

    # ── internals ──

    def _kick(self) -> None:
        if self._wakeup:
            self._wakeup.set()

    async def _monitor_loop(self) -> None:
        assert self._wakeup is not None
        while self._running:
            _raise_if_cancelled()
            try:
                # Wake immediately when kicked (NM change, new provider, re_probe);
                # otherwise sleep out the current adaptive interval.
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=self._interval)
                    self._wakeup.clear()
                except TimeoutError:
                    pass
                was_usable = self._state.usable_for_llm
                await self._probe_all()
                self._interval = self._next_interval(was_usable)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - monitor must never crash
                logger.debug("NetWatch monitor error: %s", e)

    def _next_interval(self, was_usable: bool) -> float:
        """The wait before the next probe round: ``healthy_interval`` while the state is usable; ``base_interval``
        right after a usable -> unusable transition (the outage is watched closely at first), then backoff (×factor)
        toward ``max_interval`` while it lasts."""
        if self._state.usable_for_llm:
            return self.config.healthy_interval
        if was_usable:
            return self.config.base_interval
        return min(self._interval * self.config.backoff_factor, self.config.max_interval)

    async def _nm_watch_loop(self) -> None:
        """Poll nmcli for NetworkManager state changes; re-probe immediately on change."""
        assert self._nm_wakeup is not None
        while self._running:
            _raise_if_cancelled()
            try:
                state = await self._probes.nm_state()
                verdict = _nm_verdict(state)
                if verdict != self._last_nm_verdict:
                    self._last_nm_verdict = verdict
                    if verdict != "unknown":  # bad→ok (network back) as much as ok→bad
                        self._kick()  # immediate re-probe
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.debug("NetWatch NM watch error: %s", e)
            _raise_if_cancelled()
            try:
                await asyncio.wait_for(self._nm_wakeup.wait(), timeout=self.config.nm_poll_interval)
                self._nm_wakeup.clear()
            except TimeoutError:
                pass

    async def _probe_all(self) -> None:
        internet = await self._probes.internet(self.config)
        provider_states = await self._probe_providers()
        new_state = self._compute_state(internet, provider_states)
        if new_state is not self._state:
            old, self._state = self._state, new_state
            logger.info("NetWatch state: %s -> %s", old.value, new_state.value)
            if new_state in (NetState.ONLINE, NetState.DEGRADED) and old in (
                NetState.OFFLINE,
                NetState.CAPTIVE,
                NetState.PROVIDER_DOWN,
            ):
                self.recoveries += 1  # parked retries wake on this (see PersistentRetry._park)
            for cb in list(self._callbacks):
                try:
                    res = cb(old, new_state)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as e:  # noqa: BLE001 - subscriber errors must not matter
                    logger.debug("NetWatch callback error: %s", e)

    async def _probe_providers(self) -> dict[str, NetState]:
        results: dict[str, NetState] = {}
        for name, prov in self._providers.items():
            try:
                status, _body, _final = await self._probes.provider(prov.base_url, self.config.provider_probe_timeout)
                if 0 < status < 500:
                    prov.state = NetState.ONLINE
                    prov.answering = True
                    prov.last_ok = time.monotonic()
                    prov.consecutive_fails = 0
                else:
                    prov.answering = False
                    prov.consecutive_fails += 1
                    prov.last_fail = time.monotonic()
                    if prov.consecutive_fails >= self.config.provider_fail_threshold:
                        prov.state = NetState.PROVIDER_DOWN
            except Exception:
                prov.answering = False
                prov.consecutive_fails += 1
                prov.last_fail = time.monotonic()
                if prov.consecutive_fails >= self.config.provider_fail_threshold:
                    prov.state = NetState.PROVIDER_DOWN
            results[name] = prov.state
        return results

    def _compute_state(self, internet: InternetProbeResult, provider_states: dict[str, NetState]) -> NetState:
        if internet.captive:
            return NetState.CAPTIVE
        if not internet.ok:
            # The generic probe stands in for "can we reach a provider". One that answered its own probe in this
            # round proves it: an Ollama or vLLM on loopback or the LAN of a host with no internet, or gstatic and
            # 1.1.1.1 blocked on a network that lets the provider through.
            if any(p.answering for p in self._providers.values()):
                return NetState.ONLINE
            return NetState.OFFLINE
        # Internet works: a specific provider being down is not offline.
        if provider_states and self.all_providers_down():
            return NetState.PROVIDER_DOWN
        if internet.latency_ms is not None and internet.latency_ms > self.config.degraded_threshold_ms:
            return NetState.DEGRADED
        return NetState.ONLINE

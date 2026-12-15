# Vendored from hermes-agent@4127d78da84b1eee105f298979cc57cc7457f98d:agent/fallback_cooldown.py (MIT)
# Copyright (c) 2025 Nous Research
# Adapted for k3code: Hermes arms cooldowns on the agent object; k3code keeps a
# standalone CooldownStore keyed by (provider, model, base_url, account), so the router can
# consult it without an agent. Retry-After / provider reset windows are honored
# through the vendored retry_utils parsers. k3code addition: network failures also
# cool down (the provider is down for everyone), with a flat configurable window
# instead of the exponential ladder — set ``K3CODE_NETWORK_COOLDOWN_SECONDS=0``
# (or arm with ``network_cooldown=0``) to disable.

"""Per-entry rate-limit cooldowns for the fallback walk.

A failing entry is put into cooldown until the provider's reset window (Retry-After,
body reset fields or free-text reset grammars) — or an exponential floor when the
provider declares nothing. The router skips entries still in cooldown.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from k3code.paths import ensure_private_dir
from k3code.router.classifier import FailoverReason

logger = logging.getLogger(__name__)

# rate_limit/quota use the exponential reset ladder below; network uses a flat
# window (same provider being unreachable is chain-wide news) — still configurable;
# auth has its own short ladder (a revoked key is otherwise posted to on every step).
#: The entry's circuit breaker (issue #125): one failed call (its in-walk retries included) opens the entry for a
#: short window so the next calls go straight to the backup instead of paying 3 requests and ~7 s of backoff each;
#: a window that ends with another failure doubles the next one. Never persisted: a restart is a reset.
BREAKER_REASONS = frozenset({FailoverReason.server, FailoverReason.timeout, FailoverReason.unknown})
_COOLDOWN_REASONS = (
    frozenset({FailoverReason.rate_limit, FailoverReason.quota, FailoverReason.network, FailoverReason.auth})
    | BREAKER_REASONS
)

#: A model id the endpoint does not know (a bad_request armed with ``model_missing``): the next calls skip it instead
#: of paying a request for the same 404 first, and a model added upstream is tried again soon.
_MODEL_MISSING_COOLDOWN_SECONDS = 300.0

# Breaker ladder: 15 s → 30 s → 60 s → 2 min. The cap bounds how long a one-entry chain (the common single-gateway
# config) parks an interactive turn between half-open probes; a declared Retry-After (503/529) seeds the window.
_BREAKER_BASE_COOLDOWN_SECONDS = 15.0
_BREAKER_MAX_COOLDOWN_SECONDS = 120.0

# Auth ladder: 5 min → 10 min … capped at 1 h. A replaced key skips it (the credential fingerprint changes).
_AUTH_BASE_COOLDOWN_SECONDS = 300.0
_AUTH_MAX_COOLDOWN_SECONDS = 3600.0
#: The first rejection of an entry only counts: a relay restarting can answer one 401/403 and then work, and a
#: one-entry chain would otherwise fail every prompt for 5 minutes. The second one in a row arms the cooldown.
_AUTH_STRIKES_TO_ARM = 2

_NETWORK_COOLDOWN_ENV = "K3CODE_NETWORK_COOLDOWN_SECONDS"

# Exponential fallback when the provider declares no reset: 60 s → 2 m → 4 m … capped.
_BASE_COOLDOWN_SECONDS = 60.0
_MAX_COOLDOWN_SECONDS = 14400.0  # 4 h, carried over from Hermes


def network_cooldown_seconds() -> float:
    """Flat cooldown window for network failures (0 disables arming)."""
    raw = os.environ.get(_NETWORK_COOLDOWN_ENV)
    if raw is None:
        return _BASE_COOLDOWN_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _BASE_COOLDOWN_SECONDS
    return max(0.0, value)


def key_fingerprint(api_key: str | None) -> str:
    """Short, non-reversible fingerprint of a credential (never the credential itself)."""
    return hashlib.sha256((api_key or "").encode()).hexdigest()[:12]


_Key = tuple[str, str, str, str]


def _identity(provider: str, model: str, base_url: str, account: str = "") -> _Key:
    """Cooldown identity. ``account`` (the router passes :func:`key_fingerprint`) keeps two accounts of one provider
    (same name, model and base_url, different keys) from sharing a window or a strike count."""
    return (provider.strip().lower(), model.strip().lower(), (base_url or "").strip().lower(), account.strip().lower())


@dataclass
class EntryCooldown:
    """One entry's cooldown window: a monotonic deadline and, next to it, the wall-clock reset."""

    until: float
    seconds: float
    reason: FailoverReason
    #: wall-clock epoch of the reset (what survives a restart in ``cooldowns.json``); 0 = unknown, ignored
    until_wall: float = 0.0
    #: fingerprint of the credential an auth cooldown was armed for (empty for other reasons)
    fingerprint: str = ""

    def remaining_at(self, monotonic: float, wall: float) -> float:
        """Seconds left, from whichever clock says the window ends first. The monotonic clock stops while the host
        sleeps (laptop lid, WSL2 host sleep) and the wall clock does not, so a window that reset meanwhile is over."""
        left = self.until - monotonic
        if self.until_wall > 0:
            left = min(left, self.until_wall - wall)
        return max(0.0, left)

    @property
    def remaining(self) -> float:
        return self.remaining_at(time.monotonic(), time.time())


@dataclass
class CooldownStore:
    """Cooldowns keyed by (provider, model, base_url, account); a probe-safe stand-in for
    Hermes' agent-object fields."""

    entries: dict[_Key, EntryCooldown] = field(default_factory=dict)
    #: when set, rate-limit/quota cooldowns are persisted here so a restart does not hammer the provider
    path: Path | None = None
    #: wall-clock source (injectable for tests)
    wall: Callable[[], float] = time.time
    #: consecutive rate-limit/quota arms per entry (the exponential ladder's step), reset by ``record_success``
    strikes: dict[_Key, int] = field(default_factory=dict)
    #: consecutive auth arms per entry (the auth ladder's step), reset by ``record_success``
    auth_strikes: dict[_Key, int] = field(default_factory=dict)
    #: consecutive breaker arms per entry (the breaker ladder's step), reset by ``record_success``
    breaker_strikes: dict[_Key, int] = field(default_factory=dict)
    #: consecutive per-entry failures (any reason), reset by ``record_success``: failover prefers the
    #: healthiest entry (fewest consecutive failures)
    consecutive_failures: dict[_Key, int] = field(default_factory=dict)
    #: wall-clock epoch of each entry's most recent success; failover breaks failure-count ties with it,
    #: and the walk prefers the last-known-good entry after recovery
    last_success: dict[_Key, float] = field(default_factory=dict)
    #: key of the last entry that answered (set by ``record_success``): preferred after recovery
    last_good: _Key | None = None

    def __post_init__(self) -> None:
        if self.path is not None:
            self.path = Path(self.path)
            self._load()

    # ── persistence ──

    def _read(self) -> tuple[list[tuple[_Key, dict[str, Any]]], _Key | None]:
        """The file's (key, row) cooldown rows and its ``last_good``; nothing when it is missing or unreadable."""
        assert self.path is not None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [], None
        if not isinstance(raw, dict):
            return [], None
        rows = []
        for row in raw.get("entries", []):
            try:
                key = _identity(row["provider"], row["model"], row.get("base_url", ""), str(row.get("account", "")))
                float(row["until"]), FailoverReason(row["reason"])
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            rows.append((key, row))
        good = raw.get("last_good")
        last_good = _identity(*map(str, good)) if isinstance(good, list) and len(good) == 4 else None
        return rows, last_good

    def _load(self) -> None:
        rows, self.last_good = self._read()
        now_wall, now_mono = self.wall(), time.monotonic()
        for key, row in rows:
            until_wall = float(row["until"])
            remaining = until_wall - now_wall
            if remaining > 0:
                reason, fingerprint = FailoverReason(row["reason"]), str(row.get("fingerprint", ""))
                self.entries[key] = EntryCooldown(now_mono + remaining, remaining, reason, until_wall, fingerprint)

    def _save(self, dropped: Collection[_Key] = ()) -> None:
        """Write the persisted cooldowns merged with the file's: other k3code processes (a second session, the
        daemon) write the same file, so their entries are kept, the later reset winning per entry. ``dropped`` are
        entries this store has just cleared on purpose: they leave the file too."""
        if self.path is None:
            return
        from k3code.confio import locked  # here: confio pulls in the config schema

        now_wall, now_mono = self.wall(), time.monotonic()
        rows = {
            k: {"provider": k[0], "model": k[1], "base_url": k[2], "reason": e.reason.value, "until": e.until_wall}
            | ({"account": k[3]} if k[3] else {})
            | ({"fingerprint": e.fingerprint} if e.fingerprint else {})
            for k, e in self.entries.items()
            if e.reason is not FailoverReason.network
            and e.reason not in BREAKER_REASONS
            and e.until > now_mono
            and e.until_wall > now_wall
        }
        try:
            ensure_private_dir(self.path.parent)  # $K3CODE_HOME: 0700 whatever the umask (issue #163)
            with locked(self.path):
                theirs, their_good = self._read()
                for key, row in theirs:
                    if key in dropped or float(row["until"]) <= now_wall:
                        continue
                    if key not in rows or float(row["until"]) > float(rows[key]["until"]):
                        rows[key] = row
                data: dict[str, Any] = {"entries": list(rows.values())}
                if (good := self.last_good or their_good) is not None:
                    data["last_good"] = list(good)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data), encoding="utf-8")
                tmp.replace(self.path)
        except (OSError, RuntimeError) as e:  # RuntimeError: another user's directory
            logger.warning("could not persist cooldowns to %s: %s", self.path, e)

    def arm(
        self,
        reason: FailoverReason,
        *,
        provider: str,
        model: str,
        base_url: str = "",
        account: str = "",
        retry_after: float | None = None,
        backoff_count: int | None = None,
        network_cooldown: float | None = None,
        now: float | None = None,
        fingerprint: str = "",
        keyless: bool = False,
        model_missing: bool = False,
    ) -> float | None:
        """Put an entry into cooldown until its reset window. Returns the armed seconds.

        ``network_cooldown`` overrides the flat network window (0 disables arming
        on network failures); rate_limit/quota keep the reset/exponential ladder, whose step is the number of
        consecutive arms of this entry unless ``backoff_count`` is given (it always was 0: the ladder never climbed).
        ``auth`` follows its own 300 s → 3600 s ladder and ignores any Retry-After; ``fingerprint`` (see
        :func:`key_fingerprint`) ties that cooldown to the credential that was rejected.
        The first auth rejection in a row only counts; the second arms the cooldown (returns None before that).
        A ``keyless`` entry (claude-cli: logged in with ``claude /login``, no key in the config) never arms an auth
        cooldown: nothing would clear it once the login is fixed.
        A ``bad_request`` only arms with ``model_missing`` (the endpoint has no such model id): a flat 300 s.
        """
        if reason not in _COOLDOWN_REASONS and not (reason is FailoverReason.bad_request and model_missing):
            return None
        key = _identity(provider, model, base_url, account)
        auth_step = breaker_step = 0
        if reason is FailoverReason.auth:
            if keyless:
                return None
            strikes = self.auth_strikes.get(key, 0) + 1
            self.auth_strikes[key] = strikes
            if strikes < _AUTH_STRIKES_TO_ARM:
                return None
            auth_step = strikes - _AUTH_STRIKES_TO_ARM
        elif reason in BREAKER_REASONS:
            breaker_step = self.breaker_strikes.get(key, 0)
            self.breaker_strikes[key] = breaker_step + 1
        elif reason not in (FailoverReason.network, FailoverReason.bad_request):
            if backoff_count is None:
                backoff_count = self.strikes.get(key, 0)
            self.strikes[key] = backoff_count + 1
        if reason is FailoverReason.network:
            window = network_cooldown if network_cooldown is not None else network_cooldown_seconds()
            if window <= 0:
                return None
            seconds = math.ceil(window)
        elif reason is FailoverReason.auth:
            seconds = min(_AUTH_BASE_COOLDOWN_SECONDS * (2 ** min(auth_step, 16)), _AUTH_MAX_COOLDOWN_SECONDS)
        elif reason is FailoverReason.bad_request:
            seconds = _MODEL_MISSING_COOLDOWN_SECONDS
        elif reason in BREAKER_REASONS and not _provider_reset_delay(retry_after):
            seconds = min(_BREAKER_BASE_COOLDOWN_SECONDS * (2 ** min(breaker_step, 16)), _BREAKER_MAX_COOLDOWN_SECONDS)
        elif provider_delta := _provider_reset_delay(retry_after):
            seconds = math.ceil(provider_delta)
        else:
            seconds = min(_BASE_COOLDOWN_SECONDS * (2 ** min(backoff_count or 0, 16)), _MAX_COOLDOWN_SECONDS)
        monotonic_now = time.monotonic() if now is None else now
        self._drop_expired(monotonic_now)
        self.entries[key] = EntryCooldown(
            until=monotonic_now + seconds,
            seconds=seconds,
            reason=reason,
            until_wall=self.wall() + seconds,
            fingerprint=fingerprint if reason is FailoverReason.auth else "",
        )
        self._save()
        return seconds

    def _drop_expired(self, monotonic_now: float) -> None:
        """Drop every window that is over, so keys that are never read again (an old model override, a rotated key)
        do not stay for the life of the process."""
        wall = self.wall()
        for key in [k for k, e in self.entries.items() if e.remaining_at(monotonic_now, wall) <= 0]:
            del self.entries[key]

    def _live_entry(
        self, provider: str, model: str, base_url: str, fingerprint: str | None, account: str = ""
    ) -> EntryCooldown | None:
        """The entry's cooldown, or None; an auth cooldown armed for another credential no longer applies.

        An expired entry is dropped here, so every read path prunes (#520): ``reason_of`` and
        ``remaining_seconds`` used to return the stale reason / a negative left forever, and a 24/7
        gateway grew one entry per distinct (provider, model, base_url, account) that ever failed.
        The expiry check follows ``in_cooldown``'s own precedence: the wall clock wins once it has
        passed the reset, otherwise the monotonic window (which excludes host suspend)."""
        key = _identity(provider, model, base_url, account)
        entry = self.entries.get(key)
        if entry is None:
            return None
        now_wall = self.wall()
        expired = (now_wall >= entry.until_wall) if entry.until_wall else (self._left(entry, None) <= 0)
        if expired:
            self.entries.pop(key, None)
            return None
        if entry.reason is FailoverReason.auth and fingerprint is not None and fingerprint != entry.fingerprint:
            # The key was replaced since the rejection: try it at once, and restart the ladder.
            self.entries.pop(key, None)
            self.auth_strikes.pop(key, None)
            self._save(dropped=[key])
            return None
        return entry

    def _left(self, entry: EntryCooldown, now: float | None) -> float:
        """Seconds left on ``entry``; ``now`` overrides the monotonic clock (tests), ``wall`` is the wall clock."""
        return entry.remaining_at(time.monotonic() if now is None else now, self.wall())

    def in_cooldown(
        self,
        *,
        provider: str,
        model: str,
        base_url: str = "",
        account: str = "",
        now: float | None = None,
        fingerprint: str | None = None,
    ) -> bool:
        """Whether this entry is still cooling down. ``fingerprint`` is the entry's current credential (see
        :func:`key_fingerprint`); omit it to skip the credential check."""
        entry = self._live_entry(provider, model, base_url, fingerprint, account)
        if entry is None:
            return False
        if self._left(entry, now) <= 0:
            # Expired windows are dropped so a long-lived store never grows unbounded.
            self.entries.pop(_identity(provider, model, base_url, account), None)
            return False
        return True

    def remaining_seconds(
        self,
        *,
        provider: str,
        model: str,
        base_url: str = "",
        account: str = "",
        now: float | None = None,
        fingerprint: str | None = None,
    ) -> float:
        entry = self._live_entry(provider, model, base_url, fingerprint, account)
        if entry is None:
            return 0.0
        left = self._left(entry, now)
        if left <= 0:
            self.entries.pop(_identity(provider, model, base_url, account), None)
            return 0.0
        return left

    def reason_of(
        self, *, provider: str, model: str, base_url: str = "", account: str = "", fingerprint: str | None = None
    ) -> FailoverReason | None:
        entry = self._live_entry(provider, model, base_url, fingerprint, account)
        return entry.reason if entry is not None else None

    def record_success(self, *, provider: str, model: str, base_url: str = "", account: str = "") -> None:
        """The entry answered: its next rate limit starts the ladder from the bottom again."""
        key = _identity(provider, model, base_url, account)
        self.strikes.pop(key, None)
        self.auth_strikes.pop(key, None)
        self.breaker_strikes.pop(key, None)
        self.consecutive_failures.pop(key, None)
        self.last_success[key] = self.wall()
        if self.last_good != key:  # persisted, so the failover order survives a restart
            self.last_good = key
            self._save()

    def record_failure(self, *, provider: str, model: str, base_url: str = "", account: str = "") -> int:
        """Count one failed call for an entry; returns its consecutive-failure count."""
        key = _identity(provider, model, base_url, account)
        count = self.consecutive_failures.get(key, 0) + 1
        self.consecutive_failures[key] = count
        return count

    def failure_count(self, *, provider: str, model: str, base_url: str = "", account: str = "") -> int:
        """Consecutive failures of an entry since its last success (0 when never failed)."""
        return self.consecutive_failures.get(_identity(provider, model, base_url, account), 0)

    def last_success_at(self, *, provider: str, model: str, base_url: str = "", account: str = "") -> float | None:
        """Wall-clock epoch of the entry's most recent success, or None when it never answered."""
        return self.last_success.get(_identity(provider, model, base_url, account))

    def tripped(self, *, provider: str, model: str, base_url: str = "", account: str = "") -> bool:
        """Whether the entry's breaker opened before and the entry has not answered since: the call after a window
        ends is the half-open probe, and its failure reopens the breaker at once instead of retrying inline."""
        return self.breaker_strikes.get(_identity(provider, model, base_url, account), 0) > 0

    def clear(self, *, provider: str, model: str, base_url: str = "", account: str = "") -> None:
        key = _identity(provider, model, base_url, account)
        self.entries.pop(key, None)
        self._save(dropped=[key])

    def clear_reason(self, reason: FailoverReason, *, provider: str | None = None) -> int:
        """Drop every cooldown armed for ``reason`` (e.g. network ones once connectivity is back), optionally
        only those of one provider."""
        wanted = provider.strip().lower() if provider is not None else None
        keys = [k for k, e in self.entries.items() if e.reason is reason and (wanted is None or k[0] == wanted)]
        for k in keys:
            self.entries.pop(k, None)
            if reason is FailoverReason.auth:
                self.auth_strikes.pop(k, None)
        if keys:
            self._save(dropped=keys)
        return len(keys)

    def only_network_cooling(self) -> bool:
        """True when at least one entry is cooling and every active cooldown is a network one."""
        now = time.monotonic()
        wall = self.wall()
        active = [e for e in self.entries.values() if e.remaining_at(now, wall) > 0]
        return bool(active) and all(e.reason is FailoverReason.network for e in active)


def clear_auth_cooldowns(path: Path, provider: str | None = None) -> int:
    """Forget the persisted auth cooldowns (of one provider, or all) in ``cooldowns.json``.

    For ``k3code doctor`` (the key just answered) and ``setup``/``onboard`` (a key was just written): they run
    without a router, so they edit the file the next router start loads. Returns how many were dropped.
    """
    if not Path(path).is_file():
        return 0
    return CooldownStore(path=path).clear_reason(FailoverReason.auth, provider=provider)


def _provider_reset_delay(retry_after: Any) -> float | None:
    """Seconds until the provider-declared reset, or None when missing/invalid/negative.

    ``retry_after`` comes from the classifier's Retry-After / body / prose parsing,
    already in seconds-during so wall-clock epoch values never enter the monotonic
    comparison (carried over from Hermes' _provider_reset_delay).
    """
    if retry_after is None:
        return None
    try:
        delay = float(retry_after)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(delay) or delay <= 0:
        return None
    return delay

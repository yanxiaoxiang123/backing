from __future__ import annotations

import json
import logging
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, ClassVar

import pandas as pd

from app.config import settings
from app.services.cache import market_cache
from app.services.tasks.metrics import task_metrics

logger = logging.getLogger(__name__)

Server = tuple[str, int]

# Statuses exposed by ``FetchResult``.
STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_UNAVAILABLE = "unavailable"

# Endpoint tags used for both internal counters and the public health snapshot.
ENDPOINT_BARS = "bars"
ENDPOINT_QUOTES = "quotes"
ENDPOINT_INDICES = "indices"

# Short-term cache TTL for the realtime endpoints. Smaller than the WS poll
# cadence (10s) so the client always sees fresh data when it polls, but large
# enough to dedupe concurrent calls from a single Dashboard render.
_FULL_CACHE_TTL_S = 60.0
_TAIL_CACHE_TTL_S = 10.0
_STALE_RETENTION_S = 7 * 24 * 60 * 60.0
_MEMORY_CACHE_MAX_ENTRIES = max(
    16, int(getattr(settings, "REALTIME_MEMORY_CACHE_MAX_ENTRIES", 512))
)
_MEMORY_CACHE_MAX_BYTES = max(
    1 * 1024 * 1024,
    int(getattr(settings, "REALTIME_MEMORY_CACHE_MAX_BYTES", 64 * 1024 * 1024)),
)


@dataclass(frozen=True)
class FetchResult:
    """Structured envelope around a realtime data fetch.

    Distinguishes ``ok`` (real data returned) from ``empty`` (provider reachable
    but no rows, e.g. closed market) and ``unavailable`` (no healthy server).
    Callers use ``status`` to decide between graceful-degrade (200 + empty
    data) and a structured 503.
    """

    status: str
    data: list[dict[str, Any]] = field(default_factory=list)
    provider: str = "mootdx"
    reason: str | None = None
    selected_server: Server | None = None
    served_at: float = field(default_factory=time.time)
    cache_age_ms: int = 0
    fetched_at: float | None = None
    #: Epoch when the provider payload was actually received.  Unlike
    #: ``served_at`` this stays at the original reception time on cache hits, so
    #: execution evidence can prove a snapshot predates order activation.
    received_at: float | None = None
    market_at: str | None = None
    stale: bool = False
    cache_source: str = "provider"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable snapshot for the HTTP layer."""
        server: dict[str, Any] | None
        if self.selected_server is None:
            server = None
        else:
            host, port = self.selected_server
            server = {"host": host, "port": port}
        return {
            "status": self.status,
            "data": self.data,
            "provider": self.provider,
            "reason": self.reason,
            "selected_server": server,
            "served_at": self.served_at,
            "cache_age_ms": self.cache_age_ms,
            "fetched_at": self.fetched_at,
            "received_at": self.received_at,
            "market_at": self.market_at,
            "stale": self.stale,
            "cache_source": self.cache_source,
        }


class RealtimeService:
    """Thread-safe mootdx market-data adapter with server failover."""

    _local = threading.local()
    _selection_lock = threading.Lock()
    _selected_server: Server | None = None
    _unhealthy_until: ClassVar[dict[Server, float]] = {}
    _unhealthy_ttl_s = 60.0
    _discovered_servers: ClassVar[list[Server]] = []
    _last_discovery_time: ClassVar[float] = 0.0
    _discovery_cooldown_s: ClassVar[float] = 300.0

    # Short-term caches keyed by (endpoint, key). Values are
    # (FetchResult, stored_at, estimated_bytes).
    _bars_cache: ClassVar[OrderedDict[tuple[str, str, str, str], tuple[FetchResult, float, int]]] = OrderedDict()
    _snapshot_cache: ClassVar[OrderedDict[str, tuple[FetchResult, float, int]]] = OrderedDict()
    _bars_cache_bytes: int = 0
    _snapshot_cache_bytes: int = 0
    _cache_evictions: int = 0

    # Aggregated counters mirrored into ``task_metrics`` for the /jobs/metrics
    # endpoint.
    _request_count: int = 0
    _failover_count: int = 0
    _cache_hit_count: int = 0
    _provider_unavailable_count: int = 0
    _last_failure_reason: ClassVar[dict[str, str]] = {}
    _cache_lock = threading.RLock()
    # Weak values prevent one lock object per symbol from becoming a second
    # unbounded cache. A lock remains alive while a caller holds it.
    _fetch_locks: ClassVar[weakref.WeakValueDictionary[tuple[str, str, str], threading.Lock]] = weakref.WeakValueDictionary()

    @classmethod
    def _fetch_lock(cls, symbol: str, period: str, scope: str) -> threading.Lock:
        with cls._cache_lock:
            return cls._fetch_locks.setdefault((symbol, period, scope), threading.Lock())

    @classmethod
    def _server_candidates(cls) -> list[Server]:
        candidates: list[Server] = []
        raw_servers = getattr(settings, "MOOTDX_SERVERS", "") or ""
        for raw in raw_servers.split(","):
            raw = raw.strip()
            if not raw:
                continue
            try:
                host, port = raw.rsplit(":", 1)
                candidate = (host.strip(), int(port))
            except (TypeError, ValueError):
                logger.warning("Ignoring invalid MOOTDX_SERVERS entry: %s", raw)
                continue
            if candidate not in candidates:
                candidates.append(candidate)

        for s in cls._discovered_servers:
            if s not in candidates:
                candidates.append(s)

        return candidates

    @classmethod
    def _connect(cls, server: Server):
        """Connect to one explicit server and verify that it serves K-line data."""
        from mootdx.quotes import Quotes

        client = Quotes.factory(
            market="std",
            server=server,
            timeout=settings.MOOTDX_TIMEOUT_S,
            auto_retry=False,
            raise_exception=True,
        )
        try:
            probe = client.bars(symbol="000001", frequency=9, offset=1)
            if probe is None or probe.empty:
                raise ConnectionError("server returned no probe data")
        except Exception:
            client.close()
            raise
        return client

    @classmethod
    def get_client(cls):
        """Return a per-thread client backed by one process-wide selected server."""
        cached = getattr(cls._local, "client", None)
        if cached is not None:
            return cached

        with cls._selection_lock:
            cached = getattr(cls._local, "client", None)
            if cached is not None:
                return cached

            candidates = cls._server_candidates()
            if cls._selected_server in candidates:
                candidates.remove(cls._selected_server)
                candidates.insert(0, cls._selected_server)

            now = time.monotonic()
            available = [
                server
                for server in candidates
                if cls._unhealthy_until.get(server, 0) <= now
            ]
            if not available:
                cls._unhealthy_until.clear()
                available = candidates

            for server in available:
                try:
                    client = cls._connect(server)
                except Exception as exc:
                    cls._unhealthy_until[server] = now + cls._unhealthy_ttl_s
                    logger.warning("mootdx server %s:%s unavailable: %s", *server, exc)
                    cls._failover_count += 1
                    task_metrics.inc("realtime.failover", endpoint="connect")
                    continue

                cls._selected_server = server
                cls._local.client = client
                cls._local.server = server
                logger.info("mootdx connected to %s:%s", *server)
                return client

            # All configured candidates failed. Trigger automatic server discovery if enabled.
            if getattr(settings, "MOOTDX_AUTO_DISCOVER", False):
                if now - cls._last_discovery_time >= cls._discovery_cooldown_s or not cls._discovered_servers:
                    logger.warning(
                        "All configured mootdx servers failed. Triggering automatic server discovery..."
                    )
                    cls._last_discovery_time = now
                    try:
                        from app.services.mootdx_discovery import discover_best_servers

                        discovered = discover_best_servers(
                            limit=5,
                            timeout_s=min(getattr(settings, "MOOTDX_TIMEOUT_S", 1.5) or 1.5, 1.5),
                        )
                        cls._discovered_servers = [(d.host, d.port) for d in discovered]
                    except Exception as disc_err:
                        logger.error("Automatic mootdx server discovery failed: %s", disc_err)

                for server in cls._discovered_servers:
                    if server in cls._unhealthy_until and cls._unhealthy_until[server] > now:
                        continue
                    try:
                        client = cls._connect(server)
                    except Exception as exc:
                        cls._unhealthy_until[server] = now + cls._unhealthy_ttl_s
                        logger.warning(
                            "Discovered mootdx server %s:%s unavailable: %s", *server, exc
                        )
                        cls._failover_count += 1
                        task_metrics.inc("realtime.failover", endpoint="connect")
                        continue

                    cls._selected_server = server
                    cls._local.client = client
                    cls._local.server = server
                    logger.info("mootdx connected to auto-discovered server %s:%s", *server)
                    return client

            logger.error("No usable mootdx server found")
            return None

    @classmethod
    def _discard_client(cls, *, unhealthy: bool = True) -> None:
        client = getattr(cls._local, "client", None)
        server = getattr(cls._local, "server", None)
        if client is not None:
            try:
                client.close()
            except Exception:
                logger.debug("Failed to close mootdx client", exc_info=True)
        cls._local.client = None
        cls._local.server = None
        if unhealthy and server:
            cls._unhealthy_until[server] = time.monotonic() + cls._unhealthy_ttl_s
            if cls._selected_server == server:
                cls._selected_server = None

    def _fetch_frame(self, method: str, **kwargs: Any) -> pd.DataFrame:
        """Call a mootdx DataFrame method once, then fail over and retry once."""
        for attempt in range(2):
            client = self.get_client()
            if client is None:
                return pd.DataFrame()
            try:
                frame = getattr(client, method)(**kwargs)
                return frame if frame is not None else pd.DataFrame()
            except Exception as exc:
                logger.warning(
                    "mootdx %s failed (attempt %s) for %s: %s",
                    method,
                    attempt + 1,
                    kwargs.get("symbol", "unknown"),
                    exc,
                )
                self._discard_client()
        return pd.DataFrame()

    # ------------------------------------------------------------------
    # Envelope + cache helpers
    # ------------------------------------------------------------------

    def _bump_request(self, endpoint: str, **tags: str) -> None:
        cls = type(self)
        cls._request_count += 1
        task_metrics.inc("realtime.request", endpoint=endpoint, **tags)

    def _record_failover(self, endpoint: str) -> None:
        cls = type(self)
        cls._failover_count += 1
        task_metrics.inc("realtime.failover", endpoint=endpoint)

    def _record_cache_hit(self, endpoint: str) -> None:
        cls = type(self)
        cls._cache_hit_count += 1
        task_metrics.inc("realtime.cache_hit", endpoint=endpoint)

    def _record_unavailable(self, endpoint: str, reason: str) -> None:
        cls = type(self)
        cls._provider_unavailable_count += 1
        cls._last_failure_reason[endpoint] = reason
        task_metrics.inc("realtime.provider_unavailable", endpoint=endpoint)
        logger.warning("realtime provider unavailable for %s: %s", endpoint, reason)

    def _cache_age_ms(self, stored_at: float) -> int:
        return max(0, int((time.time() - stored_at) * 1000))

    @staticmethod
    def _with_execution_meta(
        records: list[dict[str, Any]],
        *,
        status: str,
        stale: bool,
        cache_age_ms: int,
    ) -> list[dict[str, Any]]:
        """Attach the envelope's execution metadata to each quote row.

        Execution evidence is evaluated per security, so each row carries its
        own stale/status/age markers.  Rows without the adapter's raw
        ``execution`` block (for example mootdx bars) are left untouched.
        """
        enriched: list[dict[str, Any]] = []
        for row in records:
            if isinstance(row, dict) and "execution" in row:
                enriched.append(
                    {
                        **row,
                        "execution_status": status,
                        "execution_stale": stale,
                        "execution_cache_age_ms": cache_age_ms,
                    }
                )
            else:
                enriched.append(row)
        return enriched

    @staticmethod
    def _estimate_result_bytes(result: FetchResult) -> int:
        """Cheap upper bound used to keep process-local caches bounded."""
        try:
            return len(json.dumps(result.to_dict(), ensure_ascii=False, default=str).encode("utf-8"))
        except Exception:
            return 1024

    @classmethod
    def _trim_memory_caches(cls) -> None:
        """Evict oldest records until both count and byte budgets are met."""
        # Recalculate to remain correct when callers clear the public cache
        # dictionaries (notably test fixtures and maintenance hooks).
        cls._bars_cache_bytes = sum(item[2] for item in cls._bars_cache.values())
        cls._snapshot_cache_bytes = sum(item[2] for item in cls._snapshot_cache.values())
        while (
            len(cls._bars_cache) + len(cls._snapshot_cache) > _MEMORY_CACHE_MAX_ENTRIES
            or cls._bars_cache_bytes + cls._snapshot_cache_bytes > _MEMORY_CACHE_MAX_BYTES
        ):
            target = cls._bars_cache if cls._bars_cache else cls._snapshot_cache
            if cls._snapshot_cache and (
                not cls._bars_cache or next(iter(cls._snapshot_cache.values()))[1] <= next(iter(cls._bars_cache.values()))[1]
            ):
                target = cls._snapshot_cache
            _, (_, _, size) = target.popitem(last=False)
            if target is cls._bars_cache:
                cls._bars_cache_bytes -= size
            else:
                cls._snapshot_cache_bytes -= size
            cls._cache_evictions += 1

    def _cache_get_bars(
        self, symbol: str, period: str, *, tail: bool = False, allow_stale: bool = True
    ) -> FetchResult | None:
        scope = "tail" if tail else "full"
        key = (ENDPOINT_BARS, symbol, period, scope)
        with self._cache_lock:
            entry = self._bars_cache.get(key)
        if entry is not None:
            result, stored_at, _ = entry
            age = self._cache_age_ms(stored_at)
            stale = age / 1000 > (_TAIL_CACHE_TTL_S if tail else _FULL_CACHE_TTL_S)
            if age / 1000 <= _STALE_RETENTION_S and (allow_stale or not stale):
                with self._cache_lock:
                    self._bars_cache.move_to_end(key)
                return FetchResult(
                    status=result.status,
                    data=result.data,
                    provider=result.provider,
                    reason=result.reason,
                    selected_server=result.selected_server,
                    served_at=result.served_at,
                    cache_age_ms=age,
                    fetched_at=result.fetched_at,
                    market_at=result.market_at,
                    stale=stale,
                    cache_source="memory",
                )
            if not allow_stale:
                return None
            with self._cache_lock:
                removed = self._bars_cache.pop(key, None)
                if removed:
                    type(self)._bars_cache_bytes -= removed[2]

        if not market_cache.enabled:
            return None
        record = market_cache.get(self._cache_key(symbol, period, scope), allow_stale=allow_stale)
        if record is None:
            return None
        payload = record.get("payload") or {}
        try:
            result = FetchResult(**payload)
        except (TypeError, ValueError):
            market_cache.delete(self._cache_key(symbol, period, scope))
            return None
        selected_server = result.selected_server
        if isinstance(selected_server, dict):
            selected_server = (selected_server.get("host", ""), int(selected_server.get("port", 0)))
        elif isinstance(selected_server, list):
            selected_server = tuple(selected_server)  # type: ignore[assignment]
        age = self._cache_age_ms(float(record.get("stored_at", time.time())))
        stale = time.time() >= float(record.get("fresh_until", 0))
        result = FetchResult(
            status=result.status,
            data=result.data,
            provider=result.provider,
            reason=result.reason,
            selected_server=selected_server,
            served_at=result.served_at,
            cache_age_ms=age,
            fetched_at=result.fetched_at,
            market_at=result.market_at,
            stale=stale,
            cache_source="redis",
        )
        with self._cache_lock:
            size = self._estimate_result_bytes(result)
            old = self._bars_cache.pop(key, None)
            if old:
                type(self)._bars_cache_bytes -= old[2]
            self._bars_cache[key] = (result, time.time() - age / 1000, size)
            type(self)._bars_cache_bytes += size
            type(self)._trim_memory_caches()
        return result

    @staticmethod
    def _cache_key(symbol: str, period: str, scope: str) -> str:
        return f"bars:v2:{symbol}:{period}:{scope}"

    def _cache_put_bars(
        self, symbol: str, period: str, result: FetchResult, *, tail: bool = False
    ) -> None:
        scope = "tail" if tail else "full"
        stored_at = time.time()
        key = (ENDPOINT_BARS, symbol, period, scope)
        with self._cache_lock:
            size = self._estimate_result_bytes(result)
            old = self._bars_cache.pop(key, None)
            if old:
                type(self)._bars_cache_bytes -= old[2]
            self._bars_cache[key] = (result, stored_at, size)
            type(self)._bars_cache_bytes += size
            type(self)._trim_memory_caches()
        if market_cache.enabled:
            market_cache.set(
                self._cache_key(symbol, period, scope),
                result.to_dict(),
                fresh_ttl_s=_TAIL_CACHE_TTL_S if tail else _FULL_CACHE_TTL_S,
                stale_ttl_s=_STALE_RETENTION_S,
            )

    def _merge_tail_into_full(self, symbol: str, period: str, tail: FetchResult) -> None:
        if tail.status != STATUS_OK or not tail.data:
            return
        full = self._cache_get_bars(symbol, period, tail=False, allow_stale=True)
        if full is None or full.status != STATUS_OK:
            return
        by_date = {str(item.get("date")): item for item in full.data}
        by_date.update({str(item.get("date")): item for item in tail.data})
        merged = FetchResult(
            status=STATUS_OK,
            data=[by_date[key] for key in sorted(by_date)],
            provider=tail.provider,
            selected_server=tail.selected_server or full.selected_server,
            served_at=tail.served_at,
            fetched_at=tail.fetched_at,
            market_at=tail.market_at,
            cache_source=tail.cache_source,
        )
        self._cache_put_bars(symbol, period, merged, tail=False)

    def _cache_get_snapshot(self, endpoint: str, *, allow_stale: bool = False) -> FetchResult | None:
        with self._cache_lock:
            entry = self._snapshot_cache.get(endpoint)
        if entry is None:
            entry = None
        if entry is not None:
            result, stored_at, _ = entry
            age = self._cache_age_ms(stored_at)
            stale = age / 1000 > _TAIL_CACHE_TTL_S
            if age / 1000 <= _STALE_RETENTION_S and (allow_stale or not stale):
                with self._cache_lock:
                    self._snapshot_cache.move_to_end(endpoint)
                return FetchResult(
                    status=result.status,
                    data=self._with_execution_meta(
                        result.data,
                        status=result.status,
                        stale=stale,
                        cache_age_ms=age,
                    ),
                    provider=result.provider,
                    reason=result.reason,
                    selected_server=result.selected_server,
                    served_at=result.served_at,
                    cache_age_ms=age,
                    fetched_at=result.fetched_at,
                    received_at=result.received_at,
                    market_at=result.market_at,
                    stale=stale,
                    cache_source="memory",
                )
            # A fresh-only miss must retain the last good result for failover.
            if age / 1000 > _STALE_RETENTION_S:
                with self._cache_lock:
                    removed = self._snapshot_cache.pop(endpoint, None)
                    if removed:
                        type(self)._snapshot_cache_bytes -= removed[2]

        if not market_cache.enabled:
            return None
        record = market_cache.get(f"snapshot:v2:{endpoint}", allow_stale=allow_stale)
        if record is None:
            return None
        payload = record.get("payload") or {}
        try:
            result = FetchResult(**payload)
        except (TypeError, ValueError):
            market_cache.delete(f"snapshot:v2:{endpoint}")
            return None
        selected_server = result.selected_server
        if isinstance(selected_server, dict):
            selected_server = (selected_server.get("host", ""), int(selected_server.get("port", 0)))
        elif isinstance(selected_server, list):
            selected_server = tuple(selected_server)  # type: ignore[assignment]
        age = self._cache_age_ms(float(record.get("stored_at", time.time())))
        redis_stale = time.time() >= float(record.get("fresh_until", 0))
        result = FetchResult(
            status=result.status,
            data=self._with_execution_meta(
                result.data,
                status=result.status,
                stale=redis_stale,
                cache_age_ms=age,
            ),
            provider=result.provider,
            reason=result.reason,
            selected_server=selected_server,
            served_at=result.served_at,
            cache_age_ms=age,
            fetched_at=result.fetched_at,
            received_at=result.received_at,
            market_at=result.market_at,
            stale=redis_stale,
            cache_source="redis",
        )
        size = self._estimate_result_bytes(result)
        with self._cache_lock:
            old = self._snapshot_cache.pop(endpoint, None)
            if old:
                type(self)._snapshot_cache_bytes -= old[2]
            self._snapshot_cache[endpoint] = (result, time.time() - age / 1000, size)
            type(self)._snapshot_cache_bytes += size
            type(self)._trim_memory_caches()
        return result

    def _cache_put_snapshot(self, endpoint: str, result: FetchResult) -> None:
        stored_at = time.time()
        size = self._estimate_result_bytes(result)
        with self._cache_lock:
            old = self._snapshot_cache.pop(endpoint, None)
            if old:
                type(self)._snapshot_cache_bytes -= old[2]
            self._snapshot_cache[endpoint] = (result, stored_at, size)
            type(self)._snapshot_cache_bytes += size
            type(self)._trim_memory_caches()
        if market_cache.enabled:
            market_cache.set(
                f"snapshot:v2:{endpoint}",
                result.to_dict(),
                fresh_ttl_s=_TAIL_CACHE_TTL_S,
                stale_ttl_s=_STALE_RETENTION_S,
            )

    # ------------------------------------------------------------------
    # Public envelope-returning methods
    # ------------------------------------------------------------------

    def _fetch_tencent_bars(self, symbol: str, period: str, *, tail: bool) -> FetchResult:
        from app.services.tencent_realtime import fetch_bars

        # Isolate the HTTPS series from existing mootdx memory and Redis caches.
        cache_symbol = f"tencent:{symbol}"
        with self._fetch_lock(cache_symbol, period, "tail" if tail else "full"):
            cached = self._cache_get_bars(cache_symbol, period, tail=tail, allow_stale=False)
            if cached is not None:
                self._record_cache_hit(ENDPOINT_BARS)
                return cached
            self._bump_request(ENDPOINT_BARS, period=period)
            try:
                records = fetch_bars(
                    symbol, period, count=2 if tail else 640,
                    timeout=settings.MOOTDX_TIMEOUT_S,
                )
                result = FetchResult(
                    status=STATUS_OK if records else STATUS_EMPTY,
                    data=records, provider="tencent", fetched_at=time.time(),
                    market_at=records[-1]["date"] if records else None,
                )
            except Exception as exc:
                logger.warning("Tencent bars unavailable for %s/%s: %s", symbol, period, exc)
                self._record_unavailable(ENDPOINT_BARS, "tencent_unavailable")
                stale = self._cache_get_bars(cache_symbol, period, tail=tail, allow_stale=True)
                if stale is not None and stale.status == STATUS_OK:
                    return FetchResult(
                        status=STATUS_OK, data=stale.data, provider="tencent",
                        reason="tencent_unavailable", stale=True,
                        cache_age_ms=stale.cache_age_ms, fetched_at=stale.fetched_at,
                        market_at=stale.market_at, cache_source=stale.cache_source,
                    )
                return FetchResult(
                    status=STATUS_UNAVAILABLE, provider="tencent", reason="tencent_unavailable",
                )
            self._cache_put_bars(cache_symbol, period, result, tail=tail)
            if tail:
                self._merge_tail_into_full(cache_symbol, period, result)
            return result

    def fetch_bars(self, symbol: str, period: str = "daily") -> FetchResult:
        if settings.REALTIME_BARS_PROVIDER == "tencent":
            return self._fetch_tencent_bars(symbol, period, tail=False)
        cached = self._cache_get_bars(symbol, period, tail=False, allow_stale=False)
        if cached is not None:
            self._record_cache_hit(ENDPOINT_BARS)
            return cached
        with self._fetch_lock(symbol, period, "full"):
            cached = self._cache_get_bars(symbol, period, tail=False, allow_stale=False)
            if cached is not None:
                self._record_cache_hit(ENDPOINT_BARS)
                return cached
            return self._fetch_bars_uncached(symbol, period)

    def _fetch_bars_uncached(self, symbol: str, period: str = "daily") -> FetchResult:
        """Fetch a full historical snapshot, with a seven-day stale fallback."""
        cached = self._cache_get_bars(symbol, period, tail=False, allow_stale=False)
        if cached is not None:
            self._record_cache_hit(ENDPOINT_BARS)
            return cached

        self._bump_request(ENDPOINT_BARS, period=period)
        freq_map = {"daily": 9, "weekly": 5, "monthly": 6}
        frequency = freq_map.get(period, 9)

        selected_before = type(self)._selected_server
        df = self._fetch_frame("bars", symbol=symbol, frequency=frequency, offset=750)
        selected_after = type(self)._selected_server

        if selected_before is not None and selected_after != selected_before:
            self._record_failover(ENDPOINT_BARS)

        if df.empty:
            client = self.get_client()
            if client is None:
                result = FetchResult(
                    status=STATUS_UNAVAILABLE,
                    data=[],
                    reason="no_healthy_server",
                    selected_server=None,
                )
                self._record_unavailable(ENDPOINT_BARS, result.reason or "")
            else:
                result = FetchResult(
                    status=STATUS_EMPTY,
                    data=[],
                    selected_server=type(self)._selected_server,
                )
        else:
            records = self._normalise_frame(df, symbol)
            result = FetchResult(
                status=STATUS_OK,
                data=records,
                selected_server=type(self)._selected_server,
                fetched_at=time.time(),
                market_at=records[-1].get("date") if records else None,
            )

        # A provider failure must not erase a good snapshot.  Return the last
        # successful record as stale when one exists.
        if result.status == STATUS_UNAVAILABLE:
            stale = self._cache_get_bars(symbol, period, tail=False, allow_stale=True)
            if stale is not None and stale.status == STATUS_OK:
                result = FetchResult(
                    status=STATUS_OK,
                    data=stale.data,
                    provider=stale.provider,
                    reason=result.reason,
                    selected_server=stale.selected_server,
                    served_at=time.time(),
                    cache_age_ms=stale.cache_age_ms,
                    fetched_at=stale.fetched_at,
                    market_at=stale.market_at,
                    stale=True,
                    cache_source=stale.cache_source,
                )
                task_metrics.inc("realtime.stale_fallback", endpoint=ENDPOINT_BARS)
                return result

        if result.status != STATUS_UNAVAILABLE:
            self._cache_put_bars(symbol, period, result, tail=False)
        return result

    def fetch_bars_tail(self, symbol: str, period: str = "daily") -> FetchResult:
        if settings.REALTIME_BARS_PROVIDER == "tencent":
            return self._fetch_tencent_bars(symbol, period, tail=True)
        cached = self._cache_get_bars(symbol, period, tail=True, allow_stale=False)
        if cached is not None:
            self._record_cache_hit(ENDPOINT_BARS)
            return cached
        with self._fetch_lock(symbol, period, "tail"):
            cached = self._cache_get_bars(symbol, period, tail=True, allow_stale=False)
            if cached is not None:
                self._record_cache_hit(ENDPOINT_BARS)
                return cached
            return self._fetch_bars_tail_uncached(symbol, period)

    def _fetch_bars_tail_uncached(self, symbol: str, period: str = "daily") -> FetchResult:
        """Fetch only the newest two bars used by WebSocket updates."""
        cached = self._cache_get_bars(symbol, period, tail=True, allow_stale=False)
        if cached is not None:
            self._record_cache_hit(ENDPOINT_BARS)
            return cached

        self._bump_request(ENDPOINT_BARS, period=period, scope="tail")
        frequency = {"daily": 9, "weekly": 5, "monthly": 6}.get(period, 9)
        df = self._fetch_frame("bars", symbol=symbol, frequency=frequency, offset=2)
        if df.empty:
            client_available = self.get_client() is not None
            result = FetchResult(
                status=STATUS_UNAVAILABLE if not client_available else STATUS_EMPTY,
                data=[],
                reason="no_healthy_server" if not client_available else None,
                selected_server=type(self)._selected_server,
            )
            if result.status == STATUS_UNAVAILABLE:
                self._record_unavailable(ENDPOINT_BARS, result.reason or "")
            stale = self._cache_get_bars(symbol, period, tail=True, allow_stale=True)
            if stale is not None and stale.status == STATUS_OK:
                return FetchResult(
                    status=STATUS_OK,
                    data=stale.data,
                    provider=stale.provider,
                    reason=result.reason,
                    selected_server=stale.selected_server,
                    served_at=time.time(),
                    cache_age_ms=stale.cache_age_ms,
                    fetched_at=stale.fetched_at,
                    market_at=stale.market_at,
                    stale=True,
                    cache_source=stale.cache_source,
                )
        else:
            records = self._normalise_frame(df, symbol)
            result = FetchResult(
                status=STATUS_OK,
                data=records,
                selected_server=type(self)._selected_server,
                fetched_at=time.time(),
                market_at=records[-1].get("date") if records else None,
            )
        if result.status != STATUS_UNAVAILABLE:
            self._cache_put_bars(symbol, period, result, tail=True)
            self._merge_tail_into_full(symbol, period, result)
        return result

    def _fetch_tencent_snapshot(self, symbols: list[str], *, indices: bool = False) -> FetchResult:
        from app.services.tencent_realtime import fetch_quotes

        endpoint = ENDPOINT_INDICES if indices else ENDPOINT_QUOTES
        key = f"tencent:{endpoint}:{','.join(sorted(set(symbols)))}"
        with self._fetch_lock(key, "snapshot", endpoint):
            cached = self._cache_get_snapshot(key)
            if cached is not None:
                self._record_cache_hit(endpoint)
                return cached
            self._bump_request(endpoint)
            try:
                records = fetch_quotes(symbols, timeout=settings.MOOTDX_TIMEOUT_S)
                received_at = time.time()
                if indices:
                    records = [{**row, "symbol": row["symbol"][2:]} for row in records]
                status = STATUS_OK if records else STATUS_EMPTY
                records = self._with_execution_meta(
                    records, status=status, stale=False, cache_age_ms=0
                )
                result = FetchResult(
                    status=status,
                    data=records,
                    provider="tencent",
                    fetched_at=received_at,
                    received_at=received_at,
                    market_at=min(row["market_at"] for row in records) if records else None,
                )
            except Exception as exc:
                logger.warning("Tencent %s unavailable: %s", endpoint, exc)
                self._record_unavailable(endpoint, "tencent_unavailable")
                stale = self._cache_get_snapshot(key, allow_stale=True)
                if stale is not None and stale.status == STATUS_OK:
                    return FetchResult(
                        status=STATUS_OK,
                        data=self._with_execution_meta(
                            stale.data,
                            status=STATUS_OK,
                            stale=True,
                            cache_age_ms=stale.cache_age_ms,
                        ),
                        provider="tencent",
                        reason="tencent_unavailable", stale=True,
                        cache_age_ms=stale.cache_age_ms, fetched_at=stale.fetched_at,
                        received_at=stale.received_at,
                        market_at=stale.market_at, cache_source=stale.cache_source,
                    )
                return FetchResult(
                    status=STATUS_UNAVAILABLE, provider="tencent",
                    reason="tencent_unavailable",
                )
            self._cache_put_snapshot(key, result)
            return result

    def fetch_quotes(self, symbols: list[str]) -> FetchResult:
        """Fetch latest quotes through the configured snapshot provider."""
        if settings.REALTIME_SNAPSHOT_PROVIDER == "tencent":
            return self._fetch_tencent_snapshot(symbols)
        cache_key = f"{ENDPOINT_QUOTES}:{','.join(sorted(set(symbols)))}"
        cached = self._cache_get_snapshot(cache_key)
        if cached is not None:
            self._record_cache_hit(ENDPOINT_QUOTES)
            return cached

        with self._fetch_lock(cache_key, "snapshot", "quotes"):
            cached = self._cache_get_snapshot(cache_key)
            if cached is not None:
                self._record_cache_hit(ENDPOINT_QUOTES)
                return cached
            return self._fetch_quotes_uncached(symbols, cache_key)

    def _fetch_quotes_uncached(
        self, symbols: list[str], cache_key: str
    ) -> FetchResult:

        self._bump_request(ENDPOINT_QUOTES)
        selected_before = type(self)._selected_server
        results: list[dict[str, Any]] = []
        for symbol in symbols:
            df = self._fetch_frame("bars", symbol=symbol, frequency=9, offset=2)
            if len(df) < 2:
                continue
            today, yesterday = df.iloc[-1], df.iloc[-2]
            close = float(today.get("close", 0))
            prev_close = float(yesterday.get("close", close))
            change = close - prev_close
            results.append(
                {
                    "symbol": symbol,
                    "open": float(today.get("open", 0)),
                    "high": float(today.get("high", 0)),
                    "low": float(today.get("low", 0)),
                    "close": close,
                    "volume": float(today.get("vol", today.get("volume", 0))),
                    "amount": float(today.get("amount", 0)),
                    "change": change,
                    "change_percent": (change / prev_close * 100) if prev_close else 0,
                    "prev_close": prev_close,
                }
            )

        if selected_before is not None and type(self)._selected_server != selected_before:
            self._record_failover(ENDPOINT_QUOTES)

        if not results and self.get_client() is None:
            result = FetchResult(
                status=STATUS_UNAVAILABLE,
                data=[],
                reason="no_healthy_server",
                selected_server=None,
            )
            self._record_unavailable(ENDPOINT_QUOTES, result.reason or "")
        elif not results:
            result = FetchResult(
                status=STATUS_EMPTY,
                data=[],
                selected_server=type(self)._selected_server,
            )
        else:
            result = FetchResult(
                status=STATUS_OK,
                data=results,
                selected_server=type(self)._selected_server,
                fetched_at=time.time(),
                market_at=str(results[-1].get("date")) if results else None,
            )

        if result.status == STATUS_UNAVAILABLE:
            stale = self._cache_get_snapshot(cache_key, allow_stale=True)
            if stale is not None and stale.status == STATUS_OK:
                return FetchResult(
                    status=STATUS_OK,
                    data=stale.data,
                    provider=stale.provider,
                    reason=result.reason,
                    selected_server=stale.selected_server,
                    served_at=time.time(),
                    cache_age_ms=stale.cache_age_ms,
                    fetched_at=stale.fetched_at,
                    market_at=stale.market_at,
                    stale=True,
                    cache_source=stale.cache_source,
                )
        if result.status != STATUS_UNAVAILABLE:
            self._cache_put_snapshot(cache_key, result)
        return result

    def fetch_indices(self) -> FetchResult:
        """Fetch snapshots for the major indices wrapped in ``FetchResult``."""
        if settings.REALTIME_SNAPSHOT_PROVIDER == "tencent":
            return self._fetch_tencent_snapshot(
                ["sh000001", "sz399001", "sh000300", "sz399006", "sh000688"],
                indices=True,
            )
        cached = self._cache_get_snapshot(ENDPOINT_INDICES)
        if cached is not None:
            self._record_cache_hit(ENDPOINT_INDICES)
            return cached

        with self._fetch_lock(ENDPOINT_INDICES, "snapshot", "indices"):
            cached = self._cache_get_snapshot(ENDPOINT_INDICES)
            if cached is not None:
                self._record_cache_hit(ENDPOINT_INDICES)
                return cached
            return self._fetch_indices_uncached()

    def _fetch_indices_uncached(self) -> FetchResult:

        self._bump_request(ENDPOINT_INDICES)
        selected_before = type(self)._selected_server

        index_codes = ["000001", "399001", "000300", "399006", "000688"]
        index_names = {
            "000001": "上证指数",
            "399001": "深证成指",
            "000300": "沪深300",
            "399006": "创业板指",
            "000688": "科创50",
        }
        results: list[dict[str, Any]] = []
        for code in index_codes:
            df = self._fetch_frame("index", symbol=code, frequency=9, offset=2)
            if len(df) < 2:
                continue
            today, yesterday = df.iloc[-1], df.iloc[-2]
            close = float(today.get("close", 0))
            prev_close = float(yesterday.get("close", close))
            change = close - prev_close
            results.append(
                {
                    "symbol": code,
                    "name": index_names[code],
                    "close": close,
                    "change": change,
                    "change_percent": (change / prev_close * 100) if prev_close else 0,
                    "prev_close": prev_close,
                }
            )

        if selected_before is not None and type(self)._selected_server != selected_before:
            self._record_failover(ENDPOINT_INDICES)

        if not results and self.get_client() is None:
            result = FetchResult(
                status=STATUS_UNAVAILABLE,
                data=[],
                reason="no_healthy_server",
                selected_server=None,
            )
            self._record_unavailable(ENDPOINT_INDICES, result.reason or "")
        elif not results:
            result = FetchResult(
                status=STATUS_EMPTY,
                data=[],
                selected_server=type(self)._selected_server,
            )
        else:
            result = FetchResult(
                status=STATUS_OK,
                data=results,
                selected_server=type(self)._selected_server,
                fetched_at=time.time(),
                market_at=str(results[-1].get("date")) if results else None,
            )

        if result.status == STATUS_UNAVAILABLE:
            stale = self._cache_get_snapshot(ENDPOINT_INDICES, allow_stale=True)
            if stale is not None and stale.status == STATUS_OK:
                return FetchResult(
                    status=STATUS_OK,
                    data=stale.data,
                    provider=stale.provider,
                    reason=result.reason,
                    selected_server=stale.selected_server,
                    served_at=time.time(),
                    cache_age_ms=stale.cache_age_ms,
                    fetched_at=stale.fetched_at,
                    market_at=stale.market_at,
                    stale=True,
                    cache_source=stale.cache_source,
                )
        if result.status != STATUS_UNAVAILABLE:
            self._cache_put_snapshot(ENDPOINT_INDICES, result)
        return result

    # ------------------------------------------------------------------
    # Backward-compatible list helpers
    # ------------------------------------------------------------------

    def _normalise_frame(self, df: pd.DataFrame, symbol: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            dt = str(row.get("datetime", ""))
            records.append(
                {
                    "date": dt[:10] if len(dt) >= 10 else dt,
                    "open": float(row.get("open", 0)),
                    "high": float(row.get("high", 0)),
                    "low": float(row.get("low", 0)),
                    "close": float(row.get("close", 0)),
                    "volume": float(row.get("vol", row.get("volume", 0))),
                    "amount": float(row.get("amount", 0)),
                    "symbol": symbol,
                }
            )
        return records

    def bars(
        self, symbol: str, frequency: int = 9, offset: int = 750
    ) -> pd.DataFrame:
        """Fetch stock K-lines; frequency 9/5/6 means daily/weekly/monthly."""
        return self._fetch_frame(
            "bars", symbol=symbol, frequency=frequency, offset=offset
        )

    def normalise_bars(
        self, symbol: str, frequency: int = 9, offset: int = 750
    ) -> list[dict[str, Any]]:
        """Convert mootdx bars to the stable HTTP/WebSocket response shape.

        Backward-compatible wrapper: returns ``list[dict]`` like before, while
        internally delegating through the envelope-aware path so caching and
        metrics still apply.
        """
        # Map frequency to period so we can share the envelope cache.
        period = {9: "daily", 5: "weekly", 6: "monthly"}.get(frequency, "daily")
        result = (
            self.fetch_bars_tail(symbol, period)
            if offset <= 2
            else self.fetch_bars(symbol, period)
        )
        # Trim to the requested ``offset`` so callers asking for a 2-bar tail
        # don't accidentally get the full 750-bar cache record.
        return list(result.data[-offset:]) if offset else result.data

    def get_realtime_quotes(self, symbols: list[str]) -> list[dict[str, Any]]:
        """Fetch the latest two bars and derive quotes for multiple stocks."""
        return self.fetch_quotes(symbols).data

    def get_index_realtime(self) -> list[dict[str, Any]]:
        """Fetch the main Shanghai/Shenzhen index snapshots."""
        return self.fetch_indices().data

    # ------------------------------------------------------------------
    # Health / observability surface
    # ------------------------------------------------------------------

    def get_provider_health(self) -> dict[str, Any]:
        """Return a JSON-serialisable view of the provider state."""
        cls = type(self)
        now = time.monotonic()
        candidates = self._server_candidates()
        with cls._cache_lock:
            cls._trim_memory_caches()
        healthy = [
            s for s in candidates if cls._unhealthy_until.get(s, 0) <= now
        ]
        return {
            "provider": "mootdx",
            "snapshot_provider": settings.REALTIME_SNAPSHOT_PROVIDER,
            "bars_provider": settings.REALTIME_BARS_PROVIDER,
            "selected_server": cls._selected_server,
            "total_servers": len(candidates),
            "healthy_count": len(healthy),
            "cooldown_count": len(candidates) - len(healthy),
            "cooldown_ttl_s": cls._unhealthy_ttl_s,
            "counters": {
                "requests": cls._request_count,
                "failovers": cls._failover_count,
                "cache_hits": cls._cache_hit_count,
                "provider_unavailable": cls._provider_unavailable_count,
            },
            "last_failure_reason": dict(cls._last_failure_reason),
            "cache": market_cache.stats(),
            "memory_cache": {
                "entries": len(cls._bars_cache) + len(cls._snapshot_cache),
                "bytes": cls._bars_cache_bytes + cls._snapshot_cache_bytes,
                "max_entries": _MEMORY_CACHE_MAX_ENTRIES,
                "max_bytes": _MEMORY_CACHE_MAX_BYTES,
                "evictions": cls._cache_evictions,
            },
        }


realtime_service = RealtimeService()

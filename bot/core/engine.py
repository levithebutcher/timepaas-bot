import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import aiohttp

from bot.config import VERIFY_SSL

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EngineProfile:
    key: str
    label: str
    aria2_splits: int
    http_per_host: int
    description: str


ENGINE_PROFILES: Dict[str, EngineProfile] = {
    "turbo": EngineProfile(
        key="turbo",
        label="⚡ Turbo (16-Split)",
        aria2_splits=16,
        http_per_host=16,
        description="Max multi-stream throughput & keep-alive pooling",
    ),
    "balanced": EngineProfile(
        key="balanced",
        label="⚖️ Balanced (8-Split)",
        aria2_splits=8,
        http_per_host=8,
        description="Smooth throughput with moderate RAM & socket footprint",
    ),
    "stealth": EngineProfile(
        key="stealth",
        label="🛡️ Stealth (4-Split)",
        aria2_splits=4,
        http_per_host=4,
        description="Low-concurrency pacing for strict rate-limited hosts",
    ),
}


class ButcherEngine:
    """
    BUTCHER TURBO ENGINE v2.0:
    - Shared keep-alive aiohttp ClientSession pool (DNS cache + TLS session reuse)
    - Rolling 5-second EMA speed & ETA estimator per active stream
    - Live-switchable concurrency profiles (Turbo / Balanced / Stealth)
    """

    def __init__(self, default_profile: str = "turbo"):
        self.profile_key: str = default_profile if default_profile in ENGINE_PROFILES else "turbo"
        self._session: Optional[aiohttp.ClientSession] = None
        self._session_loop: Optional[asyncio.AbstractEventLoop] = None
        self._samples: Dict[str, Tuple[float, int, float]] = {}  # task_id -> (last_ts, last_bytes, ema_bps)

    @property
    def profile(self) -> EngineProfile:
        return ENGINE_PROFILES[self.profile_key]

    def set_profile(self, key: str) -> EngineProfile:
        if key not in ENGINE_PROFILES:
            raise ValueError(f"Unknown engine profile: {key}")
        self.profile_key = key
        logger.info(f"ButcherEngine profile switched to: {self.profile.label}")
        return self.profile

    async def get_http_session(self) -> aiohttp.ClientSession:
        """Returns a shared keep-alive ClientSession bound to the running event loop."""
        loop = asyncio.get_running_loop()
        if (
            self._session is None
            or self._session.closed
            or self._session_loop is not loop
        ):
            if self._session is not None and not self._session.closed:
                try:
                    await self._session.close()
                except Exception:
                    pass
            connector = aiohttp.TCPConnector(
                limit=128,
                limit_per_host=self.profile.http_per_host,
                ttl_dns_cache=300,
                enable_cleanup_closed=True,
                ssl=None if VERIFY_SSL else False,
            )
            timeout = aiohttp.ClientTimeout(total=None, connect=45, sock_read=60)
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                read_bufsize=2 * 1024 * 1024,
            )
            self._session_loop = loop
        return self._session

    def record_progress(
        self,
        task_id: str,
        current_bytes: int,
        total_bytes: int = 0,
        start_time: Optional[float] = None,
        now: Optional[float] = None,
    ) -> Tuple[float, float]:
        """
        Computes a responsive rolling EMA transfer speed (bytes/sec) and ETA (seconds).
        Prevents stale cumulative averages from masking recent throttling or bursts.
        """
        ts = now if now is not None else time.time()
        prev = self._samples.get(task_id)
        ema_bps = 0.0

        if prev is not None:
            last_ts, last_bytes, last_ema = prev
            dt = ts - last_ts
            db = current_bytes - last_bytes
            if dt >= 0.35 and db >= 0:
                inst_bps = db / dt
                ema_bps = inst_bps if last_ema <= 0 else (0.35 * inst_bps + 0.65 * last_ema)
                self._samples[task_id] = (ts, current_bytes, ema_bps)
            else:
                ema_bps = last_ema
        else:
            if start_time and current_bytes > 0 and ts > start_time:
                ema_bps = current_bytes / (ts - start_time)
            self._samples[task_id] = (ts, current_bytes, ema_bps)

        if ema_bps <= 0 and start_time and current_bytes > 0 and ts > start_time:
            ema_bps = current_bytes / (ts - start_time)

        eta = 0.0
        if total_bytes > current_bytes and ema_bps > 0:
            eta = (total_bytes - current_bytes) / ema_bps

        # Cap tracking table size in case a caller forgets clear_task
        if len(self._samples) > 512:
            oldest_key = next(iter(self._samples))
            if oldest_key != task_id:
                self._samples.pop(oldest_key, None)

        return ema_bps, eta

    def clear_task(self, task_id: str):
        self._samples.pop(task_id, None)

    def get_telemetry(self) -> dict:
        return {
            "version": "BUTCHER ENGINE v2.0",
            "profile": self.profile.key,
            "profile_label": self.profile.label,
            "aria2_splits": self.profile.aria2_splits,
            "http_per_host": self.profile.http_per_host,
            "http_pool_active": bool(self._session is not None and not self._session.closed),
            "tracked_streams": len(self._samples),
        }

    async def close(self):
        if self._session is not None and not self._session.closed:
            try:
                await self._session.close()
            except Exception:
                pass
        self._session = None
        self._session_loop = None
        self._samples.clear()


butcher_engine = ButcherEngine()

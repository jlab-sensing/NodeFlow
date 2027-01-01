import logging
import os
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

logger = logging.getLogger("app.dirtviz_metrics")


def is_metrics_enabled() -> bool:
    return os.getenv("DIRTVIZ_METRICS", "").strip() == "1"


@dataclass
class DirtvizRequestMetrics:
    request_id: str
    route: str
    started_at: float = field(default_factory=time.perf_counter)
    upstream_calls: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    coalesced_waits: int = 0
    cells: set[int] = field(default_factory=set)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def has_activity(self) -> bool:
        return bool(
            self.upstream_calls
            or self.cache_hits
            or self.cache_misses
            or self.coalesced_waits
        )

    def total_ms(self) -> float:
        return (time.perf_counter() - self.started_at) * 1000

    def record_call(
        self,
        method: str,
        path: str,
        status: int | str,
        duration_ms: float,
    ) -> None:
        self.upstream_calls += 1
        self.calls.append(
            {
                "method": method,
                "path": path,
                "status": status,
                "duration_ms": round(duration_ms, 2),
            }
        )

    def record_cache_hit(self) -> None:
        self.cache_hits += 1

    def record_cache_miss(self) -> None:
        self.cache_misses += 1

    def record_coalesced_wait(self) -> None:
        self.coalesced_waits += 1

    def record_cell(self, cell_id: int) -> None:
        self.cells.add(cell_id)


_current_metrics: ContextVar[DirtvizRequestMetrics | None] = ContextVar(
    "dirtviz_request_metrics",
    default=None,
)


def start_request_metrics(
    route: str,
    request_id: str | None = None,
) -> tuple[DirtvizRequestMetrics, Token[DirtvizRequestMetrics | None]]:
    tracker = DirtvizRequestMetrics(
        request_id=request_id or uuid4().hex[:8],
        route=route,
    )
    token = _current_metrics.set(tracker)
    return tracker, token


def reset_request_metrics(token: Token[DirtvizRequestMetrics | None]) -> None:
    _current_metrics.reset(token)


def get_request_metrics() -> DirtvizRequestMetrics | None:
    return _current_metrics.get()


def record_upstream_call(
    method: str,
    path: str,
    status: int | str,
    duration_ms: float,
) -> None:
    tracker = _current_metrics.get()
    if tracker is None:
        return
    tracker.record_call(method, path, status, duration_ms)


def record_cache_hit() -> None:
    tracker = _current_metrics.get()
    if tracker is None:
        return
    tracker.record_cache_hit()


def record_cache_miss() -> None:
    tracker = _current_metrics.get()
    if tracker is None:
        return
    tracker.record_cache_miss()


def record_coalesced_wait() -> None:
    tracker = _current_metrics.get()
    if tracker is None:
        return
    tracker.record_coalesced_wait()


def record_cell(cell_id: int) -> None:
    tracker = _current_metrics.get()
    if tracker is None:
        return
    tracker.record_cell(cell_id)


def log_request_metrics(tracker: DirtvizRequestMetrics) -> None:
    if not tracker.has_activity():
        return
    logger.info(
        "dirtviz_metrics request_id=%s route=%s cells=%s "
        "upstream_calls=%d cache_hits=%d cache_misses=%d coalesced_waits=%d total_ms=%.2f",
        tracker.request_id,
        tracker.route,
        sorted(tracker.cells),
        tracker.upstream_calls,
        tracker.cache_hits,
        tracker.cache_misses,
        tracker.coalesced_waits,
        tracker.total_ms(),
    )

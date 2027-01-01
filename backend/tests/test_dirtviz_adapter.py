import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.models.shared import CellMetadata
from app.services import dirtviz_adapter as dirtviz
from app.services import dirtviz_metrics, ents_client


@pytest.fixture(autouse=True)
def reset_dirtviz_state(monkeypatch):
    monkeypatch.setenv("ENTS_SOURCE_INSTANCE", "test-dirtviz")
    monkeypatch.setenv("ENTS_API_BASE_URL", "https://dirtviz.example")
    monkeypatch.setenv("ENTS_API_KEY", "test-api-key")
    dirtviz.clear_caches()
    dirtviz.reset_concurrency_limiter()
    yield
    dirtviz.clear_caches()
    dirtviz.reset_concurrency_limiter()


def make_cell(
    cell_id=1,
    name="Cell 1",
    enabled=True,
    source_instance="test-dirtviz",
):
    return SimpleNamespace(
        uuid=uuid4(),
        source_instance=source_instance,
        cell_id=cell_id,
        cached_name=name,
        enabled=enabled,
    )


def make_metadata(name="Updated Cell"):
    return CellMetadata(
        name=name,
        location="Lab",
        latitude=37.0,
        longitude=-122.0,
        archive=False,
    )


def test_directory_rejects_invalid_rows(monkeypatch):
    invalid_payloads = [
        {"not": "a list"},
        [{"id": 0, "name": "Bad"}],
        [{"id": "1", "name": "Bad"}],
        [{"id": True, "name": "Bad"}],
        [{"id": 1, "name": 123}],
        [{"id": 1, "name": "A"}, {"id": 1, "name": "Duplicate"}],
    ]

    async def run():
        for payload in invalid_payloads:
            dirtviz.clear_caches()

            async def fake_upstream(method, path, **kwargs):
                return payload

            monkeypatch.setattr(dirtviz, "upstream", fake_upstream)
            with pytest.raises(HTTPException) as exc_info:
                await dirtviz.directory()
            assert exc_info.value.status_code == 502

    asyncio.run(run())


def test_directory_caches_within_ttl_and_expires(monkeypatch):
    monkeypatch.setenv("DIRTVIZ_DIRECTORY_CACHE_TTL_SECONDS", "30")
    now = {"value": 100.0}
    calls = 0

    monkeypatch.setattr(dirtviz.time, "monotonic", lambda: now["value"])

    async def fake_upstream(method, path, **kwargs):
        nonlocal calls
        calls += 1
        return [{"id": 1, "name": f"Cell v{calls}"}]

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)

    async def run():
        first = await dirtviz.directory()
        now["value"] = 129.0
        second = await dirtviz.directory()
        now["value"] = 131.0
        third = await dirtviz.directory()
        return first, second, third

    first, second, third = asyncio.run(run())
    assert calls == 2
    assert first == [{"id": 1, "name": "Cell v1"}]
    assert second == [{"id": 1, "name": "Cell v1"}]
    assert third == [{"id": 1, "name": "Cell v2"}]


def test_directory_does_not_cache_errors(monkeypatch):
    attempts = 0

    async def fake_upstream(method, path, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise HTTPException(502, "upstream unavailable")
        return [{"id": 7, "name": "Recovered"}]

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)

    async def run():
        with pytest.raises(HTTPException) as exc_info:
            await dirtviz.directory()
        assert exc_info.value.status_code == 502
        return await dirtviz.directory()

    result = asyncio.run(run())
    assert attempts == 2
    assert result == [{"id": 7, "name": "Recovered"}]


def test_directory_coalesces_concurrent_misses(monkeypatch):
    calls = 0
    release = None

    async def fake_upstream(method, path, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        await release.wait()
        return [{"id": 1, "name": "Shared"}]

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)

    async def run():
        nonlocal release
        release = asyncio.Event()
        tracker, token = dirtviz_metrics.start_request_metrics("/test")
        try:
            tasks = [asyncio.create_task(dirtviz.directory()) for _ in range(10)]
            await asyncio.sleep(0.01)
            release.set()
            results = await asyncio.gather(*tasks)
            return results, tracker
        finally:
            dirtviz_metrics.reset_request_metrics(token)

    results, tracker = asyncio.run(run())
    assert calls == 1
    assert all(result == [{"id": 1, "name": "Shared"}] for result in results)
    assert tracker.cache_misses == 1
    assert tracker.cache_hits == 0
    assert tracker.coalesced_waits == 9


def test_directory_keeps_shared_fetch_alive_when_waiter_cancelled(monkeypatch):
    calls = 0

    async def fake_upstream(method, path, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return [{"id": 42, "name": "Alive"}]

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)

    async def run():
        waiter1 = asyncio.create_task(dirtviz.directory())
        waiter2 = asyncio.create_task(dirtviz.directory())
        await asyncio.sleep(0.005)
        waiter1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter1
        return await waiter2

    result = asyncio.run(run())
    assert calls == 1
    assert result == [{"id": 42, "name": "Alive"}]


def test_catalog_overlays_fresh_public_cell_across_cache_hits(monkeypatch):
    calls = 0

    async def fake_upstream(method, path, **kwargs):
        nonlocal calls
        calls += 1
        if path == "/api/cell/":
            return [{"id": 5, "name": "Remote 5"}]
        if path == "/api/cell/5/sensors":
            return []
        if path == "/api/catalog/sensors":
            return {"entries": [{"panel_id": "power-vi"}]}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)

    row1 = make_cell(cell_id=5, name="Local One", enabled=True)
    row2 = make_cell(cell_id=5, name="Local Two", enabled=True)
    disabled = make_cell(cell_id=5, name="Disabled", enabled=False)

    async def run():
        first = await dirtviz.catalog(row1)
        second = await dirtviz.catalog(row2)
        third = await dirtviz.catalog(disabled)
        return first, second, third

    first, second, third = asyncio.run(run())
    assert calls == 3
    assert first["uuid"] == str(row1.uuid)
    assert second["uuid"] == str(row2.uuid)
    assert first["uuid"] != second["uuid"]
    assert second["name"] == "Remote 5"
    assert third["status"] == "disabled"
    assert third["uuid"] == str(disabled.uuid)
    assert third["enabled"] is False


def test_catalog_skips_caching_degraded_responses(monkeypatch):
    attempt = 0

    async def fake_upstream(method, path, **kwargs):
        nonlocal attempt
        if path == "/api/cell/":
            return [{"id": 9, "name": "Cell 9"}]
        if path == "/api/cell/9/sensors":
            return []
        if path == "/api/catalog/sensors":
            attempt += 1
            if attempt == 1:
                raise HTTPException(502, "catalog blip")
            return {"entries": [{"panel_id": "teros"}]}
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)
    row = make_cell(cell_id=9, name="Cell 9")

    async def run():
        degraded = await dirtviz.catalog(row)
        recovered = await dirtviz.catalog(row)
        return degraded, recovered

    degraded, recovered = asyncio.run(run())
    assert attempt == 2
    assert degraded["status"] == "partial"
    assert any(err["scope"] == "catalog" for err in degraded["errors"])
    assert recovered["status"] == "ready"
    assert recovered["errors"] == []


def test_catalog_invalidated_on_mutations(monkeypatch):
    version = 1

    async def fake_upstream(method, path, **kwargs):
        if path == "/api/cell/" and method == "GET":
            return [{"id": 3, "name": f"Cell v{version}"}]
        if path == "/api/cell/3/sensors":
            return []
        if path == "/api/catalog/sensors":
            return {"entries": []}
        if path == "/api/user" and method == "GET":
            return {"email": "svc@example.com"}
        if path == "/api/cell/" and method == "POST":
            return {"id": 3}
        if path == "/api/cell/3" and method == "PUT":
            return {"ok": True}
        raise AssertionError(f"unexpected {method} {path}")

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)
    monkeypatch.setattr(
        dirtviz,
        "save_selection",
        lambda session, remote: make_cell(cell_id=remote["id"], name=remote["name"]),
    )

    row = make_cell(cell_id=3, name="Cell v1")
    fake_session = MagicMock()

    async def run():
        nonlocal version
        # Populate caches
        initial = await dirtviz.catalog(row)
        assert initial["name"] == "Cell v1"

        # select_cell invalidates
        version = 2
        await dirtviz.select_cell(fake_session, 3)
        after_select = await dirtviz.catalog(row)
        assert after_select["name"] == "Cell v2"

        # register_cell invalidates
        version = 3
        await dirtviz.register_cell(fake_session, make_metadata("Cell v3"))
        after_register = await dirtviz.catalog(row)
        assert after_register["name"] == "Cell v3"

        # update_metadata invalidates
        version = 4
        await dirtviz.update_metadata(fake_session, row, make_metadata("Cell v4"))
        after_update = await dirtviz.catalog(row)
        assert after_update["name"] == "Cell v4"

    asyncio.run(run())


def test_availability_batches_multiple_cell_ids(monkeypatch):
    captured = {}

    async def fake_upstream(method, path, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["params"] = kwargs.get("params")
        return {
            "earliest_timestamp": "2026-01-01T00:00:00+00:00",
            "latest_timestamp": "2026-01-02T00:00:00+00:00",
            "has_recent_data": True,
        }

    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)
    rows = [
        make_cell(cell_id=5, enabled=True),
        make_cell(cell_id=2, enabled=True),
        make_cell(cell_id=5, enabled=True),
        make_cell(cell_id=9, enabled=False),
    ]

    result = asyncio.run(dirtviz.availability(rows))
    assert captured == {
        "method": "GET",
        "path": "/api/data-availability",
        "params": {"cell_ids": "2,5"},
    }
    assert result["has_recent_data"] is True


def test_safe_catalog_returns_error_shape_on_http_exception(monkeypatch):
    async def failing_catalog(row):
        raise HTTPException(502, "boom")

    monkeypatch.setattr(dirtviz, "catalog", failing_catalog)
    row = make_cell(cell_id=12, name="Broken")

    result = asyncio.run(dirtviz.safe_catalog(row))
    assert result == {
        "uuid": str(row.uuid),
        "source_instance": "test-dirtviz",
        "cell_id": 12,
        "name": "Broken",
        "enabled": True,
        "status": "error",
        "channels": [],
        "entries": [],
        "metadata": None,
        "errors": [{"scope": "cell", "error": "boom"}],
    }


def test_global_semaphore_limits_peak_concurrency(monkeypatch):
    monkeypatch.setenv("DIRTVIZ_MAX_CONCURRENCY", "3")
    dirtviz.reset_concurrency_limiter()

    active = 0
    peak = 0

    async def slow_get(path, params=None):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            return {"ok": True}
        finally:
            active -= 1

    monkeypatch.setattr(dirtviz, "ents_get", slow_get)

    async def run():
        await asyncio.gather(
            *(dirtviz.upstream("GET", f"/api/test/{i}") for i in range(10))
        )

    asyncio.run(run())
    assert peak == 3


def test_history_skips_absent_legacy_and_empty_sensors(monkeypatch):
    called_paths = []
    start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc)

    async def fake_catalog(row):
        return {
            "name": "Cell 1",
            "errors": [],
            "channels": [
                {
                    "key": "sensor:10",
                    "source": "sensor",
                    "sensor_id": 10,
                    "name": "Empty",
                    "measurement": "CO2",
                    "data_type": "float",
                    "has_data": False,
                },
                {
                    "key": "sensor:11",
                    "source": "sensor",
                    "sensor_id": 11,
                    "name": "Present",
                    "measurement": "CO2",
                    "data_type": "float",
                    "has_data": True,
                },
            ],
        }

    async def fake_upstream(method, path, **kwargs):
        called_paths.append((path, kwargs.get("params", {}).get("name")))
        return {
            "timestamp": ["Thu, 01 Jan 2026 00:00:00 GMT"],
            "data": [412.5],
        }

    monkeypatch.setattr(dirtviz, "catalog", fake_catalog)
    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)

    result = asyncio.run(dirtviz.history(make_cell(cell_id=1), start, end, "hour"))
    assert called_paths == [("/api/sensor/", "Present")]
    assert result["power"] == {
        "status": "ready",
        "data": {"timestamp": [], "v": [], "i": [], "p": []},
    }
    assert result["teros"] == {
        "status": "ready",
        "data": {
            "timestamp": [],
            "vwc": [],
            "temp": [],
            "ec": [],
            "raw_vwc": [],
            "vwc_unit": "%",
            "raw_vwc_unit": "raw",
        },
    }
    assert result["sensors"]["10"] == {
        "status": "ready",
        "data": {
            "timestamp": [],
            "data": [],
            "measurement": "CO2",
            "unit": "",
            "type": "float",
        },
    }
    assert result["sensors"]["11"]["status"] == "ready"
    assert result["sensors"]["11"]["data"]["data"] == [412.5]


def test_history_fetches_when_has_data_is_none(monkeypatch):
    called_paths = []
    start = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc)

    async def fake_catalog(row):
        return {
            "name": "Cell 2",
            "errors": [{"scope": "catalog", "error": "down"}],
            "channels": [
                {
                    "key": "power:v",
                    "source": "power",
                    "field": "v",
                    "has_data": None,
                },
                {
                    "key": "teros:vwc",
                    "source": "teros",
                    "field": "vwc",
                    "has_data": None,
                },
                {
                    "key": "sensor:20",
                    "source": "sensor",
                    "sensor_id": 20,
                    "name": "Unknown",
                    "measurement": "Temp",
                    "data_type": "float",
                    "has_data": None,
                },
            ],
        }

    async def fake_upstream(method, path, **kwargs):
        called_paths.append(path)
        if path.startswith("/api/power/"):
            return {"timestamp": [], "v": [], "i": [], "p": []}
        if path.startswith("/api/teros/"):
            return {"timestamp": [], "vwc": [], "temp": [], "ec": [], "raw_vwc": []}
        return {"timestamp": [], "data": []}

    monkeypatch.setattr(dirtviz, "catalog", fake_catalog)
    monkeypatch.setattr(dirtviz, "upstream", fake_upstream)

    asyncio.run(dirtviz.history(make_cell(cell_id=2), start, end, "hour"))
    assert sorted(called_paths) == [
        "/api/power/2",
        "/api/sensor/",
        "/api/teros/2",
    ]


def test_ents_client_reuses_pool_passes_headers_per_request_and_closes(monkeypatch):
    created = []

    class FakeResponse:
        status_code = 200
        content = b'{"ok": true}'
        text = '{"ok": true}'

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class FakeAsyncClient:
        def __init__(self, *, base_url, timeout, limits, follow_redirects):
            self.base_url = base_url
            self.timeout = timeout
            self.limits = limits
            self.follow_redirects = follow_redirects
            self.is_closed = False
            self.requests = []
            created.append(self)

        async def request(self, method, path, *, headers, json, params):
            self.requests.append((method, path, headers, json, params))
            return FakeResponse()

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    async def run():
        monkeypatch.setenv("ENTS_API_BASE_URL", "https://instance-a.example")
        monkeypatch.setenv("ENTS_API_KEY", "key-1")
        await ents_client.ents_get("/api/cell/")

        monkeypatch.setenv("ENTS_API_KEY", "key-2")
        await ents_client.ents_get("/api/user")

        monkeypatch.setenv("ENTS_API_BASE_URL", "https://instance-b.example")
        await ents_client.ents_post("/api/cell/", json={"name": "New"})

        assert len(created) == 2
        client_a, client_b = created
        assert client_a.timeout.read == 20.0
        assert client_a.timeout.connect == 5.0
        assert client_a.limits.max_connections == 20
        assert client_a.limits.max_keepalive_connections == 10
        assert client_a.follow_redirects is True
        assert client_a.requests[0][2] == {"X-API-Key": "key-1"}
        assert client_a.requests[1][2] == {"X-API-Key": "key-2"}
        assert client_b.requests[0][2] == {"X-API-Key": "key-2"}

        await ents_client.close_ents_clients()
        assert client_a.is_closed is True
        assert client_b.is_closed is True
        assert ents_client._clients == {}

    asyncio.run(run())


def test_dirtviz_metrics_disabled_by_default_and_isolated_when_enabled(
    monkeypatch, caplog
):
    from app.main import dirtviz_metrics_middleware

    mini_app = FastAPI()
    mini_app.middleware("http")(dirtviz_metrics_middleware)

    @mini_app.get("/cells/{cell_id}")
    async def endpoint(cell_id: int):
        dirtviz_metrics.record_cell(cell_id)
        dirtviz_metrics.record_cache_miss()
        dirtviz_metrics.record_upstream_call("GET", f"/api/cell/{cell_id}", 200, 12.5)
        return {"ok": True}

    caplog.set_level(logging.INFO, logger="app.dirtviz_metrics")
    test_client = TestClient(mini_app)

    monkeypatch.delenv("DIRTVIZ_METRICS", raising=False)
    res_off = test_client.get("/cells/7", headers={"X-API-Key": "secret-value"})
    assert res_off.status_code == 200
    assert caplog.records == []

    monkeypatch.setenv("DIRTVIZ_METRICS", "1")
    res_on = test_client.get("/cells/7", headers={"X-API-Key": "secret-value"})
    assert res_on.status_code == 200
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "dirtviz_metrics" in message
    assert "route=/cells/{cell_id}" in message
    assert "cells=[7]" in message
    assert "upstream_calls=1" in message
    assert "cache_hits=0" in message
    assert "cache_misses=1" in message
    assert "coalesced_waits=0" in message
    assert "secret-value" not in message

    async def worker(route, cell_id, hits):
        tracker, token = dirtviz_metrics.start_request_metrics(route)
        try:
            dirtviz_metrics.record_cell(cell_id)
            for _ in range(hits):
                dirtviz_metrics.record_cache_hit()
                await asyncio.sleep(0)
            return (tracker.route, sorted(tracker.cells), tracker.cache_hits)
        finally:
            dirtviz_metrics.reset_request_metrics(token)

    async def run_concurrent():
        return await asyncio.gather(
            worker("/a", 1, 2),
            worker("/b", 2, 5),
        )

    assert asyncio.run(run_concurrent()) == [
        ("/a", [1], 2),
        ("/b", [2], 5),
    ]

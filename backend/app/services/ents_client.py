import asyncio
import os
import time
from typing import Any

import httpx
from fastapi import HTTPException, Request, Response

from app.services.dirtviz_metrics import record_upstream_call

DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_CONNECTIONS = 20
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 10
AUTH_FORWARD_HEADERS = {"authorization", "cookie", "content-type", "accept"}
AUTH_RESPONSE_HEADERS = {"content-type"}

_clients: dict[
    tuple[int, str], tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]
] = {}


def _build_timeout() -> httpx.Timeout:
    return httpx.Timeout(
        DEFAULT_TIMEOUT_SECONDS,
        connect=DEFAULT_CONNECT_TIMEOUT_SECONDS,
    )


def _build_limits() -> httpx.Limits:
    return httpx.Limits(
        max_connections=DEFAULT_MAX_CONNECTIONS,
        max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
    )


def _prune_stale_clients() -> None:
    for key, (entry_loop, client) in list(_clients.items()):
        if entry_loop.is_closed() or client.is_closed:
            _clients.pop(key, None)


def get_ents_client(base_url: str | None = None) -> httpx.AsyncClient:
    resolved_base_url = (
        base_url.rstrip("/") if base_url is not None else get_ents_base_url()
    )
    loop = asyncio.get_running_loop()
    key = (id(loop), resolved_base_url)

    _prune_stale_clients()

    existing = _clients.get(key)
    if existing is not None:
        existing_loop, existing_client = existing
        if (
            existing_loop is loop
            and not existing_loop.is_closed()
            and not existing_client.is_closed
        ):
            return existing_client

    client = httpx.AsyncClient(
        base_url=resolved_base_url,
        timeout=_build_timeout(),
        limits=_build_limits(),
        follow_redirects=True,
    )
    _clients[key] = (loop, client)
    return client


async def close_ents_clients() -> None:
    loop = asyncio.get_running_loop()
    to_close: list[httpx.AsyncClient] = []

    for key, (entry_loop, client) in list(_clients.items()):
        if entry_loop is loop:
            _clients.pop(key, None)
            if not client.is_closed:
                to_close.append(client)
        elif entry_loop.is_closed() or client.is_closed:
            _clients.pop(key, None)

    for client in to_close:
        await client.aclose()


async def _ents_request(
    method: str,
    path: str,
    *,
    json: Any | None = None,
    params: dict[str, Any] | None = None,
    allow_empty_response: bool = False,
) -> Any:
    base_url = get_ents_base_url()
    client = get_ents_client(base_url)
    headers = get_ents_headers()
    started_at = time.perf_counter()
    status: int | str = "error"

    try:
        response = await client.request(
            method,
            path,
            headers=headers,
            json=json,
            params=params,
        )
        status = response.status_code
        response.raise_for_status()
        if allow_empty_response and not response.content:
            return {}
        return response.json()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=exc.response.status_code,
            detail=exc.response.text,
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"ENTS request failed: {exc}",
        ) from exc
    finally:
        duration_ms = (time.perf_counter() - started_at) * 1000
        record_upstream_call(method, path, status, duration_ms)


def get_ents_base_url() -> str:
    base_url = os.getenv("ENTS_API_BASE_URL", "").rstrip("/")
    if not base_url:
        raise HTTPException(
            status_code=500, detail="ENTS_API_BASE_URL is not configured"
        )
    return base_url


def get_ents_headers() -> dict[str, str]:
    api_key = os.getenv("ENTS_API_KEY", "")
    if not api_key:
        return {}

    header_name = os.getenv("ENTS_API_KEY_HEADER", "X-API-Key")
    header_value = f"{api_key}"
    return {header_name: header_value}


def get_forwarded_auth_headers(request: Request) -> dict[str, str]:
    return {
        key: value
        for key, value in request.headers.items()
        if key.lower() in AUTH_FORWARD_HEADERS
    }


async def ents_auth_request(
    request: Request, path: str, method: str = "GET"
) -> Response:
    """Forward user auth/session requests to ENTS without JSON coercion.

    ENTS auth endpoints return raw access-token bodies and set/clear refresh-token
    cookies. This helper preserves those response details instead of using the
    normal API-key-backed JSON helpers.
    """
    try:
        body = await request.body()
        async with httpx.AsyncClient(
            base_url=get_ents_base_url(),
            timeout=DEFAULT_TIMEOUT_SECONDS,
            follow_redirects=True,
        ) as client:
            ents_response = await client.request(
                method,
                path,
                params=dict(request.query_params),
                content=body or None,
                headers=get_forwarded_auth_headers(request),
            )

        headers = {
            key: value
            for key, value in ents_response.headers.items()
            if key.lower() in AUTH_RESPONSE_HEADERS
        }
        response = Response(
            content=ents_response.content,
            status_code=ents_response.status_code,
            headers=headers,
        )

        for cookie in ents_response.headers.get_list("set-cookie"):
            response.headers.append("set-cookie", cookie)

        return response
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"ENTS auth request failed: {exc}",
        ) from exc


async def ents_get(path: str, params: dict[str, Any] | None = None) -> Any:
    return await _ents_request("GET", path, params=params)


async def ents_post(
    path: str, json: Any | None = None, params: dict[str, Any] | None = None
) -> Any:
    return await _ents_request("POST", path, json=json, params=params)


async def ents_put(
    path: str, json: Any | None = None, params: dict[str, Any] | None = None
) -> Any:
    return await _ents_request("PUT", path, json=json, params=params)


async def ents_delete(path: str, params: dict[str, Any] | None = None) -> Any:
    return await _ents_request(
        "DELETE",
        path,
        params=params,
        allow_empty_response=True,
    )


def get_ents_source_instance() -> str:
    instance = os.getenv("ENTS_SOURCE_INSTANCE", "").strip()
    if not instance:
        raise HTTPException(
            status_code=500,
            detail="ENTS_SOURCE_INSTANCE is not configured",
        )
    return instance

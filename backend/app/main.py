import asyncio
import os
from contextlib import asynccontextmanager, suppress

import socketio
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.auth.routes import router as auth_router
from app.realtime_sensors import sio
from app.routers.apikey import router as apikey_router
from app.routers.cells import router as cell_router
from app.routers.chart_data import router as chart_data_router
from app.routers.chart_sources import router as chart_sources_router
from app.routers.data_availability import router as data_availability_router
from app.routers.deployments import router as deployments_router
from app.routers.groups import router as groups_router
from app.routers.logger import router as logger_router
from app.routers.public_deployments import router as public_deployments_router
from app.routers.sensor import router as sensor_router
from app.routers.sensor_data import router as sensor_data_router
from app.routers.shared_cells import router as shared_cells_router
from app.routers.solenoid import router as solenoid_router
from app.routers.tag import router as tag_router
from app.routers.test_solenoid import router as test_solenoid_router
from app.routers.users import router as user_router
from app.services.activation_engine import run_activation_loop
from app.services.dirtviz_metrics import (
    is_metrics_enabled,
    log_request_metrics,
    reset_request_metrics,
    start_request_metrics,
)
from app.services.ents_client import close_ents_clients
from app.services.sensor_reading_collector import run_sensor_reading_collection_loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    activation_task = asyncio.create_task(run_activation_loop())
    reading_collection_task = asyncio.create_task(run_sensor_reading_collection_loop())

    try:
        yield
    finally:
        activation_task.cancel()
        reading_collection_task.cancel()
        for task in (activation_task, reading_collection_task):
            with suppress(asyncio.CancelledError):
                await task
        await close_ents_clients()


fastapi_app = FastAPI(title="NodeFlow API", lifespan=lifespan)  # fastapi application

# Allow frontend to communicate with backend
cors_origins = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS",
        "http://localhost:3001",
    ).split(",")
    if origin.strip()
]
fastapi_app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@fastapi_app.middleware("http")
async def dirtviz_metrics_middleware(request: Request, call_next):
    if not is_metrics_enabled():
        return await call_next(request)

    tracker, token = start_request_metrics(route=request.url.path)
    try:
        return await call_next(request)
    finally:
        route = request.scope.get("route")
        route_path = getattr(route, "path", None)
        if isinstance(route_path, str):
            tracker.route = route_path
        log_request_metrics(tracker)
        reset_request_metrics(token)


fastapi_app.include_router(solenoid_router)
fastapi_app.include_router(sensor_router)
fastapi_app.include_router(logger_router)
fastapi_app.include_router(groups_router)
fastapi_app.include_router(cell_router)
fastapi_app.include_router(data_availability_router)
fastapi_app.include_router(tag_router)
fastapi_app.include_router(user_router)
fastapi_app.include_router(apikey_router)
fastapi_app.include_router(auth_router)
fastapi_app.include_router(test_solenoid_router)
fastapi_app.include_router(chart_sources_router)
fastapi_app.include_router(chart_data_router)
fastapi_app.include_router(sensor_data_router)
fastapi_app.include_router(shared_cells_router)
fastapi_app.include_router(deployments_router)
fastapi_app.include_router(public_deployments_router)


@fastapi_app.get("/")
async def root():
    return {"message": "It's Working!!!"}


app = socketio.ASGIApp(
    sio,
    other_asgi_app=fastapi_app,
)

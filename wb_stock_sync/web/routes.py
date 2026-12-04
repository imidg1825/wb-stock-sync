import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from wb_stock_sync.runtime import open_dashboard, open_engine
from wb_stock_sync.services.status_service import StatusService
from wb_stock_sync.services.sync_engine import SyncEngine
from wb_stock_sync.utils.logging import get_logger

logger = get_logger(__name__)

# Global instances (initialized in lifespan)
status_service: StatusService | None = None
DASHBOARD_ONLY = False
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global status_service
    if DASHBOARD_ONLY:
        async with open_dashboard() as backend:
            status_service = StatusService(backend.storage, backend, is_view_only=True)
            try:
                yield
            finally:
                status_service = None
        return

    async with open_engine() as engine:
        status_service = StatusService(engine.storage, engine)
        task = asyncio.create_task(run_sync_loop(engine))
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                status_service = None


async def run_sync_loop(engine: SyncEngine):
    """Run one cycle at a time; don't spawn catch-up work after slow cycles."""
    loop = asyncio.get_running_loop()
    interval = engine.config.sync_interval_seconds
    while True:
        start = loop.time()
        try:
            await engine.run_cycle()
        except Exception:
            logger.exception("Sync loop error")
        await asyncio.sleep(max(1, interval - (loop.time() - start)))


app = FastAPI(title="WB Stock Sync", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def status_page(request: Request):
    """Status page with all required fields."""
    if status_service is None:
        raise HTTPException(503, "Сервис ещё не инициализирован")
    status = status_service.get_status()
    return templates.TemplateResponse(
        request=request,
        name="status.html",
        context={"status": status.model_dump(mode="json")},
    )


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok"}


@app.get("/status-json")
async def status_json():
    """Status as JSON for programmatic access."""
    if status_service is None:
        raise HTTPException(503, "Сервис ещё не инициализирован")
    status = status_service.get_status()
    return JSONResponse(status.model_dump(mode="json"))

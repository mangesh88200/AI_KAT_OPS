"""
FastAPI app that enqueues GitLab webhook payloads to Redis (RQ).
"""
from contextlib import asynccontextmanager
import logging
import os
import hashlib
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from redis import Redis
from redis.exceptions import RedisError
from rq import Queue
from rq_dashboard_fast import RedisQueueDashboard
from dotenv import load_dotenv
from database import init_db_pool
from logger import setup_logging
load_dotenv()

setup_logging(service_name="cicd-logs-api")
logger = logging.getLogger(__name__)

APP_PORT = int(os.environ.get("APP_PORT", 5000))
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_PORT", 6379))
REDIS_DB = int(os.environ.get("REDIS_DB", 0))
REDIS_SOCKET_TIMEOUT = int(os.environ.get("REDIS_SOCKET_TIMEOUT", 5))
REDIS_CONNECT_TIMEOUT = int(os.environ.get("REDIS_CONNECT_TIMEOUT", 3))
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_SECONDS", 60 * 60 * 24))
redis_conn = Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=REDIS_DB,
    socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
    socket_timeout=REDIS_SOCKET_TIMEOUT,
    retry_on_timeout=True,
    health_check_interval=30,
)
q = Queue(os.environ.get("RQ_QUEUE", "cicd_queue"), connection=redis_conn)

@asynccontextmanager
async def lifespan(app):
    # Best-effort: app can start even if Postgres is temporarily down.
    try:
        init_db_pool(strict=False)
    except Exception:
        logger.exception("DB pool init failed at startup; continuing in degraded mode")
    yield

app = FastAPI(
    title="CI/CD Logs API",
    description="API to process CI/CD logs and perform health checks.",
    lifespan=lifespan
    )

@app.post("/webhook")
async def webhook_response(request: Request, background_tasks: BackgroundTasks):
    ''' webhook'''
    try:
        data = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    if not data:
        raise HTTPException(status_code=400, detail="Empty payload received")

    # dedupe logic
    obj_kind = data.get("object_kind", "")
    project_id = str(data.get("project", {}).get("id", ""))
    event_id = str(data.get("event_id", "") or data.get("object_attributes", {}).get("id", ""))
    status = data.get("object_attributes", {}).get("status", "")

    raw_key = f"{obj_kind}:{project_id}:{event_id}:{status}"
    dedupe_key = "event:" + hashlib.sha256(raw_key.encode()).hexdigest()

    try:
        if not redis_conn.setnx(dedupe_key, "1"):
            return {"detail": "Duplicate webhook ignored"}
        redis_conn.expire(dedupe_key, JOB_TTL_SECONDS)
    except RedisError as exc:
        logger.warning("Redis dedupe unavailable; proceeding without dedupe: %s", exc)

    # enqueue job (fallback to in-process background task if Redis/RQ is down)
    try:
        from tasks import process_event
        q.enqueue(process_event, data, dedupe_key, job_timeout=1200)
        return {"detail": "Webhook received and queued"}
    except RedisError as exc:
        logger.error("RQ enqueue failed; falling back to local processing: %s", exc)
        from tasks import process_event
        background_tasks.add_task(process_event, data, dedupe_key)
        return {"detail": "Webhook received; processing locally (Redis unavailable)"}


@app.get("/health")
async def health_check():
    try:
        redis_conn.ping()
        return {"detail": "OK"}
    except RedisError as exc:
        raise HTTPException(status_code=500, detail="Redis unreachable") from exc


@app.get("/live")
async def live_check():
    # Kubernetes liveness probe: keep it simple and always return OK if process is running.
    return {"detail": "OK"}


@app.get("/ready")
async def ready_check():
    # Kubernetes readiness probe: this service can operate in degraded mode (e.g., Redis down).
    return {"detail": "OK"}


@app.get("/queue-size")
def queue_size():
    try:
        return {"queue_size": q.count}
    except RedisError as exc:
        logger.warning("Queue size unavailable: %s", exc)
        return {"queue_size": None}

try:
    redis_url = (os.getenv("REDIS_URL") or f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}").strip()
    dashboard = RedisQueueDashboard(redis_url, "/rq")
    app.mount("/rq", dashboard)
except Exception:
    logger.exception("Failed to mount RQ dashboard; continuing without /rq")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=APP_PORT, reload=True)

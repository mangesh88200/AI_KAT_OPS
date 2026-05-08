import traceback
import logging

from dotenv import load_dotenv

from database import init_db_pool
from utils import webhook

load_dotenv()  # Load .env BEFORE DB init

logger = logging.getLogger(__name__)

# Best-effort: worker can start even if Postgres is temporarily down.
try:
    init_db_pool(strict=False)
except Exception:
    logger.exception("DB pool init failed in worker; continuing in degraded mode")


def process_event(data: dict, dedupe_key: str | None = None, job_timeout: int | None = None):
    try:
        logger.info(
            "[worker] Starting processing of event: %s",
            {"project": data.get("project", {}).get("id"), "object_kind": data.get("object_kind")},
        )
        webhook(data)
        logger.info("[worker] Event processed successfully")
        return {"status": 200, "message": "processed"}
    except Exception as exc:
        logger.exception("[worker] Error processing event: %s", str(exc))
        raise

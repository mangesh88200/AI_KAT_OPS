"""
Worker for processing background jobs from Redis Queue.
"""

import os
import logging
from logger import setup_logging
from redis import Redis
from redis.exceptions import RedisError
from rq import Worker, Queue
# from rq.worker import SpawnWorker
from dotenv import load_dotenv
load_dotenv()

logger = logging.getLogger(__name__)

REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_PORT", 6379))
REDIS_DB = int(os.environ.get("REDIS_DB", 0))
REDIS_SOCKET_TIMEOUT = int(os.environ.get("REDIS_SOCKET_TIMEOUT", 5))
REDIS_CONNECT_TIMEOUT = int(os.environ.get("REDIS_CONNECT_TIMEOUT", 3))

redis_conn = Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    db=REDIS_DB,
    socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
    socket_timeout=REDIS_SOCKET_TIMEOUT,
    retry_on_timeout=True,
    health_check_interval=30,
    # decode_responses=True
)
listen = [os.environ.get("RQ_QUEUE", "cicd_queue")]

if __name__ == "__main__":
    setup_logging(service_name="cicd-logs-worker")
    logger.info("Starting worker on queues=%s", listen)
    try:
        redis_conn.ping()
    except RedisError as exc:
        logger.warning("Redis unreachable; worker will retry via RQ connection attempts: %s", exc)

    queues = [Queue(name, connection=redis_conn) for name in listen]
    #FIXME: for server use Worker(queues)  and for local testing windows use SpawnWorker
    worker = Worker(queues)
    # worker = SpawnWorker(queues, connection=redis_conn)
    worker.work()

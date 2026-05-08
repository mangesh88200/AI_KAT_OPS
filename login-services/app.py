import logging
import os
import threading
import time
from contextlib import contextmanager
from functools import lru_cache
from typing import Optional, Dict
from datetime import datetime, timedelta
import jwt
import dotenv
from cachetools import TTLCache
from fastapi import FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from ldap3 import Server, Connection, ALL, SUBTREE, AUTO_BIND_NO_TLS, SIMPLE
from ldap3.core.exceptions import LDAPBindError
from pydantic import BaseModel

dotenv.load_dotenv()
app = FastAPI(title="LDAP Authentication Service")

# ---------------------------------------
# Logger Setup
# ---------------------------------------
def setup_logger():
    log_format = "%(asctime)s - %(levelname)s - [%(thread)d] - %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=log_format,
        handlers=[logging.StreamHandler()],
    )
    return logging.getLogger(__name__)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


logger = setup_logger()

# ---------------------------------------
# Configuration
# ---------------------------------------
class LDAPConfig:
    def __init__(self):
        self.LDAP_SERVER = os.getenv("LDAP_SERVER")
        self.LDAP_USER = os.getenv("LDAP_USER")
        self.LDAP_PASSWORD = os.getenv("LDAP_PASSWORD")
        self.BASE_DN = os.getenv("BASE_DN", "dc=kpit,dc=com")
        self.CACHE_TTL = int(os.getenv("CACHE_TTL", "300"))
        self.CACHE_MAXSIZE = int(os.getenv("CACHE_MAXSIZE", "1000"))
        self.CONNECTION_TIMEOUT = int(os.getenv("LDAP_CONNECTION_TIMEOUT", "10"))
        self.CONNECTION_POOL_SIZE = int(os.getenv("LDAP_POOL_SIZE", "5"))
        self.CONNECTION_LIFETIME = int(os.getenv("LDAP_CONNECTION_LIFETIME", "3600"))  # 1 hour

        # JWT settings
        self.JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "super_secret_key")
        self.JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
        self.JWT_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", "60"))


@lru_cache()
def get_config():
    return LDAPConfig()

# ---------------------------------------
# Cache
# ---------------------------------------
auth_cache = TTLCache(maxsize=get_config().CACHE_MAXSIZE, ttl=get_config().CACHE_TTL)

# ---------------------------------------
# LDAP Connection Class
# ---------------------------------------
class LDAPConnection:
    def __init__(self, server_url: str, bind_dn: str, bind_password: str):
        self.server_url = server_url
        self.bind_dn = bind_dn
        self.bind_password = bind_password
        self.server = None
        self.conn = None
        self.last_used = None
        self.created_at = None
        self.lock = threading.Lock()
        self.error_count = 0
        self.max_errors = 3

    def is_healthy(self) -> bool:
        return self.error_count < self.max_errors

    def mark_error(self):
        self.error_count += 1

    def reset_errors(self):
        self.error_count = 0

    def connect(self) -> bool:
        try:
            self.server = Server(self.server_url, get_info=ALL)
            bind_dn = f"{self.bind_dn}@kpit.com"
            self.conn = Connection(
                self.server,
                user=bind_dn,
                password=self.bind_password,
                authentication=SIMPLE,
                auto_bind=AUTO_BIND_NO_TLS,
                receive_timeout=get_config().CONNECTION_TIMEOUT,
            )
            self.created_at = time.time()
            self.last_used = time.time()
            logger.info(f"Connected to LDAP server {self.server_url}")
            return True
        except Exception as e:
            logger.error(f"LDAP connection error ({self.server_url}): {e}")
            self.conn = None
            return False

    def is_connected(self) -> bool:
        try:
            return self.conn and self.conn.bound
        except Exception:
            return False

    def is_expired(self) -> bool:
        return not self.created_at or (time.time() - self.created_at) > get_config().CONNECTION_LIFETIME

# ---------------------------------------
# LDAP Connection Pool
# ---------------------------------------
class LDAPConnectionPool:
    def __init__(self):
        self.config = get_config()
        self.pool: Dict[int, LDAPConnection] = {}
        self.lock = threading.Lock()
        self.maintenance_interval = 300  # 5 minutes
        threading.Thread(target=self._connection_maintenance, daemon=True).start()

    def _create_connection(self) -> Optional[LDAPConnection]:
        conn = LDAPConnection(
            self.config.LDAP_SERVER,
            self.config.LDAP_USER,
            self.config.LDAP_PASSWORD,
        )
        return conn if conn.connect() else None

    @contextmanager
    def get_connection(self) -> LDAPConnection:
        connection = None
        try:
            with self.lock:
                valid_connections = [
                    c
                    for c in self.pool.values()
                    if c.is_connected() and not c.is_expired() and c.is_healthy()
                ]
                if valid_connections:
                    connection = min(valid_connections, key=lambda c: c.last_used)
                else:
                    connection = self._create_connection()
                    if connection:
                        self.pool[id(connection)] = connection

            if not connection:
                raise HTTPException(status_code=503, detail="No LDAP connection available")

            connection.last_used = time.time()
            yield connection

        except Exception as e:
            logger.error(f"LDAP connection error: {e}")
            if connection:
                connection.mark_error()
            raise
        finally:
            if connection:
                connection.last_used = time.time()

    def _connection_maintenance(self):
        while True:
            time.sleep(self.maintenance_interval)
            try:
                with self.lock:
                    expired_ids = [
                        cid
                        for cid, c in self.pool.items()
                        if c.is_expired() or not c.is_connected() or not c.is_healthy()
                    ]
                    for cid in expired_ids:
                        del self.pool[cid]
                        logger.info(f"Removed expired/unhealthy LDAP connection. Pool size: {len(self.pool)}")

                    while len(self.pool) < self.config.CONNECTION_POOL_SIZE:
                        new_conn = self._create_connection()
                        if new_conn:
                            self.pool[id(new_conn)] = new_conn
            except Exception as e:
                logger.error(f"Connection maintenance error: {e}")

ldap_pool = LDAPConnectionPool()

# ---------------------------------------
# Models
# ---------------------------------------
class AuthRequest(BaseModel):
    username: str
    password: str

# ---------------------------------------
# Helper Functions
# ---------------------------------------
def is_email(s: str) -> bool:
    return "@" in s and "." in s

def get_username_from_ldap(email: str, ldap_conn: LDAPConnection) -> Optional[str]:
    try:
        search_filter = f"(mail={email})"
        ldap_conn.conn.search(
            get_config().BASE_DN, search_filter, SUBTREE, attributes=["sAMAccountName"]
        )
        if ldap_conn.conn.entries:
            return str(ldap_conn.conn.entries[0].sAMAccountName)
    except Exception as e:
        logger.error(f"Error fetching username from LDAP: {e}")
    return None

def create_access_token(username: str) -> str:
    """Create JWT token with expiration."""
    config = get_config()
    expire = datetime.utcnow() + timedelta(minutes=config.JWT_EXPIRE_MINUTES)
    payload = {"sub": username, "exp": expire}
    token = jwt.encode(payload, config.JWT_SECRET_KEY, algorithm=config.JWT_ALGORITHM)
    return token

# ---------------------------------------
# Routes
# ---------------------------------------
@app.post("/authenticate")
async def authenticate(auth_data: AuthRequest):
    try:
        cache_key = f"{auth_data.username}:{auth_data.password}"
        if cache_key in auth_cache:
            cached = auth_cache[cache_key]
            return JSONResponse(
                status_code=status.HTTP_200_OK if cached["authenticated"] else status.HTTP_401_UNAUTHORIZED,
                content={**cached, "cache_hit": True},
            )

        with ldap_pool.get_connection() as ldap_conn:
            username = (
                get_username_from_ldap(auth_data.username, ldap_conn)
                if is_email(auth_data.username)
                else auth_data.username.strip().lower().replace("@kpit.com", "")
            )

            if not username:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={
                        "status": "failed",
                        "message": "User not found in LDAP",
                        "authenticated": False,
                        "username": None,
                        "full_name": None,
                        "access_token": None,
                        "token_type": None,
                        "cache_hit": False,
                    },
                )

            full_name = None
            try:
                if ldap_conn.conn.search(
                    get_config().BASE_DN,
                    f"(sAMAccountName={username})",
                    attributes=["displayName"],
                ):
                    if ldap_conn.conn.entries:
                        full_name = str(ldap_conn.conn.entries[0].displayName)
            except Exception:
                pass

            # Attempt authentication safely
            server = Server(get_config().LDAP_SERVER, get_info=ALL)
            try:
                auth_conn = Connection(
                    server,
                    user=f"{username}@kpit.com",
                    password=auth_data.password,
                    authentication=SIMPLE,
                    auto_bind=AUTO_BIND_NO_TLS,
                )
                authenticated = auth_conn.bound
                auth_conn.unbind()
            except LDAPBindError as e:
                logger.warning(f"Invalid credentials for user {username}: {e}")
                authenticated = False
            except Exception as e:
                logger.error(f"Unexpected LDAP error for {username}: {e}")
                raise HTTPException(status_code=500, detail="Internal server error")

            # Create token if valid
            token = create_access_token(username) if authenticated else None

            result = {
                "status": "SUCCESS" if authenticated else "failed",
                "message": "Authentication successful" if authenticated else "Invalid credentials",
                "authenticated": authenticated,
                "data": {
                    "userDetails": {
                        "username": username if authenticated else None,
                        "full_name": full_name if authenticated else None,
                    },
                    "token": token,
                    "token_type": "bearer" if authenticated else None,
                },
            }

            auth_cache[cache_key] = result
            return JSONResponse(
                status_code=status.HTTP_200_OK if authenticated else status.HTTP_401_UNAUTHORIZED,
                content={**result, "cache_hit": False},
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Authentication error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/health")
async def health_check():
    try:
        with ldap_pool.get_connection() as conn:
            ldap_status = "healthy" if conn and conn.is_connected() else "unhealthy"
    except:
        ldap_status = "unhealthy"

    return {
        "status": "healthy",
        "ldap_status": ldap_status,
        "ldap_server": get_config().LDAP_SERVER,
        "pool_size": len(ldap_pool.pool),
        "timestamp": time.time(),
    }

# ---------------------------------------
# Entrypoint
# ---------------------------------------
if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("DEBUG", "False").lower() == "true"
    logger.info(f"Starting Single LDAP Auth Service on {host}:{port}")

    uvicorn.run("app:app", host=host, port=port, reload=debug)

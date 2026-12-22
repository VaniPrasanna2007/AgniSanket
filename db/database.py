import os
import logging
from urllib.parse import urlparse
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base
from dotenv import load_dotenv

load_dotenv()

# Logger setup
logger = logging.getLogger("db.database")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

# Check DATABASE_URL (Render default), DB_URL, and NEON_DATABASE_URL
raw_db_url = os.getenv("DATABASE_URL") or os.getenv("DB_URL") or os.getenv("NEON_DATABASE_URL")

def sanitize_db_url(url: str) -> str:
    """Returns a sanitized DB URL masking any credentials."""
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme
        host = parsed.hostname or "localhost"
        port = f":{parsed.port}" if parsed.port else ""
        dbname = parsed.path
        return f"{scheme}://***:***@{host}{port}{dbname}"
    except Exception:
        return "<masked-url>"

_primary_db_error = None
_using_emergency_fallback = False

_SQLITE_FALLBACK_FILE = os.getenv("AGNI_SQLITE_FALLBACK_PATH", "./sih_thermal.db").strip() or "./sih_thermal.db"
_SQLITE_FALLBACK_URL = _SQLITE_FALLBACK_FILE if _SQLITE_FALLBACK_FILE.startswith("sqlite:///") else f"sqlite:///{_SQLITE_FALLBACK_FILE}"


def _build_sqlite_engine(url: str):
    eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(eng, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=15000")
        finally:
            cursor.close()

    return eng


if raw_db_url and raw_db_url.strip():
    configured_url = raw_db_url.strip()
    # Normalize postgres:// to postgresql:// for SQLAlchemy compatibility
    if configured_url.startswith("postgres://"):
        configured_url = configured_url.replace("postgres://", "postgresql://", 1)

    # Ensure compatible SQLAlchemy PostgreSQL driver:
    # - postgresql+psycopg:// uses psycopg (v3)
    # - postgresql:// falls back to postgresql+psycopg:// if psycopg2 is unavailable (e.g. Python 3.13/3.14 builds)
    if configured_url.startswith("postgresql://"):
        try:
            import psycopg2  # noqa: F401
        except ImportError:
            configured_url = configured_url.replace("postgresql://", "postgresql+psycopg://", 1)
    elif configured_url.startswith("postgresql+psycopg2://"):
        try:
            import psycopg2  # noqa: F401
        except ImportError:
            configured_url = configured_url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
    
    DB_URL = configured_url
    dialect = DB_URL.split("://")[0] if "://" in DB_URL else "unknown"
    
    if DB_URL.startswith("sqlite"):
        logger.info("[DATABASE CONFIG] Using SQLite database. Connection: %s", sanitize_db_url(DB_URL))
        engine = _build_sqlite_engine(DB_URL)
    else:
        logger.info("[DATABASE CONFIG] Configured database type: %s. Connecting to: %s", dialect, sanitize_db_url(DB_URL))
        try:
            # Configure pooling with fast connect_timeout so unresponsive/quota-exceeded DBs fail fast
            engine = create_engine(
                DB_URL,
                pool_pre_ping=True,
                pool_size=5,
                max_overflow=5,
                pool_timeout=10,
                pool_recycle=1800,
                connect_args={"connect_timeout": 6},
            )
            with engine.connect() as conn:
                pass
            logger.info("[DATABASE CONFIG] Successfully established connection to %s database.", dialect)
        except Exception as e:
            _primary_db_error = str(e).strip()[:240]
            logger.error("[DATABASE ERROR] Connection to %s database failed: %s", dialect, _primary_db_error)
            logger.error("[DATABASE ERROR] Target endpoint: %s", sanitize_db_url(DB_URL))
            strict_persistent = os.getenv("AGNI_REQUIRE_PERSISTENT_DB", "false").lower() in ("true", "1", "yes")
            if strict_persistent:
                raise ConnectionError(
                    f"Failed to connect to configured database ({dialect}): {_primary_db_error}"
                ) from e
            _using_emergency_fallback = True
            DB_URL = _SQLITE_FALLBACK_URL
            logger.warning("[DATABASE FALLBACK] Falling back to SQLite (%s) so API remains operational while primary PostgreSQL is unavailable.", _SQLITE_FALLBACK_FILE)
            engine = _build_sqlite_engine(DB_URL)
else:
    # No PostgreSQL URL configured - only now fall back to local SQLite
    DB_URL = _SQLITE_FALLBACK_URL
    logger.info("[DATABASE CONFIG] No DATABASE_URL or DB_URL configured. Defaulting to SQLite: %s", _SQLITE_FALLBACK_FILE)
    engine = _build_sqlite_engine(DB_URL)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def get_database_info() -> dict:
    """Returns non-secret database connection metadata."""
    url_str = str(engine.url)
    is_pg = "postgresql" in url_str
    is_neon = "neon.tech" in url_str
    provider = "Neon PostgreSQL" if is_neon else ("PostgreSQL" if is_pg else "SQLite (ephemeral local)")
    if not is_pg and _using_emergency_fallback:
        provider = "SQLite (emergency fallback — primary PostgreSQL unavailable)"
    return {
        "database_type": "PostgreSQL" if is_pg else "SQLite",
        "database_provider": provider,
        "is_persistent": is_pg,
        "is_emergency_fallback": _using_emergency_fallback,
        "primary_db_error": _primary_db_error,
        "sanitized_endpoint": sanitize_db_url(DB_URL),
    }


def _ensure_columns(table_name: str, columns: list):
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    if not inspector.has_table(table_name):
        return
    existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
    for col_name, col_type in columns:
        if col_name not in existing_cols:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}"))


def _sync_missing_table_columns():
    from sqlalchemy import inspect, text
    inspector = inspect(engine)
    dialect = engine.dialect
    for table_name, table in Base.metadata.tables.items():
        if not inspector.has_table(table_name):
            continue
        existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
        for col in table.columns:
            if col.name in existing_cols or col.primary_key:
                continue
            col_type = col.type.compile(dialect=dialect)
            default_clause = ""
            if col.default is not None and col.default.is_scalar:
                arg = col.default.arg
                if isinstance(arg, str):
                    safe_arg = arg.replace("'", "''")
                    default_clause = f" DEFAULT '{safe_arg}'"
                elif isinstance(arg, (int, float)):
                    default_clause = f" DEFAULT {arg}"
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col.name} {col_type}{default_clause}"))


def init_db():
    Base.metadata.create_all(bind=engine)
    _sync_missing_table_columns()
    _ensure_columns("hotspot_clusters", [
        ("government_status", "VARCHAR DEFAULT 'UNACKNOWLEDGED'"),
        ("government_notes", "TEXT"),
        ("acknowledged_by", "VARCHAR"),
        ("acknowledged_at", "TIMESTAMP"),
    ])
    _ensure_columns("raw_hotspots", [
        ("cluster_id", "INTEGER"),
        ("risk_score", "FLOAT DEFAULT 0.0"),
        ("risk_level", "VARCHAR DEFAULT 'LOW'"),
        ("ingested_at", "TIMESTAMP"),
        ("source_feed", "VARCHAR"),
    ])
    _ensure_columns("users", [
        ("is_active", "INTEGER DEFAULT 1"),
        ("status", "VARCHAR DEFAULT 'ACTIVE'"),
    ])

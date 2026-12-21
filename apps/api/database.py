import os
import logging
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase

log = logging.getLogger("freeframe.database")

# Import settings - handle both package and direct execution
try:
    from .config import settings
except ImportError:
    from config import settings


def pin_psycopg2_driver(url: str) -> str:
    """Make the psycopg2 driver explicit for a driver-less Postgres URL.

    SQLAlchemy 2.1 changed the default driver for a bare ``postgresql://``
    (or ``postgres://``) URL from psycopg2 to psycopg (v3). We ship only
    psycopg2-binary, so pin the driver in the URL. A URL that already names
    a driver (``postgresql+psycopg://``, ``postgresql+psycopg2://``) or a
    non-Postgres URL is returned unchanged.
    """
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


def _engine_options() -> dict:
    """Pool settings for where the app runs.

    A Vercel Function instance can sit frozen between requests for longer than
    a managed Postgres (Neon, Supabase) keeps an idle connection, so on Vercel
    each checkout is pinged first and connections are recycled sooner. The pool
    is also kept small there, since many instances may run at once.
    """
    if settings.running_on_vercel:
        return {"pool_pre_ping": True, "pool_recycle": 300, "pool_size": 2, "max_overflow": 8}
    # Elsewhere the pool is the driver's default unless DB_POOL_SIZE or
    # DB_MAX_OVERFLOW say otherwise, and each pooled connection is tested before
    # it is handed out (a connection Postgres closed in a restart, failover or
    # proxy idle timeout is replaced instead of failing the first request that
    # draws it) unless DB_POOL_PRE_PING=false (see config.py).
    options: dict = {}
    if settings.db_pool_size is not None:
        options["pool_size"] = settings.db_pool_size
    if settings.db_max_overflow is not None:
        options["max_overflow"] = settings.db_max_overflow
    if settings.db_pool_pre_ping:
        options["pool_pre_ping"] = True
    return options


engine = create_engine(pin_psycopg2_driver(settings.database_url), **_engine_options())
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

class Base(DeclarativeBase):
    pass

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        _persist_admin_access_audit(db)
        db.close()


def _persist_admin_access_audit(db) -> None:
    """Give a read-only request's instance-admin audit row a chance to land.

    A GET never commits, so the row the permission gate added would be dropped
    at ``db.close()`` and the audit would only ever show writes. The helper
    commits nothing unless those rows are the whole of the pending work; see
    ``services.permissions.persist_admin_access_audit``. Imported here rather
    than at module import, because the permission service reaches back into the
    models, which reach back into this module.
    """
    try:
        from .services.permissions import persist_admin_access_audit
        persist_admin_access_audit(db)
    except Exception:
        log.warning("could not persist the admin access audit", exc_info=True)

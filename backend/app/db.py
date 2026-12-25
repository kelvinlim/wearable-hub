"""SQLAlchemy 2.0 engine, session factory, and FastAPI session dependency."""

import logging
import time
from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


_settings = get_settings()

# pool_pre_ping avoids stale connections after MariaDB idle timeouts.
engine = create_engine(_settings.database_url, pool_pre_ping=True, future=True)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a request-scoped session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_webhook_db() -> Generator[Session, None, None]:
    """Webhook request session. Retries pool checkout so a busy pool does not 500
    the provider callback before the handler's always-200 guard can run.

    Checkout happens here (not on the first query) so a timeout is visible to
    this dependency rather than mid-handler. After three misses the timeout
    propagates; the app handler turns webhook-path pool timeouts into HTTP 200.
    """
    db: Session | None = None
    last: BaseException | None = None
    for attempt in range(1, 4):
        candidate = SessionLocal()
        try:
            candidate.connection()
            db = candidate
            break
        except PoolTimeoutError as exc:
            last = exc
            candidate.close()
            log.warning("webhook db pool busy attempt=%s/3", attempt)
            time.sleep(0.15 * attempt)
        except Exception:
            candidate.close()
            raise
    if db is None:
        assert last is not None
        raise last
    try:
        yield db
    finally:
        db.close()

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from app.core.settings import settings

DATABASE_URL = settings.DATABASE_URL   # required in core/settings.py, no public fallback

# Optimized connection pool for production
# pool_size: maintain 20 idle connections
# max_overflow: allow up to 40 additional connections
# pool_recycle: recycle connection after 1 hour (avoid stale DB connections)
# pool_pre_ping: test connection before use (avoid "connection closed" errors)
engine = create_engine(
    DATABASE_URL,
    poolclass=QueuePool,
    pool_size=20,
    max_overflow=40,
    pool_recycle=3600,
    pool_pre_ping=True,
    echo_pool=False,  # Set to True for debugging connection pool issues
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Optional: Log pool checkout/checkin for debugging
def log_pool_event(dbapi_conn, connection_record):
    """Log when a connection is checked out from the pool."""
    pass

# Uncomment for debugging:
# event.listen(engine, "connect", log_pool_event)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

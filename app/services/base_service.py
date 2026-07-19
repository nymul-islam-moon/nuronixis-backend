"""Base Service Class - Dependency Injection & Common Functionality

All services inherit from BaseService to ensure:
- Consistent DB session management
- Error handling patterns
- Logging patterns
- Type safety
"""

from sqlalchemy.orm import Session
from typing import Any
import logging

logger = logging.getLogger(__name__)


class BaseService:
    """Base class for all service layer classes.

    Provides:
    - DB session management
    - Error handling defaults
    - Logging infrastructure
    """

    def __init__(self, db: Session):
        """Initialize service with database session.

        Args:
            db: SQLAlchemy Session (from FastAPI dependency injection)
        """
        self.db = db

    def log_info(self, message: str, **kwargs) -> None:
        """Log info level message with structured context."""
        logger.info(f"[{self.__class__.__name__}] {message}", extra=kwargs)

    def log_error(self, message: str, exc: Exception = None, **kwargs) -> None:
        """Log error level message with optional exception."""
        if exc:
            logger.error(
                f"[{self.__class__.__name__}] {message}: {str(exc)}",
                exc_info=True,
                extra=kwargs
            )
        else:
            logger.error(f"[{self.__class__.__name__}] {message}", extra=kwargs)

    def log_warning(self, message: str, **kwargs) -> None:
        """Log warning level message."""
        logger.warning(f"[{self.__class__.__name__}] {message}", extra=kwargs)

    def commit_changes(self) -> None:
        """Commit database changes."""
        try:
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            self.log_error("Commit failed", exc=e)
            raise

    def rollback_changes(self) -> None:
        """Rollback database changes."""
        self.db.rollback()
        self.log_warning("Transaction rolled back")

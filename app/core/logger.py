"""Structured logging for the application.

Uses Python's logging module for all backend operations. Logs are printed to
stdout (captured by docker logs) and optionally to files.
"""
import logging
import logging.handlers
import os
from pathlib import Path

# Ensure logs directory exists
LOGS_DIR = Path(__file__).parent.parent / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Configure root logger
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
)

# Create loggers for different components
webhook_logger = logging.getLogger("webhook")
messenger_logger = logging.getLogger("messenger")
enrichment_logger = logging.getLogger("enrichment")
database_logger = logging.getLogger("database")
error_logger = logging.getLogger("error")

# Optional: Add file handlers for critical operations
if os.getenv("LOG_TO_FILE"):
    for logger_name, logger_obj in [
        ("webhook", webhook_logger),
        ("error", error_logger),
    ]:
        handler = logging.handlers.RotatingFileHandler(
            LOGS_DIR / f"{logger_name}.log",
            maxBytes=10 * 1024 * 1024,  # 10MB
            backupCount=5
        )
        handler.setFormatter(logging.Formatter(
            '%(asctime)s - %(levelname)s - %(message)s'
        ))
        logger_obj.addHandler(handler)

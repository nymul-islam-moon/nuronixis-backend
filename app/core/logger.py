"""Structured logging for the application.

Uses Python's logging module for all backend operations. Logs go to stdout (captured by docker logs) and,
through the Log Portal handler, to the admin panel's Logs tab.
"""
import logging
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

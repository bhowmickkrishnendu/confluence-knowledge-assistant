"""
app/logger.py
Configures loguru for structured, file + console logging.
Import `logger` from here in every module.
"""
import sys
import os
from loguru import logger
from app.config import settings


def setup_logger():
    # Remove default handler
    logger.remove()

    # Console  -  human-readable
    logger.add(
        sys.stdout,
        level=settings.log_level,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{line}</cyan>  -  <level>{message}</level>",
        colorize=True,
    )

    # File  -  JSON-compatible, rotated daily, kept 30 days
    os.makedirs(os.path.dirname(settings.log_file), exist_ok=True)
    logger.add(
        settings.log_file,
        level=settings.log_level,
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{line}  -  {message}",
        rotation="00:00",   # rotate at midnight
        retention="30 days",
        compression="gz",
    )

    return logger


setup_logger()

"""Loads all settings from the .env file."""
import os
from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


API_ID = _int("API_ID")
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = _int("OWNER_ID")
LOG_GROUP_ID = _int("LOG_GROUP_ID")
SEND_DELAY = _float("SEND_DELAY", 0.2)


def validate() -> list[str]:
    """Returns a list of human-readable problems with the configuration."""
    problems = []
    if not API_ID:
        problems.append("API_ID is missing")
    if not API_HASH:
        problems.append("API_HASH is missing")
    if not BOT_TOKEN:
        problems.append("BOT_TOKEN is missing")
    if not OWNER_ID:
        problems.append("OWNER_ID is missing")
    if not LOG_GROUP_ID:
        problems.append("LOG_GROUP_ID is missing")
    return problems

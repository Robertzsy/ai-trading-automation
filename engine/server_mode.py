"""Shared settings for the single-host Linux deployment."""

import os
from pathlib import Path

ENVIRONMENT_CREDENTIALS_PATCH = Path("profiles/patches/environment-credentials.yml")
SERVER_TOOLS_PATCH = Path("profiles/patches/linux-server-tools.yml")


def is_server_mode() -> bool:
    return os.getenv("ATA_SERVER_MODE") == "1"

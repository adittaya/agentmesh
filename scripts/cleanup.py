#!/usr/bin/env python3
"""CLI utility to manually trigger file dropzone cleanup."""

import asyncio
import sys
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.files import cli_purge

if __name__ == "__main__":
    asyncio.run(cli_purge())

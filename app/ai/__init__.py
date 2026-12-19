"""AI infrastructure: provider MCPs, universal MCP, and the model catalog.

This package is intentionally additive. It reuses the website's existing
session authentication, request-scoped project resolution, Fernet credential
storage, and public JSON-RPC MCP conventions. Importing the package registers
its SQLAlchemy tables so ``init_db()`` creates them on startup.
"""

from app.ai import models  # noqa: F401

__all__ = ["models"]

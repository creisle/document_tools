"""Compatibility import for the PostgreSQL connection helper.

New code should import from :mod:`document_tools.db`.
"""

from .db.postgres import connect

__all__ = ["connect"]

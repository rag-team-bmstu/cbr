"""SQLite persistence for users, sessions, and search history."""

from .storage import AuthError, Database

__all__ = ["AuthError", "Database"]

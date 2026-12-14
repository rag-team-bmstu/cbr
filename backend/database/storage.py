"""Thread-safe SQLite storage for users, sessions, and search history."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SESSION_TTL_DAYS = 30
MIN_PASSWORD_LENGTH = 6
MAX_NAME_LENGTH = 60


class AuthError(ValueError):
    """User-facing validation or authentication error."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)


class Database:
    """SQLite database backing real accounts, sessions, and search history."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _tx(self):
        conn = sqlite3.connect(self.path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._tx() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE,
                    password_salt BLOB NOT NULL,
                    password_hash BLOB NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

                CREATE TABLE IF NOT EXISTS search_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    query TEXT NOT NULL,
                    status TEXT NOT NULL,
                    results_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_history_user_time
                    ON search_history(user_id, created_at DESC, id DESC);

                CREATE TABLE IF NOT EXISTS answer_cache (
                    query_key TEXT PRIMARY KEY,
                    question TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def register_user(self, name: str, email: str, password: str) -> dict:
        clean_name = " ".join((name or "").split()).strip()
        clean_email = (email or "").strip().casefold()
        if not clean_name or len(clean_name) > MAX_NAME_LENGTH:
            raise AuthError(f"Укажите имя длиной от 1 до {MAX_NAME_LENGTH} символов.")
        if not clean_email or not EMAIL_RE.match(clean_email) or len(clean_email) > 254:
            raise AuthError("Укажите корректный адрес электронной почты.")
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
            raise AuthError(f"Пароль должен содержать не менее {MIN_PASSWORD_LENGTH} символов.")
        if len(password) > 128:
            raise AuthError("Пароль слишком длинный.")

        salt = secrets.token_bytes(16)
        digest = _hash_password(password, salt)
        now = _utc_now().isoformat()

        with self._lock, self._tx() as conn:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO users (name, email, password_salt, password_hash, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (clean_name, clean_email, salt, digest, now),
                )
            except sqlite3.IntegrityError as exc:
                raise AuthError("Пользователь с таким email уже зарегистрирован.") from exc
            user_id = int(cursor.lastrowid)
        return {"id": user_id, "name": clean_name, "email": clean_email, "created_at": now}

    def authenticate_user(self, email: str, password: str) -> dict:
        clean_email = (email or "").strip().casefold()
        if not clean_email or not password:
            raise AuthError("Введите email и пароль.")

        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT id, name, email, password_salt, password_hash, created_at FROM users WHERE email = ?",
                (clean_email,),
            ).fetchone()
        if row is None:
            raise AuthError("Неверный email или пароль.")

        expected = bytes(row["password_hash"])
        actual = _hash_password(password, bytes(row["password_salt"]))
        if not hmac.compare_digest(expected, actual):
            raise AuthError("Неверный email или пароль.")

        return {
            "id": int(row["id"]),
            "name": row["name"],
            "email": row["email"],
            "created_at": row["created_at"],
        }

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        now = _utc_now()
        expires = now + timedelta(days=SESSION_TTL_DAYS)
        with self._lock, self._tx() as conn:
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now.isoformat(), expires.isoformat()),
            )
        return token

    def get_user_by_session(self, token: str | None) -> dict | None:
        if not token:
            return None
        with self._lock, self._tx() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.name, u.email, u.created_at, s.expires_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = ?
                """,
                (token,),
            ).fetchone()
            if row is None:
                return None
            expires_at = datetime.fromisoformat(row["expires_at"])
            if expires_at <= _utc_now():
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                return None
            return {
                "id": int(row["id"]),
                "name": row["name"],
                "email": row["email"],
                "created_at": row["created_at"],
            }

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock, self._tx() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    def add_history(self, user_id: int, query: str, result_payload: dict) -> dict:
        now = _utc_now().isoformat()
        status = str(result_payload.get("status") or "answered")
        documents = result_payload.get("documents") or result_payload.get("sources") or []
        results_count = len(documents)
        serialized = json.dumps(result_payload, ensure_ascii=False)
        with self._lock, self._tx() as conn:
            cursor = conn.execute(
                """
                INSERT INTO search_history (user_id, query, status, results_count, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, query, status, results_count, serialized, now),
            )
            entry_id = int(cursor.lastrowid)
        return {
            "id": entry_id,
            "query": query,
            "status": status,
            "count": results_count,
            "created_at": now,
        }

    def list_history(self, user_id: int, *, limit: int = 100) -> list[dict]:
        with self._lock, self._tx() as conn:
            rows = conn.execute(
                """
                SELECT id, query, status, results_count, created_at
                FROM search_history
                WHERE user_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "query": row["query"],
                "status": row["status"],
                "count": int(row["results_count"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def get_history_entry(self, user_id: int, entry_id: int) -> dict | None:
        with self._lock, self._tx() as conn:
            row = conn.execute(
                """
                SELECT id, query, status, results_count, payload_json, created_at
                FROM search_history
                WHERE id = ? AND user_id = ?
                """,
                (entry_id, user_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "query": row["query"],
            "status": row["status"],
            "count": int(row["results_count"]),
            "created_at": row["created_at"],
            "result": json.loads(row["payload_json"]),
        }

    def delete_history_entry(self, user_id: int, entry_id: int) -> bool:
        with self._lock, self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM search_history WHERE id = ? AND user_id = ?",
                (entry_id, user_id),
            )
            return cursor.rowcount > 0

    def clear_history(self, user_id: int) -> int:
        with self._lock, self._tx() as conn:
            cursor = conn.execute("DELETE FROM search_history WHERE user_id = ?", (user_id,))
            return cursor.rowcount

    @staticmethod
    def _cache_key(question: str) -> str:
        return " ".join(question.casefold().replace("ё", "е").split())

    def get_cached_answer(self, question: str, *, max_age_seconds: int | None = None) -> dict | None:
        key = self._cache_key(question)
        if not key:
            return None
        with self._lock, self._tx() as conn:
            row = conn.execute(
                "SELECT payload_json, updated_at FROM answer_cache WHERE query_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        if max_age_seconds is not None and row["updated_at"]:
            try:
                updated_at = datetime.fromisoformat(row["updated_at"])
                if (_utc_now() - updated_at).total_seconds() > max_age_seconds:
                    return None
            except ValueError:
                return None
        try:
            return json.loads(row["payload_json"])
        except ValueError:
            return None

    def set_cached_answer(self, question: str, payload: dict) -> None:
        key = self._cache_key(question)
        if not key:
            return
        now = _utc_now().isoformat()
        serialized = json.dumps(payload, ensure_ascii=False)
        with self._lock, self._tx() as conn:
            conn.execute(
                """
                INSERT INTO answer_cache (query_key, question, payload_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(query_key) DO UPDATE SET
                    question = excluded.question,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (key, question, serialized, now),
            )

"""Single-user authentication.

Exactly one user exists (row id = 1 in `users`). The owner logs in with
username + password; successful login creates an auth session whose token is
stored hashed (SHA-256) so a DB leak does not leak usable tokens. The token is
set as an HttpOnly cookie and must also be sent as `X-Auth-Token` by API clients.

Password hashing uses hashlib.scrypt with a per-user random salt.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import timedelta

from app.config import Config
from app.db import Database
from app.timeutil import iso, iso_now, parse_iso, utcnow

_TOKEN_BYTES = 32


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_hex, digest_hex = stored.split("$")
        if algo != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class AuthIdentity:
    """Who a bearer token belongs to.

    Two users exist: the owner (role "owner") and User 1 (role "user").
    The owner may see every run; User 1 only ever sees their own.
    """

    user_id: int
    username: str
    role: str = "owner"

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"


class AuthService:
    """Single-owner auth backed by SQLite."""

    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self._lock = threading.Lock()
        self._failed_attempts: list[float] = []
        self._max_attempts = 10
        self._window_seconds = 300

    # ------------------------------------------------------------------ setup
    def ensure_user(self) -> None:
        """Create/refresh the owner row and install User 1 (idempotent)."""
        cfg = self.config
        if not cfg.owner_password_hash:
            raise RuntimeError(
                "OWNER_PASSWORD_HASH is not set; generate with python -m app.scripts.set_password"
            )
        with self.db.tx() as conn:
            row = conn.execute("SELECT id FROM users WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO users (id, username, password_hash, role, created_at) "
                    "VALUES (1, ?, ?, 'owner', ?)",
                    (cfg.owner_username, cfg.owner_password_hash, iso_now()),
                )
            else:
                conn.execute(
                    "UPDATE users SET username = ?, password_hash = ?, role = 'owner' WHERE id = 1",
                    (cfg.owner_username, cfg.owner_password_hash),
                )
            self._ensure_second_user(conn)

    def _second_username(self) -> str:
        return getattr(self.config, "second_user_username", "User 1") or "User 1"

    def _second_user_enabled(self) -> bool:
        return bool(getattr(self.config, "second_user_enabled", True))

    def _ensure_second_user(self, conn) -> None:
        """Install User 1 with NO password.

        The empty password_hash is the contract: the first sign-in with the
        exact username saves the typed password as that account's password
        (see login()). A restart never clears it — only a DB reset does.
        """
        name = self._second_username()
        existing = conn.execute(
            "SELECT id, username, password_hash FROM users WHERE id = 2"
        ).fetchone()
        if existing is None:
            # Never steal a username the owner already holds.
            clash = conn.execute(
                "SELECT id FROM users WHERE username = ?", (name,)
            ).fetchone()
            if clash is not None:
                return
            conn.execute(
                "INSERT INTO users (id, username, password_hash, role, created_at) "
                "VALUES (2, ?, '', 'user', ?)",
                (name, iso_now()),
            )
            return
        # Keep the account's name stable and the claimed password untouched.
        if existing["username"] != name:
            clash = conn.execute(
                "SELECT id FROM users WHERE username = ? AND id <> 2", (name,)
            ).fetchone()
            if clash is None:
                conn.execute("UPDATE users SET username = ? WHERE id = 2", (name,))
        conn.execute("UPDATE users SET role = 'user' WHERE id = 2")

    # ------------------------------------------------------------------ login
    def login(self, username: str, password: str) -> str:
        """Verify credentials, return a fresh bearer token. Raises AuthError.

        Two accounts: the owner, and "User 1". User 1 has no password until
        its FIRST sign-in with that exact username — the password typed then
        becomes the account's password. Later sign-ins verify against it.
        """
        username = (username or "").strip()
        password = password or ""
        if self._second_user_enabled() and username == self._second_username():
            return self._login_second_user(password)
        now = time.monotonic()
        with self._lock:
            self._failed_attempts = [t for t in self._failed_attempts if now - t < self._window_seconds]
            if len(self._failed_attempts) >= self._max_attempts:
                raise AuthError("Too many failed attempts; wait a few minutes", status=429)
        # Credential shape BEFORE the username comparison. A stored value that
        # cannot possibly verify (most often a plaintext password pasted into
        # OWNER_PASSWORD_HASH) is a server misconfiguration, not a wrong guess:
        # report it as one — and never let a wrong/missing OWNER_USERNAME
        # short-circuit `or` into hiding it behind a generic 401. As a bonus
        # the message can only appear if the running app actually read that
        # misconfiguration from its environment, so it doubles as a live
        # check that the environment file is being loaded at all.
        stored = self._stored_hash()
        if not stored.startswith("scrypt$"):
            raise AuthError(
                "Stored password hash is malformed. Set OWNER_PASSWORD in .env to the "
                "password you want to sign in with (or regenerate OWNER_PASSWORD_HASH "
                "with python -m app.scripts.set_password), then restart the app.",
                status=500,
            )
        if username != self.config.owner_username or not verify_password(password, stored):
            with self._lock:
                self._failed_attempts.append(now)
            raise AuthError("Invalid credentials", status=401)

        return self._issue_token(1)

    def _login_second_user(self, password: str) -> str:
        """First sign-in claims the account; later ones verify the password."""
        now = time.monotonic()
        with self._lock:
            self._failed_attempts = [t for t in self._failed_attempts if now - t < self._window_seconds]
            if len(self._failed_attempts) >= self._max_attempts:
                raise AuthError("Too many failed attempts; wait a few minutes", status=429)
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT password_hash FROM users WHERE id = 2"
            ).fetchone()
            if row is None:
                # The owner row may never have been seeded (dev boot without
                # OWNER_PASSWORD_HASH). Install User 1 lazily so the account
                # still exists exactly once.
                self._ensure_second_user(conn)
                row = conn.execute(
                    "SELECT password_hash FROM users WHERE id = 2"
                ).fetchone()
            if row is None:
                raise AuthError("Invalid credentials", status=401)
            stored = (row["password_hash"] or "").strip()
            if not stored:
                if not password.strip():
                    raise AuthError("Password required for first sign-in", status=400)
                # First login WITH that username: the typed password becomes
                # the password of the User 1 account.
                conn.execute(
                    "UPDATE users SET password_hash = ?, claimed_at = ? WHERE id = 2",
                    (hash_password(password), iso_now()),
                )
            elif not verify_password(password, stored):
                with self._lock:
                    self._failed_attempts.append(now)
                raise AuthError("Invalid credentials", status=401)
        # Issued OUTSIDE the transaction above: a token write opens its own.
        return self._issue_token(2)

    def _issue_token(self, user_id: int) -> str:
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        issued = utcnow()
        expires = issued + timedelta(hours=self.config.auth_session_ttl_hours)
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO auth_sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (_hash_token(token), user_id, iso(issued), iso(expires)),
            )
        return token

    def _stored_hash(self) -> str:
        """The owner's stored password hash, or "" when no user row exists."""
        with self.db.read() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id = 1").fetchone()
        return (row["password_hash"] if row else None) or ""

    # ---------------------------------------------------------------- verify
    def identity_for_token(self, token: str) -> AuthIdentity | None:
        """The user a live token belongs to, or None when it is not valid."""
        if not token:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT s.expires_at, u.id, u.username, u.role "
                "FROM auth_sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = ?",
                (_hash_token(token),),
            ).fetchone()
        if row is None:
            return None
        if parse_iso(row["expires_at"]) < utcnow():
            self.logout(token)
            return None
        return AuthIdentity(
            user_id=int(row["id"]),
            username=row["username"],
            role=(row["role"] or "owner"),
        )

    def verify_token(self, token: str) -> bool:
        """True if the token maps to a live, unexpired auth session."""
        return self.identity_for_token(token) is not None

    def logout(self, token: str) -> None:
        with self.db.tx() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (_hash_token(token),))

    def purge_expired(self) -> int:
        with self.db.tx() as conn:
            cur = conn.execute(
                "DELETE FROM auth_sessions WHERE expires_at < ?", (iso_now(),)
            )
            return cur.rowcount




"""Persist one-time invites and revocable browser sessions without storing their secrets."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

INVITE_SECONDS = 5 * 60
SESSION_SECONDS = 30 * 24 * 60 * 60
FAIL_LIMIT = 12
FAIL_WINDOW = 60
SECRET = re.compile(r"[A-Za-z0-9_-]{32}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?")
DEFAULT_DB = Path.home() / ".local/state/cloudcar/pairing.sqlite3"


def origin(value):
    try:
        url = urlsplit(value)
        port = url.port
        if (url.scheme not in ("http", "https") or not HOST.fullmatch(url.netloc)
                or url.path not in ("", "/") or url.query or url.fragment or port == 0):
            raise ValueError
    except ValueError as error:
        raise argparse.ArgumentTypeError("请输入完整网址，例如 https://car.example.com:8443") from error
    default = 443 if url.scheme == "https" else 80
    return f"{url.scheme}://{url.hostname}" + (f":{port}" if port and port != default else "")


def digest(secret):
    return sha256(secret.encode("ascii")).hexdigest()


class Pairing:
    def __init__(self, path):
        self.path = path.expanduser().resolve()
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS invites (
                    secret TEXT PRIMARY KEY, origin TEXT NOT NULL, expires INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY, secret TEXT UNIQUE NOT NULL, origin TEXT NOT NULL,
                    label TEXT NOT NULL, paired INTEGER NOT NULL, expires INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS failures (at INTEGER NOT NULL);
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            with db:
                yield db
        finally:
            db.close()

    def invite(self, site):
        key = secrets.token_urlsafe(24)
        now = int(time.time())
        with self.connection() as db:
            db.execute("DELETE FROM invites WHERE expires <= ?", (now,))
            db.execute("INSERT INTO invites VALUES (?, ?, ?)", (digest(key), site, now + INVITE_SECONDS))
        return f"{site}/#{key}"

    def redeem(self, key, site, label):
        now = int(time.time())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM failures WHERE at <= ?", (now - FAIL_WINDOW,))
            if db.execute("SELECT count(*) FROM failures").fetchone()[0] >= FAIL_LIMIT:
                return "pairing_rate", None
            if not db.execute(
                "DELETE FROM invites WHERE secret = ? AND origin = ? AND expires > ?",
                (digest(key) if SECRET.fullmatch(key) else "", site, now),
            ).rowcount:
                db.execute("INSERT INTO failures VALUES (?)", (now,))
                return "invite_invalid", None
            session = secrets.token_urlsafe(24)
            db.execute("DELETE FROM devices WHERE expires <= ?", (now,))
            db.execute("INSERT INTO devices VALUES (?, ?, ?, ?, ?, ?)",
                       (secrets.token_hex(8), digest(session), site, label, now, now + SESSION_SECONDS))
            return None, session

    def session(self, secret, site):
        if not SECRET.fullmatch(secret):
            return None
        with self.connection() as db:
            row = db.execute("SELECT id FROM devices WHERE secret = ? AND origin = ? AND expires > ?",
                             (digest(secret), site, int(time.time()))).fetchone()
        return row[0] if row else None

    def active_devices(self):
        with self.connection() as db:
            return {row[0] for row in db.execute("SELECT id FROM devices WHERE expires > ?", (int(time.time()),))}

    def devices(self):
        with self.connection() as db:
            return db.execute("SELECT id, label, origin, paired, expires FROM devices WHERE expires > ? ORDER BY paired",
                              (int(time.time()),)).fetchall()

    def revoke(self, device):
        with self.connection() as db:
            return db.execute("DELETE FROM devices WHERE id = ?", (device,)).rowcount > 0

"""Durable local execution journal. One account, one directory, one host."""
import contextlib
import fcntl
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path


class Journal:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mutex = threading.RLock()
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS intents (id TEXT PRIMARY KEY, day TEXT NOT NULL UNIQUE,
                    payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, at TEXT NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL);
            ''')
        os.chmod(self.directory / 'execution.sqlite3', 0o600)

    @contextlib.contextmanager
    def connect(self):
        db = sqlite3.connect(self.directory / 'execution.sqlite3', timeout=20)
        db.execute('PRAGMA synchronous=FULL')
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextlib.contextmanager
    def locked(self):
        with self.mutex, open(self.directory / 'worker.lock', 'a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def meta(self, key, value=None):
        with self.connect() as db:
            if value is not None:
                db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, json.dumps(value)))
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def intents(self):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT payload FROM intents ORDER BY day')]

    def save(self, row):
        with self.connect() as db:
            db.execute('INSERT INTO intents VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                       (row['id'], row['day'], json.dumps(row)))
            db.execute('INSERT INTO events(at,kind,payload) VALUES (?,?,?)',
                       (datetime.now(timezone.utc).isoformat(), 'intent', json.dumps(row)))

    def event(self, kind, payload):
        with self.connect() as db:
            db.execute('INSERT INTO events(at,kind,payload) VALUES (?,?,?)',
                       (datetime.now(timezone.utc).isoformat(), kind, json.dumps(payload)))

    def status(self):
        with self.connect() as db:
            row = db.execute('SELECT at,payload FROM events WHERE kind="cycle" ORDER BY seq DESC LIMIT 1').fetchone()
        return {'latest': {'at': row[0], **json.loads(row[1])} if row else None,
                'intents': self.intents(), 'approval': self.meta('approval')}

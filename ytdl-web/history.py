"""Persistent download outcomes and app-owned media files."""

import errno
import os
import re
import sqlite3
import stat
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone


MEDIA = re.compile(r"media-[0-9a-f]{32}")
PUBLIC = ("id", "title", "format", "size_bytes", "finished_at", "status")
STORAGE_ERRORS = (OSError, sqlite3.Error)


def finished_at():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


class HistoryError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def open_media(path):
    # Open before sending headers, and use the same descriptor for metadata and bytes.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FileNotFoundError from None
        raise
    try:
        details = os.fstat(fd)
        if not stat.S_ISREG(details.st_mode):
            raise FileNotFoundError
        return os.fdopen(fd, "rb"), details.st_size
    except BaseException:
        os.close(fd)
        raise


class History:
    def __init__(self, root):
        self.root = root
        self.database = root / "history.sqlite3"

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def initialize(self):
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                format TEXT NOT NULL,
                size_bytes INTEGER,
                finished_at TEXT NOT NULL,
                status TEXT NOT NULL,
                media TEXT,
                filename TEXT
            )""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(history)")}
            if "size_bytes" not in columns:
                db.execute("ALTER TABLE history ADD COLUMN size_bytes INTEGER")
            retained = {row["media"] for row in db.execute("SELECT media FROM history")}
        # A crash between moving a file and committing its row may leave an orphan.
        for path in self.root.glob("media-*"):
            if MEDIA.fullmatch(path.name) and path.name not in retained:
                path.unlink(missing_ok=True)

    def record(self, title, kind, path=None):
        media = filename = size = None
        if path is not None:
            media, filename = f"media-{uuid.uuid4().hex}", path.name
            size = path.stat().st_size
            path.rename(self.root / media)
        try:
            with self.connect() as db:
                db.execute("""INSERT INTO history (title, format, size_bytes, finished_at, status, media, filename)
                              VALUES (?, ?, ?, ?, ?, ?, ?)""",
                           (title, kind, size, finished_at(), "finished" if path else "failed", media, filename))
        except Exception:
            if media is not None:
                (self.root / media).unlink(missing_ok=True)
            raise
        return self.root / media if media is not None else None

    def path(self, row):
        media = row["media"]
        if row["status"] == "finished" and media and MEDIA.fullmatch(media):
            return self.root / media
        return None

    def entries(self, *, q="", kind=None, status=None):
        clauses, values = [], []
        if kind is not None:
            clauses.append("format = ?")
            values.append(kind)
        if status is not None:
            clauses.append("status = ?")
            values.append(status)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connect() as db:
            rows = db.execute(f"SELECT * FROM history{where} ORDER BY finished_at DESC, id DESC", values).fetchall()
        needle = q.casefold()
        for row in rows:
            if needle and needle not in row["title"].casefold():
                continue
            path = self.path(row)
            try:
                available = path is not None and stat.S_ISREG(path.lstat().st_mode)
            except FileNotFoundError:
                available = False
            yield {**{key: row[key] for key in PUBLIC}, "file_available": available}

    def summary(self):
        with self.connect() as db:
            row = db.execute("""SELECT COUNT(*) AS count,
                                       COALESCE(SUM(size_bytes), 0) AS total_bytes,
                                       COUNT(*) - COUNT(size_bytes) AS unknown
                                FROM history""").fetchone()
        return dict(row)

    def get(self, entry_id):
        if re.fullmatch(r"[0-9]{1,19}", entry_id) and 0 < int(entry_id) <= 2**63 - 1:
            with self.connect() as db:
                row = db.execute("SELECT * FROM history WHERE id = ?", (int(entry_id),)).fetchone()
            if row is not None:
                return row
        raise HistoryError(404, "not_found")

    def download(self, entry_id):
        row = self.get(entry_id)
        if row["status"] != "finished":
            raise HistoryError(409, "not_finished")
        path = self.path(row)
        if path is not None:
            try:
                source, size = open_media(path)
                return source, size, row["filename"]
            except FileNotFoundError:
                pass
        raise HistoryError(410, "file_missing")

    def delete(self, entry_id):
        row = self.get(entry_id)
        if (path := self.path(row)) is not None:
            path.unlink(missing_ok=True)
        with self.connect() as db:
            db.execute("DELETE FROM history WHERE id = ?", (row["id"],))

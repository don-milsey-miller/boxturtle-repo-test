import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as backend
import history
from downloader import Problem
from test_api import CHOICE, ID, error, start, wait_state


HISTORY = "/api/history"
FILENAME = f"youtube-{ID}.webm"
AUDIO = {"url": CHOICE["url"], "kind": "audio", "format": "mp3"}


def entries(client, **params):
    response = client.get(HISTORY, params=params)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()["entries"]


def history_error(response, status, code):
    assert (response.status_code, response.json()) == (status, {"error": code})


def entry_path(entry):
    return f"{HISTORY}/{entry['id']}"


def assert_summary(client, count, total_bytes, unknown):
    response = client.get(f"{HISTORY}/summary")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"count": count, "total_bytes": total_bytes, "unknown": unknown}


def test_empty_history_summary(tmp_path):
    with TestClient(backend.create_app(root=tmp_path)) as client:
        assert_summary(client, count=0, total_bytes=0, unknown=0)


def test_history_summary_uses_recorded_sizes(tmp_path):
    store = history.History(tmp_path)
    with TestClient(backend.create_app(root=tmp_path)) as client:
        source = tmp_path / FILENAME
        retained = []
        for size in (5, 7, 0):
            source.write_bytes(b"x" * size)
            retained.append(store.record("Title", "video", source))
        assert_summary(client, count=3, total_bytes=12, unknown=0)

        store.record("Failed download", "video")
        assert_summary(client, count=4, total_bytes=12, unknown=1)

        retained[0].unlink()
        assert_summary(client, count=4, total_bytes=12, unknown=1)


def test_history_summary_storage_error(tmp_path, monkeypatch):
    def unavailable(_):
        raise sqlite3.OperationalError("private information")

    with TestClient(backend.create_app(root=tmp_path)) as client:
        monkeypatch.setattr(history.History, "connect", unavailable)
        response = client.get(f"{HISTORY}/summary")
        history_error(response, 500, "history_error")
        assert response.headers["Cache-Control"] == "no-store"


def test_outcomes_order_restart_and_repeat_download(tmp_path, monkeypatch):
    later, earlier = "2026-12-15T10:00:01.000000Z", "2026-12-15T10:00:00.000000Z"
    times = iter([later, earlier, later])
    monkeypatch.setattr(history, "finished_at", lambda: next(times))
    calls = []

    async def worker(url, kind, choice, directory, update, *, root_lock):
        calls.append(kind)
        if kind == "audio":
            raise Problem("download_failed")
        update({"title": "Same <title>"})
        path = directory / FILENAME
        path.write_bytes(b"first" if len(calls) == 1 else b"second")
        return path

    monkeypatch.setattr(backend, "run_worker", worker)
    with TestClient(backend.create_app(root=tmp_path)) as client:
        assert client.get(HISTORY).json() == {"entries": []}
        error(client.post("/api/downloads", json={**CHOICE, "url": "invalid"}), 422, "invalid_url")
        first_job = start(client)
        wait_state(client, first_job, "ready")
        assert client.get(first_job + "/file").content == b"first"
        failed_job = client.post("/api/downloads", json=AUDIO)
        assert failed_job.status_code == 202
        wait_state(client, f'/api/downloads/{failed_job.json()["job_id"]}', "failed")
        wait_state(client, start(client), "ready")

    with TestClient(backend.create_app(root=tmp_path)) as client:
        second, first, failed = entries(client)
        assert second["id"] > failed["id"] > first["id"] > 0
        assert first == {"id": first["id"], "title": "Same <title>", "format": "video", "size_bytes": 5,
                         "finished_at": later, "status": "finished", "file_available": True}
        assert second == {**first, "id": second["id"], "size_bytes": 6}
        assert failed == {"id": failed["id"], "title": AUDIO["url"], "format": "audio", "size_bytes": None,
                          "finished_at": earlier, "status": "failed", "file_available": False}
        history_error(client.get(entry_path(failed) + "/download"), 409, "not_finished")
        for entry, data in [(first, b"first"), (second, b"second")]:
            response = client.get(entry_path(entry) + "/download")
            assert (response.status_code, response.content) == (200, data)
            assert response.headers["Content-Disposition"] == f'attachment; filename="{FILENAME}"'
            assert response.headers["Content-Type"] == "video/webm"
        assert calls == ["video", "audio", "video"]
        assert entries(client) == [second, first, failed]
        assert client.delete(entry_path(first)).status_code == 204
        assert [path.read_bytes() for path in tmp_path.glob("media-*")] == [b"second"]
        assert client.get(entry_path(second) + "/download").content == b"second"
        response = client.delete(entry_path(failed))
        assert (response.status_code, response.content) == (204, b"")
        assert entries(client) == [second]


def test_history_filters(tmp_path, monkeypatch):
    later, earlier = "2026-12-15T10:00:01.000000Z", "2026-12-15T10:00:00.000000Z"
    times = iter([later, earlier, later, later, earlier])
    monkeypatch.setattr(history, "finished_at", lambda: next(times))
    long_title = "é" * 200
    store = history.History(tmp_path)
    with TestClient(backend.create_app(root=tmp_path)) as client:
        source = tmp_path / FILENAME
        for title in ("Straße %_ Live", "STRASSE Live", "Straße Replay"):
            source.write_bytes(b"media")
            store.record(title, "audio" if title == "STRASSE Live" else "video", source)
        store.record("Straße Preview", "video")
        store.record(long_title, "audio")

        all_entries = entries(client)
        assert [row["title"] for row in all_entries] == [
            "Straße Preview", "Straße Replay", "Straße %_ Live", long_title, "STRASSE Live",
        ]
        preview, replay, live, long, audio = all_entries
        assert entries(client, q="rAsSe") == [preview, replay, live, audio]
        assert entries(client, q="%_") == [live]
        assert entries(client, kind="video") == [preview, replay, live]
        assert entries(client, kind="audio") == [long, audio]
        assert entries(client, status="finished") == [replay, live, audio]
        assert entries(client, status="failed") == [preview, long]
        assert entries(client, q="STRASSE", kind="video", status="finished") == [replay, live]
        assert entries(client, q="STRASSE", kind="audio", status="failed") == []
        assert entries(client, q="video") == []  # Only titles are searchable.
        assert entries(client, q="") == all_entries
        assert entries(client, q="É" * 200) == [long]
        assert_summary(client, count=5, total_bytes=15, unknown=2)


@pytest.mark.parametrize("params", [
    {"kind": "all"}, {"kind": ""}, {"status": "ready"}, {"status": ""}, {"q": "é" * 201},
])
def test_invalid_history_filters(tmp_path, params):
    with TestClient(backend.create_app(root=tmp_path)) as client:
        response = client.get(HISTORY, params=params)
        history_error(response, 422, "invalid_query")
        assert response.headers["Cache-Control"] == "no-store"


def test_legacy_history_migrates_and_reopens(tmp_path):
    database = tmp_path / "history.sqlite3"
    media = "media-" + "a" * 32
    (tmp_path / media).write_bytes(b"legacy media")
    timestamp = "2026-12-15T10:00:00.000000Z"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            format TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            status TEXT NOT NULL,
            media TEXT,
            filename TEXT
        )""")
        db.execute("INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (42, "Legacy title", "video", timestamp, "finished", media, FILENAME))

    for _ in range(2):
        with TestClient(backend.create_app(root=tmp_path)) as client:
            assert entries(client) == [
                {"id": 42, "title": "Legacy title", "format": "video", "size_bytes": None,
                 "finished_at": timestamp, "status": "finished", "file_available": True}
            ]
            response = client.get(f"{HISTORY}/42/download")
            assert (response.status_code, response.content) == (200, b"legacy media")
        with closing(sqlite3.connect(database)) as db:
            columns = {row[1]: (row[2], row[3]) for row in db.execute("PRAGMA table_info(history)")}
            assert columns["size_bytes"] == ("INTEGER", 0)


@pytest.fixture
def saved(tmp_path, monkeypatch):
    async def worker(url, kind, choice, directory, update, *, root_lock):
        path = directory / FILENAME
        path.write_bytes(b"media")
        return path

    monkeypatch.setattr(backend, "run_worker", worker)
    with TestClient(backend.create_app(root=tmp_path)) as client:
        job = start(client)
        wait_state(client, job, "ready")
        entry, = entries(client)
        media, = tmp_path.glob("media-*")
        yield client, entry, media, job


def test_missing_file_is_still_deletable(saved):
    client, entry, media, job = saved
    media.unlink()
    assert entries(client, status="finished") == [{**entry, "file_available": False}]
    history_error(client.get(entry_path(entry) + "/download"), 410, "file_missing")
    error(client.get(job + "/file"), 404, "job_not_found")
    response = client.delete(entry_path(entry))
    assert (response.status_code, response.content) == (204, b"")
    assert entries(client) == []
    history_error(client.delete(entry_path(entry)), 404, "not_found")


def test_unlink_error_keeps_entry(saved, monkeypatch):
    client, entry, media, _ = saved
    unlink = Path.unlink

    def denied(path, *args, **kwargs):
        if path == media:
            raise PermissionError("private information")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied)
    history_error(client.delete(entry_path(entry)), 500, "history_error")
    assert entries(client) == [entry]
    assert media.read_bytes() == b"media"


def test_replaced_media_is_not_followed(saved):
    client, entry, media, _ = saved
    external = media.parent / "unowned"
    external.write_bytes(b"not a download")
    media.unlink()
    media.symlink_to(external)
    assert entries(client) == [{**entry, "file_available": False}]
    history_error(client.get(entry_path(entry) + "/download"), 410, "file_missing")
    assert client.delete(entry_path(entry)).status_code == 204
    assert external.read_bytes() == b"not a download"


@pytest.mark.parametrize("bad_id", ["unknown", "0", "-1", "1.5", "9223372036854775808", "100"])
def test_invalid_or_unknown_ids(tmp_path, bad_id):
    with TestClient(backend.create_app(root=tmp_path)) as client:
        path = f"{HISTORY}/{bad_id}"
        history_error(client.get(path + "/download"), 404, "not_found")
        history_error(client.delete(path), 404, "not_found")


def test_known_title_is_used_when_preparation_fails(tmp_path, monkeypatch):
    async def worker(url, kind, choice, directory, update, *, root_lock):
        update({"title": "Known title"})
        raise Problem("format_unavailable")

    monkeypatch.setattr(backend, "run_worker", worker)
    with TestClient(backend.create_app(root=tmp_path)) as client:
        wait_state(client, start(client), "failed")
        entry, = entries(client)
        assert (entry["title"], entry["status"]) == ("Known title", "failed")

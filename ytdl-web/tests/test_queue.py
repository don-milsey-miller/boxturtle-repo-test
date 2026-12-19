import asyncio
import errno
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

import app as backend
from downloader import Problem


QUEUE = "/api/queue"
VIDEO = {"kind": "video", "quality": "best"}
AUDIO = {"kind": "audio", "format": "mp3"}


def link(number):
    return f"https://youtu.be/{number:011d}"


def add(client, urls, fmt=VIDEO):
    response = client.post(QUEUE, json={"urls": urls, **fmt})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    return response.json()["results"]


def items(client):
    response = client.get(QUEUE)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    return response.json()["items"]


def clear(client, count):
    response = client.post(f"{QUEUE}/clear")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"cleared": count}


def action(client, job_id, verb, **kwargs):
    response = client.post(f"{QUEUE}/{job_id}/{verb}", **kwargs)
    assert response.headers["Cache-Control"] == "no-store"
    if response.status_code == 204:
        assert not response.content
    return response


def error(response, status, code):
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["message"]


def wait_for(read, check):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        result = read()
        if check(result):
            return result
        time.sleep(0.01)
    pytest.fail(f"Timed out waiting for a queue change: {result!r}")


def wait_item(client, job_id, state, **fields):
    wanted = {"id": job_id, "state": state, **fields}
    return wait_for(lambda: next((row for row in items(client) if row["id"] == job_id), {}),
                    lambda row: all(key in row and row[key] == value for key, value in wanted.items()))


async def until(event):
    while not event.is_set():
        await asyncio.sleep(0.005)


def media(directory):
    path = directory / "video.mp4"
    path.write_bytes(b"media")
    return path


def test_partial_acceptance_and_capacity(tmp_path, monkeypatch):
    async def worker(*args, **kwargs):
        await asyncio.Future()

    monkeypatch.setattr(backend, "run_worker", worker)
    app = backend.create_app(root=tmp_path / "jobs")
    with TestClient(app) as client:
        urls = [f" {link(1)} ", " \t ", "not youtube", "https://youtube.com/shorts/00000000001"]
        urls += [link(n) for n in range(2, 11)]
        results = add(client, urls)
        assert [row["line"] for row in results] == [1, *range(3, 14)]
        assert results[0]["url"] == link(1)
        rejected = {row["line"]: row["error"]["code"] for row in results if row["error"]}
        assert rejected == {3: "invalid_url", 4: "duplicate_url", 12: "queue_full", 13: "queue_full"}
        assert all((row["id"] is None) == (row["error"] is not None) for row in results)
        queued = items(client)
        assert [row["id"] for row in queued] == [row["id"] for row in results if row["id"]]
        assert [row["position"] for row in queued] == list(range(1, 9))
        assert [row["state"] for row in queued] == ["preparing"] + ["waiting"] * 7
        assert len(list(app.state.jobs.root.glob("job-*"))) == 1
        assert add(client, ["invalid"])[0]["error"]["code"] == "invalid_url"


@pytest.mark.parametrize("body", [
    {}, {"urls": "text", **VIDEO}, {"urls": [123], **VIDEO}, {"urls": [], **VIDEO},
    {"urls": ["", "\t"], **VIDEO}, {"urls": [link(1)], "kind": "video"},
    {"urls": [link(1)], **VIDEO, "quality": "144p"}, {"urls": [link(1)], **VIDEO, "format": None},
    {"urls": [link(1)], **AUDIO, "quality": "best"}, {"urls": [link(1)], **AUDIO, "format": "wav"},
    {"urls": [link(1)], **AUDIO, "unexpected": True},
])
def test_invalid_batch(tmp_path, body):
    with TestClient(backend.create_app(root=tmp_path / "jobs")) as client:
        error(client.post(QUEUE, json=body), 422, "invalid_request")
        assert items(client) == []


def test_clear_empty_queue(tmp_path):
    with TestClient(backend.create_app(root=tmp_path / "jobs")) as client:
        clear(client, 0)


def test_clear_cancelled_item_keeps_waiting_position(tmp_path, monkeypatch):
    async def worker(*args, **kwargs):
        await asyncio.Future()

    monkeypatch.setattr(backend, "run_worker", worker)
    with TestClient(backend.create_app(root=tmp_path / "jobs")) as client:
        assert client.post("/api/downloads", json={"url": link(0), **VIDEO}).status_code == 202
        waiting, cancelled = [row["id"] for row in add(client, [link(1), link(2)])]
        assert action(client, cancelled, "cancel").status_code == 204
        assert [(row["id"], row["state"], row["position"]) for row in items(client)] == [
            (waiting, "waiting", 1), (cancelled, "cancelled", None),
        ]
        clear(client, 1)
        assert [(row["id"], row["state"], row["position"]) for row in items(client)] == [
            (waiting, "waiting", 1),
        ]
        clear(client, 0)


def test_clear_ready_and_failed_items_preserves_pending_and_history(tmp_path, monkeypatch):
    async def worker(url, kind, choice, directory, update, *, root_lock):
        number = int(url.rsplit("=", 1)[-1])
        update({"title": f"Video {number}"})
        if number == 1:
            return media(directory)
        if number == 2:
            raise Problem("download_failed")
        await asyncio.Future()

    monkeypatch.setattr(backend, "run_worker", worker)
    with TestClient(backend.create_app(root=tmp_path / "jobs")) as client:
        ready, failed, preparing, waiting = [row["id"] for row in add(client, [link(n) for n in range(1, 5)])]
        wait_item(client, preparing, "preparing", title="Video 3")
        queued = items(client)
        assert [(row["id"], row["state"], row["position"]) for row in queued] == [
            (preparing, "preparing", 1), (waiting, "waiting", 2),
            (failed, "failed", None), (ready, "ready", None),
        ]
        history = client.get("/api/history").json()["entries"]
        assert [(row["title"], row["status"]) for row in history] == [
            ("Video 2", "failed"), ("Video 1", "finished"),
        ]
        clear(client, 2)
        assert items(client) == queued[:2]
        error(client.get(queued[-1]["download_url"]), 404, "job_not_found")
        assert client.get("/api/history").json()["entries"] == history
        assert client.get(f'/api/history/{history[1]["id"]}/download').content == b"media"


def test_queue_actions_lifecycle_and_history(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    gates = {n: threading.Event() for n in range(7)}
    entered = []
    now = [0]

    async def worker(url, kind, choice, directory, update, *, root_lock):
        number = int(url.rsplit("=", 1)[-1])
        entered.append((number, kind, choice))
        update({"title": f"Video {number}"})
        update({"state": "downloading", "percent": 42})
        await until(gates[number])
        if number == 2:
            (directory / "partial").touch()
            raise Problem("format_unavailable")
        return media(directory)

    monkeypatch.setattr(backend, "run_worker", worker)
    legacy = {"url": link(0), **VIDEO}
    app = backend.create_app(root=root, clock=lambda: now[0])
    with TestClient(app) as client:
        error(client.post(QUEUE, content="{", headers={"Content-Type": "application/json"}), 422, "invalid_request")
        assert client.post("/api/downloads", json=legacy).status_code == 202
        first, second, cancelled = [row["id"] for row in add(client, [link(1), link(2), link(3)], AUDIO)]
        assert [(row["id"], row["position"], row["state"]) for row in items(client)] == [
            (first, 1, "waiting"), (second, 2, "waiting"), (cancelled, 3, "waiting"),
        ]
        error(action(client, first, "move", json={"direction": "up"}), 409, "cannot_move")
        error(action(client, cancelled, "move", json={"direction": "down"}), 409, "cannot_move")
        error(action(client, first, "move", json={"direction": "left"}), 422, "invalid_request")
        error(action(client, first, "move", json={"direction": "up", "extra": 1}), 422, "invalid_request")
        error(action(client, "bad-id", "cancel"), 404, "queue_item_not_found")
        error(action(client, "0" * 32, "move", json={"direction": "up"}), 404, "queue_item_not_found")
        assert action(client, first, "move", json={"direction": "down"}).status_code == 204
        assert action(client, first, "move", json={"direction": "up"}).status_code == 204
        assert action(client, second, "move", json={"direction": "up"}).status_code == 204
        assert action(client, cancelled, "cancel").status_code == 204
        error(action(client, cancelled, "cancel"), 409, "invalid_state")
        assert not (root / f"job-{cancelled}").exists()
        error(client.post("/api/downloads", json=legacy), 503, "busy")

        # Waiting time does not count toward the job deadline.
        now[0] = 50
        gates[0].set()
        wait_item(client, second, "preparing", position=1, title="Video 2", percent=42)
        assert app.state.jobs.jobs[second].deadline == now[0] + backend.TTL
        error(action(client, second, "move", json={"direction": "down"}), 409, "invalid_state")
        last = add(client, [link(4)])[0]["id"]
        # A fresh request without cookies still gets the server-owned queue.
        client.cookies.clear()
        assert [row["id"] for row in items(client)] == [second, first, last, cancelled]
        assert not (root / f"job-{first}").exists()
        error(client.post("/api/downloads", json=legacy), 503, "busy")
        gates[2].set()
        wait_item(client, first, "preparing", title="Video 1")
        failed = wait_item(client, second, "failed", position=None, percent=None, download_url=None)
        assert failed["error"]["code"] == "format_unavailable"
        assert not (root / f"job-{second}").exists()
        gates[1].set()
        wait_item(client, last, "preparing", title="Video 4")
        gates[4].set()
        ready = wait_item(client, first, "ready", position=None, percent=100, error=None)
        wait_item(client, last, "ready")
        assert entered == [(0, "video", "best"), (2, "audio", "mp3"), (1, "audio", "mp3"), (4, "video", "best")]
        assert [row["id"] for row in items(client)] == [last, first, second, cancelled]
        error(action(client, first, "cancel"), 409, "invalid_state")
        file = ready["download_url"]
        assert file == f"/api/downloads/{first}/file"
        assert client.get(file).content == b"media"
        error(client.get(file), 404, "job_not_found")
        error(action(client, first, "cancel"), 404, "queue_item_not_found")
        history = client.get("/api/history").json()["entries"]
        assert [(row["title"], row["status"]) for row in history] == [
            ("Video 4", "finished"), ("Video 1", "finished"), ("Video 2", "failed"), ("Video 0", "finished"),
        ]
        redownload = f'/api/history/{history[1]["id"]}/download'
        assert client.get(redownload).content == b"media"
        now[0] += backend.TTL
        assert items(client) == []  # Expiry removes unclaimed originals and terminal rows, not History.
        assert client.get(f"/api/downloads/{last}/file").status_code == 404
        active, waiting = [row["id"] for row in add(client, [link(5), link(6)])]
        wait_item(client, active, "preparing", title="Video 5")
        wait_item(client, waiting, "waiting")

    with TestClient(backend.create_app(root=root)) as client:
        assert items(client) == []
        assert client.get("/api/history").json()["entries"] == history
        assert client.get(redownload).content == b"media"


def test_cancellation_drains_before_cleanup_and_successor(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    draining, stopped = threading.Event(), threading.Event()
    running_paths = []

    async def worker(url, kind, choice, directory, update, *, root_lock):
        running_paths.append(directory)
        if url.endswith("00000000001"):
            (directory / "partial").touch()
            update({"title": "Active"})
            try:
                await asyncio.Future()
            finally:
                draining.set()
                await until(stopped)
        assert not running_paths[0].exists()
        return media(directory)

    monkeypatch.setattr(backend, "run_worker", worker)
    app = backend.create_app(root=root)
    with TestClient(app) as client:
        first, second, *_ = [row["id"] for row in add(client, [link(n) for n in range(1, 9)])]
        try:
            wait_item(client, first, "preparing", title="Active", percent=None)
            assert action(client, first, "cancel").status_code == 204
            assert draining.wait(2)
            wait_item(client, first, "cancelled", position=None, percent=None, error=None)
            wait_item(client, second, "waiting", position=1, percent=None)
            error(action(client, first, "cancel"), 409, "invalid_state")
            assert add(client, [link(9)])[0]["error"]["code"] == "queue_full"
            clear(client, 1)
            assert all(row["id"] != first for row in items(client))
            assert (running_paths[0] / "partial").exists()
            assert len(running_paths) == 1
        finally:
            stopped.set()
        wait_item(client, second, "ready")
        assert add(client, [link(9)])[0]["error"] is None
        assert "Active" not in {row["title"] for row in client.get("/api/history").json()["entries"]}


@pytest.mark.parametrize("cancel_during_retry", [False, True])
def test_preparation_cleanup_retries_before_finalizing(tmp_path, monkeypatch, cancel_during_retry):
    async def scenario():
        history = backend.History(tmp_path)
        history.initialize()
        jobs = backend.Jobs(tmp_path, history=history)
        cleanup_failed = asyncio.Event()
        original_remove = backend.remove

        async def worker(url, kind, choice, directory, update, *, root_lock):
            if url.endswith("00000000001"):
                (directory / "partial").touch()
                update({"title": "First"})
                raise Problem("download_failed")
            assert not first_directory.exists()
            update({"title": "Second"})
            return media(directory)

        def remove(directory):
            if directory == first_directory and not cleanup_failed.is_set():
                assert (directory / "partial").exists()
                cleanup_failed.set()
                raise OSError(errno.EIO, "transient removal failure")
            original_remove(directory)

        monkeypatch.setattr(backend, "MAX_JOBS", 2)
        monkeypatch.setattr(backend, "run_worker", worker)
        monkeypatch.setattr(backend, "remove", remove)
        first, second = [row["id"] for row in jobs.add([link(1), link(2)], "video", "best")]
        first_directory = jobs.jobs[first].directory
        first_worker = jobs.worker
        try:
            await asyncio.wait_for(cleanup_failed.wait(), 2)
            assert jobs.active is jobs.jobs[first]
            assert jobs.queue[second].state == "waiting"
            assert jobs.add([link(3)], "video", "best")[0]["error"]["code"] == "queue_full"
            assert not list(history.entries())
            if cancel_during_retry:
                jobs.cancel(first)
            await asyncio.wait_for(first_worker, 2)
            await asyncio.wait_for(jobs.worker, 2)

            assert first not in jobs.jobs and not first_directory.exists()
            assert jobs.queue[second].state == "ready"
            assert jobs.queue[first].state == ("cancelled" if cancel_during_retry else "failed")
            expected = [("Second", "finished")]
            if not cancel_during_retry:
                assert jobs.queue[first].error["code"] == "download_failed"
                expected.append(("First", "failed"))
            assert [(row["title"], row["status"]) for row in history.entries()] == expected
        finally:
            await jobs.shutdown()

    asyncio.run(scenario())


def test_cancel_prestart_and_shutdown_does_not_dispatch(tmp_path, monkeypatch):
    calls = []

    async def scenario():
        started = asyncio.Event()

        async def worker(url, kind, choice, directory, update, *, root_lock):
            calls.append(url)
            started.set()
            await asyncio.Future()

        monkeypatch.setattr(backend, "run_worker", worker)
        jobs = backend.Jobs(tmp_path)
        first, second, _ = [row["id"] for row in jobs.add([link(n) for n in range(1, 4)], "video", "best")]
        jobs.cancel(first)  # Do not give the newly scheduled task a turn before cancelling.
        await asyncio.wait_for(started.wait(), 2)
        assert len(calls) == 1 and calls[0].endswith("00000000002")
        assert jobs.active is jobs.jobs[second]
        assert not (tmp_path / f"job-{first}").exists()
        await jobs.shutdown()
        assert len(calls) == 1 and jobs.list_queue() == [] and not jobs.jobs
        assert not list(tmp_path.glob("job-*"))

    asyncio.run(scenario())


def test_cancel_wins_if_worker_result_has_not_been_committed(tmp_path, monkeypatch):
    async def scenario():
        history = backend.History(tmp_path)
        history.initialize()
        jobs = backend.Jobs(tmp_path, history=history)

        async def worker(url, kind, choice, directory, update, *, root_lock):
            path = media(directory)
            # Same event-loop turn: the media exists, but the supervisor hasn't handled it.
            jobs.cancel(job_id)
            return path

        monkeypatch.setattr(backend, "run_worker", worker)
        job_id = jobs.add([link(1)], "video", "best")[0]["id"]
        await asyncio.wait_for(jobs.worker, 2)
        assert jobs.list_queue()[0]["state"] == "cancelled"
        assert not list(history.entries())
        assert not list(tmp_path.glob("job-*"))
        assert not jobs.jobs

    asyncio.run(scenario())


def test_terminal_retention_releases_waiting_slots(tmp_path, monkeypatch):
    async def worker(*args, **kwargs):
        await asyncio.Future()

    monkeypatch.setattr(backend, "run_worker", worker)
    now = [0]
    with TestClient(backend.create_app(root=tmp_path / "jobs", clock=lambda: now[0])) as client:
        active = add(client, [link(0)])[0]["id"]
        cancelled = []
        for n in range(1, 11):
            job_id = add(client, [link(n)])[0]["id"]
            assert action(client, job_id, "cancel").status_code == 204
            cancelled.append(job_id)
        assert [row["id"] for row in items(client)] == [active, *reversed(cancelled[-8:])]
        error(action(client, cancelled[0], "cancel"), 404, "queue_item_not_found")
        now[0] = backend.TTL
        assert [row["id"] for row in items(client)] == [active]


def test_active_cancellation_stops_real_guarded_subprocess(tmp_path, monkeypatch):
    (tmp_path / "downloader.py").write_text('''
import os, pathlib, sys, time

job = pathlib.Path(sys.argv[4])
if sys.argv[1].endswith("00000000001"):
    (job / "partial").write_text(str(os.getpid()))
    print('{"state":"downloading","percent":12}', flush=True)
    time.sleep(60)
else:
    assert not any(job.parent.glob("job-*/partial"))
    (job / "video.mp4").write_bytes(b"media")
    print('{"file":"video.mp4"}', flush=True)
''')
    monkeypatch.setattr(backend, "HERE", tmp_path)
    root = tmp_path / "jobs"
    with TestClient(backend.create_app(root=root)) as client:
        first, second = [row["id"] for row in add(client, [link(1), link(2)])]
        wait_item(client, first, "preparing", percent=12)
        directory = root / f"job-{first}"
        pid = int((directory / "partial").read_text())
        assert action(client, first, "cancel").status_code == 204
        wait_item(client, second, "ready")
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not directory.exists()
        assert [row["status"] for row in client.get("/api/history").json()["entries"]] == ["finished"]

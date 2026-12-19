import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest
from fastapi.testclient import TestClient

import app as backend
from downloader import Problem


ID = "dQw4w9WgXcQ"
URL = f"https://www.youtube.com/watch?v={ID}"
CHOICE = {"url": f"https://youtu.be/{ID}?si=example", "kind": "video", "quality": "720p"}


@pytest.fixture
def setup(tmp_path):
    now = [0]
    root = tmp_path / "jobs"
    root.mkdir(mode=0o700)
    (root / "job-orphan").mkdir()
    (root / "job-orphan" / "partial").write_bytes(b"partial")
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<title>Test UI</title>")
    (static / "app.js").write_text("// placeholder")
    app = backend.create_app(root=root, static=static, clock=lambda: now[0])
    with TestClient(app) as client:
        assert not list(root.glob("job-*"))
        yield client, app.state.jobs, now
    assert not list(root.glob("job-*"))


def wait_state(client, path, wanted):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        if response.json()["state"] == wanted:
            return response.json()
        time.sleep(0.01)
    pytest.fail(f"Job did not become {wanted}: {response.json()}")


def start(client):
    response = client.post("/api/downloads", json=CHOICE)
    assert response.status_code == 202
    return f'/api/downloads/{response.json()["job_id"]}'


def error(response, status, code):
    assert response.status_code == status
    payload = response.json()
    assert payload["error"]["code"] == code
    assert payload["error"]["message"]
    return payload["error"]


def test_version(setup):
    client, _, _ = setup
    response = client.get("/api/version")
    assert response.status_code == 200
    assert response.json() == {"version": "3.0.0"}
    assert response.headers["Cache-Control"] == "no-store"


def test_static_and_info(setup, monkeypatch):
    client, _, _ = setup
    assert "Test UI" in client.get("/").text
    assert client.get("/static/app.js").text == "// placeholder"
    info = {"title": "Title", "duration_seconds": 30, "thumbnail_url": None,
            "video_qualities": ["best", "720p"], "audio_formats": ["mp3", "m4a"]}

    def metadata(url):
        assert url == URL
        return info

    monkeypatch.setattr(backend.downloader, "metadata", metadata)
    response = client.post("/api/info", json={"url": CHOICE["url"]})
    assert (response.status_code, response.json()) == (200, info)
    error(client.post("/api/info", json={"url": "http://example.com"}), 422, "invalid_url")
    error(client.post("/api/info", content="{", headers={"Content-Type": "application/json"}), 422, "invalid_request")

    def unavailable(url):
        raise Problem("video_unavailable")

    monkeypatch.setattr(backend.downloader, "metadata", unavailable)
    error(client.post("/api/info", json={"url": URL}), 404, "video_unavailable")


@pytest.mark.parametrize("body", [{"quality": None}, {"quality": "144p"}, {"extra": True},
                                  {"kind": "audio"}, {"format": "mp3"}, {"format": None}])
def test_reject_mixed_or_invalid_options(setup, body):
    client, _, _ = setup
    error(client.post("/api/downloads", json={**CHOICE, **body}), 422, "invalid_request")


def test_progress_busy_and_single_use_attachment(setup, monkeypatch):
    client, jobs, _ = setup
    release = threading.Event()

    async def worker(url, kind, choice, directory, update, *, root_lock):
        assert (url, kind, choice) == (URL, "video", "720p")
        update({"state": "downloading", "percent": 42})
        while not release.is_set():
            await asyncio.sleep(0.01)
        update({"state": "processing", "percent": None})
        path = directory / f"youtube-{ID}.webm"
        path.write_bytes(b"download bytes")
        return path

    monkeypatch.setattr(backend, "run_worker", worker)
    path = start(client)
    assert wait_state(client, path, "downloading") == {"state": "downloading", "percent": 42, "error": None}
    error(client.post("/api/downloads", json=CHOICE), 503, "busy")
    error(client.get(path + "/file"), 409, "not_ready")
    release.set()
    assert wait_state(client, path, "ready")["percent"] == 100
    response = client.get(path + "/file")
    assert (response.status_code, response.content) == (200, b"download bytes")
    assert response.headers["Content-Type"] == "video/webm"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Content-Disposition"] == f'attachment; filename="youtube-{ID}.webm"'
    error(client.get(path + "/file"), 404, "job_not_found")
    error(client.get(path), 404, "job_not_found")
    assert not list(jobs.root.glob("job-*"))


@pytest.mark.parametrize("failure, code", [(Problem("format_unavailable"), "format_unavailable"),
                                            (Problem("video_unavailable"), "video_unavailable"),
                                            (RuntimeError("raw detail"), "download_failed")])
def test_failure_removes_partials(setup, monkeypatch, failure, code):
    client, jobs, _ = setup

    async def worker(url, kind, choice, directory, update, *, root_lock):
        (directory / "partial").write_bytes(b"partial")
        raise failure

    monkeypatch.setattr(backend, "run_worker", worker)
    path = start(client)
    status = wait_state(client, path, "failed")
    assert status["percent"] is None and status["error"]["code"] == code
    assert "raw detail" not in status["error"]["message"]
    error(client.get(path + "/file"), 409, "not_ready")
    assert not list(jobs.root.glob("job-*"))


def test_expired_jobs_reaped(setup, monkeypatch):
    client, jobs, now = setup

    async def worker(url, kind, choice, directory, update, *, root_lock):
        path = directory / f"youtube-{ID}.mp4"
        path.write_bytes(b"media")
        return path

    monkeypatch.setattr(backend, "run_worker", worker)
    path = start(client)
    wait_state(client, path, "ready")
    now[0] = backend.TTL
    error(client.get(path), 404, "job_not_found")
    for _ in range(100):
        if not list(jobs.root.glob("job-*")):
            break
        time.sleep(0.01)
    assert not list(jobs.root.glob("job-*"))


@pytest.mark.parametrize("disconnect", [True, False])
def test_attachment_cleanup_when_send_blocks(tmp_path, disconnect):
    async def scenario():
        jobs = backend.Jobs(tmp_path)
        directory = tmp_path / "job-1"
        directory.mkdir()
        path = directory / f"youtube-{ID}.mp3"
        path.write_bytes(b"media")
        job = backend.Job(directory, jobs.clock() + (2 if disconnect else 0.03),
                          state="ready", percent=100, file=path, claimed=True)
        jobs.jobs["1"] = job
        sending = asyncio.Event()

        async def send(message):
            sending.set()
            await asyncio.Future()  # Stalled client/socket, including response headers.

        async def receive():
            await sending.wait()
            if disconnect:
                return {"type": "http.disconnect"}
            await asyncio.Future()

        response = backend.Attachment(jobs, "1", job)
        await asyncio.wait_for(response({"type": "http"}, receive, send), 1)
        assert not directory.exists() and not jobs.jobs

    asyncio.run(scenario())


def test_worker_deadline_stops_process_before_cleanup(tmp_path, monkeypatch):
    # Use a real, offline subprocess instead of invoking yt-dlp or FFmpeg.
    (tmp_path / "downloader.py").write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[4], 'partial').write_text(str(os.getpid()))\n"
        "print('{\"state\":\"downloading\",\"percent\":null}', flush=True)\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(backend, "HERE", tmp_path)
    monkeypatch.setattr(backend, "TTL", 1)

    async def scenario():
        jobs = backend.Jobs(tmp_path)
        job_id = jobs.start(URL, "video", "best")
        job = jobs.jobs[job_id]
        async with asyncio.timeout(3):
            while job.state != "downloading":
                await asyncio.sleep(0.01)
        pid = int((job.directory / "partial").read_text())
        await asyncio.wait_for(jobs.worker, 3)
        assert job.state == "failed" and job.error["code"] == "download_failed"
        assert "deadline" in job.error["message"]
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not job.directory.exists() and jobs.active is None

    asyncio.run(scenario())


def test_restart_stops_orphaned_writer_before_reaping(tmp_path):
    root = tmp_path / "jobs"
    release = tmp_path / "release"
    (tmp_path / "downloader.py").write_text('''
import pathlib, subprocess, sys, time

job = pathlib.Path(sys.argv[4])
release = job.parent.parent / "release"
if len(sys.argv) == 5:
    subprocess.Popen([sys.executable, __file__, *sys.argv[1:], "child"], stdout=subprocess.DEVNULL)
    print('{"state":"downloading","percent":null}', flush=True)
else:
    (job / "child-started").touch()
while not release.exists():
    time.sleep(0.01)
# Model yt-dlp recreating a removed directory when extraction finishes.
job.mkdir(exist_ok=True)
(job / f"late-{len(sys.argv)}.part").touch()
''')
    server_code = '''
import socket, sys, uvicorn
from pathlib import Path
import app
app.HERE = Path(sys.argv[1])
uvicorn.Server(uvicorn.Config(app.create_app(root=app.HERE / "jobs"), log_level="warning")).run(
    sockets=[socket.socket(fileno=int(sys.argv[2]))])
'''
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"

        def start_server():
            fd = listener.fileno()
            return subprocess.Popen([sys.executable, "-c", server_code, str(tmp_path), str(fd)],
                                    cwd=backend.HERE, pass_fds=(fd,))

        def wait_until(check):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if check():
                    return
                time.sleep(0.01)
            pytest.fail("Timed out waiting for the test server or worker")

        def server_ready():
            try:
                # The isolated app has no static page, but this status route is live.
                urlopen(base + "/api/downloads/unknown", timeout=0.1).close()
            except HTTPError as exc:
                with exc:
                    return exc.code == 404
            except (URLError, TimeoutError):
                pass
            return False

        server = start_server()
        try:
            wait_until(server_ready)
            request = Request(base + "/api/downloads", data=json.dumps(CHOICE).encode(),
                              headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=2) as response:
                job = root / ("job-" + json.load(response)["job_id"])
            wait_until(lambda: (job / "child-started").exists())
            server.kill()  # Kill only Uvicorn, not the worker's process group.
            server.wait(timeout=2)
            server = start_server()
            wait_until(server_ready)
            assert not job.exists()
            release.touch()
            # Neither the paused downloader nor its child may recreate the swept job.
            for _ in range(30):
                assert not job.exists(), "An orphaned worker recreated its deleted directory"
                time.sleep(0.01)
        finally:
            release.touch()
            if server.poll() is None:
                server.kill()
                server.wait(timeout=2)

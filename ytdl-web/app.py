"""Local FastAPI app and single-worker download lifecycle."""

import asyncio
import fcntl
import json
import logging
import mimetypes
import os
import shutil
import stat
import sys
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import anyio
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException

import downloader
from downloader import Problem, canonical_url
from history import History, HistoryError, STORAGE_ERRORS, open_media


HERE = Path(__file__).resolve().parent
APP_VERSION = "3.0.0"
NO_STORE = {"Cache-Control": "no-store"}
TTL = 3600
MAX_JOBS = 8
LOG = logging.getLogger(__name__)


class Link(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str


class FormatChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["video", "audio"]
    quality: Literal["best", "1080p", "720p", "480p", "360p"] | None = None
    format: Literal["mp3", "m4a"] | None = None

    def choice(self):
        expected = "quality" if self.kind == "video" else "format"
        other = "format" if expected == "quality" else "quality"
        if other in self.model_fields_set or getattr(self, expected) is None:
            raise Problem("invalid_request")
        return getattr(self, expected)


class Download(FormatChoice, Link):
    pass


class Batch(FormatChoice):
    urls: list[str]


class Move(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: Literal["up", "down"]


class QueueProblem(Exception):
    def __init__(self, code):
        self.status, message = {
            "duplicate_url": (422, "This video already appeared in the batch."),
            "queue_full": (503, "The queue is full. Collect a prepared file or cancel a waiting item."),
            "queue_item_not_found": (404, "This item is not in the queue."),
            "invalid_state": (409, "This action is not available for the item's current state."),
            "cannot_move": (409, "The item is already at that end of the waiting list."),
        }[code]
        self.error = {"code": code, "message": message}
        super().__init__(message)


@dataclass
class QueueItem:
    url: str
    canonical: str
    kind: str
    choice: str
    state: str = "waiting"
    title: str | None = None
    error: dict | None = None
    completed_at: float | None = None


@dataclass
class Job:
    directory: Path
    deadline: float
    state: str = "preparing"
    percent: int | None = None
    error: dict | None = None
    file: Path | None = None
    claimed: bool = False
    filename: str | None = None


async def run_worker(url, kind, choice, directory, update, *, root_lock=None):
    # The guard inherits the root lock and watches for EOF if this server dies.
    launch = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).with_name("worker_guard.py")),
        str(HERE / "downloader.py"), url, kind, choice, str(directory),
        start_new_session=True, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, pass_fds=() if root_lock is None else (root_lock,),
    ))
    process = None
    try:
        process = await asyncio.shield(launch)
        result = None
        async for line in process.stdout:
            event = json.loads(line)
            if "file" in event or "error" in event:
                result = event
            else:
                update(event)
        if await process.wait() != 0 or result is None:
            raise Problem("download_failed")
        if "error" in result:
            raise Problem(result["error"]["code"])
        return directory / result["file"]
    except BaseException:
        if process is None:
            process = await launch
        # EOF tells the guard to stop the worker group and wait for the downloader to exit.
        process.stdin.close()
        await process.communicate()
        raise
    finally:
        if process is not None:
            process.stdin.close()


def remove(directory):
    if directory.exists():
        shutil.rmtree(directory)


class Jobs:
    def __init__(self, root, clock=time.monotonic, *, history=None):
        self.root = root
        self.clock = clock
        self.history = history
        self.jobs = {}
        self.queue = {}
        self.waiting = []
        self.active = None
        self.worker = None
        self.stop = None
        self.stopping = False
        self.root_lock = None

    def prune_terminal(self):
        now = self.clock()
        terminal = [key for key in reversed(self.queue) if self.queue[key].state in ("failed", "cancelled")]
        for index, job_id in enumerate(terminal):
            if index >= MAX_JOBS or now >= self.queue[job_id].completed_at + TTL:
                del self.queue[job_id]

    def expire(self):
        now = self.clock()
        for job_id, job in list(self.jobs.items()):
            if now >= job.deadline and job is not self.active and not job.claimed:
                self.discard(job_id)
        self.prune_terminal()

    async def sweep(self):
        while True:
            self.expire()
            await asyncio.sleep(0.25)

    def start(self, url, kind, choice, *, label=None):
        self.expire()
        if self.stopping or self.active is not None or self.waiting or len(self.jobs) >= MAX_JOBS:
            raise Problem("busy")
        job_id = uuid.uuid4().hex
        directory = self.root / f"job-{job_id}"
        directory.mkdir(mode=0o700)
        self.launch(job_id, directory, url, kind, choice, label or url)
        return job_id

    def launch(self, job_id, directory, url, kind, choice, title, item=None):
        job = Job(directory, self.clock() + TTL)
        self.active = self.jobs[job_id] = job
        self.stop = asyncio.get_running_loop().create_future()
        self.worker = asyncio.create_task(self.prepare(job_id, job, url, kind, choice, title, item))

    def signal_stop(self):
        if not self.stop.done():
            self.stop.set_result(None)

    def dispatch(self):
        if not self.stopping and self.active is None and self.waiting:
            job_id = self.waiting.pop(0)
            item = self.queue[job_id]
            item.state = "preparing"
            self.launch(job_id, self.root / f"job-{job_id}", item.canonical, item.kind, item.choice, item.url, item)

    def add(self, urls, kind, choice):
        self.expire()
        results, seen = [], set()
        for line, raw in enumerate(urls, 1):
            if not (url := raw.strip()):
                continue
            job_id = error = None
            try:
                canonical = canonical_url(url)
                if canonical in seen:
                    raise QueueProblem("duplicate_url")
                seen.add(canonical)
                if len(self.jobs) + len(self.waiting) >= MAX_JOBS:
                    raise QueueProblem("queue_full")
                job_id = uuid.uuid4().hex
                self.queue[job_id] = QueueItem(url, canonical, kind, choice)
                self.waiting.append(job_id)
            except (Problem, QueueProblem) as exc:
                error = exc.error
            results.append({"line": line, "url": url, "id": job_id, "error": error})
        if not results:
            raise Problem("invalid_request")
        self.dispatch()
        return results

    def list_queue(self):
        self.expire()
        preparing = [key for key, item in self.queue.items() if item.state == "preparing"]
        pending = preparing + self.waiting
        terminal = [key for key in reversed(self.queue) if self.queue[key].completed_at is not None]
        rows = []
        for index, job_id in enumerate(pending + terminal):
            item = self.queue[job_id]
            percent = self.jobs[job_id].percent if item.state in ("preparing", "ready") else None
            rows.append({
                "id": job_id, "url": item.url, "title": item.title,
                "position": index + 1 if index < len(pending) else None,
                "state": item.state, "error": item.error,
                "percent": int(percent) if percent is not None else None,
                "download_url": f"/api/downloads/{job_id}/file" if item.state == "ready" else None,
            })
        return rows

    def clear_queue(self):
        finished = [(job_id, item.state) for job_id, item in self.queue.items()
                    if item.state in ("ready", "failed", "cancelled")]
        for job_id, state in finished:
            if state == "ready":
                self.discard(job_id)
            else:
                # A cancelled worker may still own and be cleaning up its job.
                del self.queue[job_id]
        return len(finished)

    def queue_item(self, job_id):
        self.expire()
        if job_id not in self.queue:
            raise QueueProblem("queue_item_not_found")
        return self.queue[job_id]

    def finish_item(self, job_id, item, state, error=None):
        item.state, item.error, item.completed_at = state, error, self.clock()
        # Reverse insertion order gives newest completion first, even at equal clock times.
        del self.queue[job_id]
        self.queue[job_id] = item
        self.prune_terminal()

    def cancel(self, job_id):
        item = self.queue_item(job_id)
        if item.state == "waiting":
            self.waiting.remove(job_id)
        elif item.state == "preparing":
            self.jobs[job_id].state = "cancelled"
            self.signal_stop()
        else:
            raise QueueProblem("invalid_state")
        self.finish_item(job_id, item, "cancelled")

    def move(self, job_id, direction):
        if self.queue_item(job_id).state != "waiting":
            raise QueueProblem("invalid_state")
        index = self.waiting.index(job_id)
        other = index + (-1 if direction == "up" else 1)
        if not 0 <= other < len(self.waiting):
            raise QueueProblem("cannot_move")
        self.waiting[index], self.waiting[other] = self.waiting[other], self.waiting[index]

    async def cleanup_preparation(self, directory):
        delay = 0.1
        while True:
            try:
                remove(directory)
                return
            except OSError:
                if self.stopping:
                    raise  # Shutdown makes a final removal attempt when it discards jobs.
                LOG.warning("Could not clean up %s; retrying in %.1fs", directory, delay, exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5)

    async def prepare(self, job_id, job, url, kind, choice, title, item):
        stop = self.stop

        def update(event):
            nonlocal title
            if stop.done():
                return
            if "title" in event:
                title = event["title"]
                if item is not None:
                    item.title = title
            else:
                job.state, job.percent = event["state"], event["percent"]

        operation = None
        try:
            if stop.done():
                return  # Cancelled before this task was scheduled.
            if item is not None:
                job.directory.mkdir(mode=0o700)
            operation = asyncio.create_task(run_worker(url, kind, choice, job.directory, update, root_lock=self.root_lock))
            # A single owner cancels and drains the worker for both stop requests and deadlines.
            done, _ = await asyncio.wait({operation, stop}, return_when=asyncio.FIRST_COMPLETED,
                                         timeout=max(0, job.deadline - self.clock()))
            if stop.done():
                return
            if operation not in done:
                raise Problem("download_failed", "The download exceeded its one-hour deadline.")
            path = operation.result()
            if path.parent != job.directory or not path.is_file() or path.is_symlink():
                raise Problem("download_failed")
            job.filename = path.name
            if self.history is not None:
                path = self.history.record(title, kind, path)
            job.file, job.state, job.percent = path, "ready", 100
            if item is not None:
                self.finish_item(job_id, item, "ready")
        except Problem as exc:
            job.error = exc.error
        except STORAGE_ERRORS:
            LOG.exception("Could not store the prepared download")
            job.error = Problem("download_failed").error
        except Exception:
            job.error = Problem("download_failed").error
        finally:
            if operation is not None and not operation.done():
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
            elif operation is not None and not operation.cancelled():
                operation.exception()  # Retrieve errors if a stop won the race with completion.
            if job.state != "ready":
                # Keep the job and worker slot reserved until partial files are gone.
                await self.cleanup_preparation(job.directory)
                if job.state != "cancelled" and (item is None or not self.stopping):
                    job.state, job.percent = "failed", None
                    job.error = job.error or Problem("download_failed").error
                    if self.history is not None:
                        try:
                            self.history.record(title, kind)
                        except STORAGE_ERRORS:
                            LOG.exception("Could not record the failed download")
                    if item is not None:
                        self.finish_item(job_id, item, "failed", job.error)
                if item is not None:
                    del self.jobs[job_id]
            self.active = None
            self.dispatch()

    def get(self, job_id):
        job = self.jobs.get(job_id)
        if job is None or job.claimed or self.clock() >= job.deadline:
            raise Problem("job_not_found")
        return job

    def discard(self, job_id):
        remove(self.jobs[job_id].directory)
        del self.jobs[job_id]
        self.queue.pop(job_id, None)

    async def shutdown(self):
        self.stopping = True
        if self.worker is not None:
            self.signal_stop()
            await asyncio.gather(self.worker, return_exceptions=True)
        for job_id in list(self.jobs):
            self.discard(job_id)
        self.active = self.worker = self.stop = None
        self.waiting.clear()
        self.queue.clear()


class LocalAttachment(StreamingResponse):
    def __init__(self, source, size, filename, *, timeout=lambda: None, cleanup=lambda: None):
        self.source, self.timeout, self.cleanup = source, timeout, cleanup
        try:
            media_type = {".m4a": "audio/mp4", ".mkv": "video/x-matroska"}.get(Path(filename).suffix)
            media_type = media_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
            encoded = quote(filename, safe="")
            disposition = (f'attachment; filename="{filename}"' if encoded == filename
                           else f"attachment; filename*=UTF-8''{encoded}")

            async def chunks():
                while chunk := source.read(64 * 1024):
                    await asyncio.sleep(0)
                    yield chunk

            super().__init__(chunks(), media_type=media_type, headers={
                **NO_STORE, "Content-Disposition": disposition, "Content-Length": str(size),
            })
        except BaseException:
            source.close()
            raise

    async def __call__(self, scope, receive, send):
        # Watch disconnects even if the current ASGI server doesn't interrupt a blocked send.
        try:
            async with asyncio.timeout(self.timeout()):
                async with anyio.create_task_group() as group:
                    async def watch():
                        await self.listen_for_disconnect(receive)
                        group.cancel_scope.cancel()

                    group.start_soon(watch)
                    try:
                        await self.stream_response(send)
                    except OSError:
                        pass  # A server may report a disconnected client via send().
                    group.cancel_scope.cancel()
        except TimeoutError:
            pass  # The server closes a response that has started but not completed.
        finally:
            self.source.close()
            await self.body_iterator.aclose()
            self.cleanup()


class Attachment(LocalAttachment):
    def __init__(self, jobs, job_id, job):
        source, size = open_media(job.file)
        super().__init__(source, size, job.filename or job.file.name,
                         timeout=lambda: max(0, job.deadline - jobs.clock()),
                         cleanup=lambda: jobs.discard(job_id))


def create_app(root=None, static=None, clock=time.monotonic):
    if root is None:
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        root = data_home / "ytdl-web"
    root = Path(root).absolute()
    static = static if static is not None else HERE / "static"
    history = History(root)
    jobs = Jobs(root, clock, history=history)

    @asynccontextmanager
    async def lifespan(_):
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            details = os.fstat(fd)
            if details.st_uid != os.getuid() or stat.S_IMODE(details.st_mode) != 0o700:
                raise RuntimeError("The download directory must be private and owned by the app user.")
            # After a crash, the previous worker guard still holds this lock until it
            # has stopped the worker. Never sweep a root whose lock we didn't get.
            async with asyncio.timeout(5):
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.05)
            jobs.root_lock = fd
            for directory in root.glob("job-*"):
                if directory.is_dir() and not directory.is_symlink():
                    remove(directory)
            history.initialize()
            jobs.stopping = False
            sweeper = asyncio.create_task(jobs.sweep())
            try:
                yield
            finally:
                sweeper.cancel()
                await jobs.shutdown()
                await asyncio.gather(sweeper, return_exceptions=True)
        finally:
            jobs.root_lock = None
            os.close(fd)

    app = FastAPI(lifespan=lifespan)
    app.state.jobs = jobs

    @app.exception_handler(Problem)
    @app.exception_handler(QueueProblem)
    async def problem_handler(_, exc):
        return JSONResponse({"error": exc.error}, status_code=exc.status, headers=NO_STORE)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_, __):
        return await problem_handler(None, Problem("invalid_request"))

    @app.exception_handler(HTTPException)
    async def http_error(_, exc):
        code = "not_found" if exc.status_code == 404 else "http_error"
        return JSONResponse({"error": {"code": code, "message": str(exc.detail)}},
                            status_code=exc.status_code, headers={**(exc.headers or {}), **NO_STORE})

    @app.exception_handler(Exception)
    async def unexpected_error(_, __):
        return JSONResponse({"error": {"code": "server_error", "message": "The server could not complete the request."}},
                            status_code=500, headers=NO_STORE)

    @app.get("/")
    async def index():
        page = static / "index.html"
        if not page.is_file():
            raise HTTPException(404, "The web page is not installed.")
        return FileResponse(page)

    if static.is_dir():
        app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/api/version")
    async def version(response: Response):
        response.headers.update(NO_STORE)
        return {"version": APP_VERSION}

    @app.post("/api/info")
    def info(link: Link):
        url = canonical_url(link.url)
        try:
            return downloader.metadata(url)
        except Problem:
            raise
        except Exception:
            raise Problem("download_failed") from None

    @app.post("/api/downloads", status_code=202)
    async def create_download(body: Download):
        return {"job_id": jobs.start(canonical_url(body.url), body.kind, body.choice(), label=body.url.strip())}

    @app.post("/api/queue")
    async def add_queue(body: Batch, response: Response):
        response.headers.update(NO_STORE)
        return {"results": jobs.add(body.urls, body.kind, body.choice())}

    @app.get("/api/queue")
    async def list_queue(response: Response):
        response.headers.update(NO_STORE)
        return {"items": jobs.list_queue()}

    @app.post("/api/queue/clear")
    async def clear_queue(response: Response):
        response.headers.update(NO_STORE)
        return {"cleared": jobs.clear_queue()}

    @app.post("/api/queue/{job_id}/cancel", status_code=204)
    async def cancel_queue(job_id: str):
        jobs.cancel(job_id)
        return Response(status_code=204, headers=NO_STORE)

    @app.post("/api/queue/{job_id}/move", status_code=204)
    async def move_queue(job_id: str, body: Move):
        jobs.move(job_id, body.direction)
        return Response(status_code=204, headers=NO_STORE)

    @app.get("/api/downloads/{job_id}")
    async def status(job_id: str, response: Response):
        job = jobs.get(job_id)
        response.headers.update(NO_STORE)
        return {"state": job.state, "percent": job.percent, "error": job.error}

    @app.get("/api/downloads/{job_id}/file")
    async def file(job_id: str):
        job = jobs.get(job_id)
        if job.state != "ready":
            raise Problem("not_ready")
        try:
            response = Attachment(jobs, job_id, job)
        except FileNotFoundError:
            jobs.discard(job_id)
            raise Problem("job_not_found") from None
        job.claimed = True
        jobs.queue.pop(job_id, None)
        return response

    @app.exception_handler(HistoryError)
    async def history_error(_, exc):
        return JSONResponse({"error": exc.code}, status_code=exc.status, headers=NO_STORE)

    @app.get("/api/history")
    async def list_history(response: Response, q: str = "", kind: str | None = None, status: str | None = None):
        if len(q) > 200 or kind not in (None, "video", "audio") or status not in (None, "finished", "failed"):
            raise HistoryError(422, "invalid_query")
        try:
            entries = list(history.entries(q=q, kind=kind, status=status))
        except STORAGE_ERRORS:
            raise HistoryError(500, "history_error") from None
        response.headers.update(NO_STORE)
        return {"entries": entries}

    @app.get("/api/history/summary")
    async def summarize_history(response: Response):
        try:
            summary = history.summary()
        except STORAGE_ERRORS:
            raise HistoryError(500, "history_error") from None
        response.headers.update(NO_STORE)
        return summary

    @app.get("/api/history/{entry_id}/download")
    async def download_history(entry_id: str):
        try:
            return LocalAttachment(*history.download(entry_id))
        except STORAGE_ERRORS:
            raise HistoryError(500, "history_error") from None

    @app.delete("/api/history/{entry_id}", status_code=204)
    async def delete_history(entry_id: str):
        try:
            history.delete(entry_id)
        except STORAGE_ERRORS:
            raise HistoryError(500, "history_error") from None
        return Response(status_code=204, headers=NO_STORE)

    return app


app = create_app()

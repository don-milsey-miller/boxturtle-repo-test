# YouTube Download Web App

Paste a YouTube video link to see its details and available formats, then choose a video quality or an audio format and download the prepared file. Only download videos you have the right to download.

## Install and run

Use Python 3.11 on Linux or macOS. For real downloads, install `ffmpeg`, `ffprobe`, and [Deno](https://deno.com/) 2.3 or later and make sure all three are on `PATH`. The pinned `yt-dlp-ejs` package supplies the JavaScript challenge scripts that yt-dlp runs with Deno.

From the repository root:

```sh
cd ytdl-web
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000 --workers 1 --timeout-graceful-shutdown 5
```

Open <http://127.0.0.1:8000/>. This app has no accounts and is intended for localhost only. Run one server process (no reload or extra workers). There is one preparation slot and space for up to eight jobs; there is no queue. Numbered qualities match the source height exactly. The selected video container determines the file extension.

Downloads are prepared in private temporary job directories. The original download link can be claimed once, and jobs and their original transfers have a one-hour deadline from creation. Temporary job files are cleaned up on failure, expiry, or shutdown. If the server dies abruptly, a watchdog stops the download worker and its subprocesses. A restarted server waits for the watchdog to release the data-directory lock before removing leftover temporary job files. YouTube changes and media availability can affect real downloads.

Finished files and download outcomes are kept across restarts in the app's private data directory: `$XDG_DATA_HOME/ytdl-web` when set, otherwise `~/.local/share/ytdl-web`. History metadata is stored in `history.sqlite3`. Retained files use disk space until deleted; history has no automatic expiry. If a file is removed outside the app, its metadata stays in history and its entry is still deletable.

## History API

These same-origin routes take no body or query parameters. IDs are positive integers. Errors are JSON objects of the form `{"error":"code"}`.

| Request | Success | Other expected responses |
| --- | --- | --- |
| `GET /api/history` | `200` with `{"entries":[...]}` (empty array if there is no history), ordered by `finished_at` descending, then `id` descending | |
| `GET /api/history/{id}/download` | `200` with the retained file as an attachment; does not contact YouTube or add an entry | `404 not_found` (malformed or unknown ID), `409 not_finished` (failed entry), `410 file_missing` (finished file no longer available) |
| `DELETE /api/history/{id}` | `204` with no body; deletes the retained file if present, then removes the history entry | `404 not_found` (malformed or unknown ID) |

Entries contain `id`, `title` (or the submitted URL if no title is known), `format` (`video` or `audio`), `size_bytes` (the file size at completion or `null` for failure), `finished_at` (ISO 8601 UTC ending in `Z`), `status` (`finished` or `failed`), and `file_available` (true only if the finished file is still present). A missing file does not change the recorded size or status. Unexpected storage or I/O errors before streaming return `500 history_error`; if removing the file fails, the entry is kept.

## Test offline

With the virtual environment active in `ytdl-web/`, run:

```sh
python -m pytest
```

The tests use mock yt-dlp results and a local test subprocess. They do not contact YouTube or require FFmpeg or Deno.

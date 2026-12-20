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

Open <http://127.0.0.1:8000/>. This app has no accounts and is intended for localhost only. Run one server process (no reload or extra workers). Numbered qualities match the source height exactly. The selected video container determines the file extension.

The page footer shows the running app version from `GET /api/version`.

The download queue prepares items in order, one at a time. You can cancel a waiting or preparing item and move waiting items up or down. The queue survives a page reload but is cleared on app restart. The single-link download still starts immediately or returns `503 busy`; it cannot bypass waiting items. The eight-job capacity is shared by waiting items, active preparation, unclaimed originals, and original transfers still cleaning up. Legacy failed jobs count until expiry as before. Queued failures and cancellations release capacity after cleanup; the latest eight failed or cancelled queue rows remain visible for at most one hour.

Downloads are prepared in private temporary job directories. The original download link can be claimed once. The one-hour deadline for preparation and the original transfer starts when an item begins preparing, not when it joins the queue. Temporary job files are cleaned up on failure, cancellation, expiry, or shutdown. If the server dies abruptly, a watchdog stops the download worker and its subprocesses. A restarted server waits for the watchdog to release the data-directory lock before removing leftover temporary job files. YouTube changes and media availability can affect real downloads.

Finished files and download outcomes are kept across restarts in the app's private data directory: `$XDG_DATA_HOME/ytdl-web` when set, otherwise `~/.local/share/ytdl-web`. History metadata is stored in `history.sqlite3`. Retained files use disk space until deleted; history has no automatic expiry. If a file is removed outside the app, its metadata stays in history and its entry is still deletable.

Use **Clear finished** to remove ready, failed, and cancelled queue items without deleting retained History files.

In History, search by part of a title (ignoring case) and filter by kind (Video or Audio) and status (Finished or Failed). The filters work together, and the list shows how many downloads match out of the whole history. Use **Clear search and filters** to see all downloads again. The total recorded size in MB and the count of entries with an unknown size always describe the whole history.

## Download queue API

These same-origin routes use `Cache-Control: no-store`. Errors use `{"error":{"code":"…","message":"…"}}`; unexpected request failures return `500 server_error`.

| Request | Success | Other expected responses |
| --- | --- | --- |
| `POST /api/queue` | `200` with `{"results":[...]}`, even if all lines are rejected | `422 invalid_request` for malformed JSON, extra or missing fields, wrong types, a blank batch, or invalid/mixed format choices |
| `GET /api/queue` | `200` with `{"items":[...]}` (empty array if the queue is empty) | |
| `POST /api/queue/clear` (no body) | `200` with `{"cleared": <count>}`; removes `ready`, `failed`, and `cancelled` items, leaving `waiting` and `preparing` items and their positions unchanged | |
| `POST /api/queue/{id}/cancel` (no body) | `204` with no body; cancels a waiting or preparing item | `404 queue_item_not_found` for malformed, unknown or no-longer-listed IDs; `409 invalid_state` for other states |
| `POST /api/queue/{id}/move` with `{"direction":"up"}` or `{"direction":"down"}` | `204` with no body; swaps the item with its waiting neighbor | `422 invalid_request` for an invalid body; `404 queue_item_not_found`; `409 invalid_state` unless waiting; `409 cannot_move` at the corresponding end of the waiting list |

Clearing an empty queue or repeating the call with no newly finished items returns `{"cleared": 0}`. Clearing a `ready` item retires its one-use queue link; its retained file is still available through History.

Submit one string per original line, for example `{"urls":["https://youtu.be/dQw4w9WgXcQ"],"kind":"video","quality":"best"}`. Video qualities are `best`, `1080p`, `720p`, `480p`, and `360p`. For `kind:"audio"`, send `format:"mp3"` or `format:"m4a"` instead of `quality`. Lines are trimmed; blank lines are skipped without renumbering. Results are in input order and contain `line` (1-based), `url` (trimmed), `id` (opaque ID or `null` if rejected), and `error` (`null` on success, otherwise a code/message object). Line errors are `invalid_url`, `duplicate_url` (later occurrence of the same video in the batch), and `queue_full`. Rejected lines do not roll back accepted ones. Video and format availability are checked during preparation, not on submission.

Each item includes `id`, `url`, `title` (or `null` until known), `position`, `state`, `percent`, `error`, and `download_url`. A preparing queue item is listed first, then waiting items in execution order, then terminal items newest first. Only `preparing` and `waiting` items have a 1-based position. Progress is an integer or `null` (indeterminate while preparing); it is `100` when `ready` and `null` for `waiting`, `failed`, and `cancelled`. Only `failed` items have an error object. A `ready` item offers its one-use `GET /api/downloads/{id}/file` path; all other download URLs are `null`. The item disappears when that original file is claimed or expires. Successes and failures appear in History; cancellations do not. Legacy single-link jobs are not listed in the queue.

## History API

These same-origin routes take no body. Only the history list accepts filters as query parameters. IDs are positive integers. Errors are JSON objects of the form `{"error":"code"}`.

| Request | Success | Other expected responses |
| --- | --- | --- |
| `GET /api/history` with optional `q` (title substring), `kind` (`video` or `audio`), and `status` (`finished` or `failed`) | `200` with `{"entries":[...]}` (empty array if nothing matches), ordered by `finished_at` descending, then `id` descending | `422 invalid_query` for `q` longer than 200 characters or an invalid `kind` or `status`; `500 history_error` on storage failure |
| `GET /api/history/summary` | `200` with `{"count": <entries>, "total_bytes": <sum of known sizes>, "unknown": <entries without a recorded size>}` for the whole history | `500 history_error` on storage failure |
| `GET /api/history/{id}/download` | `200` with the retained file as an attachment; does not contact YouTube or add an entry | `404 not_found` (malformed or unknown ID), `409 not_finished` (failed entry), `410 file_missing` (finished file no longer available) |
| `DELETE /api/history/{id}` | `204` with no body; deletes the retained file if present, then removes the history entry | `404 not_found` (malformed or unknown ID) |

`q` matches a literal title substring case-insensitively. Omit it or leave it empty for no title filter. Omit `kind` or `status` to include all values for that filter. An entry must match every supplied filter; with none, the list returns the whole history.

Entries contain `id`, `title` (or the submitted URL if no title is known), `format` (`video` or `audio`), `size_bytes` (integer bytes at download completion, or `null` for entries recorded without a file and legacy entries whose size was not captured), `finished_at` (ISO 8601 UTC ending in `Z`), `status` (`finished` or `failed`), and `file_available` (true only if the finished file is still present). A missing file does not change the recorded size or status. Unexpected storage or I/O errors before streaming return `500 history_error`; if removing the file fails, the entry is kept.

The summary uses recorded `size_bytes`, not current disk usage: a recorded zero is known, and a recorded size still contributes if the file is missing. Entries with `null` sizes count toward `unknown` but not `total_bytes`. An empty history returns `{"count":0,"total_bytes":0,"unknown":0}`. Summary responses include `Cache-Control: no-store`.

## Test offline

With the virtual environment active in `ytdl-web/`, run:

```sh
python -m pytest
```

The tests use mock yt-dlp results and a local test subprocess. They do not contact YouTube or require FFmpeg or Deno.

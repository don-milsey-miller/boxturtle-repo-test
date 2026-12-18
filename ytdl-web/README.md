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

Downloads use private temporary directories. A file can be claimed once; its directory is removed when the transfer finishes or the browser disconnects. Failures are cleaned up too, and jobs and transfers have a one-hour deadline from creation. Shutdown cleans up remaining files. If the server dies abruptly, a watchdog stops the download worker and its subprocesses. A restarted server waits for the watchdog to release the temp-directory lock before removing leftovers. To enforce deletion while the app is down, configure host-side temporary-file housekeeping. YouTube changes and media availability can affect real downloads.

## Test offline

With the virtual environment active in `ytdl-web/`, run:

```sh
python -m pytest
```

The tests use mock yt-dlp results and a local test subprocess. They do not contact YouTube or require FFmpeg or Deno.

"""Validate YouTube links and adapt yt-dlp to the app's metadata and job events."""

import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yt_dlp
from yt_dlp.utils import DownloadError, determine_protocol, get_compatible_ext


VIDEO_QUALITIES = ("best", "1080p", "720p", "480p", "360p")
AUDIO_FORMATS = ("mp3", "m4a")
ID = r"[A-Za-z0-9_-]{11}"
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
ERRORS = {
    "invalid_url": (422, "Enter a YouTube link to a single video."),
    "invalid_request": (422, "Provide a URL and, for downloads, one valid video quality or audio format."),
    "video_unavailable": (404, "This video is private, unavailable, or not yet available as a recording."),
    "format_unavailable": (422, "That format isn't available for this video. Check the available choices and try again."),
    "download_failed": (502, "YouTube extraction or file preparation failed. Try again and check that FFmpeg and the JavaScript runtime are installed."),
    "job_not_found": (404, "This download doesn't exist, has expired, or has already been claimed."),
    "not_ready": (409, "The file isn't ready. Check the download status for details."),
    "busy": (503, "The downloader is busy. Wait for an active download or collect a prepared file and try again."),
}


class Problem(Exception):
    def __init__(self, code, message=None):
        self.status, default = ERRORS[code]
        self.error = {"code": code, "message": message or default}
        super().__init__(self.error["message"])


def canonical_url(raw):
    raw = raw.strip()
    if re.search(r"[\x00-\x20\x7f]", raw):
        raise Problem("invalid_url")
    try:
        link = urlsplit(raw)
        ids = parse_qs(link.query, keep_blank_values=True).get("v", [])
    except ValueError:
        raise Problem("invalid_url") from None
    host = link.netloc.lower()  # Exact netloc also rejects credentials and ports.
    if link.scheme not in ("http", "https"):
        raise Problem("invalid_url")
    if host in HOSTS and link.path == "/watch" and len(ids) == 1:
        video_id = ids[0] if re.fullmatch(ID, ids[0]) else None
    elif not ids:
        pattern = r"/" if host == "youtu.be" else r"/(?:shorts|live)/" if host in HOSTS else None
        match = re.fullmatch(pattern + f"({ID})/?", link.path) if pattern else None
        video_id = match[1] if match else None
    else:
        video_id = None
    if not video_id:
        raise Problem("invalid_url")
    return f"https://www.youtube.com/watch?v={video_id}"


def has_stream(fmt, codec):
    return bool(fmt.get(codec)) and fmt[codec] != "none"


def streams(formats):
    eligible = [f for f in formats if f.get("format_id") and not f.get("has_drm")]
    return ([f for f in eligible if has_stream(f, "vcodec")],
            [f for f in eligible if has_stream(f, "acodec")])


def video_matches(video, quality):
    return quality == "best" or video.get("height") == int(quality[:-1])


def select_format(formats, kind, choice):
    videos, audio = streams(formats)  # yt-dlp supplies formats sorted from worst to best.
    if kind == "audio":
        if not audio:
            raise Problem("format_unavailable")
        return next((f for f in reversed(audio) if not has_stream(f, "vcodec")), audio[-1])
    video = next((f for f in reversed(videos) if video_matches(f, choice)), None)
    if video is None:
        raise Problem("format_unavailable")
    if has_stream(video, "acodec") or not audio:
        return video
    audio_only = next((f for f in reversed(audio) if not has_stream(f, "vcodec")), None)
    if audio_only is None:
        # Tell the merger to map only the audio track of this combined stream.
        audio_only = {**audio[-1], "vcodec": "none"}
    return {
        "format_id": f'{video["format_id"]}+{audio_only["format_id"]}',
        "ext": get_compatible_ext(vcodecs=[video["vcodec"]], acodecs=[audio_only["acodec"]],
                                  vexts=[video["ext"]], aexts=[audio_only["ext"]]),
        "requested_formats": [video, audio_only],
        "protocol": "+".join(determine_protocol(f) for f in (video, audio_only)),
    }


class QuietLogger:
    def debug(self, message):
        pass

    warning = error = debug


def check_video(info, *, incomplete=False):
    if (info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}
            or info.get("availability") in {"private", "needs_auth", "premium_only", "subscriber_only"}
            or info.get("_type") in {"playlist", "multi_video"}):
        raise Problem("video_unavailable")
    return None


def extract(url, download=False, *, on_title=None, **options):
    last_title = None

    def inspect(info, *, incomplete=False):
        nonlocal last_title
        title = info.get("title")
        if on_title is not None and isinstance(title, str) and title and title != last_title:
            on_title(title)
            last_title = title
        return check_video(info, incomplete=incomplete)

    try:
        with yt_dlp.YoutubeDL({"logger": QuietLogger(), "noplaylist": True, "socket_timeout": 15,
                               "match_filter": inspect, "noprogress": True, **options}) as ydl:
            info = ydl.extract_info(url, download=download, ie_key="Youtube")
            if not info:
                raise Problem("download_failed")
            inspect(info)
            return info
    except DownloadError as exc:
        detail = str(exc).lower()
        if any(marker in detail for marker in (
            "private video", "this video is private", "video unavailable", "video is unavailable",
            "video has been removed", "video has been deleted", "is not available in your country",
            "this video is not available", "this video is no longer available",
            "members-only", "upcoming live", "live event will begin",
        )):
            raise Problem("video_unavailable") from None
        raise Problem("download_failed") from None


def metadata(url):
    info = extract(url)
    videos, audio = streams(info.get("formats") or [])
    thumbnail = info.get("thumbnail")
    return {
        "title": info.get("title") or "YouTube video",
        "duration_seconds": info.get("duration"),
        "thumbnail_url": thumbnail if thumbnail and thumbnail.startswith(("https://", "http://")) else None,
        "video_qualities": [q for q in VIDEO_QUALITIES if any(video_matches(v, q) for v in videos)],
        "audio_formats": list(AUDIO_FORMATS) if audio else [],
    }


def download(url, kind, choice, directory, emit, *, on_title=None):
    video_id = url.rsplit("=", 1)[1]

    def progress(event):
        if event["status"] == "downloading":
            total = event.get("total_bytes") or event.get("total_bytes_estimate")
            percent = min(99, 100 * event.get("downloaded_bytes", 0) // total) if total else None
            emit(state="downloading", percent=percent)
        elif event["status"] == "finished":
            emit(state="processing", percent=None)

    def selector(context):
        yield select_format(context["formats"], kind, choice)

    postprocessors = ([{"key": "FFmpegExtractAudio", "preferredcodec": choice}]
                      if kind == "audio" else [])
    info = extract(url, download=True, on_title=on_title, format=selector, postprocessors=postprocessors,
                   outtmpl=str(directory / f"youtube-{video_id}.%(ext)s"),
                   progress_hooks=[progress],
                   postprocessor_hooks=[lambda _: emit(state="processing", percent=None)])
    results = info.get("requested_downloads") or []
    path = Path(results[0].get("filepath") or "") if results else Path()
    if (path.parent != directory or not re.fullmatch(rf"youtube-{ID}\.[a-zA-Z0-9]{{1,10}}", path.name)
            or (kind == "audio" and path.suffix != f".{choice}")
            or not path.is_file() or path.is_symlink()):
        raise Problem("download_failed")
    return path.name


def worker(url, kind, choice, directory):
    def emit(**event):
        print(json.dumps(event), flush=True)

    try:
        emit(file=download(url, kind, choice, Path(directory), emit, on_title=lambda title: emit(title=title)))
    except Problem as exc:
        emit(error=exc.error)
    except Exception:
        emit(error=Problem("download_failed").error)


if __name__ == "__main__":
    worker(*sys.argv[1:])

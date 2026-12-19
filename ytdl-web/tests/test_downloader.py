import json
from pathlib import Path

import pytest
from yt_dlp.utils import DownloadError

import downloader as d


ID = "dQw4w9WgXcQ"
URL = f"https://www.youtube.com/watch?v={ID}"
AUDIO = dict(format_id="audio", acodec="mp4a.40.2", vcodec="none", ext="m4a", protocol="https")
LOW = dict(format_id="low", height=360, acodec="mp4a.40.2", vcodec="avc1", ext="mp4", protocol="https")
HIGH = dict(format_id="high", height=720, acodec="none", vcodec="vp9", ext="webm", protocol="https")
FORMATS = [AUDIO, LOW, HIGH, {**HIGH, "height": 1080, "has_drm": True}]
INFO = {"title": "Example", "duration": 12, "thumbnail": "https://example.com/image", "formats": FORMATS}


@pytest.mark.parametrize("url", [URL, f"http://youtube.com/watch?si=abc&v={ID}&list=playlist",
                                  f" https://m.youtube.com/shorts/{ID} ", f"https://youtube.com/live/{ID}",
                                  f"https://YOUTU.BE/{ID}?si=shared&t=23"])
def test_canonical_url(url):
    assert d.canonical_url(url) == URL


@pytest.mark.parametrize("url", [f"https://www.youtube.com.evil/watch?v={ID}",
                                  f"https://evil@www.youtube.com/watch?v={ID}",
                                  f"https://www.youtube.com:443/watch?v={ID}",
                                  f"https://www.youtube.com/watch?v={ID}&v={ID}",
                                  f"https://youtu.be/{ID}?v=", f"https://youtu.be/{ID}/extra",
                                  "https://youtube.com/playlist?list=abc", "https://youtube.com/watch",
                                  "https://youtu.be/invalid", f"https://youtube.com/watch?v={ID[:4]}\t{ID[4:]}",
                                  f"file://youtube.com/watch?v={ID}", "https://[bad"])
def test_invalid_url(url):
    with pytest.raises(d.Problem) as failure:
        d.canonical_url(url)
    assert failure.value.error["code"] == "invalid_url"


@pytest.fixture
def mock_yt(monkeypatch):
    class YDL:
        result = INFO
        callback = None

        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, *, download, ie_key):
            assert (url, ie_key, self.options["noplaylist"]) == (URL, "Youtube", True)
            if isinstance(self.result, Exception):
                raise self.result
            self.options["match_filter"](self.result)
            return self.callback(self.options, download) if self.callback else self.result

    monkeypatch.setattr(d.yt_dlp, "YoutubeDL", YDL)
    return YDL


def test_metadata(mock_yt):
    assert d.metadata(URL) == {
        "title": "Example", "duration_seconds": 12, "thumbnail_url": "https://example.com/image",
        "video_qualities": ["best", "720p", "360p"], "audio_formats": ["mp3", "m4a"],
    }
    mock_yt.result = {"title": "No streams"}
    assert d.metadata(URL) == {"title": "No streams", "duration_seconds": None, "thumbnail_url": None,
                               "video_qualities": [], "audio_formats": []}


def test_video_choice():
    assert d.select_format(FORMATS, "video", "360p") == LOW
    best = d.select_format(FORMATS, "video", "best")
    assert best["requested_formats"] == [HIGH, AUDIO]
    assert best == d.select_format(FORMATS, "video", "720p")
    assert d.select_format([HIGH], "video", "best") == HIGH
    assert d.select_format([LOW, HIGH], "video", "best")["requested_formats"] == [HIGH, {**LOW, "vcodec": "none"}]
    with pytest.raises(d.Problem) as failure:
        d.select_format(FORMATS, "video", "1080p")
    assert failure.value.error["code"] == "format_unavailable"


@pytest.mark.parametrize("kind, choice, selected, ext", [
    ("video", "720p", "high+audio", "mkv"), ("audio", "mp3", "audio", "mp3"),
    ("audio", "m4a", "audio", "m4a"),
])
def test_worker_adapts_formats_and_progress(mock_yt, tmp_path, kind, choice, selected, ext):
    def simulate(_, options, download):
        assert download
        fmt, = options["format"]({"formats": FORMATS})
        assert fmt["format_id"] == selected
        expected_pps = [{"key": "FFmpegExtractAudio", "preferredcodec": choice}] if kind == "audio" else []
        assert options["postprocessors"] == expected_pps
        hook, = options["progress_hooks"]
        hook({"status": "downloading", "downloaded_bytes": 42, "total_bytes": 100})
        hook({"status": "finished"})
        path = Path(options["outtmpl"].replace("%(ext)s", ext))
        path.write_bytes(b"test media")
        return {"requested_downloads": [{"filepath": str(path)}]}

    mock_yt.callback = simulate
    events = []
    assert d.download(URL, kind, choice, tmp_path, lambda **event: events.append(event)) == f"youtube-{ID}.{ext}"
    assert events == [{"state": "downloading", "percent": 42}, {"state": "processing", "percent": None}]


@pytest.mark.parametrize("result, code", [
    (DownloadError("Private video; raw detail"), "video_unavailable"),
    (DownloadError("Video unavailable; raw detail"), "video_unavailable"),
    ({"is_live": True}, "video_unavailable"),
    ({"live_status": "is_upcoming"}, "video_unavailable"),
    (DownloadError("Unrecognized failure; raw detail"), "download_failed"),
])
def test_safe_upstream_errors(mock_yt, result, code):
    mock_yt.result = result
    with pytest.raises(d.Problem) as failure:
        d.metadata(URL)
    assert failure.value.error["code"] == code
    assert "raw detail" not in str(failure.value)


def test_worker_reports_title_before_format_failure(mock_yt, tmp_path, capsys):
    def simulate(_, options, download):
        list(options["format"]({"formats": FORMATS}))

    mock_yt.callback = simulate
    d.worker(URL, "video", "1080p", tmp_path)
    title, failure = map(json.loads, capsys.readouterr().out.splitlines())
    assert title == {"title": INFO["title"]}
    assert failure["error"]["code"] == "format_unavailable"


def test_download_rechecks_choice_and_needs_final_file(mock_yt, tmp_path):
    def simulate(_, options, download):
        list(options["format"]({"formats": FORMATS}))
        return {"requested_downloads": [{"filepath": str(tmp_path / f"youtube-{ID}.mp4")}]}

    mock_yt.callback = simulate
    for quality, code in [("1080p", "format_unavailable"), ("360p", "download_failed")]:
        with pytest.raises(d.Problem) as failure:
            d.download(URL, "video", quality, tmp_path, lambda **_: None)
        assert failure.value.error["code"] == code

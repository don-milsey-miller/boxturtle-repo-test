import re

from fastapi.testclient import TestClient

from app import create_app


def test_index_serves_history_summary_and_clear_button(tmp_path):
    with TestClient(create_app(root=tmp_path)) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert re.search(r'''<\w+\b[^>]*\sid=["']history-summary["']''', response.text)
    assert re.search(r'''<button\b[^>]*\sid=["']queue-clear["']''', response.text)


def test_index_serves_labelled_history_filters(tmp_path):
    with TestClient(create_app(root=tmp_path)) as client:
        response = client.get("/")

    assert response.status_code == 200
    history = re.search(r'<details id="history">(.*?)</details>', response.text, re.S)
    assert history
    controls, separator, _ = history[1].partition('<ul id="history-list">')
    assert separator, "History filters must appear before the list"
    for control, label in (
        ("history-search", "Search by title"), ("history-kind", "Kind"), ("history-outcome", "Status")
    ):
        assert re.search(rf'<label for="{control}">\s*{label}\s*</label>', controls)
    assert re.search(r'<input id="history-search" type="search">', controls)
    for control, options in (
        ("history-kind", [("", "All"), ("video", "Video"), ("audio", "Audio")]),
        ("history-outcome", [("", "All"), ("finished", "Finished"), ("failed", "Failed")]),
    ):
        select = re.search(rf'<select id="{control}">(.*?)</select>', controls, re.S)
        assert select
        assert re.findall(r'<option value="([^"]*)">\s*([^<]+)</option>', select[1]) == options
    assert re.search(r'<button id="history-clear" type="button">\s*Clear search and filters\s*</button>', controls)


def test_app_script_calls_history_summary_and_queue_clear(tmp_path):
    with TestClient(create_app(root=tmp_path)) as client:
        response = client.get("/static/app.js")

    assert response.status_code == 200
    script = response.text
    assert re.search(
        r'''\bapi\(\s*["']/api/history/summary["']\s*,'''
        r'''\s*signal\s*,\s*undefined\s*,\s*["']GET["']\s*\)''',
        script,
    ), "app.js should GET the history summary"
    assert re.search(
        r'''\bapi\(\s*["']/api/queue/clear["']\s*,'''
        r'''\s*undefined\s*,\s*undefined\s*,\s*["']POST["']\s*\)''',
        script,
    ), "app.js should POST to clear the finished queue items"


def test_page_includes_version_footer_and_requests_version(tmp_path):
    with TestClient(create_app(root=tmp_path)) as client:
        page = client.get("/")
        script = client.get("/static/app.js")

    assert page.status_code == 200
    assert re.search(r'''<footer\b[^>]*\sid=["']app-version["'][^>]*\shidden\b''', page.text)
    assert script.status_code == 200
    assert re.search(r'''\bapi\(\s*["']/api/version["']\s*\)''', script.text), (
        "app.js should GET the app version using the API helper's default method"
    )

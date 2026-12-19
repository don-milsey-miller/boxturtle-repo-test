import re

from fastapi.testclient import TestClient

from app import create_app


def test_index_serves_history_summary_and_clear_button(tmp_path):
    with TestClient(create_app(root=tmp_path)) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert re.search(r'''<\w+\b[^>]*\sid=["']history-summary["']''', response.text)
    assert re.search(r'''<button\b[^>]*\sid=["']queue-clear["']''', response.text)


def test_app_script_calls_history_summary_and_queue_clear(tmp_path):
    with TestClient(create_app(root=tmp_path)) as client:
        response = client.get("/static/app.js")

    assert response.status_code == 200
    script = response.text
    history_fetch = re.search(r'''\bfetch\(\s*["']/api/history/summary["']\s*,\s*\{([^}]*)\}''', script)
    assert history_fetch, "app.js should fetch the history summary"
    method = re.search(r'''\bmethod\s*:\s*["']([^"']+)["']''', history_fetch[1])
    assert method is None or method[1] == "GET"
    assert re.search(
        r'''\bapi\(\s*["']/api/queue/clear["']\s*,'''
        r'''\s*undefined\s*,\s*undefined\s*,\s*["']POST["']\s*\)''',
        script,
    ), "app.js should POST to clear the finished queue items"

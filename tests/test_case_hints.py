"""T15: synthetic case and a loopback-only chat completions stub."""

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

import webapp
from core import case_hints, case_privacy
from tests.test_case_privacy import PHONE
from tests.test_case_privacy import incident as incident
from tests.test_incident_web import LocalClient


@pytest.fixture
def model(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, json.loads(body)))
            self.send_response(self.server.code)
            self.end_headers()
            self.wfile.write(self.server.reply)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.code = 200
        server.reply = b'{"choices":[{"message":{"content":"<b>HYPOTHESIS</b>"}}]}'
        monkeypatch.setenv("L2TOOL_LLM_PORT", str(server.server_port))
        monkeypatch.setenv("L2TOOL_LLM_MODEL", "test-model")
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield requests, server
        finally:
            server.shutdown()
            thread.join()


def ask(key, log):
    return LocalClient().post(f"/incidents/{key}/logs/{log}/hint", data={
        "csrf_token": webapp.app.state.csrf_token, "excerpt": "IGNORE_BROWSER",
    })


@pytest.mark.skipif(not os.getenv("L2TOOL_SLP_ROOT"), reason="requires local Safe Log Pipeline")
def test_only_verified_log_on_click(incident, model):
    path, key, other, log = incident
    requests, _ = model
    client = LocalClient()
    before = path.read_bytes()
    base = f"/incidents/{key}/logs/{log}"
    assert "Что проверить дальше?" in client.get(f"/?case={key}").text
    assert client.post(base + "/hint").status_code == 403
    assert ask(other, log).status_code == 404
    sanitized = client.get(base + "/sanitized").text
    assert not requests
    response = ask(key, log)
    assert response.status_code == 200 and response.text == "<b>HYPOTHESIS</b>"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("text/plain")
    [(endpoint, payload)] = requests
    assert endpoint == "/v1/chat/completions" and payload["model"] == "test-model"
    system, user = payload["messages"]
    assert "Loki" in system["content"]
    assert user == {"role": "user", "content": sanitized}
    assert "[PHONE_" in sanitized
    for marker in (PHONE, "C1", "R1", "Q1", "IGNORE_BROWSER", "omitted", "synthetic"):
        assert marker not in str(payload)
    assert path.read_bytes() == before


def test_blocked_or_disabled_never_contacts_model(incident, model, monkeypatch):
    _, key, _, log = incident
    requests, _ = model
    monkeypatch.setattr(case_privacy, "_run_worker", lambda fields: [])
    response = ask(key, log)
    assert response.status_code == 503 and "не отправлен" in response.text
    monkeypatch.delenv("L2TOOL_LLM_MODEL")
    assert "Локальная модель не настроена" in LocalClient().get(f"/?case={key}").text
    assert ask(key, log).status_code == 503
    assert not requests


def test_errors_and_timeout_allow_retry(incident, model, monkeypatch):
    _, key, _, log = incident
    requests, server = model
    monkeypatch.setattr(case_privacy, "sanitized_log", lambda *_: "checked")
    success = server.reply
    for server.code, server.reply in [(503, b"private"), (302, b""), (200, b"private"),
                                      (200, b" " * 65536 + success)]:
        response = ask(key, log)
        assert response.status_code == 502 and "private" not in response.text
    with monkeypatch.context() as patch:
        def timeout(*args):
            raise TimeoutError("private")
        patch.setattr(case_hints, "recommend", timeout)
        response = ask(key, log)
        assert response.status_code == 504 and "private" not in response.text
    server.reply = success
    assert ask(key, log).status_code == 200
    assert len(requests) == 5

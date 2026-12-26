"""Case-scoped RTP availability and verified full-history export."""

import json
import os
import sqlite3

import pytest

import webapp
from core import case_call_history, case_rtp, incident_store
from tests.test_case_calls_stage03 import CONTEXT, save
from tests.test_incident_web import LocalClient

DEMO = (
    "08.09.2026 12:45:09-12:45:13 (0:00:04)\n"
    "79991000004 → 79991234567 Цифровой звонок\n\n"
    "08.09.2026 12:46:41-12:48:23 (0:01:42)\n"
    "79991000004 → 79991234567 Интернет-звонки: VoLTE\n\n"
    "08.09.2026 12:48:41-12:50:23 (0:01:42)\n"
    "79991000004 → 79991234567\n\n"
    "08.09.2026 12:50:41-12:52:23 (0:01:42)\n"
    "79991000004 → 0900 ← 79991234567 (занято) Цифровой звонок\n"
)


@pytest.fixture
def case(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    key = save(path, CONTEXT)
    other = save(path, CONTEXT, request_id="other")
    ctx = case_call_history.context(incident_store.details(path, key)["runs"])
    assert case_call_history.add(path, key, DEMO, ctx)
    item = case_call_history.list_imports(path, key, ctx)[0]["id"]
    return path, key, other, item


def _url(key, item, index=0, suffix=""):
    return f"/incidents/call-history/{item}/calls/{index}{suffix}?inc={key}"


def _form(raw="{}"):
    return {"csrf_token": webapp.app.state.csrf_token, "rtp_json": raw}


def test_rtp_gate_fail_closed(case, monkeypatch):
    path, key, other, item = case
    monkeypatch.delenv("L2TOOL_RTP_ROOT", raising=False)
    client = LocalClient()
    assert [case_call_history.rtp_eligible(case_call_history.read_call(path, key, item, i))
            for i in range(4)] == [True, False, False, False]
    for index in (1, 2, 3):
        get = client.get(_url(key, item, index))
        assert get.status_code == 200 and 'name="rtp_json"' not in get.text
        assert client.post(_url(key, item, index, "/rtp"), data=_form()).status_code == 403
    assert client.post(_url(other, item, suffix="/rtp"), data=_form()).status_code == 404
    assert client.get(_url(other, item)).status_code == 404
    assert client.post(_url(key, item, 22, "/rtp"), data=_form()).status_code == 404
    url = _url(key, item, suffix="/rtp")
    assert client.post(url, data={**_form(), "csrf_token": "fixture"}).status_code == 403
    assert client.post(url, data=_form("a" * (case_rtp.MAX_INPUT + 1))).status_code == 413
    assert client.post(url, data=_form()).status_code == 503
    with sqlite3.connect(path) as conn:
        parsed, = conn.execute("SELECT parsed FROM case_call_imports").fetchone()
        calls = json.loads(parsed)
        del calls[0]["legs"]
        conn.execute("UPDATE case_call_imports SET parsed=?", (json.dumps(calls),))
    assert client.post(url, data=_form()).status_code == 403


@pytest.mark.skipif(not os.getenv("L2TOOL_RTP_ROOT"), reason="requires local RTP analyzer")
def test_rtp_report_is_bound_to_call_and_expires_export_revision(case):
    path, key, _, item = case
    client = LocalClient()
    export_url = f"/incidents/{key}/export"
    preview = client.get(export_url) if os.getenv("L2TOOL_SLP_ROOT") else None
    get = client.get(_url(key, item))
    assert get.status_code == 200 and 'name="rtp_json"' in get.text
    url = _url(key, item, suffix="/rtp")
    assert client.post(url, data=_form("[]")).status_code == 400
    marker = "SYNTHETIC_RTP_PRIVATE_INPUT"
    raw = json.dumps({
        "tags": {marker: {"medias": [{"codec": marker, "streams": [{
            "flags": ["RTP"], "SSRC": 37,
            "endpoint": {"address": "192.0.2.7", "port": 5000}, "stats": {"packets": 1},
        }]}]}},
    })
    response = client.post(url, data=_form(raw))
    assert response.status_code == 303
    restored = client.get(response.headers["location"])
    assert restored.status_code == 200
    assert "UNKNOWN" in restored.text and "PARTIAL" in restored.text
    assert marker not in restored.text and "192.0.2.7" not in restored.text
    assert "RTP CALL ANALYSIS" not in client.get(_url(key, item, 1)).text
    with sqlite3.connect(path) as conn:
        report, = conn.execute("SELECT report FROM case_rtp_reports").fetchone()
        assert marker not in report and "192.0.2.7" not in report
    with pytest.raises(ValueError, match="RTP"):
        case_call_history.remove(path, key, item)
    if preview is None:
        return
    assert preview.status_code == 200
    prior = preview.json()["revision"]
    assert client.get(f"{export_url}?revision={prior}").status_code == 409
    export = client.get(export_url)
    assert export.status_code == 200 and export.headers["x-l2tool-privacy"] == "verified"
    data = export.json()
    assert "## RTP" in data["text"] and "импорт 1, звонок 1" in data["text"]
    assert "UNKNOWN" in data["text"] and marker not in data["text"]
    for fmt in ("md", "txt"):
        saved = client.get(f"{export_url}?revision={data['revision']}&format={fmt}")
        assert saved.content == data["text"].encode()


def test_rtp_changes_are_revalidated_before_saving(case, monkeypatch):
    path, key, _, item = case

    def change_call(_):
        with sqlite3.connect(path) as conn:
            parsed, = conn.execute("SELECT parsed FROM case_call_imports").fetchone()
            calls = json.loads(parsed)
            calls[0]["call_type"] = None
            conn.execute("UPDATE case_call_imports SET parsed=?", (json.dumps(calls),))
        return "RTP report"

    monkeypatch.setattr(case_rtp, "analyze", change_call)
    response = LocalClient().post(_url(key, item, suffix="/rtp"), data=_form())
    assert response.status_code == 409
    assert not case_rtp.read_report(path, key, item, 0)

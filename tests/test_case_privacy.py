"""T08: synthetic incident data only."""

import csv
import os
import subprocess

import pytest

import webapp
from core import case_call_history, case_logs, case_materials, case_privacy, incident_store
from tests.test_case_calls_stage03 import CONTEXT, DEMO, save
from tests.test_incident_web import LocalClient

PHONE = CONTEXT["msisdn"]
BODY = '{"callId":"C1","recordId":"R1","phone":"' + PHONE + '"}'


@pytest.fixture
def incident(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.db"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    key = save(path, {**CONTEXT, "nested": [{"description": f"C1 {PHONE}"}],
                      "links": ["https://example.invalid/omitted"]})
    other = save(path, {"title": "different"}, "other")
    ctx = case_call_history.context(incident_store.details(path, key)["runs"])
    assert case_call_history.add(path, key, DEMO, ctx)
    check = case_materials.add_check(path, key, {
        "source": "synthetic", "note": f"check C1 {PHONE}", "status": "found",
    })
    legacy = case_materials.add_material(
        path, key, check, caption="previous", excerpt=f"C1 R1 Q1 {PHONE}",
    )
    case_logs.add(path, key, {"source": "source", "note": f"log C1 {PHONE}"}, [
        case_logs.from_upload("omitted.json", BODY.encode()),
        case_logs.from_upload("omitted.csv", b"recordId,requestId\nR1,Q1"),
    ])
    return path, key, other, legacy


def url(key, log):
    return f"/incidents/{key}/logs/{log}/sanitized"


def test_scope_and_snapshot(incident, monkeypatch):
    path, key, other, legacy = incident

    def verify(fields):
        joined = "\n".join(fields)
        for marker in ("previous", "synthetic", "check C1", "log C1", "description",
                       "79991000004", "source", BODY, "requestId"):
            assert marker in joined
        assert "omitted" not in joined and "different" not in joined
        return [f"checked-{pos}" for pos in range(len(fields))]

    monkeypatch.setattr(case_privacy, "_verify", verify)
    original = path.read_bytes()
    client = LocalClient()
    result = client.get(url(key, legacy))
    assert result.status_code == 200 and result.text.startswith("checked-")
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["x-l2tool-privacy"] == "verified"
    assert result.headers["content-type"].startswith("text/plain")
    assert client.get(url(other, legacy)).status_code == 404
    assert path.read_bytes() == original


@pytest.mark.skipif(not os.getenv("L2TOOL_SLP_ROOT"), reason="requires local Safe Log Pipeline")
def test_real_pipeline_t08(incident):
    path, key, other, legacy = incident
    client = LocalClient()
    ids = {log["filename"]: log["id"] for log in case_logs.workspace(path, key)["logs"]}
    first = client.get(url(key, ids["omitted.json"]))
    second = client.get(url(key, ids["omitted.csv"]))
    note = client.get(url(key, legacy))
    assert first.status_code == second.status_code == note.status_code == 200
    for marker in ("C1", "R1", "Q1", PHONE, "omitted", "mapping", "description"):
        assert marker not in first.text + second.text + note.text
    for category in ("CALL_ID", "RECORD_ID", "PHONE"):
        assert f"[{category}_1]" in note.text
    assert "[RECORD_ID_1]" in first.text and "[RECORD_ID_1]" in second.text
    request_alias = second.json()[0]["requestId"]
    assert request_alias.startswith("[REQUEST_ID_") and request_alias in note.text
    with incident_store._connect(path) as conn:
        verified = case_privacy._verify([text for _, text in case_privacy._fields(conn, key)])
    assert any('"description": "[CALL_ID_1] [PHONE_1]"' in value for value in verified)
    assert "check [CALL_ID_1] [PHONE_1]" in verified
    assert "log [CALL_ID_1] [PHONE_1]" in verified
    separate = case_materials.add_material(path, other, None, excerpt=f"C1 {PHONE}")
    assert client.get(url(other, separate)).text == "C1 [PHONE_1]"


@pytest.mark.parametrize("failure", ["missing", "timeout", "wrong", "stale", "oversize"])
def test_fail_closed(incident, monkeypatch, tmp_path, failure):
    path, key, _, legacy = incident
    monkeypatch.delenv("L2TOOL_SLP_ROOT", raising=False)
    if failure != "missing":
        (tmp_path / "src").mkdir()
        (tmp_path / "src/leak_scanner.py").touch()
        monkeypatch.setenv("L2TOOL_SLP_ROOT", str(tmp_path))
    if failure == "oversize":
        monkeypatch.setattr(case_privacy, "_MAX_BYTES", 1)

    def simulate(command, *, input, **options):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 30, output=BODY.encode())
        if failure == "stale":
            case_materials.add_material(path, key, None, excerpt="changed")
        stdout = b"[]" if failure == "wrong" else input
        return subprocess.CompletedProcess(command, 0, stdout)

    monkeypatch.setattr(subprocess, "run", simulate)
    result = LocalClient().get(url(key, legacy))
    assert result.status_code == 503
    assert result.text == "Проверка не пройдена."
    assert result.headers["cache-control"] == "no-store"
    assert "x-l2tool-privacy" not in result.headers


@pytest.mark.parametrize("kind", ["text", "log"])
@pytest.mark.parametrize("sep", [",", ";", "\t"])
def test_text_tables_keep_column_context(kind, sep):
    text = f'"password"{sep}username\r\nsyntheticMarker{sep}sample'
    assert case_privacy._body(text, kind) == (
        '[{"password":"syntheticMarker","username":"sample"}]'
    )


@pytest.mark.parametrize("bad", [
    "token,number\nsyntheticMarker",
    "INFO header\npassword,username\nsyntheticMarker,test",
    'token,"number\nsyntheticMarker,test',
])
def test_mixed_or_malformed_tables_block(bad):
    with pytest.raises((ValueError, csv.Error)):
        case_privacy._body(bad, "text")


@pytest.mark.skipif(not os.getenv("L2TOOL_SLP_ROOT"), reason="requires local Safe Log Pipeline")
def test_pasted_credentials_and_legacy_tables(incident):
    path, key, _, _ = incident
    case_logs.add(path, key, {"source": "demo"}, [
        case_logs.from_paste("password,username\nsyntheticMarker,test"),
    ])
    pasted = case_logs.workspace(path, key)["logs"][0]["id"]
    legacy = case_materials.add_material(
        path, key, None, excerpt="token,number\nsyntheticOther,42",
    )
    for log in (pasted, legacy):
        response = LocalClient().get(url(key, log))
        assert response.status_code == 200
        assert "[REDACTED]" in response.text and "synthetic" not in response.text


@pytest.mark.skipif(not os.getenv("L2TOOL_SLP_ROOT"), reason="requires local Safe Log Pipeline")
@pytest.mark.parametrize("key", ["phone_number", "phoneNumber"])
def test_named_phone_protected_through_all_case_outputs(incident, key):
    path, case, _, _ = incident
    number = "2025550147"
    case_logs.add(path, case, {"source": "synthetic", "note": f"same {number}"}, [
        case_logs.from_upload("synthetic.csv", f"{key},event\n{number},hello".encode()),
        case_logs.from_upload("synthetic.json", ('[{"' + key + '":' + number + "}]").encode()),
    ])
    ids = {log["filename"]: log["id"] for log in case_logs.workspace(path, case)["logs"]}
    client = LocalClient()
    aliases = []
    for filename in ["synthetic.csv", "synthetic.json"]:
        response = client.get(url(case, ids[filename]))
        assert response.status_code == 200 and response.headers["x-l2tool-privacy"] == "verified"
        assert number not in response.text
        alias = response.json()[0][key]
        assert alias.startswith("[PHONE_")
        aliases.append(alias)
    assert aliases[0] == aliases[1]
    result = client.get(f"/incidents/{case}/export")
    assert result.status_code == 200 and result.headers["x-l2tool-privacy"] == "verified"
    report = result.json()
    assert number not in report["text"] and "same " + aliases[0] in report["text"]
    for fmt in ("md", "txt"):
        saved = client.get(f"/incidents/{case}/export?revision={report['revision']}&format={fmt}")
        assert saved.content == report["text"].encode()

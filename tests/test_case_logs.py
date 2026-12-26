import sqlite3
from contextlib import closing

import pytest

import webapp
from core import case_call_history, case_logs, case_materials, incident_store
from tests.test_case_calls_stage03 import CONTEXT, DEMO, save
from tests.test_incident_web import LocalClient


@pytest.fixture
def setup_logs(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    cases = [save(path, CONTEXT, request_id=f"new{i}") for i in range(2)]
    ctx = case_call_history.context(incident_store.details(path, cases[0])["runs"])
    assert case_call_history.add(path, cases[0], DEMO, ctx)
    row = case_call_history.list_imports(path, cases[0], ctx)[0]
    return path, cases, row["id"], {"csrf_token": webapp.app.state.csrf_token}


def test_upload_preserves_exact_bytes_and_reports_errors_in_the_same_request(setup_logs):
    path, (case, other), imported, token = setup_logs
    client = LocalClient()
    base = f"/incidents/{case}/logs"
    original = b'\xef\xbb\xbf{\r\n"message":"WARN marker"}\r\n'
    response = client.post(base, data={
        **token, "source": "Grafana", "call_ref": f"{imported}:0", "note": "Синтетическая заметка",
        "excerpt": '<img src=x onerror="alert(1)">\nERROR ' + "x" * 10000,
    }, files=[
        ("files", ("ok.json", original, "application/json")),
        ("files", ("ok.csv", b"level,message\r\nWARN,example\r\n", "text/csv")),
        ("files", ("invalid.log", b"\xff", "text/plain")),
        ("files", ("large.txt", b"z" * (case_logs.MAX_BYTES + 1), "text/plain")),
        ("files", ("bad.zip", b"test archive", "application/zip")),
    ])
    assert response.status_code == 400 and "invalid.log" in response.text
    assert "large.txt" in response.text and "bad.zip" in response.text
    assert '<img src=x onerror="alert(1)">' not in response.text
    logs = case_logs.workspace(path, case)["logs"]
    assert len(logs) == 3 and {item["source"] for item in logs} == {"Grafana"}
    assert {item["call_ref"] for item in logs} == {f"{imported}:0"}
    by_name = {item["filename"]: item for item in logs}
    assert by_name["ok.json"]["byte_length"] == len(original)
    assert by_name["ok.json"]["format"] == "json"
    assert by_name["ok.csv"]["format"] == "csv"
    log_id = by_name["ok.json"]["id"]
    result = client.get(f"{base}/{log_id}/original")
    assert result.content == original
    assert result.headers["content-type"].startswith("text/plain")
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"/incidents/{other}/logs/{log_id}/original").status_code == 404
    assert client.post(
        f"/incidents/{other}/logs/{log_id}/binding", data={**token, "source": "Из другого кейса"},
    ).status_code == 404


def test_rebind_keeps_bodies_and_protects_the_import(setup_logs):
    path, (case, other), imported, token = setup_logs
    client = LocalClient()
    base = f"/incidents/{case}/logs"
    legacy_id = case_materials.add_material(
        path, case, None, excerpt="Старый синтетический фрагмент",
    )
    assert case_logs.workspace(path, case)["logs"][0]["id"] == legacy_id
    assert client.post(base, data={
        **token, "excerpt": "new", "source": "Новая проверка", "call_ref": f"{imported}:0",
    }).status_code == 303
    log_id = case_logs.workspace(path, case)["logs"][0]["id"]
    assert client.post(f"{base}/{log_id}/binding", data={
        **token, "source": "Другой источник", "call_ref": f"{imported}:1", "note": "Новая заметка",
    }).status_code == 303
    log = case_logs.workspace(path, case)["logs"][0]
    assert (log["source"], log["call_ref"], log["note"]) == (
        "Другой источник", f"{imported}:1", "Новая заметка",
    )
    assert client.post(f"/incidents/{other}/logs", data={
        **token, "excerpt": "wrong", "call_ref": f"{imported}:1",
    }).status_code == 400
    assert not case_logs.workspace(path, other)["logs"]
    ctx = case_call_history.context(incident_store.details(path, case)["runs"])
    assert case_call_history.list_imports(path, case, ctx)[0]["linked_logs"] == 1
    with pytest.raises(ValueError, match="связанные логи"):
        case_call_history.remove(path, case, imported)
    assert client.post(f"{base}/{log_id}/binding", data=token).status_code == 303
    assert case_call_history.remove(path, case, imported)
    assert client.get(f"{base}/{log_id}/original").text == "new"
    assert client.get(f"{base}/{legacy_id}/original").text == "Старый синтетический фрагмент"
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_workspace_selects_call_logs_and_follows_reassignment(setup_logs):
    path, (case, other), imported, token = setup_logs
    client = LocalClient()
    base = f"/incidents/{case}/logs"
    first_ref, second_ref = f"{imported}:0", f"{imported}:1"
    first = f"/incidents/call-history/{imported}/calls/0?inc={case}"
    second = f"/incidents/call-history/{imported}/calls/1?inc={case}"
    for source, ref in [("FirstDemo", first_ref), ("SecondDemo", second_ref), ("GeneralDemo", "")]:
        result = client.post(base, data={
            **token, "source": source, "call_ref": ref, "view_ref": ref, "excerpt": "Demo log",
        })
        assert result.status_code == 303
        if source == "FirstDemo":
            assert result.headers["location"] == first + "#case-logs"
    rows = {row["source"]: row for row in case_logs.workspace(path, case)["logs"]}
    first_id = rows["FirstDemo"]["id"]
    markers = {source: f'id="case-log-{row["id"]}"' for source, row in rows.items()}
    response = client.get(first)
    assert response.status_code == 200 and markers["FirstDemo"] in response.text
    assert markers["SecondDemo"] not in response.text
    assert markers["GeneralDemo"] not in response.text
    assert f'<option value="{first_ref}" selected>' in response.text
    whole_case = client.get(f"/?case={case}").text
    assert all(marker in whole_case for marker in markers.values())
    assert client.get(first.replace(case, other)).status_code == 404

    moved = client.post(f"{base}/{first_id}/binding", data={
        **token, "source": "FirstDemo", "view_ref": first_ref, "call_ref": second_ref,
    })
    assert moved.status_code == 303
    assert moved.headers["location"] == second + f"#case-log-{first_id}"
    assert markers["FirstDemo"] not in client.get(first).text
    page = client.get(second).text
    assert markers["FirstDemo"] in page and markers["SecondDemo"] in page
    assert markers["GeneralDemo"] not in page
    assert client.get(f"{base}/{first_id}/original").text == "Demo log"

"""Full incident export T09 and T10 with synthetic data."""

import os
import sqlite3
from pathlib import Path

import pytest

import webapp
from core import case_logs, case_materials
from tests.test_case_privacy import PHONE
from tests.test_case_privacy import incident as incident
from tests.test_incident_web import LocalClient

pytestmark = pytest.mark.skipif(
    not os.getenv("L2TOOL_SLP_ROOT"), reason="requires local Safe Log Pipeline",
)


def test_exports_match_preview_and_include_all_materials(incident):
    path, key, other, _ = incident
    case_logs.add(path, key, {"source": "Export demo"}, [
        case_logs.from_paste("first line\r\n" + "`" * 7 + "\r\nLAST_LINE_FIRST"),
        case_logs.from_paste("second line\nLAST_LINE_SECOND"),
    ])
    with sqlite3.connect(path) as conn:
        conn.execute(
            """INSERT INTO incident_attachments(check_id,kind,caption,excerpt,image)
            VALUES ((SELECT min(id) FROM incident_checks WHERE incident=?),'image',?,'',X'00')""",
            (key, "SYNTHETIC_IMAGE_FILENAME.png"),
        )
    client = LocalClient()
    url = f"/incidents/{key}/export"
    preview = client.get(url)
    assert preview.status_code == 200 and preview.headers["x-l2tool-privacy"] == "verified"
    data = preview.json()
    assert data["logs"] == 5 and data["images"] == 1
    text = data["text"]
    assert data["bytes"] == len(text.encode())
    for marker in ("LAST_LINE_FIRST", "LAST_LINE_SECOND", "## Контекст", "## Звонки"):
        assert marker in text
    assert "\n" + "`" * 8 + "\n" in text
    assert "Скриншотов исключено — 1" in text
    assert "[PHONE_1]" in text
    assert all(value not in text for value in (PHONE, "omitted", "SYNTHETIC_IMAGE_FILENAME", "\r"))
    same = client.get(f"{url}?revision={data['revision']}")
    assert same.json() == data
    for fmt in ("md", "txt"):
        response = client.get(f"{url}?revision={data['revision']}&format={fmt}")
        assert response.content == text.encode()
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-disposition"] == f'attachment; filename="incident.{fmt}"'
        assert response.headers["x-l2tool-privacy"] == "verified"
    assert client.get(f"{url}?format=md").status_code == 400
    assert client.get(f"/incidents/{other}/export?revision={data['revision']}").status_code == 409


def test_stale_even_when_edit_redacts_to_same_bytes(incident):
    path, key, _, _ = incident
    client = LocalClient()
    url = f"/incidents/{key}/export"
    log = case_logs.from_paste("INFO synthetic")
    case_logs.add(path, key, {"source": "demo", "note": "token=test_alpha_secret"}, [log])
    log_id = case_logs.workspace(path, key)["logs"][0]["id"]
    first = client.get(url).json()
    case_logs.rebind(path, key, log_id, {"source": "demo", "note": "token=test_beta_secret"})
    next_export = client.get(url).json()
    assert first["text"] == next_export["text"]
    assert first["revision"] != next_export["revision"]
    for params in ("", "&format=md", "&format=txt"):
        response = client.get(f"{url}?revision={first['revision']}{params}")
        assert response.status_code == 409
        assert response.headers["cache-control"] == "no-store"
        assert "x-l2tool-privacy" not in response.headers
        assert "test_alpha_secret" not in response.text


def test_edit_of_omitted_source_link_invalidates_preview(incident):
    path, key, _, _ = incident
    client = LocalClient()
    url = f"/incidents/{key}/export"
    first = client.get(url).json()
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE case_log_details SET source_link=? WHERE case_id=?",
            ("https://example.invalid/synthetic-source", key),
        )
    next_export = client.get(url).json()
    assert first["text"] == next_export["text"]
    assert client.get(f"{url}?revision={first['revision']}").status_code == 409


def test_final_report_scan_failure_blocks_output(incident, tmp_path, monkeypatch):
    _, key, _, _ = incident
    local = Path(os.environ["L2TOOL_SLP_ROOT"])
    target = tmp_path / "engine/src"
    target.mkdir(parents=True)
    for module in (local / "src").glob("*.py"):
        (target / module.name).symlink_to(module)
    scanner = target / "leak_scanner.py"
    source = scanner.read_text()
    scanner.unlink()
    scanner.write_text(source + """
real_require_report = require_report_leak_free
def require_report_leak_free(report):
    if report.startswith("# Обезличенная история инцидента"):
        return real_require_report("192.0.2.1")
    return real_require_report(report)
""")
    monkeypatch.setenv("L2TOOL_SLP_ROOT", str(target.parent))
    response = LocalClient().get(f"/incidents/{key}/export")
    assert response.status_code == 503
    assert response.text == "Проверка не пройдена."
    assert response.headers["cache-control"] == "no-store"
    assert "x-l2tool-privacy" not in response.headers


def test_legacy_check_only_and_missing_case(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    client = LocalClient()
    url = "/incidents/INC987654/export"
    assert client.get(url).status_code == 404
    with sqlite3.connect(path) as conn:
        conn.execute(case_materials._CHECKS)
        conn.execute(
            """INSERT INTO incident_checks(
                incident,uuid,source,search_window,status,note,recorded_at
            )
            VALUES ('INC987654','','Legacy','','found','SYNTHETIC_LEGACY','2022-01-01 10:00:00')""",
        )
    response = client.get(url)
    assert response.status_code == 200
    assert "SYNTHETIC_LEGACY" in response.json()["text"]
    assert "Время или часовой пояс не установлены" in response.json()["text"]
    assert response.json()["logs"] == response.json()["images"] == 0


def test_saved_description_and_note_with_commas_are_prose(incident):
    import json

    path, key, _, log_id = incident
    description = "Запись не видна, звук пропал\nДата: 01.01.2026 10:00"
    note = "Звук пропал, запись недоступна\nПроверка продолжается"
    with sqlite3.connect(path) as conn:
        for run, payload in conn.execute(
            "SELECT id,payload FROM diagnostic_runs WHERE case_id=?", (key,),
        ).fetchall():
            data = json.loads(payload)
            data["form"] = {"ticket_text": description}
            conn.execute("UPDATE diagnostic_runs SET payload=? WHERE id=?", (json.dumps(data), run))
        conn.execute("UPDATE incident_checks SET note=? WHERE incident=?", (note, key))
    client = LocalClient()
    preview = client.get(f"/incidents/{key}/export")
    assert preview.status_code == 200
    assert description in preview.json()["text"] and note in preview.json()["text"]
    assert client.get(f"/incidents/{key}/logs/{log_id}/sanitized").status_code == 200


@pytest.mark.parametrize(("column", "row"), [
    ("password", "LEAK_MARKER"),
    ("phone", "LEAK_MARKER"),
    ("full name", "LEAK_MARKER"),
    ("requestId", "LEAK_MARKER"),
    ("api secret", "LEAK_MARKER,test"),
    ("api token", "LEAK_MARKER,test"),
    ("phone number", "LEAK_MARKER,test"),
])
def test_sensitive_note_table_blocks_both_routes(incident, column, row):
    path, key, _, log_id = incident
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE incident_checks SET note=? WHERE incident=?",
            (f"{column},other\n{row}", key),
        )
    client = LocalClient()
    for tail in ("export", f"logs/{log_id}/sanitized"):
        response = client.get(f"/incidents/{key}/{tail}")
        assert response.status_code == 503
        assert "LEAK_MARKER" not in response.text
        assert "x-l2tool-privacy" not in response.headers


@pytest.mark.parametrize("filename,body", [
    ("demo.csv", b"phone_number,event\n2025550147,EXCLUDED_ROW"),
    ("demo.json", b'{"phoneNumber":2025550147,"event":"EXCLUDED_ROW"}'),
])
def test_partial_history_keeps_case_aliases_and_excludes_other_fields(incident, filename, body):
    path, key, _, legacy = incident
    case_logs.add(path, key, {"source": "Chosen", "note": "KEEP_THIS_NOTE"}, [
        case_logs.from_paste("KEEP_THIS_ROW 2025550147"),
    ])
    chosen = case_logs.workspace(path, key)["logs"][0]["id"]
    case_logs.add(path, key, {"source": "Excluded", "note": "EXCLUDED_NOTE"}, [
        case_logs.from_upload(filename, body),
    ])
    client = LocalClient()
    url = f"/incidents/{key}/export"
    partial = f"{url}?mode=partial&log={chosen}"
    data = client.get(partial).json()
    assert data["partial"] and data["logs"] == 1 and data["excluded"] == 4
    text = data["text"]
    assert text.startswith("# Частичная обезличенная история инцидента")
    assert "KEEP_THIS_ROW [PHONE_" in text and "KEEP_THIS_NOTE" in text
    assert all(value not in text for value in (
        "2025550147", "EXCLUDED_ROW", "EXCLUDED_NOTE", "## Контекст", "## Звонки", "## Проверки",
    ))
    original = client.get(f"/incidents/{key}/logs/{chosen}/sanitized").text
    assert original in text
    revision = data["revision"]
    for fmt in ("md", "txt"):
        saved = client.get(f"{partial}&revision={revision}&format={fmt}")
        assert saved.content == text.encode()
        assert "incident-partial." in saved.headers["content-disposition"]
    assert client.get(f"{url}?revision={revision}").status_code == 409
    assert client.get(f"{partial}&log={legacy}&revision={revision}").status_code == 409
    case_logs.rebind(path, key, legacy, {"note": "CHANGED_OTHER"})
    assert client.get(f"{partial}&revision={revision}").status_code == 409


def test_partial_rejects_bad_selection_and_unavailable_worker(incident, monkeypatch):
    _, key, other, log_id = incident
    client = LocalClient()
    url = f"/incidents/{key}/export"
    for query in ("mode=partial", "mode=unknown", f"log={log_id}",
                  f"mode=partial&log={log_id}&log={log_id}", "mode=partial&log=oops"):
        response = client.get(f"{url}?{query}")
        assert response.status_code == 400
        assert "x-l2tool-privacy" not in response.headers
    query = f"?mode=partial&log={log_id}"
    assert client.get(f"/incidents/{other}/export{query}").status_code == 404
    monkeypatch.delenv("L2TOOL_SLP_ROOT", raising=False)
    response = client.get(url + query)
    assert response.status_code == 503 and "x-l2tool-privacy" not in response.headers


def test_opensearch_csv_export(incident):
    path, key, _, _ = incident
    csv = (
        "@timestamp,message,level\r\n"
        '2026-09-08T06:12:07.010Z,"Поток получен, запись активна",WARN\r\n'
        '2026-09-08T06:12:03Z,"Запрос принят\nкод ответа 202",INFO\r\n'
    )
    case_logs.add(
        path,
        key,
        {"source": "OpenSearch"},
        [
            case_logs.from_upload("events.csv", csv.encode()),
            case_logs.from_upload(
                "calls.csv", b"@timestamp,phone_number\n2026-09-08T06:12:03Z,2025550147"
            ),
            case_logs.from_upload(
                "login.csv", b"@timestamp,password\n2026-09-08T06:12:03Z,syntheticMarker"
            ),
        ],
    )
    response = LocalClient().get(f"/incidents/{key}/export")
    assert response.status_code == 200 and response.headers["x-l2tool-privacy"] == "verified"
    text = response.json()["text"]
    assert "Поток получен, запись активна" in text and "код ответа 202" in text
    assert "2025550147" not in text and "syntheticMarker" not in text
    assert '"phone_number": "[PHONE_' in text
    assert '"password": "[REDACTED]"' in text


@pytest.mark.parametrize(
    "header", ["@timestamp_extra,password", "@password,password", "@timestamp,password"]
)
def test_unsupported_header_or_malformed_password_csv_blocks_export(incident, header):
    path, key, _, _ = incident
    row = (
        "syntheticMarker"
        if header == "@timestamp,password"
        else "2026-09-08T06:12:03Z,syntheticMarker"
    )
    case_logs.add(
        path,
        key,
        {"source": "OpenSearch"},
        [
            case_logs.from_upload("invalid.csv", f"{header}\n{row}".encode()),
        ],
    )
    response = LocalClient().get(f"/incidents/{key}/export")
    assert response.status_code == 503
    assert "syntheticMarker" not in response.text and "x-l2tool-privacy" not in response.headers


def test_hash_opensearch_log_and_partial_export(incident):
    path, key, _, _ = incident
    value = "aabbccddeeff1234"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE diagnostic_runs SET payload=json_set(payload,'$.facts',?) WHERE case_id=?",
            (f"Номер клиента: {PHONE} · {value}", key),
        )
    case_logs.add(path, key, {"source": "synthetic", "note": value.upper()}, [
        case_logs.from_upload("one.csv", f"auth.msisdn,operation_id\n{value},test_fn".encode()),
        case_logs.from_paste("earlier " + value),
    ])
    ids = {log["filename"]: log["id"] for log in case_logs.workspace(path, key)["logs"]}
    client = LocalClient()
    alias = client.get(f"/incidents/{key}/logs/{ids['one.csv']}/sanitized").json()[0]["auth.msisdn"]
    assert alias.startswith("[USER_ID_")
    url = f"/incidents/{key}/export"
    for query in ("", f"?mode=partial&log={ids['one.csv']}"):
        data = client.get(url + query).json()
        assert value not in data["text"].lower()
        assert data["text"].count(alias) >= 2
        assert "test_fn" in data["text"]
        if not query:
            assert f"[PHONE_1] · {alias}" in data["text"]


@pytest.mark.parametrize("kind", ["hash", "phone"])
def test_worker_leak_blocks_every_output(incident, monkeypatch, kind):
    path, key, _, log = incident
    value = "abcdef1234567890"
    case_logs.add(path, key, {"source": "synthetic"}, [
        case_logs.from_paste(f"client {PHONE} · {value}"),
    ])
    leak = "f" + value.upper() + "a" if kind == "hash" else PHONE
    monkeypatch.setattr("core.case_privacy._run_worker", lambda fields: (
        leak if isinstance(fields, dict) else [leak] * len(fields)
    ))
    client = LocalClient()
    for route in (f"logs/{log}/sanitized", "export", f"export?mode=partial&log={log}"):
        response = client.get(f"/incidents/{key}/{route}")
        assert response.status_code == 503
        assert leak not in response.text and "x-l2tool-privacy" not in response.headers

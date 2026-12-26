import sqlite3

import pytest

import webapp
from core import case_call_history as history
from core import incident_store
from tests.test_incident_web import LocalClient

DEMO = (
    "08.09.2026 12:45:09-12:45:13 (0:00:04)\n"
    "79991000004 → 0900 ← 79991234567 (занято)\n\n"
    "09.09.2026 13:58:41-14:00:23 (0:01:42)\n"
    "79991234567 → 0900\n"
    "10.09.2026 13:58:41-14:00:23 (0:01:42)\n"
    "нет участников\n"
)
CONTEXT = {
    "product": "recording",
    "msisdn": "79991234567",
    "window": 10,
    "event_bounds": [["2026-09-08T09:40:00Z", "2026-09-08T09:50:00Z"]],
}


def save(path, values, request_id="first", key=""):
    return incident_store.save(
        path, request_id=request_id, case_id=key, inc="", separate=False,
        snapshot={"title": "Синтетический кейс", "context": values},
    )


def test_contextual_calls_and_reclassification(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    case_id = save(path, CONTEXT)
    ctx = history.context(incident_store.details(path, case_id)["runs"])
    assert history.add(path, case_id, DEMO, ctx)
    assert not history.add(path, case_id, DEMO.replace("\n", "\r\n"), ctx)
    result = history.list_imports(path, case_id, ctx)[0]
    assert (result["total"], result["inside"], result["outside"], result["unrecognized"]) == (
        2, 1, 1, 1,
    )
    assert result["days"][0][0] == "08.09.2026"
    assert result["days"][0][1][0]["call"].forward_condition == "занято"
    assert result["days"][0][1][0]["call"].service_phone == "0900"
    assert result["other_days"][0][1][0]["call"].remote_phone == "0900"
    new = {**CONTEXT, "event_bounds": [["2026-09-08T08:40:00Z", "2026-09-08T08:50:00Z"]]}
    save(path, new, request_id="edit", key=case_id)
    updated_ctx = history.context(incident_store.details(path, case_id)["runs"])
    updated = history.list_imports(path, case_id, updated_ctx)[0]
    assert updated["inside"] == 0
    assert updated["other_days"][0][1][0]["index"] == result["days"][0][1][0]["index"]
    assert not result["has_original"]
    other = save(path, CONTEXT, request_id="other")
    assert history.read_call(path, other, result["id"], 0) is None
    assert not history.remove(path, other, result["id"])
    assert history.read_call(path, case_id, result["id"], 0)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE case_call_imports SET original = 'Старая синтетическая выгрузка'")
    assert history.read_original(path, other, result["id"]) is None
    assert history.read_original(path, case_id, result["id"]) == "Старая синтетическая выгрузка"


def test_calls_web_preserves_paste_and_uses_server_context(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    client = LocalClient()
    case_id = save(path, {**CONTEXT, "msisdn": ""})
    form = {"inc": case_id, "csrf_token": webapp.app.state.csrf_token, "history": DEMO}
    response = client.post("/incidents/call-history", data=form)
    assert response.status_code == 400
    assert "номер клиента" in response.text and "0900" in response.text
    save(path, CONTEXT, request_id="resolved", key=case_id)
    response = client.post("/incidents/call-history", data=form)
    assert response.status_code == 303
    index = client.get(response.headers["location"])
    assert "08.09.2026" in index.text and "Разобрать звонки" in index.text
    item = incident_store.details(path, case_id)["imports"][0]["id"]
    link_page = client.get(f"/incidents/call-history/{item}/calls/1?inc={case_id}")
    assert link_page.status_code == 200 and "FindCallInLogs" in link_page.text
    assert "var-second_phone=0900" in link_page.text
    assert "Loki хранит логи" in link_page.text
    overflow = 2**63
    bad_link = f"/incidents/call-history/{overflow}/calls/0?inc={case_id}"
    assert client.get(bad_link).status_code == 404
    assert client.get(f"/incidents/call-history/{overflow}?inc={case_id}").status_code == 404
    repeat = client.post("/incidents/call-history", data=form)
    assert repeat.status_code == 200 and "Эта выгрузка уже есть" in repeat.text
    csrf = {"csrf_token": webapp.app.state.csrf_token}
    assert client.post(
        f"/incidents/call-history/{overflow}/delete", data={**csrf, "inc": case_id}
    ).status_code == 404
    check = client.post(f"/incidents/{case_id}/check", data={
        **csrf, "source": "FindCallInLogs", "status": "needs_check", "import_id": str(item),
    })
    assert check.status_code == 303
    deleted = client.post(f"/incidents/call-history/{item}/delete", data={**csrf, "inc": case_id})
    assert deleted.status_code == 409 and "Удаление недоступно" in deleted.text
    assert history.read_call(path, case_id, item, 0)


def test_import_uses_saved_utc_window_with_z_suffix(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    values = {
        **CONTEXT,
        "event_bounds": [
            ["2026-09-08T09:40:00.000Z", "2026-09-08T09:50:00.000Z"],
            ["2026-09-09T13:50:00+03:00", "2026-09-09T14:10:00+03:00"],
        ],
    }
    case_id = save(path, values)
    ctx = history.context(incident_store.details(path, case_id)["runs"])

    assert history.add(path, case_id, DEMO, ctx)
    result = history.list_imports(path, case_id, ctx)[0]
    assert result["inside"] == 2
    assert result["outside"] == 0


def test_import_context_rejects_ambiguous_values():
    facts = "Номер А: 79991234567\nНомер Б: 79991234568"
    ctx = history.context([{"facts": facts, "product": "recording", "context": {"window": 60}}])
    assert "номер клиента" in ctx.missing
    assert "время события" in ctx.missing
    with pytest.raises(ValueError):
        history.normalize("")


@pytest.mark.parametrize("as_file", [False, True])
def test_preview_is_read_only_and_overlap_import_keeps_first_call(tmp_path, monkeypatch, as_file):
    from tests.test_incident_web import hidden

    path = tmp_path / "synthetic.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    client = LocalClient()
    case_id = save(path, CONTEXT)
    form = {"inc": case_id, "csrf_token": webapp.app.state.csrf_token}
    first = DEMO.split("\n\n")[0]
    endpoint = "/incidents/call-history"
    assert client.post(endpoint, data={**form, "history": first}).status_code == 303
    existing = incident_store.details(path, case_id)["imports"][0]["id"]
    payload = ({"files": {"file": ("synthetic.txt", DEMO.encode("utf-8-sig"), "text/plain")}}
               if as_file else {"data": {**form, "mode": "preview", "history": DEMO}})
    if as_file:
        payload["data"] = {**form, "mode": "preview"}
    preview = client.post(endpoint, **payload)
    assert preview.status_code == 200 and 'id="case-calls-preview"' in preview.text
    assert "Новых звонков · 1 · Дублей · 1 · Пропущено записей · 1" in preview.text
    assert "Вне окна · 1" in preview.text
    assert len(incident_store.details(path, case_id)["imports"]) == 1
    commit = {**form, **hidden(preview, "preview_token"), "mode": "commit", "history": DEMO}
    assert client.post(endpoint, data=commit).status_code == 303
    ctx = history.context(incident_store.details(path, case_id)["runs"])
    imports = history.list_imports(path, case_id, ctx)
    assert len(imports) == 2 and sum(item["total"] for item in imports) == 2
    assert history.read_call(path, case_id, existing, 0).service_phone == "0900"
    assert client.post(endpoint, data=commit).status_code == 200
    assert len(history.list_imports(path, case_id, ctx)) == 2


def test_preview_retains_input_when_context_changes(tmp_path, monkeypatch):
    from tests.test_incident_web import hidden

    path = tmp_path / "synthetic.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    client = LocalClient()
    case_id = save(path, CONTEXT)
    form = {"inc": case_id, "csrf_token": webapp.app.state.csrf_token, "history": DEMO}
    endpoint = "/incidents/call-history"
    preview = client.post(endpoint, data={**form, "mode": "preview"})
    fields = hidden(preview, "preview_token")
    new_context = {
        **CONTEXT,
        "event_bounds": [["2026-09-08T11:40:00+03:00", "2026-09-08T11:50:00+03:00"]],
    }
    save(path, new_context, request_id="edited", key=case_id)
    stale = client.post(endpoint, data={**form, **fields, "mode": "commit"})
    assert stale.status_code == 409 and "08.09.2026 12:45:09" in stale.text
    assert incident_store.details(path, case_id)["imports"] == []
    updated = client.post(endpoint, data={**form, "mode": "preview"})
    assert "В окне · 0" in updated.text and "Вне окна · 2" in updated.text
    assert client.post(endpoint, data={
        **form, **hidden(updated, "preview_token"), "mode": "commit",
    }).status_code == 303


def test_concurrent_overlapping_import_keeps_one_copy(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "synthetic.sqlite3"
    case_id = save(path, CONTEXT)
    ctx = history.context(incident_store.details(path, case_id)["runs"])
    first, other = DEMO.split("\n\n")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda text: history.add(path, case_id, text, ctx), [first, DEMO]))
    imports = history.list_imports(path, case_id, ctx)
    assert sum(item["total"] for item in imports) == 2
    new_length = other.replace("14:00:23 (0:01:42)", "14:00:21 (0:01:40)")
    assert history.add(path, case_id, new_length, ctx)
    assert sum(item["total"] for item in history.list_imports(path, case_id, ctx)) == 3

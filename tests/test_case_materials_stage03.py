import asyncio
import io
import sqlite3
from contextlib import closing

import httpx
import pytest
from PIL import Image

import webapp
from core import case_materials as materials
from core import incident_store


def test_materials_workspace_persists_and_scopes_access(tmp_path, monkeypatch):
    path = tmp_path / "test.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", path)
    cases = [
        incident_store.save(
            path, request_id=f"new{i}", case_id="", inc="", separate=False,
            snapshot={"title": "Synthetic", "facts": "Synthetic evidence", "services": []},
        )
        for i in range(2)
    ]
    first, other = cases
    token = {"csrf_token": webapp.app.state.csrf_token}
    incident = f"/incidents/{first}"
    uuid = "11111111-2222-3333-4444-555555555555"
    log = f"<b>demo log</b> call_id={uuid} trace_id=22222222-3333-4444-5555-666666666666"
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, format="PNG")

    async def write_and_read():
        transport = httpx.ASGITransport(app=webapp.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            response = await client.post(f"{incident}/inc", data={**token, "inc": "321"})
            assert response.headers["location"] == f"/?case={first}#case-materials"
            duplicate = await client.post(f"/incidents/{other}/inc", data={**token, "inc": "321"})
            assert duplicate.status_code == 409 and first in duplicate.text
            source = "https://grafana.example.test/d/demo?from=now-2h&to=now"
            response = await client.post(f"{incident}/check", data={
                **token, "source": "Grafana", "status": "found", "source_link": source,
                "search_window": "Не брать из формы", "note": "Синтетическая проверка",
            })
            assert response.status_code == 303
            check = incident_store.details(path, first)["checks"][0]
            assert check["search_window"] == "now-2h → now"
            data = {**token, "check_id": str(check["id"]), "caption": "Лог", "excerpt": log}
            response = await client.post(f"/incidents/{other}/material", data=data)
            assert response.status_code == 404
            response = await client.post(f"{incident}/material", data=data)
            assert response.status_code == 303
            response = await client.post(
                f"{incident}/material", data={**token, "check_id": str(check["id"])},
                files={"image": ("screen.png", buf.getvalue(), "image/png")},
            )
            assert response.status_code == 303
            response = await client.post(
                f"{incident}/material", data={**token, "excerpt": "Общий фрагмент"},
            )
            assert response.status_code == 303
            case = incident_store.details(path, first)
            log_id, image_id, general_id = (a["id"] for a in case["attachments"])
            assert (await client.get(f"/?case={first}")).status_code == 200
            assert case["inc"] == "INC321"
            assert materials.call_uuid_candidates(path, first) == {log_id: [uuid]}
            assert materials.call_uuid_candidates(path, other) == {}
            response = await client.get(f"{incident}/materials/{log_id}")
            assert response.text == log
            assert response.headers["content-type"].startswith("text/plain")
            response = await client.get(f"{incident}/materials/{image_id}")
            assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
            assert response.content.startswith(b"RIFF")
            for item in (log_id, image_id, general_id):
                assert (await client.get(f"/incidents/{other}/materials/{item}")).status_code == 404
            assert (await client.get(f"/incidents/log/{log_id}?inc=INC321")).text == log
            legacy = f"/incidents/check/{check['id']}/attachment/{image_id}/image"
            assert (await client.get(legacy, params={"inc": first})).status_code == 200

    asyncio.run(write_and_read())
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_linked_check_requires_own_import(tmp_path):
    path = tmp_path / "test.sqlite3"
    case_id = incident_store.save(
        path, request_id="first", case_id="", inc="", separate=False,
        snapshot={"title": "Synthetic"},
    )
    fields = {"status": "needs_check", "source": "FindCallInLogs"}
    with pytest.raises(materials.MissingResource):
        materials.add_check(path, case_id, fields, 1234567890123456789)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE case_call_imports (id INTEGER PRIMARY KEY, case_id TEXT)")
        conn.execute("INSERT INTO case_call_imports VALUES (?,?)", (1234567890123456789, case_id))
        conn.commit()
        check = materials.add_check(path, case_id, fields, 1234567890123456789)
        assert conn.execute("SELECT * FROM case_import_checks").fetchall() == [
            (check, case_id, 1234567890123456789),
        ]


@pytest.mark.parametrize("link", ["javascript:alert(1)", "https://demo.test?token=secret"])
def test_check_refuses_unsafe_link(tmp_path, link):
    with pytest.raises(ValueError, match="HTTP"):
        materials.add_check(
            tmp_path / "absent.sqlite3", "L2-DEMO",
            {"source": "Demo", "source_link": link, "status": "found"},
        )

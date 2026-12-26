import asyncio
import re
import sqlite3

import httpx
import pytest

import webapp
from core import incident_store


class LocalClient:
    @staticmethod
    async def request(method, path, **kwargs):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=webapp.app), base_url="http://localhost"
        ) as session:
            return await session.request(method, path, **kwargs)

    def get(self, path):
        return asyncio.run(self.request("GET", path))

    def post(self, path, **kwargs):
        return asyncio.run(self.request("POST", path, **kwargs))


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "INCIDENT_DB", tmp_path / "cases.db")
    return LocalClient()


def submit(client, **fields):
    return client.post("/analyze", data={
        "csrf_token": webapp.app.state.csrf_token,
        "ticket_text": "INC000123 Номер клиента (msisdn): 79991234567\n"
                       "Дата и время проблемного звонка: 03.09.2026 14:30",
        "window": "60",
        "product": "recording",
        **fields,
    })


def hidden(response, *names):
    return {
        name: re.search(f'name="{name}" value="([^"]+)"', response.text)[1] for name in names
    }


def save_fields(client):
    page = submit(client)
    assert page.status_code == 200 and "Сохранить инцидент" in page.text
    return hidden(page, "csrf_token", "draft", "signature", "inc")


def test_quick_diagnostic_save_reopen_correct_and_choose(client):
    save_fields(client)
    data = save_fields(client)
    assert not webapp.INCIDENT_DB.exists()
    assert client.post("/incidents/save", data={**data, "draft": "invalid"}).status_code == 400
    assert not webapp.INCIDENT_DB.exists()
    first = client.post("/incidents/save", data=data)
    assert first.status_code == 303
    link = first.headers["location"]
    key = link.split("=")[1]
    assert client.post("/incidents/save", data=data).headers["location"] == link
    assert client.get("/incidents?inc=INC000123").headers["location"] == link
    assert link in client.get("/incidents").text
    for _ in range(2):
        reopened = client.get(link)
        assert reopened.status_code == 200 and "Сохранено локально" in reopened.text
    assert len(incident_store.details(webapp.INCIDENT_DB, key)["runs"]) == 1
    edit = hidden(reopened, "incident_key", "operation_id")
    for _ in range(2):
        assert submit(client, window="90", **edit).headers["location"] == link
    assert [r["context"]["window"] for r in
            incident_store.details(webapp.INCIDENT_DB, key)["runs"]] == [60, 90]
    duplicate = save_fields(client)
    choice = client.post("/incidents/save", data=duplicate)
    assert choice.status_code == 409 and link in choice.text
    assert len(incident_store.search(webapp.INCIDENT_DB)) == 1
    created = client.post("/incidents/save", data={**duplicate, "separate": "1"})
    assert created.headers["location"] != link
    assert len(incident_store.search(webapp.INCIDENT_DB)) == 2


def test_failed_write_preserves_input_and_retry_without_inc(client, monkeypatch):
    data = {**save_fields(client), "inc": ""}

    def reject(*args, **kwargs):
        raise sqlite3.OperationalError("disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(incident_store, "save", reject)
        failed = client.post("/incidents/save", data=data)
        assert failed.status_code == 503
        assert "79991234567" in failed.text and "Ошибка записи" in failed.text
        assert hidden(failed, "draft", "signature")["draft"] == data["draft"]
    saved = client.post("/incidents/save", data=data)
    assert saved.status_code == 303
    assert len(incident_store.search(webapp.INCIDENT_DB)) == 1


@pytest.mark.parametrize("continue_to, section", [
    ("logs", "case-logs"),
    ("calls", "case-call-history"),
])
def test_save_draft_continues_to_selected_form(client, monkeypatch, continue_to, section):
    page = submit(client)
    assert page.status_code == 200
    assert "Добавить лог" in page.text and "Добавить историю звонков" in page.text
    assert "Исходная заявка" in page.text and "Окно поиска" in page.text
    assert not webapp.INCIDENT_DB.exists()
    data = {**hidden(page, "csrf_token", "draft", "signature", "inc"), "continue_to": continue_to}

    def reject(*args, **kwargs):
        raise sqlite3.OperationalError("disk unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(incident_store, "save", reject)
        failed = client.post("/incidents/save", data=data)
    assert failed.status_code == 503
    assert "Ошибка записи" in failed.text and "79991234567" in failed.text
    assert hidden(failed, "csrf_token", "draft", "signature", "inc") == {
        key: value for key, value in data.items() if key != "continue_to"
    }
    assert re.search(r'<details class="draft-action"\s+open>\s+<summary>Добавить', failed.text)

    response = client.post("/incidents/save", data=data)
    assert response.status_code == 303
    link = response.headers["location"]
    assert link.endswith(f"&continue_to={continue_to}#{section}")
    assert client.post("/incidents/save", data=data).headers["location"] == link
    assert len(incident_store.search(webapp.INCIDENT_DB)) == 1
    assert f'id="{section}"' in client.get(link).text

    conflict = client.post(
        "/incidents/save", data={**save_fields(client), "continue_to": continue_to}
    )
    assert conflict.status_code == 409
    assert f"&amp;continue_to={continue_to}#{section}" in conflict.text
    assert re.search(r'<details class="draft-action"\s+open>', conflict.text)
    assert len(incident_store.search(webapp.INCIDENT_DB)) == 1
    home = client.get("/")
    assert "Недавние кейсы" in home.text and link.split("&")[0] in home.text


def test_save_ignores_unknown_continuation(client):
    response = client.post(
        "/incidents/save", data={**save_fields(client), "continue_to": "//example.test"}
    )
    assert re.fullmatch(r"/\?case=L2-[A-F0-9]+", response.headers["location"])


def test_archive_search_includes_current_client_and_keeps_old_inc_redirect(client):
    assert "Сохранённых инцидентов пока нет." in client.get("/incidents").text
    diagnosis = submit(client, ticket_text=(
        "INC000123\nНомер клиента (msisdn): 79991234567\n"
        "Дата и время проблемного звонка: 03.09.2026 14:30\n"
        "Местонахождение абонента: Москва"
    ))
    fields = hidden(diagnosis, "csrf_token", "draft", "signature", "inc")
    saved = client.post("/incidents/save", data=fields)
    link = saved.headers["location"]
    assert client.get("/incidents?inc=INC000123").headers["location"] == link
    for term in (link.split("=")[1], "INC000123", "8%20(999)%20123-45-67", "диагностика"):
        result = client.get(f"/incidents?q={term}")
        assert result.status_code == 200 and link in result.text
    assert "По запросу ничего не найдено." in client.get("/incidents?q=00000000000").text

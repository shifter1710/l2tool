import re

import webapp
from tests.test_incident_web import LocalClient, hidden, submit


def test_single_current_result_and_archived_run(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "INCIDENT_DB", tmp_path / "cases.db")
    client = LocalClient()
    draft = submit(client, override_msisdn="79991234567")
    payload = hidden(draft, "csrf_token", "draft", "signature", "inc")
    link = client.post("/incidents/save", data=payload).headers["location"]
    page = client.get(link)
    assert page.text.count('<h1>Инцидент INC000123') == 1
    assert page.text.count('id="ticket-form"') == 1
    assert 'class="diagnosis-source"' not in page.text
    assert 'case-workspace--empty' in page.text
    assert re.search(r'data-copy-value="[0-9a-f]{16}"', page.text)
    assert 'class="service-list ' not in page.text.split('class="case-workspace')[0]
    assert 'data-case-log-add' in page.text
    assert 'data-copy-link="' in page.text
    assert re.search(r'<small>\d{2}\.\d{2}\.\d{4} .* UTC\+00:00</small>', page.text)

    edit = hidden(page, "incident_key", "operation_id")
    assert submit(client, window="90", **edit).status_code == 303
    updated = client.get(link).text
    header = updated.split('class="case-workspace')[0]
    assert header.count('class="service-list ') == 1
    assert '<dt>Окно поиска</dt><dd>60 мин</dd>' in header
    assert '<dt>Окно поиска</dt><dd>90 мин</dd>' in updated


def test_legacy_run_keeps_escaped_facts_and_offset():
    header = webapp.templates.env.get_template("_incident_header.html")
    page = header.render(
        incident={"id": "test", "runs": [
            {"recorded_at": "2026-09-10T12:15:00+05:00", "facts": "<старый снимок>"}
        ]},
        call_context={}, products=[],
    )
    assert "<pre>&lt;старый снимок&gt;</pre>" in page
    assert "10.09.2026 12:15:00 UTC+05:00" in page


def test_future_call_compares_actual_local_time_in_utc():
    from datetime import datetime, timedelta, timezone

    now = datetime(2030, 1, 1, 10, tzinfo=timezone.utc)
    local = datetime(2030, 1, 1, 13)
    assert not webapp._future_call([local], "Europe/Moscow", now=now)
    assert not webapp._future_call([local], "Asia/Yekaterinburg", now=now)
    assert webapp._future_call([local], "UTC", now=now)
    assert webapp._future_call([local, local + timedelta(seconds=1)], "Europe/Moscow", now=now)
    assert not webapp._future_call([local], "Unknown", now=now)


def test_future_call_warning_recomputed_on_reopen_and_correction(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(webapp, "INCIDENT_DB", tmp_path / "cases.db")
    client = LocalClient()
    ticket = (
        "INC000123 Номер клиента (msisdn): 79991234567\n"
        "Дата и время проблемного звонка: 21.01.2030 13:15\n"
        "Местонахождение абонента: Москва"
    )
    warning = "Время звонка в будущем"
    clock = datetime(2030, 1, 21, 10, tzinfo=timezone.utc)
    compare = webapp._future_call
    monkeypatch.setattr(
        webapp, "_future_call", lambda values, zone: compare(values, zone, now=clock)
    )
    page = submit(client, ticket_text=ticket)
    assert warning in page.text and "21.01.2030 13:15:00" in page.text
    data = hidden(page, "csrf_token", "draft", "signature", "inc")
    link = client.post("/incidents/save", data=data).headers["location"]
    assert warning in client.get(link).text
    clock = clock.replace(minute=16)  # Window still extends into the future.
    assert warning not in client.get(link).text
    clock = clock.replace(minute=0)
    edit = hidden(client.get(link), "incident_key", "operation_id")
    corrected = submit(client, ticket_text=ticket,
                       override_event_datetime_picker="2030-01-21T12:59", **edit)
    assert corrected.status_code == 303
    reopened = client.get(link).text
    assert warning not in reopened and "21.01.2030 12:59:00" in reopened

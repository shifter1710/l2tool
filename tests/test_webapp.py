import asyncio
import io
import json
import re
from datetime import datetime, timezone
from html import unescape
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from PIL import Image

import webapp
from core import dynamic_sources, runner


def opensearch_example(index_pattern="web-bff"):
    return (
        "https://dashboards.example.local/app/data-explorer/discover"
        f"#?_a=(metadata:(indexPattern:{index_pattern},view:discover),"
        "query:(language:kuery,query:'msisdn:79991234567'))"
        "&_g=(time:(from:'2026-09-03T11:00:00.000',to:'2026-09-03T12:00:00.000'))"
    )


def grafana_uuid_example(call_uuid="12345678-1234-5678-1234-567812345678"):
    panes = {
        "A": {
            "queries": [{"refId": "A", "expr": f'{{job="calls"}} |= `{call_uuid}`'}],
            "range": {"from": "now-1h", "to": "now"},
        }
    }
    return "https://grafana.example.local/explore?" + urlencode(
        {"panes": json.dumps(panes, separators=(",", ":"))}
    )


def grafana_phone_pair_example():
    return (
        "https://grafana.example.local/d/calls/find-call-in-logs?orgId=1"
        "&var-phone=9835623921&var-second_phone=9994579778"
        "&from=2026-09-03T11:00:00.000Z&to=2026-09-03T12:00:00.000Z"
    )


def request(method, path, **kwargs):
    async def send():
        transport = httpx.ASGITransport(app=webapp.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://localhost",
        ) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(send())


def valid_ticket():
    return "\n".join(
        [
            "Номер клиента (msisdn): 79991234567",
            "Номер звонящего (А): 79991234567",
            "Номер принимающего звонок (Б): 79997654321",
            "Дата и время проблемного звонка: 03.09.2026 14:30",
            "Местонахождение абонента: Москва",
        ]
    )


def test_home_is_local_and_has_security_headers():
    response = request("GET", "/")

    assert response.status_code == 200
    assert "Только на этом компьютере" in response.text
    assert 'action="/analyze#result"' in response.text
    assert "data-theme-toggle" in response.text
    assert '/static/app.js' in response.text
    assert 'type="datetime-local"' in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "script-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"


def test_untrusted_host_is_rejected():
    response = request("GET", "/", headers={"host": "example.test"})

    assert response.status_code == 400


def test_settings_page_lists_editable_sources():
    save_response = request(
        "POST",
        "/settings/source",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "name": "Свёрнутый блок",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example(),
            "sample_value": "",
            "minutes_before": "2",
            "minutes_after": "90",
        },
    )
    assert save_response.status_code == 303

    response = request("GET", "/settings")

    assert response.status_code == 200
    assert "Свои диагностические блоки" in response.text
    assert "Распознать и добавить" in response.text
    assert "OpenSearch" in response.text
    assert "Grafana" in response.text
    assert response.text.count("Поиск по номерам") >= 5
    assert response.text.count("Поиск по UUID") >= 5
    assert "product-recording" in response.text
    assert "product-secretary" in response.text
    assert "styles.css?v=" in response.text
    assert 'class="config-level config-level-number"' in response.text
    assert 'class="config-level level-number"' not in response.text
    assert 'action="/settings/import"' in response.text
    assert "Скачать текущий" in response.text
    assert '<details class="panel source-card is-configured">' in response.text
    assert 'formaction="/settings/source/delete"' in response.text
    assert "data-confirm-delete=" in response.text
    assert "Свёрнутый блок" in response.text


def test_settings_levels_use_non_shrinking_vertical_layout():
    response = request("GET", "/static/styles.css")

    assert response.status_code == 200
    assert ".product-levels { display: flex" in response.text
    assert "flex: 0 0 auto" in response.text


def test_settings_can_add_rename_and_delete_a_source():
    save_response = request(
        "POST",
        "/settings/source",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "name": "Мой BFF",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example(),
            "sample_value": "",
            "minutes_before": "2",
            "minutes_after": "90",
        },
    )

    assert save_response.status_code == 303
    source = dynamic_sources.list_sources()[0]
    assert source["name"] == "Мой BFF"

    rename_response = request(
        "POST",
        "/settings/source",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "source_id": source["id"],
            "name": "BFF после переименования",
            "product": "calls",
            "level": "number",
            "example_url": opensearch_example(),
            "sample_value": "",
            "minutes_before": "2",
            "minutes_after": "90",
        },
    )
    assert rename_response.status_code == 303
    assert dynamic_sources.list_sources()[0]["name"] == "BFF после переименования"

    delete_response = request(
        "POST",
        "/settings/source/delete",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "source_id": source["id"],
        },
    )

    assert delete_response.status_code == 303
    assert dynamic_sources.list_sources() == []


def test_settings_imports_and_exports_dynamic_config():
    payload = json.dumps(
        {
            "version": 1,
            "sources": [
                {
                    "name": "Импортированный BFF",
                    "product": "recording",
                    "level": "number",
                    "example_url": opensearch_example("imported-view"),
                    "sample_value": "",
                    "minutes_before": 2,
                    "minutes_after": 90,
                }
            ],
        }
    ).encode()
    response = request(
        "POST",
        "/settings/import",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"config_file": ("diagnostic_sources.json", payload, "application/json")},
    )

    assert response.status_code == 303
    assert "imported=1" in response.headers["location"]
    assert dynamic_sources.list_sources()[0]["name"] == "Импортированный BFF"

    export_response = request("GET", "/settings/export")
    assert export_response.status_code == 200
    assert export_response.json()["sources"][0]["name"] == "Импортированный BFF"
    assert "diagnostic_sources.json" in export_response.headers["content-disposition"]


def test_settings_rejects_invalid_config_without_partial_import():
    response = request(
        "POST",
        "/settings/import",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"config_file": ("diagnostic_sources.json", b'{"sources":[{}]}', "application/json")},
    )

    assert response.status_code == 400
    assert "Блок 1" in response.text
    assert dynamic_sources.list_sources() == []


def test_saved_source_is_used_by_next_diagnostic_run():
    save_response = request(
        "POST",
        "/settings/source",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "name": "Произвольное имя блока",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("new-bff-view"),
            "sample_value": "",
            "minutes_before": "2",
            "minutes_after": "90",
        },
    )
    analyze_response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
    )

    assert save_response.status_code == 303
    assert analyze_response.status_code == 200
    assert "new-bff-view" in analyze_response.text
    assert "Произвольное имя блока" in analyze_response.text


def test_two_slot_link_leaves_second_phone_empty_when_no_attached_numbers():
    dynamic_sources.save_source(
        {
            "name": "Парный поиск",
            "product": "recording",
            "level": "number",
            "example_url": grafana_phone_pair_example(),
            "sample_value": "",
            "minutes_before": 60,
            "minutes_after": 60,
        }
    )
    ticket = "\n".join(
        [
            "Номер клиента (msisdn): 79991234567",
            "Дата и время проблемного звонка: 03.09.2026 14:30",
            "Местонахождение абонента: Москва",
        ]
    )
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": ticket,
        },
    )

    assert response.status_code == 200
    assert response.text.count('class="open-link"') == 1
    assert "var-phone=9991234567" in response.text
    assert "var-second_phone=" in response.text


def test_two_slot_link_completes_missing_b_with_client_number():
    dynamic_sources.save_source(
        {
            "name": "Парный поиск",
            "product": "recording",
            "level": "number",
            "example_url": grafana_phone_pair_example(),
            "sample_value": "",
            "minutes_before": 60,
            "minutes_after": 60,
        }
    )
    ticket = "\n".join(
        [
            "Номер клиента (msisdn): 79157771575",
            "Номер звонящего (А): 79209264847",
            "Дата и время проблемного звонка: 03.09.2026 14:30",
            "Местонахождение абонента: Москва",
        ]
    )
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": ticket,
        },
    )

    assert response.status_code == 200
    assert response.text.count('class="open-link"') == 1
    assert "var-phone=9209264847" in response.text
    assert "var-second_phone=9157771575" in response.text


def test_post_requires_current_csrf_token():
    response = request(
        "POST",
        "/analyze",
        data={"csrf_token": "wrong", "ticket_text": valid_ticket()},
    )

    assert response.status_code == 403


def test_analyze_renders_parsed_values_and_links():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
    )

    assert response.status_code == 200
    assert "Первичная диагностика" in response.text
    assert "79991234567" in response.text
    assert "Диагностические ссылки" in response.text
    assert "grafana.example.local" in response.text
    assert "dashboards.example.local" in response.text
    assert "data-copy-link" in response.text
    assert "Копировать" in response.text
    assert "Скопировать все ссылки" in response.text
    assert 'class="url-details"' in response.text
    assert "service-icon--grafana" in response.text
    assert "service-icon--opensearch" in response.text
    assert re.search(
        r"Номер А.*?79991234567.*?client-badge.*?Клиент",
        response.text,
        re.DOTALL,
    )
    assert "<dt>Часовой пояс</dt>" not in response.text
    assert re.search(
        r"<dt>Регион</dt>.*?Москва.*?timezone-badge.*?\+3",
        response.text,
        re.DOTALL,
    )
    assert "+3 часа" not in response.text


def test_analyze_includes_copyable_case_summary():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
    )

    assert response.status_code == 200
    assert "Скопировать данные кейса" in response.text
    assert 'data-copy-target="case-summary-text"' in response.text
    assert re.search(
        r'<pre id="case-summary-text" hidden>[^<]*Номер клиента: 79991234567 · [0-9a-f]{16}',
        response.text,
    )
    assert "Продукт: Запись" in response.text
    assert "Окно поиска: 60 мин" in response.text


def test_analyze_xhr_fragment_includes_case_summary():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )

    assert response.status_code == 200
    assert 'data-copy-target="case-summary-text"' in response.text
    assert 'id="case-summary-text"' in response.text


def test_analyze_shows_service_failure_once(monkeypatch):
    # Сбой сервиса — одно событие в блоке предупреждений: сообщение живёт
    # только в errors (с префиксом «[ERROR] ») и не дублируется вторым
    # повтором без префикса.
    def failing_build(_ctx):
        raise RuntimeError("synthetic-failure")

    monkeypatch.setitem(
        runner.MODULES,
        "zapis",
        SimpleNamespace(build=failing_build),
    )

    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
    )

    assert response.status_code == 200
    assert "[ERROR] Service failed: zapis: synthetic-failure" in response.text
    assert response.text.count("Service failed") == 1


def test_analyze_result_page_has_no_case_export_form():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
    )

    assert response.status_code == 200
    assert "/case-export" not in response.text
    assert "Скопировать данные кейса" in response.text


def test_utc_offset_supports_non_integer_timezones():
    assert webapp.utc_offset_label(
        {
            "tz": "Asia/Kolkata",
            "event_time": webapp.datetime(2026, 9, 3, 14, 30),
        }
    ) == "+5:30"


def test_client_number_falls_back_to_separate_row_when_it_matches_neither_side():
    ticket = valid_ticket().replace(
        "Номер клиента (msisdn): 79991234567",
        "Номер клиента (msisdn): 79990000001",
    )
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": ticket,
        },
    )

    assert response.status_code == 200
    assert "client-unmatched" in response.text
    assert "79990000001" in response.text


def test_analyze_returns_partial_fragment_for_xhr():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )

    assert response.status_code == 200
    assert "<!doctype html>" not in response.text.lower()
    assert "<html" not in response.text
    assert "<body" not in response.text
    assert 'id="result"' in response.text
    assert "Первичная диагностика" in response.text
    assert 'id="result-zone"' not in response.text


def test_analyze_xhr_error_returns_fragment_with_alert():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": "",
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )

    assert response.status_code == 400
    assert "<!doctype html>" not in response.text.lower()
    assert "alert-error" in response.text
    assert "Вставьте текст заявки" in response.text


def test_xhr_without_csrf_token_is_rejected():
    response = request(
        "POST",
        "/analyze",
        data={"ticket_text": valid_ticket()},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )

    assert response.status_code == 403


def test_theme_and_copy_script_is_served_locally():
    response = request("GET", "/static/app.js")

    assert response.status_code == 200
    assert "localStorage" in response.text
    assert "navigator.clipboard" in response.text
    assert response.headers["cache-control"] == "no-store"


def test_correction_overrides_a_parsed_field():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
            "override_msisdn": "79990001122",
        },
    )

    assert response.status_code == 200
    assert "79990001122" in response.text


def test_calendar_datetime_overrides_ticket_datetime():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
            "override_event_datetime_picker": "2026-09-04T09:15",
        },
    )

    assert response.status_code == 200
    assert "04.09.2026 09:15:00" in response.text
    assert 'value="2026-09-04T09:15"' in response.text


def test_calendar_rejects_invalid_datetime():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
            "override_event_datetime_picker": "invalid",
        },
    )

    assert response.status_code == 400
    assert "корректные дату и время" in response.text


def test_secondary_rejects_invalid_uuid_without_losing_primary_result():
    response = request(
        "POST",
        "/secondary",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "effective_ticket_text": valid_ticket(),
            "call_uuid": "not-a-uuid",
            "secondary_mode": "mgw",
        },
    )

    assert response.status_code == 400
    assert "Первичная диагностика" in response.text
    assert "UUID" in response.text
    assert "not-a-uuid" in response.text


def test_secondary_builds_mgw_link_for_valid_uuid():
    call_uuid = "12345678-1234-5678-1234-567812345678"
    response = request(
        "POST",
        "/secondary",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "effective_ticket_text": valid_ticket(),
            "call_uuid": call_uuid,
            "secondary_mode": "mgw",
        },
    )

    assert response.status_code == 200
    assert "Вторичная диагностика по UUID" in response.text
    assert "Запись / MGW / Loki" in response.text
    assert call_uuid in response.text


def test_custom_uuid_block_is_used_for_any_configured_product():
    common = {"csrf_token": webapp.app.state.csrf_token, "product": "calls"}
    number_response = request(
        "POST",
        "/settings/source",
        data={
            **common,
            "name": "Поиск номера",
            "level": "number",
            "example_url": opensearch_example("calls-view"),
            "minutes_before": "2",
            "minutes_after": "90",
        },
    )
    uuid_response = request(
        "POST",
        "/settings/source",
        data={
            **common,
            "name": "Мой UUID блок",
            "level": "uuid",
            "example_url": grafana_uuid_example(),
            "minutes_before": "2",
            "minutes_after": "90",
        },
    )
    call_uuid = "87654321-4321-8765-4321-876543218765"
    response = request(
        "POST",
        "/secondary",
        data={
            **common,
            "window": "60",
            "effective_ticket_text": valid_ticket(),
            "call_uuid": call_uuid,
        },
    )

    assert number_response.status_code == 303
    assert uuid_response.status_code == 303
    assert response.status_code == 200
    assert "Мой UUID блок" in response.text
    assert call_uuid in response.text


def test_secondary_is_restricted_to_recording_product():
    response = request(
        "POST",
        "/secondary",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "calls",
            "window": "60",
            "effective_ticket_text": valid_ticket(),
            "call_uuid": "12345678-1234-5678-1234-567812345678",
            "secondary_mode": "mgw",
        },
    )

    assert response.status_code == 400
    assert "только для продукта" in response.text


def test_batch_returns_generated_workbook(monkeypatch):
    def fake_process_table(_input_path, output_path):
        output_path.write_bytes(b"generated-workbook")

    monkeypatch.setattr(webapp, "process_table", fake_process_table)
    response = request(
        "POST",
        "/batch",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"table_file": ("calls.csv", b"header\nvalue\n", "text/csv")},
    )

    assert response.status_code == 200
    assert response.content == b"generated-workbook"
    assert response.headers["content-disposition"].endswith('filename="calls.cleaned.xlsx"')


def test_batch_rejects_unsupported_extension():
    response = request(
        "POST",
        "/batch",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"table_file": ("calls.exe", b"not-a-table", "application/octet-stream")},
    )

    assert response.status_code == 400
    assert "XLSX" in response.text


def test_settings_pages_survive_corrupted_store(monkeypatch, tmp_path):
    store_path = tmp_path / "diagnostic_sources.json"
    store_path.write_text("{broken json", encoding="utf-8")
    monkeypatch.setattr(dynamic_sources, "STORE_PATH", store_path)

    settings_response = request("GET", "/settings")
    export_response = request("GET", "/settings/export")

    assert settings_response.status_code == 400
    assert "diagnostic_sources.json" in settings_response.text
    assert export_response.status_code == 400
    assert "diagnostic_sources.json" in export_response.text


def test_settings_products_section_and_crud():
    response = request("GET", "/settings")

    assert response.status_code == 200
    assert "Продукты" in response.text
    assert "Добавить продукт" in response.text

    create_response = request(
        "POST",
        "/settings/product",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "key": "zapis-msk",
            "title": "Запись МСК",
            "color": "violet",
        },
    )
    rename_response = request(
        "POST",
        "/settings/product",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product_key": "zapis-msk",
            "key": "zapis-spb",
            "title": "Запись СПБ",
            "color": "teal",
        },
    )
    delete_response = request(
        "POST",
        "/settings/product/delete",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product_key": "zapis-spb",
        },
    )

    assert create_response.status_code == 303
    assert rename_response.status_code == 303
    assert delete_response.status_code == 303
    assert dynamic_sources.list_sources() == []

    forbidden = request(
        "POST",
        "/settings/product/delete",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product_key": "recording",
        },
    )
    assert forbidden.status_code == 303


def test_settings_rejects_invalid_product_key():
    response = request(
        "POST",
        "/settings/product",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "key": "Плохой Ключ",
            "title": "Продукт",
            "color": "",
        },
    )

    assert response.status_code == 400
    assert "латиница" in response.text


def test_settings_toggle_move_and_duplicate_source():
    first = dynamic_sources.save_source(
        {
            "name": "Первый",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("first-view"),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )
    second = dynamic_sources.save_source(
        {
            "name": "Второй",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("second-view"),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )

    duplicate_response = request(
        "POST",
        "/settings/source/duplicate",
        data={"csrf_token": webapp.app.state.csrf_token, "source_id": second["id"]},
    )
    move_response = request(
        "POST",
        "/settings/source/move",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "source_id": second["id"],
            "direction": "up",
        },
    )
    toggle_response = request(
        "POST",
        "/settings/source/toggle",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "source_id": first["id"],
            "enabled": "0",
        },
    )
    bulk_response = request(
        "POST",
        "/settings/product/toggle-all",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product_key": "recording",
            "enabled": "1",
        },
    )

    assert duplicate_response.status_code == 303
    assert move_response.status_code == 303
    assert toggle_response.status_code == 303
    assert bulk_response.status_code == 303
    names = [item["name"] for item in dynamic_sources.list_sources()]
    assert names == ["Второй", "Первый", "Второй (копия)"]
    assert all(item["enabled"] for item in dynamic_sources.list_sources())

    settings_page = request("GET", "/settings")
    assert settings_page.text.count('class="source-status"') >= 3


def test_settings_preview_builds_link_without_saving():
    before = dynamic_sources.list_sources()

    response = request(
        "POST",
        "/settings/source/preview",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "name": "Черновик BFF",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("preview-view"),
            "sample_value": "",
            "minutes_before": "2",
            "minutes_after": "90",
            "preview_value": "79991230001",
        },
    )

    assert response.status_code == 200
    assert "Проверка ссылки" in response.text
    assert "msisdn:79991230001" in response.text
    assert "Открыть в новой вкладке" in response.text
    # тестовый номер остаётся в поле проверки — удобно повторить проверку
    assert 'name="preview_value" value="79991230001"' in response.text
    assert dynamic_sources.list_sources() == before

    broken = request(
        "POST",
        "/settings/source/preview",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "name": "Сломанный",
            "product": "recording",
            "level": "number",
            "example_url": "https://example.local/without-number",
            "sample_value": "",
            "preview_value": "79991230001",
        },
    )

    assert broken.status_code == 400
    assert "Ссылка не собирается" in broken.text
    assert 'name="preview_value" value="79991230001"' in broken.text
    assert dynamic_sources.list_sources() == before


def test_settings_backups_list_and_restore_roundtrip():
    created = dynamic_sources.save_source(
        {
            "name": "Для отката",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("backup-view"),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )
    delete_response = request(
        "POST",
        "/settings/source/delete",
        data={"csrf_token": webapp.app.state.csrf_token, "source_id": created["id"]},
    )
    assert delete_response.status_code == 303
    assert dynamic_sources.list_sources() == []

    page = request("GET", "/settings")
    assert "Резервные копии" in page.text
    backup_name = page.text.split('name="backup_name" value="', 1)[1].split('"', 1)[0]

    restore_response = request(
        "POST",
        "/settings/backup/restore",
        data={"csrf_token": webapp.app.state.csrf_token, "backup_name": backup_name},
    )

    assert restore_response.status_code == 303
    assert [item["name"] for item in dynamic_sources.list_sources()] == ["Для отката"]

    traversal = request(
        "POST",
        "/settings/backup/restore",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "backup_name": "../../diagnostic_sources.json",
        },
    )
    assert traversal.status_code == 400


def test_settings_import_toml_renders_report(monkeypatch, tmp_path):
    from core import config as config_module

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                "[services.zapis]",
                'url = "https://grafana.example.local/d/example/find-call-in-logs'
                '?orgId=000&var-phone=9835623921&var-second_phone=9994579778'
                '&from=2026-09-03T11:00:00.000Z&to=2026-09-03T12:00:00.000Z"',
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_path)

    response = request(
        "POST",
        "/settings/import-toml",
        data={"csrf_token": webapp.app.state.csrf_token, "product": "recording"},
    )

    assert response.status_code == 200
    assert "Отчёт о переносе" in response.text
    assert "Добавлено блоков: 1" in response.text
    assert [item["name"] for item in dynamic_sources.list_sources()] == [
        "Grafana / find-call-in-logs"
    ]
    assert dynamic_sources.list_sources()[0]["strategy"] == "national"


def test_settings_import_toml_error_keeps_product_and_sample_value(monkeypatch, tmp_path):
    from core import config as config_module

    # конфиг без сервисов с url — перенос падает, форма не должна сбрасываться
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "[services.zapis]\nurl = \"\"\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_path)

    response = request(
        "POST",
        "/settings/import-toml",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "secretary",
            "sample_value": "79991234567",
        },
    )

    assert response.status_code == 400
    assert "заполненным url" in response.text
    assert '<option value="secretary" selected' in response.text
    assert 'name="sample_value" value="79991234567"' in response.text
    assert dynamic_sources.list_sources() == []


def test_settings_import_toml_report_errors_keep_form_values(monkeypatch, tmp_path):
    from core import config as config_module

    # ссылка без номера и без значения-примера: блок не переносится,
    # отчёт просит пример — выбранный продукт должен сохраниться для повтора
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        "\n".join(
            [
                "[services.zapis]",
                'url = "https://grafana.example.local/d/example/find-call-in-logs'
                '?orgId=000&var-env=example&var-env_cluster=example"',
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_module, "CONFIG_PATH", config_path)

    response = request(
        "POST",
        "/settings/import-toml",
        data={"csrf_token": webapp.app.state.csrf_token, "product": "calls"},
    )

    assert response.status_code == 200
    assert "Не перенесены" in response.text
    assert "значение-пример" in response.text
    assert '<option value="calls" selected' in response.text


def write_reference_store(data):
    from core import reference_codes

    reference_codes.write_store(data)


def test_analyze_shows_reference_hints_without_javascript():
    write_reference_store({"Decision": {"10": "Абонент вне зоны покрытия"}})
    ticket = valid_ticket() + "\nКод решения: Decision 10"

    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": ticket,
        },
    )

    assert response.status_code == 200
    assert "Расшифровка кодов" in response.text
    assert "Абонент вне зоны покрытия" in response.text
    assert "Decision 10" in response.text


def test_analyze_deduplicates_reference_hints_in_text_order():
    write_reference_store({"Decision": {"10": "Вне покрытия", "20": "Перегрузка"}})
    ticket = valid_ticket() + "\nDecision 20, затем Decision 10 и снова Decision 20"

    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": ticket,
        },
    )

    assert response.status_code == 200
    hints = re.search(r'<ul class="reference-hints">(.*?)</ul>', response.text, re.DOTALL)
    assert hints
    assert hints.group(1).count("Decision 20") == 1
    assert hints.group(1).count("Decision 10") == 1
    assert hints.group(1).index("Decision 20") < hints.group(1).index("Decision 10")


def test_analyze_without_codes_or_reference_hides_block():
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": valid_ticket(),
        },
    )

    assert response.status_code == 200
    assert "Расшифровка кодов" not in response.text


def test_reference_page_lists_codes_and_links_from_settings():
    write_reference_store({"Decision": {"10": "Вне покрытия"}})

    page = request("GET", "/reference")
    settings_page = request("GET", "/settings")

    assert page.status_code == 200
    assert "Справочник кодов" in page.text
    assert "Группа" in page.text
    assert "Код" in page.text
    assert "Расшифровка" in page.text
    assert "Вне покрытия" in page.text
    assert 'action="/reference/import"' in page.text
    assert "/reference/export" in page.text
    assert settings_page.status_code == 200
    assert 'href="/reference"' in settings_page.text


def test_reference_page_survives_broken_store():
    from core import reference_codes

    reference_codes.write_store({"Decision": {"10": "ok"}})
    reference_codes.STORE_PATH.write_text("{broken", encoding="utf-8")

    page = request("GET", "/reference")

    assert page.status_code == 200
    assert "empty-state" in page.text


def test_reference_import_replaces_and_export_roundtrips():
    payload = json.dumps(
        {"Reason": {"42": "Перегрузка MGW"}}, ensure_ascii=False
    ).encode()
    import_response = request(
        "POST",
        "/reference/import",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"reference_file": ("reference_codes.json", payload, "application/json")},
    )
    export_response = request("GET", "/reference/export")

    assert import_response.status_code == 303
    assert "imported=1" in import_response.headers["location"]
    assert export_response.status_code == 200
    assert export_response.json() == {"Reason": {"42": "Перегрузка MGW"}}
    assert "reference_codes.json" in export_response.headers["content-disposition"]

    page = request("GET", import_response.headers["location"])
    assert "Перегрузка MGW" in page.text
    assert "записей — 1" in page.text


def test_reference_import_rejects_invalid_file_without_replacing():
    write_reference_store({"Decision": {"10": "Вне покрытия"}})
    response = request(
        "POST",
        "/reference/import",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={
            "reference_file": (
                "reference_codes.json",
                b'{"Decision": {"10": ""}}',
                "application/json",
            ),
        },
    )
    export_response = request("GET", "/reference/export")

    assert response.status_code == 400
    assert "Расшифровка кода" in response.text
    assert export_response.json() == {"Decision": {"10": "Вне покрытия"}}


def test_reference_import_rejects_oversized_file():
    padding = b'{"Decision": {"1": "' + b"x" * (256 * 1024) + b'"}}'
    response = request(
        "POST",
        "/reference/import",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"reference_file": ("reference_codes.json", padding, "application/json")},
    )

    assert response.status_code == 400
    assert "256 КБ" in response.text


def test_reference_import_requires_csrf_token():
    response = request(
        "POST",
        "/reference/import",
        data={},
        files={"reference_file": ("reference_codes.json", b"{}", "application/json")},
    )

    assert response.status_code == 403


def enable_runbook_feature():
    from core import config

    config.CONFIG_PATH.write_text(
        config.CONFIG_PATH.read_text(encoding="utf-8")
        + "\n[features]\nrunbook = true\n",
        encoding="utf-8",
    )


def write_runbook_case(case):
    from core import runbook

    return runbook.save_case(case)


def runbook_case(source_id=None, symptom="Запись есть, транскрипта нет"):
    return {
        "id": "no-transcript",
        "symptom": symptom,
        "steps": [
            {"source": source_id, "note": "Проверить приход звонка в конвейер"},
            {"source": None, "note": "Уточнить у абонента детали"},
        ],
    }


def test_home_shows_collapsed_runbook_panel_with_case_buttons():
    enable_runbook_feature()
    write_runbook_case(runbook_case())

    response = request("GET", "/")

    assert response.status_code == 200
    assert "Куда смотреть?" in response.text
    assert 'action="/runbook"' in response.text
    assert "Запись есть, транскрипта нет" in response.text
    assert 'name="case_id" value="no-transcript"' in response.text


def test_home_hides_runbook_panel_when_store_is_empty():
    enable_runbook_feature()

    response = request("GET", "/")

    assert response.status_code == 200
    assert "Куда смотреть?" not in response.text


def test_runbook_hidden_by_default_even_with_saved_cases():
    write_runbook_case(runbook_case())

    home = request("GET", "/")
    settings_page = request("GET", "/settings")

    assert home.status_code == 200
    assert "Куда смотреть?" not in home.text
    assert 'action="/runbook"' not in home.text
    assert settings_page.status_code == 200
    assert 'id="runbook"' not in settings_page.text
    assert "Ранбук «куда смотреть»" not in settings_page.text
    # данные остаются на месте и ждут включения тогла
    assert webapp.runbook.load_store()[0]["id"] == "no-transcript"


def test_runbook_routes_return_404_when_feature_disabled():
    csrf = webapp.app.state.csrf_token

    run_response = request(
        "POST",
        "/runbook",
        data={"csrf_token": csrf, "case_id": "no-transcript", "window": "60"},
    )
    save_response = request(
        "POST",
        "/settings/runbook",
        data={"csrf_token": csrf, "symptom": "Кейс", "step_note_1": "Шаг"},
    )
    delete_response = request(
        "POST",
        "/settings/runbook/delete",
        data={"csrf_token": csrf, "case_id": "no-transcript"},
    )
    export_response = request("GET", "/settings/runbook/export")

    assert run_response.status_code == 404
    assert save_response.status_code == 404
    assert delete_response.status_code == 404
    assert export_response.status_code == 404


def test_runbook_renders_steps_with_links_from_last_ticket():
    source = dynamic_sources.save_source(
        {
            "name": "BFF конвейер",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("runbook-view"),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )
    enable_runbook_feature()
    write_runbook_case(runbook_case(source_id=source["id"]))

    response = request(
        "POST",
        "/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "case_id": "no-transcript",
            "product": "recording",
            "window": "60",
            "effective_ticket_text": valid_ticket(),
        },
    )

    assert response.status_code == 200
    assert "Порядок проверки" in response.text
    assert "BFF конвейер" in response.text
    assert "runbook-view" in response.text
    assert "msisdn:79991234567" in response.text
    assert "Уточнить у абонента" in response.text
    assert 'class="open-link"' in response.text


def test_runbook_without_ticket_shows_hint_instead_of_links():
    source = dynamic_sources.save_source(
        {
            "name": "BFF конвейер",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("runbook-view"),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )
    enable_runbook_feature()
    write_runbook_case(runbook_case(source_id=source["id"]))

    response = request(
        "POST",
        "/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "case_id": "no-transcript",
            "product": "recording",
            "window": "60",
        },
    )

    assert response.status_code == 200
    assert "Сначала разберите заявку" in response.text
    assert 'class="open-link"' not in response.text


def test_runbook_step_with_missing_source_is_text_without_link():
    enable_runbook_feature()
    write_runbook_case(runbook_case(source_id="missing-block"))

    response = request(
        "POST",
        "/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "case_id": "no-transcript",
            "product": "recording",
            "window": "60",
            "effective_ticket_text": valid_ticket(),
        },
    )

    assert response.status_code == 200
    assert "не найден в настройках" in response.text
    assert 'class="open-link"' not in response.text
    assert "Проверить приход звонка" in response.text


def test_runbook_unknown_case_returns_404():
    enable_runbook_feature()

    response = request(
        "POST",
        "/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "case_id": "ghost",
            "product": "recording",
            "window": "60",
        },
    )

    assert response.status_code == 404
    assert "Кейс ранбука не найден" in response.text


def test_runbook_requires_csrf_token():
    enable_runbook_feature()
    write_runbook_case(runbook_case())

    response = request(
        "POST",
        "/runbook",
        data={"case_id": "no-transcript", "product": "recording", "window": "60"},
    )

    assert response.status_code == 403


def test_settings_runbook_crud_from_site():
    enable_runbook_feature()
    source = dynamic_sources.save_source(
        {
            "name": "BFF конвейер",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example("runbook-view"),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )
    page = request("GET", "/settings")
    assert 'id="runbook"' in page.text
    assert "Ранбук «куда смотреть»" in page.text
    assert source["name"] in page.text
    assert "Без ссылки — просто текст" in page.text

    create_response = request(
        "POST",
        "/settings/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "symptom": "Нет транскрипта",
            "case_key": "no-transcript",
            "step_source_1": source["id"],
            "step_note_1": "Проверить конвейер",
            "step_note_2": "Уточнить у абонента",
        },
    )
    assert create_response.status_code == 303
    cases = list(webapp.runbook.load_store())
    assert len(cases) == 1
    assert cases[0]["steps"][1]["source"] is None

    update_response = request(
        "POST",
        "/settings/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "case_id": "no-transcript",
            "symptom": "Транскрипта нет — обновлено",
            "step_note_1": "Новый шаг",
        },
    )
    assert update_response.status_code == 303
    updated = webapp.runbook.load_store()[0]
    assert updated["symptom"] == "Транскрипта нет — обновлено"
    assert updated["steps"] == [{"source": None, "note": "Новый шаг"}]

    delete_response = request(
        "POST",
        "/settings/runbook/delete",
        data={"csrf_token": webapp.app.state.csrf_token, "case_id": "no-transcript"},
    )
    assert delete_response.status_code == 303
    assert webapp.runbook.load_store() == []


def test_settings_runbook_rejects_case_without_steps():
    enable_runbook_feature()

    response = request(
        "POST",
        "/settings/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "symptom": "Пустой кейс",
            "case_key": "empty-case",
        },
    )

    assert response.status_code == 400
    assert "шаг" in response.text
    assert webapp.runbook.load_store() == []


def test_settings_runbook_import_and_export_roundtrip():
    enable_runbook_feature()
    write_runbook_case(runbook_case())
    export_response = request("GET", "/settings/runbook/export")

    assert export_response.status_code == 200
    assert export_response.json()[0]["id"] == "no-transcript"
    assert "runbook.json" in export_response.headers["content-disposition"]

    payload = json.dumps(
        [dict(runbook_case(symptom="Другой симптом"), id="other-case")],
        ensure_ascii=False,
    ).encode()
    import_response = request(
        "POST",
        "/settings/runbook/import",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"runbook_file": ("runbook.json", payload, "application/json")},
    )

    assert import_response.status_code == 303
    assert "runbook_imported=1" in import_response.headers["location"]
    assert [case["id"] for case in webapp.runbook.load_store()] == ["other-case"]


def test_settings_runbook_import_rejects_invalid_file_without_replacing():
    enable_runbook_feature()
    write_runbook_case(runbook_case())
    response = request(
        "POST",
        "/settings/runbook/import",
        data={"csrf_token": webapp.app.state.csrf_token},
        files={"runbook_file": ("runbook.json", b"[{}]", "application/json")},
    )

    assert response.status_code == 400
    assert "Кейс 1" in response.text
    assert [case["id"] for case in webapp.runbook.load_store()] == ["no-transcript"]


def test_settings_survives_broken_runbook_file():
    enable_runbook_feature()
    webapp.runbook.STORE_PATH.write_text("{broken", encoding="utf-8")
    webapp.runbook._LOAD_ERROR_LOGGED.clear()

    home = request("GET", "/")
    settings_page = request("GET", "/settings")
    case_response = request(
        "POST",
        "/runbook",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "case_id": "no-transcript",
            "product": "recording",
            "window": "60",
        },
    )

    assert home.status_code == 200
    assert settings_page.status_code == 200
    assert "empty-state" in settings_page.text
    assert case_response.status_code == 404


def test_csrf_check_returns_403_for_non_ascii_token():
    response = request(
        "POST",
        "/settings/source",
        data={"csrf_token": "не-ascii-токен", "name": "x"},
    )

    assert response.status_code == 403


def test_links_generated_without_event_time_with_warning():
    dynamic_sources.save_source(
        {
            "name": "BFF",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example(),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )
    ticket = "\n".join(
        [
            "Номер клиента (msisdn): 79991234567",
            "Местонахождение абонента: Рязанская область",
        ]
    )
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": ticket,
        },
    )

    assert response.status_code == 200
    assert response.text.count('class="open-link"') >= 1
    assert "Дата и время звонка не найдены" in response.text


def test_phone_fields_show_hash_next_to_numbers():
    dynamic_sources.save_source(
        {
            "name": "BFF",
            "product": "recording",
            "level": "number",
            "example_url": opensearch_example(),
            "sample_value": "",
            "minutes_before": 2,
            "minutes_after": 90,
        }
    )
    ticket = "\n".join(
        [
            "Номер клиента (msisdn): 79991234567",
            "Номер А (приложенные звонки): 79991234567, 79157771575",
            "Дата и время проблемного звонка: 03.09.2026 14:30",
        ]
    )
    response = request(
        "POST",
        "/analyze",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "ticket_text": ticket,
        },
    )

    from core.utils import hash_phone

    assert response.status_code == 200
    assert hash_phone("79157771575") in response.text
    assert response.text.count("link-label") >= 1


def test_healthz_returns_ok():
    response = request("GET", "/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_incident_history_records_only_after_save_and_copies_summary(tmp_path, monkeypatch):
    db = tmp_path / "history" / "incidents.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", db)
    token = webapp.app.state.csrf_token
    uuid = "12345678-1234-5678-1234-567812345678"
    fields = {
        "csrf_token": token,
        "source": "Collector",
        "uuid": uuid,
        "search_window": "05.12.2026 12:00–13:00 МСК",
        "status": "found",
        "note": "<b>Событие найдено</b>",
    }

    assert request("GET", "/incidents").status_code == 200
    prepare = request("POST", "/incidents/check", data={**fields, "action": "prepare"})
    assert prepare.status_code == 200
    assert not db.exists()
    assert request("POST", "/incidents/check", data={**fields, "inc": "oops"}).status_code == 400
    assert not db.exists()

    response = request("POST", "/incidents/check", data={**fields, "inc": "inc-000123"})
    assert response.status_code == 303
    assert response.headers["location"] == "/incidents?inc=INC000123"
    page = request("GET", response.headers["location"])
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert 'data-copy-target="incident-summary"' in page.text
    assert "Collector: Найдено" in page.text
    assert f"UUID: {uuid}" in page.text
    assert "&lt;b&gt;Событие найдено&lt;/b&gt;" in page.text
    assert "<b>Событие найдено</b>" not in page.text
    assert "Collector: Найдено" not in request("GET", "/incidents?inc=INC999").text

    assert request(
        "POST", "/incidents/check/1/delete", data={"inc": "INC000123"}
    ).status_code == 403
    assert request(
        "POST", "/incidents/check/1/delete", data={"csrf_token": token, "inc": "INC999"}
    ).status_code == 303
    assert "Collector: Найдено" in request("GET", "/incidents?inc=INC000123").text
    assert request(
        "POST", "/incidents/check/1/delete", data={"csrf_token": token, "inc": "INC000123"}
    ).status_code == 303
    page = request("GET", "/incidents?inc=INC000123")
    assert "Collector: Найдено" not in page.text
    assert "сохранённых проверок" in page.text


def test_secondary_proposes_recording_check_with_uuid_without_storing_ticket(tmp_path, monkeypatch):
    db = tmp_path / "incidents.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", db)
    uuid = "12345678-1234-5678-1234-567812345678"
    response = request(
        "POST",
        "/secondary",
        data={
            "csrf_token": webapp.app.state.csrf_token,
            "product": "recording",
            "window": "60",
            "effective_ticket_text": valid_ticket(),
            "call_uuid": uuid,
            "secondary_mode": "mgw",
        },
    )

    assert response.status_code == 200
    assert re.search(
        rf'action="/incidents/check"[^<]*<input[^>]+>.*?name="uuid" value="{uuid}"',
        response.text, re.S,
    )
    assert db.exists()
    assert valid_ticket().encode() not in db.read_bytes()
    assert re.search(r'data-local-case="L2-[A-F0-9]{16}"', response.text)


def test_incident_draft_is_optional_and_only_uses_selected_checks(tmp_path, monkeypatch):
    db = tmp_path / "incidents.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", db)
    monkeypatch.delenv("L2TOOL_LLM_PORT", raising=False)
    monkeypatch.delenv("L2TOOL_LLM_MODEL", raising=False)
    token = webapp.app.state.csrf_token
    fields = {"csrf_token": token, "inc": "INC000123", "status": "found"}
    for source in ("Collector", "MGW"):
        assert request(
            "POST", "/incidents/check", data={**fields, "source": source}
        ).status_code == 303
    page = request("GET", "/incidents?inc=INC000123")
    assert "Скопировать сводку" in page.text
    assert "Черновик комментария" not in page.text
    selected_fields = {**fields, "checks": "2"}
    assert request("POST", "/incidents/draft", data=selected_fields).status_code == 404

    monkeypatch.setenv("L2TOOL_LLM_PORT", "8080")
    monkeypatch.setenv("L2TOOL_LLM_MODEL", "qwen")

    def draft(config, selected):
        assert config == (8080, "qwen")
        assert [row["source"] for row in selected] == ["MGW"]
        return "<b>Только MGW</b>"

    monkeypatch.setattr(webapp.incident_draft, "make_draft", draft)
    assert request("POST", "/incidents/draft", data=fields).status_code == 400
    assert request(
        "POST", "/incidents/draft", data={**selected_fields, "inc": "INC999"}
    ).status_code == 400
    page = request("POST", "/incidents/draft", data=selected_fields)
    assert page.status_code == 200
    assert "&lt;b&gt;Только MGW&lt;/b&gt;" in page.text
    assert "Скопировать сводку" in page.text
    assert "Только MGW" not in request("GET", "/incidents?inc=INC000123").text

    def unavailable(*_):
        raise ValueError("Локальная модель не ответила.")

    monkeypatch.setattr(webapp.incident_draft, "make_draft", unavailable)
    page = request("POST", "/incidents/draft", data=selected_fields)
    assert page.status_code == 502
    assert "Локальная модель не ответила." in page.text
    assert "Скопировать сводку" in page.text


def test_incident_attachments_are_scoped_and_excluded_from_summary(tmp_path, monkeypatch):
    db = tmp_path / "incidents.sqlite3"
    monkeypatch.setattr(webapp, "INCIDENT_DB", db)
    fields = {"csrf_token": webapp.app.state.csrf_token, "inc": "INC000123"}
    assert request(
        "POST", "/incidents/check", data={**fields, "source": "Collector", "status": "found"}
    ).status_code == 303
    attach = "/incidents/check/1/attachment"
    assert request("GET", "/incidents?inc=INC000123").status_code == 200
    oversized = request(
        "POST", attach, data={**fields, "excerpt": "x" * (webapp.log_intake.MAX_LOG_BYTES + 1)}
    )
    assert oversized.status_code == 400
    assert request(
        "POST", attach, data={**fields, "inc": "INC000124", "excerpt": "wrong"}
    ).status_code == 400
    assert request(
        "POST", attach, data={**fields, "caption": "Один фрагмент", "excerpt": "<log>sample</log>"}
    ).status_code == 303
    assert request(
        "POST", attach, data=fields, files={"image": ("screen.png", b"not an image", "image/png")}
    ).status_code == 400

    encoded = io.BytesIO()
    Image.new("RGB", (200, 80)).save(encoded, "PNG")
    assert request(
        "POST", attach, data={**fields, "caption": "Скрин"},
        files={"image": ("screen.png", encoded.getvalue(), "image/png")},
    ).status_code == 303

    page = request("GET", "/incidents?inc=INC000123")
    assert "&lt;log&gt;sample&lt;/log&gt;" in page.text
    summary = re.search(r'<pre id="incident-summary" hidden>(.*?)</pre>', page.text, re.S)[1]
    assert "sample" not in summary
    assert "Скрин" not in summary

    image_url = "/incidents/check/1/attachment/2/image"
    image = request("GET", image_url + "?inc=INC000123")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/webp"
    assert image.headers["cache-control"] == "no-store"
    with Image.open(io.BytesIO(image.content)) as decoded:
        assert decoded.size == (200, 80)
    assert request("GET", image_url + "?inc=INC000124").status_code == 404

    assert request("POST", "/incidents/check/1/attachment/1/delete", data=fields).status_code == 303
    assert "sample" not in request("GET", "/incidents?inc=INC000123").text
    assert request("POST", "/incidents/check/1/delete", data=fields).status_code == 303
    assert request("GET", image_url + "?inc=INC000123").status_code == 404
    with webapp.incident_history._connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM incident_attachments").fetchone()[0] == 0


def test_diagnostic_case_links_secondary_and_attachments_without_an_inc():
    token = webapp.app.state.csrf_token
    text = valid_ticket() + "\nСлужебное примечание: do-not-store-this-line"
    form = {"csrf_token": token, "product": "recording", "ticket_text": text, "window": "60"}
    result = request("POST", "/analyze", data=form)
    assert result.status_code == 200
    case = re.search(r'data-local-case="(L2-[A-F0-9]{16})"', result.text)[1]
    assert f'name="inc" value="{case}"' in result.text
    assert 'name="search_window" value="' in result.text
    assert 'name="source_link" value="' in result.text

    same = request(
        "POST", "/analyze", data={**form, "case_id": case},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert f'data-local-case="{case}"' in same.text
    _, runs = webapp.diagnostic_cases.details(webapp.INCIDENT_DB, case)
    assert len(runs) == 1

    corrected = {
        **form, "case_id": case, "case_followup": "1", "override_region": "Санкт-Петербург",
    }
    correction = request("POST", "/analyze", data=corrected)
    assert correction.status_code == 200
    assert f'data-local-case="{case}"' in correction.text

    uuid = "12345678-1234-5678-1234-567812345678"
    stage2 = request("POST", "/secondary", data={
        "csrf_token": token, "product": "recording", "window": "60", "case_id": case,
        "effective_ticket_text": text, "call_uuid": uuid, "secondary_mode": "mgw",
    })
    assert stage2.status_code == 200
    assert f'data-local-case="{case}"' in stage2.text

    cid = {"csrf_token": token, "inc": case}
    saved = request("POST", "/incidents/check", data={
        **cid, "source": "Collector", "status": "found", "note": "Событие найдено.",
        "source_link": "https://grafana.example/d/id?from=now-1h&to=now",
    })
    assert saved.status_code == 303
    uploaded = request("POST", "/incidents/check/1/attachment", data={
        **cid, "excerpt": "INFO example_recording_created",
    })
    assert uploaded.status_code == 303
    attached = request("POST", "/incidents/case", data={**cid, "external_inc": "INC000123"})
    assert attached.status_code == 303
    page = request("GET", "/incidents?inc=INC000123")
    for value in (case, "Вторичная диагностика по UUID", uuid, "Открыть ссылку проверки",
                  "Событие найдено.", "INFO example_recording_created"):
        assert value in page.text
    assert "do-not-store-this-line" not in page.text
    assert b"do-not-store-this-line" not in webapp.INCIDENT_DB.read_bytes()
    summary = re.search(r'<pre id="incident-summary" hidden>(.*?)</pre>', page.text, re.S)[1]
    assert "INFO example_recording_created" not in summary
    assert uuid in summary

    changed = request("POST", "/analyze", data={
        **form, "case_id": case, "ticket_text": text.replace("do-not-store", "different-ticket"),
    })
    another = re.search(r'data-local-case="(L2-[A-F0-9]{16})"', changed.text)[1]
    assert another != case
    collision = request("POST", "/incidents/case", data={
        "csrf_token": token, "inc": another, "external_inc": "INC000123",
    })
    assert collision.status_code == 400
    assert request("POST", "/incidents/case", data={**cid, "action": "delete"}).status_code == 303
    assert "INFO example_recording_created" not in request(
        "GET", f"/incidents?inc={case}"
    ).text
    assert request("POST", "/incidents/check", data={
        **cid, "source": "Collector", "status": "found",
    }).status_code == 400


def test_repeated_description_offers_previous_case_before_saving_another():
    token = webapp.app.state.csrf_token
    desc = valid_ticket()
    form = {"csrf_token": token, "product": "recording", "ticket_text": desc}
    first = request("POST", "/analyze", data=form)
    original = re.search(r'data-local-case="(L2-[A-F0-9]{16})"', first.text)[1]
    assert request("POST", "/incidents/case", data={
        "csrf_token": token, "inc": original, "external_inc": "INC000123",
    }).status_code == 303
    assert request("POST", "/incidents/check", data={
        "csrf_token": token, "inc": original, "source": "Collector", "status": "found",
    }).status_code == 303

    inputs = {**form, "ticket_text": desc.replace("\n", "   \r\n")}
    repeat = request("POST", "/analyze", data=inputs)
    assert repeat.status_code == 200
    assert "В истории есть такое описание" in repeat.text
    assert "Продолжить INC000123" in repeat.text
    assert "data-case-choice" in repeat.text
    assert 'type="radio" name="case_decision"' not in repeat.text
    assert "Создать отдельный кейс" in repeat.text
    assert "Проверок: 1" in repeat.text
    assert f'href="/incidents?inc={original}"' in repeat.text
    assert "data-local-case=" not in repeat.text
    assert 'action="/incidents/check"' not in repeat.text
    assert len(webapp.diagnostic_cases.recent(webapp.INCIDENT_DB)) == 1

    same = request(
        "POST", "/analyze", data={**inputs, "case_decision": original},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert f'data-local-case="{original}"' in same.text
    assert len(webapp.diagnostic_cases.recent(webapp.INCIDENT_DB)) == 1

    separate = request("POST", "/analyze", data={**inputs, "case_decision": "new"})
    second = re.search(r'data-local-case="(L2-[A-F0-9]{16})"', separate.text)[1]
    assert second != original
    assert len(webapp.diagnostic_cases.recent(webapp.INCIDENT_DB)) == 2
    latest = request("POST", "/analyze", data=form)
    assert f'value="{original}"' in latest.text
    assert f'value="{second}"' in latest.text

    changed = request("POST", "/analyze", data={
        **form, "ticket_text": desc + "\nНовое описание", "case_decision": original,
    })
    assert "Выбранный кейс больше не совпадает" in changed.text
    assert len(webapp.diagnostic_cases.recent(webapp.INCIDENT_DB)) == 2


def test_new_search_can_match_previously_stored_description_fingerprint():
    desc = valid_ticket().replace("\n", "   \r\n")
    form = {"csrf_token": webapp.app.state.csrf_token, "product": "recording", "ticket_text": desc}
    first = request("POST", "/analyze", data=form)
    key = re.search(r'data-local-case="(L2-[A-F0-9]{16})"', first.text)[1]
    with webapp.incident_history._connect(webapp.INCIDENT_DB) as conn:
        conn.execute(
            "UPDATE diagnostic_cases SET input_key = ? WHERE id = ?",
            (webapp.diagnostic_cases._input_key(desc), key),
        )
    duplicate = request("POST", "/analyze", data=form)
    assert f'value="{key}"' in duplicate.text


def test_inline_log_belongs_to_one_link_and_optional_model_reads_only_selected(monkeypatch):
    assess = webapp.loki_retention.assess
    recent = datetime(2026, 9, 4, tzinfo=timezone.utc)
    monkeypatch.setattr(
        webapp.loki_retention, "assess", lambda bounds, now=None: assess(bounds, now or recent)
    )
    monkeypatch.delenv("L2TOOL_LLM_PORT", raising=False)
    monkeypatch.delenv("L2TOOL_LLM_MODEL", raising=False)
    token = webapp.app.state.csrf_token
    parsed = request("POST", "/analyze", data={
        "csrf_token": token, "product": "recording", "ticket_text": valid_ticket(),
    })
    block = re.search(r'data-evidence-form>(.*?)</form>', parsed.text, re.S)[1]
    scope = {
        name: unescape(value)
        for name, value in re.findall(r'name="([^"]+)" value="([^"]*)"', block)
    }
    call_id, request_id, other_id = (str(uuid4()) for _ in range(3))
    log = f"call_id={call_id} request_id={request_id}"
    headers = {"X-Requested-With": "XMLHttpRequest"}
    added = request("POST", "/incidents/link-evidence", data={**scope, "excerpt": log},
                    headers=headers)
    assert added.status_code == 200
    assert f'data-prefill-call-uuid="{call_id}"' in added.text
    assert f'data-prefill-call-uuid="{request_id}"' not in added.text
    assert "Что проверить дальше?" not in added.text
    case = scope["inc"]
    groups = webapp.inline_evidence.grouped(webapp.INCIDENT_DB, case)
    match = groups[(scope["source"], scope["source_link"], scope["uuid"])][0]
    assert len(groups) == 1
    assert match["excerpt"] == log

    wrong = request("POST", "/incidents/link-evidence", data={
        **scope, "source_link": scope["source_link"] + "-wrong", "excerpt": log,
    }, headers=headers)
    assert wrong.status_code == 400
    assert len(webapp.incident_history.get_checks(webapp.INCIDENT_DB, case)) == 1

    recommend = {**scope, "action": "recommend", "log": str(match["id"])}
    disabled = request("POST", "/incidents/link-evidence", data=recommend, headers=headers)
    assert disabled.status_code == 400
    monkeypatch.setenv("L2TOOL_LLM_PORT", "8080")
    monkeypatch.setenv("L2TOOL_LLM_MODEL", uuid4().hex)
    called = []

    def complete(config, prompt, data):
        called.append(data)
        assert data["фрагмент"] == log
        assert data["кандидаты UUID звонка"] == [call_id]
        assert case not in str(data)
        return f"{call_id} {other_id}"

    monkeypatch.setattr(webapp.incident_draft, "_complete", complete)
    output = request("POST", "/incidents/link-evidence", data=recommend, headers=headers)
    assert output.status_code == 200
    assert "Рекомендация модели" in output.text
    assert other_id not in output.text
    assert "UUID не подтверждён фрагментом" in output.text
    assert len(called) == 1
    assert "Рекомендация модели" not in request("GET", f"/incidents?inc={case}").text

    later = datetime(2026, 9, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(
        webapp.loki_retention, "assess", lambda bounds, now=None: assess(bounds, now or later)
    )
    expired = request("POST", "/incidents/link-evidence", data=recommend, headers=headers)
    assert expired.status_code == 200
    assert "Срок хранения Loki" in expired.text
    assert "Loki хранит логи 5 дней" in expired.text
    assert "искать его в Loki не нужно" in expired.text
    assert len(called) == 1

    complete_check = request("POST", "/incidents/check", data={
        key: value for key, value in {**scope, "status": "found"}.items() if key != "action"
    })
    assert complete_check.status_code == 303
    saved = webapp.incident_history.get_checks(webapp.INCIDENT_DB, case)
    assert len(saved) == 1
    assert saved[0]["status"] == "found"
    assert saved[0]["id"] == match["check_id"]


def test_log_review_compares_uploaded_call_history_and_does_not_create_cases(monkeypatch):
    monkeypatch.delenv("L2TOOL_LLM_PORT", raising=False)
    monkeypatch.delenv("L2TOOL_LLM_MODEL", raising=False)
    assert 'href="/log-review"' not in request("GET", "/").text
    assert request("GET", "/log-review").status_code == 404

    token = webapp.app.state.csrf_token
    ticket = valid_ticket()
    case = request("POST", "/analyze", data={
        "csrf_token": token, "product": "recording", "ticket_text": ticket,
    })
    key = re.search(r'data-local-case="(L2-[A-F0-9]{16})"', case.text)[1]
    phones = re.findall(r"\b\d{11}\b", ticket)[1:]
    header = "03.09.2026 14:30:10-14:30:20 (0:00:10)"
    file = (header + "\n" + " → ".join(phones)).encode("utf-8")

    monkeypatch.setenv("L2TOOL_LLM_PORT", "8080")
    monkeypatch.setenv("L2TOOL_LLM_MODEL", uuid4().hex)
    assert 'href="/log-review"' in request("GET", "/").text

    def model(config, text, report):
        assert report["total"] == report["matched"] == 1
        assert report["rows"][0]["matches"][0]["id"] == key
        return "Проверьте совпадение по времени."

    monkeypatch.setattr(webapp.incident_draft, "triage_upload", model)
    response = request("POST", "/log-review", data={"csrf_token": token},
                       files={"file": ("input.txt", file)})
    assert response.status_code == 200
    assert "Участники и время (±2 мин)" in response.text
    assert f"/incidents?inc={key}" in response.text
    assert "Что выделила модель" in response.text
    assert not any(phone in response.text for phone in phones)
    assert len(webapp.diagnostic_cases.recent(webapp.INCIDENT_DB)) == 1


def test_long_inline_log_is_saved_and_retained_in_full():
    token = webapp.app.state.csrf_token
    parsed = request("POST", "/analyze", data={
        "csrf_token": token, "product": "recording", "ticket_text": valid_ticket(),
    })
    block = re.search(r'data-evidence-form>(.*?)</form>', parsed.text, re.S)[1]
    scope = {
        name: unescape(value)
        for name, value in re.findall(r'name="([^"]+)" value="([^"]*)"', block)
    }
    log = "trace\n" * 1500 + uuid4().hex
    response = request("POST", "/incidents/link-evidence", data={**scope, "excerpt": log},
                       headers={"X-Requested-With": "XMLHttpRequest"})
    assert response.status_code == 200
    link = re.search(r'href="(/incidents/log/\d+\?inc=[^"]+)"', response.text)[1]
    assert request("GET", link).text == log
    assert log[-32:] not in response.text
    assert request("GET", link.split("?")[0] + "?inc=INC999").status_code == 404

#!/usr/bin/env python3

import argparse
import base64
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware

from core import (
    call_history,
    case_call_history,
    case_hints,
    case_log_routes,
    case_logs,
    case_material_routes,
    case_materials,
    case_rtp,
    incident_store,
    reference_codes,
    runbook,
    time_windows,
)
from core.case_calls_routes import register_case_calls
from core.case_summary import (
    case_summary_fields,
    event_value,
    format_value,
    phone_values,
    phone_with_hash,
    utc_offset_label,
)
from core.config import CONFIG_PATH, feature_enabled
from core.config_bundle import (
    MAX_BUNDLE_SIZE,
    build_bundle,
    bundle_summary,
    import_bundle,
    import_config_toml,
)
from core.dynamic_sources import (
    LEVELS,
    build_product_links,
    build_source_links,
    create_product,
    delete_product,
    delete_source,
    duplicate_source,
    import_services_from_config,
    import_sources,
    is_managed,
    list_products,
    list_sources,
    load_store,
    move_source,
    preview_source,
    product_groups,
    save_call_history_secretary_numbers,
    save_source,
    set_product_sources_enabled,
    set_source_enabled,
    update_product,
)
from core.lost_calls_table import TableFormatError, process_table
from core.products import PRODUCT_COLORS, available_products, product_title, resolve_product_modules
from core.runner import (
    MODULE_TITLES,
    RunResult,
    available_services,
    configured_call_history_max_calls,
    configured_calls_product,
    configured_default_product,
    configured_default_window,
    run_call_history,
    run_ticket,
)
from core.source_backups import list_backups, restore_backup
from core.url_guard import find_url_secrets, validate_external_url
from core.utils import normalize_uuid
from services.registry import SERVICES

LOGGER = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent
INCIDENT_DB = ROOT_DIR / ".l2tool-history" / "incidents.sqlite3"
_SIGNING_KEY = secrets.token_bytes(32)
LOCAL_HOSTS = ["127.0.0.1", "localhost"]
MAX_TICKET_LENGTH = 200_000
MAX_UPLOAD_SIZE = 25 * 1024 * 1024
MAX_CONFIG_UPLOAD_SIZE = 2 * 1024 * 1024
ALLOWED_TABLE_SUFFIXES = {".xlsx", ".xlsm", ".csv", ".tsv"}
SECONDARY_MODULES = {
    "mgw": ["recording_mgw"],
    "pipeline": [
        "recording_mgw",
        "recording_vss_crs",
        "recording_crs",
        "recording_collector",
    ],
}
CORRECTION_FIELDS = (
    ("msisdn", "Номер клиента (msisdn)"),
    ("phone_a", "Номер звонящего (А)"),
    ("phone_b", "Номер принимающего звонок (Б)"),
    ("event_datetime", "Дата и время проблемного звонка"),
    ("region", "Местонахождение абонента"),
)

app = FastAPI(
    title="l2tool",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.state.csrf_token = secrets.token_urlsafe(32)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)
app.mount("/static", StaticFiles(directory=ROOT_DIR / "static"), name="static")
templates = Jinja2Templates(directory=ROOT_DIR / "templates")


def _asset_version():
    """Версия стилей и скриптов интерфейса."""
    try:
        assets = (ROOT_DIR / "static").glob("*")
        return str(max(p.stat().st_mtime_ns for p in assets if p.suffix in {".js", ".css"}))
    except OSError:
        return "1"


def run_time(value):
    try:
        recorded = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return value
    offset = recorded.strftime("%z")
    zone = f" UTC{offset[:3]}:{offset[3:]}" if offset else ""
    return recorded.strftime("%d.%m.%Y %H:%M:%S") + zone


templates.env.filters["run_time"] = run_time
templates.env.globals["asset_version"] = _asset_version()


@app.middleware("http")
async def secure_local_responses(request: Request, call_next):
    response = None
    if request.method == "POST":
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_UPLOAD_SIZE + 1024 * 1024:
                    response = PlainTextResponse(
                        "Запрос превышает 26 МБ",
                        status_code=413,
                    )
            except ValueError:
                response = PlainTextResponse(
                    "Некорректный размер запроса",
                    status_code=400,
                )
    if response is None:
        response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


def product_options():
    options = []
    for key in available_products():
        try:
            managed = is_managed(key)
        except ValueError:
            managed = False
        options.append(
            {
                "key": key,
                "title": product_title(key),
                "enabled": managed or bool(resolve_product_modules(key)),
            }
        )
    return options


def page_context(request: Request, **values):
    context = {
        "request": request,
        "csrf_token": app.state.csrf_token,
        "products": product_options(),
        "form": {
            "product": configured_default_product(),
            "window": configured_default_window(),
            "ticket_text": "",
            "corrections": {},
            "dynamic_product": False,
        },
        "calls_form": {
            "product": configured_calls_product(),
            "window": configured_default_window(),
            "msisdn": "",
            "history_text": "",
        },
        "result": None,
        "calls_result": None,
        "secondary_result": None,
        "reference_hints": [],
        "runbook_cases": [] if runbook_feature_disabled() else runbook.load_store(),
        "has_uuid_level": False,
        "error": None,
        "partial": False,
    }
    context.update(values)
    return context


def form_text(form, name, default=""):
    value = form.get(name)
    return value.strip() if isinstance(value, str) else default


def validate_csrf(form):
    submitted = form_text(form, "csrf_token")
    if not submitted or not secrets.compare_digest(
        submitted.encode("utf-8"), app.state.csrf_token.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="Недействительная форма. Обновите страницу.")


def parse_window(form):
    raw_window = form_text(form, "window", "60")
    try:
        window = int(raw_window)
    except ValueError as error:
        raise ValueError("Окно поиска должно быть целым числом минут") from error
    if not 0 <= window <= 1440:
        raise ValueError("Окно поиска должно быть от 0 до 1440 минут")
    return window


def validate_product(product):
    if product not in available_products():
        raise ValueError("Неизвестный продукт")
    if is_managed(product):
        return []
    modules = resolve_product_modules(product)
    if not modules:
        raise ValueError(f"Для продукта «{product_title(product)}» пока нет настроенных сервисов")
    return modules


def has_uuid_sources(product):
    try:
        return is_managed(product) and bool(
            list_sources(product=product, level="uuid", enabled_only=True)
        )
    except ValueError:
        return False


def run_dynamic_ticket(
    text,
    product,
    level,
    window,
    *,
    parse_text=None,
    call_uuid=None,
):
    if level == "uuid":
        call_uuid = normalize_uuid(call_uuid)
    parsed = run_ticket(
        text,
        open_arg="",
        window=window,
        parse_text=parse_text,
        require_time=False,
    )
    if parsed.errors:
        return parsed

    has_event_time = bool(
        parsed.ctx.get("event_time")
        or parsed.ctx.get("event_datetimes")
        or parsed.ctx.get("event_time_range")
        or parsed.ctx.get("event_date")
    )
    if not has_event_time:
        parsed.ctx["missing_event_time"] = True

    parsed.ctx["call_uuid"] = call_uuid
    links, titles, errors, link_labels = build_product_links(
        product,
        level,
        parsed.ctx,
        call_uuid=call_uuid,
    )
    if not has_event_time:
        errors.append(
            "Дата и время звонка не найдены — временные диапазоны ссылок "
            "взяты из настроек блоков"
        )
    parsed.ctx["service_titles"] = titles
    parsed.ctx["service_link_labels"] = link_labels
    if not links and not errors:
        errors = [f"Для уровня «{LEVELS[level]}» ещё не добавлены диагностические блоки"]
    status = "partial" if links and errors else "failed" if errors or not links else "success"
    return RunResult(
        parsed.ctx,
        list(links),
        links,
        parsed.warnings,
        errors,
        status,
    )


def build_corrected_text(ticket_text, corrections):
    correction_lines = [
        f"{label}: {corrections[field_name]}"
        for field_name, label in CORRECTION_FIELDS
        if corrections.get(field_name)
    ]
    return "\n".join([*correction_lines, ticket_text])


def normalize_datetime_picker(value):
    try:
        selected = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError("Выберите корректные дату и время в календаре") from error
    if selected.tzinfo is not None:
        raise ValueError("Дата и время из календаря должны быть локальными")
    return selected.strftime("%d.%m.%Y %H:%M")


def parsed_fields(ctx):
    msisdn = ctx.get("msisdn")
    phone_a_values = phone_values(ctx, "phone_a")
    phone_b_values = phone_values(ctx, "phone_b")

    client_side = None
    if msisdn and msisdn in phone_a_values:
        client_side = "phone_a"
    elif msisdn and msisdn in phone_b_values:
        client_side = "phone_b"

    fields = [
        {
            "label": "Номер А",
            "value": ", ".join(
                phone_with_hash(value) for value in phone_a_values if value
            )
            or "—",
            "is_client": client_side == "phone_a",
        },
        {
            "label": "Номер Б",
            "value": ", ".join(
                phone_with_hash(value) for value in phone_b_values if value
            )
            or "—",
            "is_client": client_side == "phone_b",
        },
    ]
    if msisdn and not client_side:
        fields.insert(
            0,
            {
                "label": "Номер клиента",
                "value": phone_with_hash(msisdn),
                "is_client": True,
                "unmatched": True,
            },
        )

    fields.extend(
        [
            {"label": "Дата и время", "value": event_value(ctx)},
            {
                "label": "Регион",
                "value": format_value(ctx.get("region")),
                "utc_offset": utc_offset_label(ctx),
            },
        ]
    )
    return fields


def service_platforms():
    platforms = {name: definition.platform for name, definition in SERVICES.items()}
    try:
        platforms.update(
            {source["id"]: source["platform"] for source in list_sources()}
        )
    except (OSError, ValueError):
        pass
    return platforms


def _future_call(values, zone, *, now=None):
    if not values or not zone:
        return False
    try:
        tz = ZoneInfo(zone)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return False
    current = now or datetime.now(timezone.utc)
    for value in values:
        local = value if value.tzinfo else value.replace(tzinfo=tz)
        if local.astimezone(timezone.utc) > current:
            return True
    return False


def _saved_future_call(snapshot):
    # Old snapshots keep the actual times in fields. Search bounds include padding.
    context = snapshot.get("context") or {}
    if context.get("event_bounds") == []:
        return False  # Missing time or fallback date.
    values = []
    for field in snapshot.get("fields") or []:
        if field.get("label") == "Дата и время":
            for part in re.split(", | — ", str(field.get("value"))):
                try:
                    values.append(datetime.strptime(part, "%d.%m.%Y %H:%M:%S"))
                except ValueError:
                    continue
    return _future_call(values, context.get("tz"))


def result_view(result: RunResult, title, product=None):
    warnings = []
    for message in result.warnings:
        if message and message not in warnings:
            warnings.append(message)
    for message in result.errors:
        if message and message not in warnings:
            warnings.append(message)

    ctx = result.ctx
    platforms = service_platforms()
    times = ctx.get("event_time_range") or time_windows.event_datetimes(ctx)
    return {
        "future_call": ctx.get("event_date_source") not in (
            "fallback_yesterday", "ticket_submitted_at"
        ) and _future_call(times, ctx.get("tz")),
        "title": title,
        "status": result.status,
        "status_title": {
            "success": "Готово",
            "partial": "Частичный результат",
            "failed": "Нужна проверка",
        }.get(result.status, result.status),
        "fields": parsed_fields(ctx),
        "case_summary_text": "\n".join(
            f"{label}: {value}" for label, value in case_summary_fields(ctx, product)
        ),
        "services": [
            {
                "key": module_name,
                "title": ctx.get("service_titles", {}).get(
                    module_name, MODULE_TITLES.get(module_name, module_name)
                ),
                "platform": platforms.get(module_name),
                "links": links,
                "link_labels": ctx.get("service_link_labels", {}).get(module_name, []),
            }
            for module_name, links in result.links_by_module.items()
        ],
        "warnings": warnings,
    }


def render_index(request, *, status_code=200, partial=False, **values):
    return templates.TemplateResponse(
        request=request,
        name="_results.html" if partial else "index.html",
        context=page_context(request, partial=partial, **values),
        status_code=status_code,
    )


def wants_fragment(request: Request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def runbook_feature_disabled():
    """Ранбук спрятан за фича-тоглом [features] runbook в config.toml."""
    return not feature_enabled("runbook")


def runbook_source_options():
    """Блоки источников для выпадающих списков шагов ранбука."""
    try:
        sources = list_sources()
    except (OSError, ValueError):
        return []
    return [
        {
            "id": source["id"],
            "label": (
                f"{source['name']} · {product_title(source['product'])} · "
                f"{LEVELS.get(source['level'], source['level'])}"
            ),
        }
        for source in sources
    ]


def render_settings(request, *, status_code=200, overrides=None, **values):
    products = []
    catalog = []
    backups = []
    source_options = []
    call_history_numbers = ""
    try:
        products = product_groups(overrides=overrides)
        catalog = list_products()
        source_options = runbook_source_options()
    except (OSError, ValueError) as error:
        values.setdefault(
            "error",
            f"{error}. Проверьте файл diagnostic_sources.json или удалите его.",
        )
        status_code = max(status_code, 400)
    except Exception as error:  # повреждённые данные не должны ломать страницу
        LOGGER.exception("Не удалось загрузить настройки диагностических блоков")
        values.setdefault(
            "error",
            f"Неожиданная ошибка при чтении diagnostic_sources.json: {error!r}. "
            "Проверьте файл или удалите его.",
        )
        status_code = max(status_code, 400)
    try:
        call_history_numbers = "\n".join(call_history.secretary_numbers_ordered())
    except (OSError, ValueError):
        call_history_numbers = ""
    try:
        backups = list_backups()
    except (OSError, ValueError):
        backups = []
    context = {
        "request": request,
        "csrf_token": app.state.csrf_token,
        "products": products,
        "product_options": [
            {"key": key, "title": product_title(key)} for key in available_products()
        ],
        "catalog": catalog,
        "product_colors": PRODUCT_COLORS,
        "backups": backups,
        "levels": LEVELS,
        "runbook_enabled": not runbook_feature_disabled(),
        "runbook_cases": runbook.load_store(),
        "runbook_source_options": source_options,
        "runbook_step_limit": runbook.MAX_STEPS,
        "runbook_draft": None,
        "import_toml_draft": None,
        "call_history_numbers": call_history_numbers,
        "call_history_draft": None,
        "bundle_summary": bundle_summary(),
        "bundle_report": None,
        "draft": None,
        "preview": None,
        "import_report": None,
        "error": None,
        "message": None,
    }
    context.update(values)
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context=context,
        status_code=status_code,
    )


def _safe_links(services):
    """Read both legacy {url, window} records and current link strings."""
    clean = []
    for service in services:
        links = []
        labels = []
        for i, item in enumerate(service.get("links", [])):
            url = item.get("url") if isinstance(item, dict) else item
            try:
                if not isinstance(url, str) or not validate_external_url(url):
                    continue
                if find_url_secrets(url):
                    continue
            except ValueError:
                continue
            links.append(url)
            names = service.get("link_labels") or []
            labels.append(names[i] if i < len(names) else "")
        if links:
            clean.append({**service, "links": links, "link_labels": labels})
    return clean


_CASE_SECTIONS = {"calls": "case-call-history", "logs": "case-logs"}


def _case_destination(case_id, continue_to):
    base = "/?case=" + case_id
    if continue_to not in _CASE_SECTIONS:
        return base
    return f"{base}&continue_to={continue_to}#{_CASE_SECTIONS[continue_to]}"


def _window_display(context):
    tz_name = context.get("tz") or "UTC"
    try:
        tz = ZoneInfo(tz_name)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        tz_name, tz = "UTC", ZoneInfo("UTC")
    return [
        (start.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S"),
         end.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S"))
        for start, end in case_call_history._windows(context.get("event_bounds"))
    ], tz_name


def _snapshot(values, parsed):
    form = values["form"]
    view = values["result"]
    result = {
        "form": form,
        "product": form["product"],
        "context": {
            "product": form["product"],
            "window": int(form["window"]),
            "msisdn": parsed.get("msisdn") or "",
            "event_bounds": case_call_history.event_bounds(parsed),
            "tz": parsed.get("tz"),
        },
        "title": view["title"],
        "facts": view["case_summary_text"],
        "status": view["status_title"],
        "services": _safe_links(view["services"]),
        "fields": view["fields"],
        "warnings": view["warnings"],
        "status_code": view["status"],
        "secondary_form": values.get("secondary_form"),
        "has_uuid_level": values["has_uuid_level"],
    }
    secondary = values.get("secondary_result")
    if secondary:
        result["secondary_result"] = {**secondary, "services": _safe_links(secondary["services"])}
    return result


def _snapshot_values(snapshot):
    form = snapshot["form"]
    secondary = snapshot.get("secondary_result")
    windows, timezone_name = _window_display(snapshot.get("context") or {})
    return {
        "form": form,
        "diagnosis_windows": windows,
        "diagnosis_timezone": timezone_name,
        "result": {
            "future_call": _saved_future_call(snapshot),
            "title": snapshot["title"],
            "case_summary_text": snapshot["facts"],
            "status_title": snapshot["status"],
            "status": snapshot["status_code"],
            "services": _safe_links(snapshot["services"]),
            "fields": snapshot.get("fields", []),
            "warnings": snapshot["warnings"],
        },
        "effective_ticket_text": build_corrected_text(form["ticket_text"], form["corrections"]),
        "has_uuid_level": snapshot["has_uuid_level"],
        "secondary_form": snapshot.get("secondary_form"),
        "secondary_result": (
            {**secondary, "services": _safe_links(secondary["services"])} if secondary else None
        ),
    }


def _draft_signature(payload):
    return hmac.digest(_SIGNING_KEY, payload.encode(), "sha256").hex()


def _draft_fields(snapshot):
    # Stateless until explicit save, even when the user has several tabs open.
    data = {"request_id": secrets.token_hex(16), "snapshot": snapshot}
    payload = base64.urlsafe_b64encode(json.dumps(data, ensure_ascii=False).encode()).decode()
    return {"draft": payload, "signature": _draft_signature(payload)}


def _write_incident(
    request, snapshot, *, request_id, key="", inc="", separate=False, draft=None, continue_to=""
):
    candidates = []
    try:
        saved = incident_store.save(
            INCIDENT_DB, request_id=request_id, case_id=key, inc=inc,
            separate=separate, snapshot=snapshot,
        )
        return RedirectResponse(_case_destination(saved, continue_to), status_code=303)
    except incident_store.DuplicateIncident as exc:
        candidates = exc.cases
        message = "Этот INC уже встречался. Откройте сохранённый инцидент или создайте отдельный."
        status = 409
    except ValueError as exc:
        message, status = str(exc), 400
    except (OSError, sqlite3.Error):
        message, status = "Ошибка записи. Проверьте доступ к истории и повторите.", 503
    return render_index(
        request, **_snapshot_values(snapshot), error=message, status_code=status,
        incident_key=key, operation_id=request_id, pending_draft=draft, inc=inc,
        candidates=candidates, continue_to=continue_to,
    )


@app.post("/incidents/save")
async def save_incident(request: Request):
    data = await request.form()
    validate_csrf(data)
    draft = form_text(data, "draft")
    signature = form_text(data, "signature")
    if not draft or not secrets.compare_digest(
        _draft_signature(draft).encode(), signature.encode()
    ):
        raise HTTPException(status_code=400, detail="Разберите заявку ещё раз.")
    packet = json.loads(base64.urlsafe_b64decode(draft))
    continue_to = form_text(data, "continue_to")
    return await run_in_threadpool(
        _write_incident, request, packet["snapshot"], request_id=packet["request_id"],
        inc=form_text(data, "inc"), separate=form_text(data, "separate") == "1",
        draft={"draft": draft, "signature": signature},
        continue_to=continue_to if continue_to in _CASE_SECTIONS else "",
    )


async def _show_diagnosis(request, data, parsed, **values):
    snapshot = _snapshot(values, parsed)
    key = form_text(data, "incident_key")
    if key:
        return await run_in_threadpool(
            _write_incident, request, snapshot, request_id=form_text(data, "operation_id"), key=key
        )
    numbers = set(re.findall(r"\bINC[0-9]{1,20}\b", values["form"]["ticket_text"].upper()))
    windows, timezone_name = _window_display(snapshot["context"])
    return render_index(
        request, pending_draft=_draft_fields(snapshot),
        diagnosis_windows=windows, diagnosis_timezone=timezone_name,
        inc=numbers.pop() if len(numbers) == 1 else "", **values,
    )


@app.get("/incidents")
def incident_archive(request: Request, q: str = "", inc: str = ""):
    query = (inc or q).strip()
    try:
        items = incident_store.search(INCIDENT_DB, query, archive=True, products=product_options())
    except (OSError, sqlite3.Error, ValueError):
        return render_index(request, error="Не удалось открыть историю.", status_code=503)
    if inc:
        matches = [item for item in items if query.upper() in (item["id"], item["inc"])]
        if len(matches) == 1:
            return RedirectResponse("/?case=" + matches[0]["id"], status_code=303)
    return templates.TemplateResponse(
        request=request, name="incidents.html",
        context=page_context(request, items=items, query=query)
    )


@app.get("/")
def index(request: Request, case: str = "", continue_to: str = ""):
    if case:
        return render_case(
            request, case, continue_to=continue_to if continue_to in _CASE_SECTIONS else ""
        )
    try:
        recent = incident_store.search(INCIDENT_DB)[:5]
    except (OSError, sqlite3.Error, ValueError):
        return render_index(request, recent_cases=[], recent_cases_unavailable=True)
    return render_index(request, recent_cases=recent)


def render_case(request, incident, *, status_code=200, **values):
    try:
        if isinstance(incident, str):
            incident = incident_store.details(INCIDENT_DB, incident)
        if incident is None:
            return render_index(request, error="Инцидент не найден.", status_code=404)
        call_context = case_call_history.context(incident["runs"], product_options())
        call_imports = case_call_history.list_imports(INCIDENT_DB, incident["id"], call_context)
        material_call_uuids = case_materials.call_uuid_candidates(INCIDENT_DB, incident["id"])
        case_logs_context = case_logs.workspace(INCIDENT_DB, incident["id"])
    except (OSError, sqlite3.Error, ValueError):
        return render_index(request, error="Не удалось прочитать инцидент.", status_code=503)
    selected = values.get("call_selected")
    log_input = values.get("log_input") or {}
    active_call_ref = (
        f"{selected['import_id']}:{selected['call_index']}"
        if selected else log_input.get("view_ref", "")
    )
    active_call = next(
        (call for call in case_logs_context["calls"] if call["ref"] == active_call_ref), None
    )
    runs = incident["runs"]
    latest = next((run for run in reversed(runs) if run.get("form")), None)
    case_windows, case_timezone = _window_display({
        "event_bounds": [(a.isoformat(), b.isoformat()) for a, b in call_context.periods],
        "tz": ((latest or {}).get("context") or {}).get("tz"),
    })
    for check in incident["checks"]:
        check["source_link"] = case_materials.safe_link(check.get("source_link", ""))
    for run in runs:
        run["services"] = _safe_links(run.get("services", []))
        if run.get("secondary_result"):
            secondary = run["secondary_result"]
            secondary["services"] = _safe_links(secondary["services"])
    return render_index(
        request, incident=incident, incident_key=incident["id"], operation_id=secrets.token_hex(16),
        status_code=status_code, call_context=call_context, call_imports=call_imports,
        case_windows=case_windows, case_timezone=case_timezone, latest_run=latest,
        material_call_uuids=material_call_uuids,
        active_call_ref=active_call["ref"] if active_call else "", active_call=active_call,
        hints_configured=case_hints.settings() is not None,
        case_logs_context=case_logs_context, rtp_configured=case_rtp.analyzer_root() is not None,
        **(_snapshot_values(latest) if latest else {}),
        **values,
    )


@app.get("/settings")
async def settings(request: Request):
    params = request.query_params
    message = None
    if params.get("saved"):
        message = "Диагностический блок сохранён и уже используется"
    elif params.get("deleted"):
        message = "Диагностический блок удалён"
    elif params.get("duplicated"):
        message = "Блок скопирован — отредактируйте копию под новую задачу"
    elif params.get("toggled"):
        enabled = params.get("toggled") == "1"
        state = (
            "включён и участвует в диагностике"
            if enabled
            else "выключен и не попадает в диагностику"
        )
        message = f"Блок {state}"
    elif params.get("moved"):
        message = "Порядок блоков изменён"
    elif params.get("bulk"):
        state = "включены" if params.get("bulk") == "1" else "выключены"
        message = f"Блоки продукта {state}"
    elif params.get("product_created"):
        message = "Продукт добавлен — теперь выбирайте его в формах блоков"
    elif params.get("product_updated"):
        message = "Продукт обновлён"
    elif params.get("product_deleted"):
        message = "Продукт удалён"
    elif params.get("restored"):
        message = "Настройки восстановлены из резервной копии"
    elif params.get("runbook_saved"):
        message = "Кейс ранбука сохранён"
    elif params.get("runbook_deleted"):
        message = "Кейс ранбука удалён"
    elif params.get("runbook_imported") is not None:
        message = f"Ранбук заменён: кейсов — {params.get('runbook_imported', '0')}"
    elif params.get("config_saved"):
        message = "config.toml заменён — прежний файл сохранён в backups/"
    elif params.get("call_history_saved") is not None:
        message = "Номера Секретаря сохранены — звонки на них помечаются бейджем"
    elif params.get("imported") is not None:
        added = params.get("imported", "0")
        skipped = params.get("skipped", "0")
        message = f"Импортировано блоков: {added}. Уже существовало: {skipped}"
    return render_settings(request, message=message)


@app.post("/settings/import")
async def settings_import(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    upload = form_data.get("config_file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return render_settings(request, error="Выберите JSON-файл конфигурации", status_code=400)

    try:
        if Path(upload.filename).suffix.lower() != ".json":
            raise ValueError("Поддерживается файл diagnostic_sources.json")
        content = await upload.read(MAX_CONFIG_UPLOAD_SIZE + 1)
        if len(content) > MAX_CONFIG_UPLOAD_SIZE:
            raise ValueError("Файл конфигурации превышает 2 МБ")
        result = import_sources(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    finally:
        await upload.close()
    return RedirectResponse(
        f"/settings?imported={result['added']}&skipped={result['skipped']}",
        status_code=303,
    )


@app.get("/settings/export")
async def settings_export():
    try:
        store = load_store()
    except (OSError, ValueError) as error:
        return PlainTextResponse(
            f"{error}. Проверьте файл diagnostic_sources.json или удалите его.",
            status_code=400,
        )
    content = json.dumps(store, ensure_ascii=False, indent=2) + "\n"
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="diagnostic_sources.json"'},
    )


@app.post("/settings/source")
async def settings_save_source(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    source_id = form_text(form_data, "source_id") or None
    values = source_form_values(form_data)
    try:
        source = save_source(values, source_id=source_id)
    except (OSError, ValueError) as error:
        return render_settings(
            request,
            overrides={source_id: values} if source_id else None,
            draft=values if not source_id else None,
            error=str(error),
            status_code=400,
        )
    return RedirectResponse(f"/settings?saved={source['id']}", status_code=303)


@app.post("/settings/source/delete")
async def settings_delete_source(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    source_id = form_text(form_data, "source_id")
    try:
        delete_source(source_id)
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    return RedirectResponse("/settings?deleted=1", status_code=303)


@app.post("/settings/source/toggle")
async def settings_toggle_source(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    source_id = form_text(form_data, "source_id")
    enabled = form_text(form_data, "enabled") == "1"
    try:
        set_source_enabled(source_id, enabled)
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    state = "1" if enabled else "0"
    return RedirectResponse(f"/settings?toggled={state}#source-{source_id}", status_code=303)


@app.post("/settings/source/move")
async def settings_move_source(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    source_id = form_text(form_data, "source_id")
    direction = form_text(form_data, "direction", "up")
    try:
        move_source(source_id, direction)
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    return RedirectResponse(f"/settings?moved=1#source-{source_id}", status_code=303)


@app.post("/settings/source/duplicate")
async def settings_duplicate_source(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    source_id = form_text(form_data, "source_id")
    try:
        copy = duplicate_source(source_id)
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    return RedirectResponse(f"/settings?duplicated=1#source-{copy['id']}", status_code=303)


def source_form_values(form_data):
    return {
        "name": form_text(form_data, "name"),
        "product": form_text(form_data, "product"),
        "level": form_text(form_data, "level"),
        "example_url": form_text(form_data, "example_url"),
        "sample_value": form_text(form_data, "sample_value"),
        "minutes_before": form_text(form_data, "minutes_before", "2"),
        "minutes_after": form_text(form_data, "minutes_after", "90"),
        "range_from": form_text(form_data, "range_from"),
        "range_to": form_text(form_data, "range_to"),
        "preview_value": form_text(form_data, "preview_value"),
    }


@app.post("/settings/source/preview")
async def settings_preview_source(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    source_id = form_text(form_data, "source_id") or None
    values = source_form_values(form_data)
    preview = preview_source(values, form_text(form_data, "preview_value"))
    return render_settings(
        request,
        status_code=200 if not preview["error"] else 400,
        overrides={source_id: values} if source_id else None,
        draft=values if not source_id else None,
        preview={**preview, "name": values["name"], "value": form_text(form_data, "preview_value")},
    )


@app.post("/settings/product")
async def settings_save_product(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    original_key = form_text(form_data, "product_key")
    values = {
        "key": form_text(form_data, "key"),
        "title": form_text(form_data, "title"),
        "color": form_text(form_data, "color"),
    }
    try:
        if original_key:
            update_product(original_key, values["title"], values["color"], new_key=values["key"])
            return RedirectResponse("/settings?product_updated=1", status_code=303)
        create_product(values["key"], values["title"], values["color"])
        return RedirectResponse("/settings?product_created=1", status_code=303)
    except (OSError, ValueError) as error:
        return render_settings(
            request,
            error=str(error),
            status_code=400,
            product_draft={**values, "original_key": original_key},
        )


@app.post("/settings/product/delete")
async def settings_delete_product(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    product_key = form_text(form_data, "product_key")
    try:
        delete_product(product_key)
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    return RedirectResponse("/settings?product_deleted=1", status_code=303)


@app.post("/settings/product/toggle-all")
async def settings_toggle_all_sources(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    product_key = form_text(form_data, "product_key")
    enabled = form_text(form_data, "enabled") == "1"
    try:
        set_product_sources_enabled(product_key, enabled)
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    state = "1" if enabled else "0"
    return RedirectResponse(f"/settings?bulk={state}", status_code=303)


@app.post("/settings/backup/restore")
async def settings_restore_backup(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    name = form_text(form_data, "backup_name")
    try:
        restore_backup(name)
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    return RedirectResponse("/settings?restored=1", status_code=303)


@app.post("/settings/call-history")
async def settings_call_history(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    raw_numbers = form_text(form_data, "secretary_numbers")
    try:
        save_call_history_secretary_numbers(raw_numbers)
    except (OSError, ValueError) as error:
        return render_settings(
            request,
            error=str(error),
            status_code=400,
            call_history_draft=raw_numbers,
        )
    return RedirectResponse("/settings?call_history_saved=1#call-history", status_code=303)


@app.get("/settings/export-all")
async def settings_export_all():
    """Бандл всех конфигураций одним файлом."""
    bundle = build_bundle()
    content = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Response(
        content=content,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="l2tool-configs-{stamp}.json"'
        },
    )


@app.post("/settings/import-all")
async def settings_import_all(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    upload = form_data.get("bundle_file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return render_settings(request, error="Выберите JSON-файл бандла", status_code=400)

    try:
        if Path(upload.filename).suffix.lower() != ".json":
            raise ValueError(
                "Файл бандла — JSON, скачанный через «Скачать все конфиги»"
            )
        content = await upload.read(MAX_BUNDLE_SIZE + 1)
        if len(content) > MAX_BUNDLE_SIZE:
            raise ValueError("Файл бандла превышает 8 МБ")
        report = import_bundle(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    finally:
        await upload.close()
    return render_settings(request, bundle_report=report)


@app.get("/settings/export-config")
async def settings_export_config():
    if not CONFIG_PATH.exists():
        return PlainTextResponse("config.toml пока не создан", status_code=404)
    try:
        content = CONFIG_PATH.read_text(encoding="utf-8")
    except OSError as error:
        return PlainTextResponse(f"Не удалось прочитать config.toml: {error}", status_code=400)
    return Response(
        content=content,
        media_type="application/toml",
        headers={"Content-Disposition": 'attachment; filename="config.toml"'},
    )


@app.post("/settings/import-config")
async def settings_import_config(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    upload = form_data.get("config_toml_file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return render_settings(request, error="Выберите TOML-файл", status_code=400)

    try:
        if Path(upload.filename).suffix.lower() != ".toml":
            raise ValueError("Поддерживается файл config.toml")
        content = await upload.read(MAX_BUNDLE_SIZE + 1)
        if len(content) > MAX_BUNDLE_SIZE:
            raise ValueError("Файл config.toml слишком велик")
        import_config_toml(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    finally:
        await upload.close()
    return RedirectResponse("/settings?config_saved=1#data", status_code=303)


@app.post("/settings/import-toml")
async def settings_import_toml(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    product = form_text(form_data, "product")
    sample_value = form_text(form_data, "sample_value")
    draft = {"product": product, "sample_value": sample_value}
    try:
        report = import_services_from_config(product, sample_value=sample_value)
    except (OSError, ValueError) as error:
        return render_settings(
            request,
            error=str(error),
            status_code=400,
            import_toml_draft=draft,
        )
    # При ошибках переноса форма сохраняется: например, чтобы добавить
    # номер-пример для ссылок с хешем и повторить перенос.
    return render_settings(
        request,
        import_report=report,
        import_toml_draft=draft if report["errors"] else None,
    )


@app.get("/reference")
async def reference_page(request: Request):
    params = request.query_params
    message = None
    if params.get("imported"):
        message = f"Справочник заменён: записей — {params.get('imported')}"
    rows = _reference_rows()
    return templates.TemplateResponse(
        request=request,
        name="reference.html",
        context={
            "request": request,
            "csrf_token": app.state.csrf_token,
            "rows": rows,
            "message": message,
            "error": None,
        },
    )


@app.post("/reference/import")
async def reference_import(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    upload = form_data.get("reference_file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return templates.TemplateResponse(
            request=request,
            name="reference.html",
            context={
                "request": request,
                "csrf_token": app.state.csrf_token,
                "rows": _reference_rows(),
                "message": None,
                "error": "Выберите JSON-файл справочника",
            },
            status_code=400,
        )

    try:
        if Path(upload.filename).suffix.lower() != ".json":
            raise ValueError("Поддерживается файл reference_codes.json")
        content = await upload.read(reference_codes.MAX_FILE_SIZE + 1)
        if len(content) > reference_codes.MAX_FILE_SIZE:
            raise ValueError("Файл справочника превышает 256 КБ")
        count = reference_codes.import_store(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return templates.TemplateResponse(
            request=request,
            name="reference.html",
            context={
                "request": request,
                "csrf_token": app.state.csrf_token,
                "rows": _reference_rows(),
                "message": None,
                "error": str(error),
            },
            status_code=400,
        )
    finally:
        await upload.close()
    return RedirectResponse(f"/reference?imported={count}", status_code=303)


@app.get("/reference/export")
async def reference_export():
    return Response(
        content=reference_codes.export_store(),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="reference_codes.json"'},
    )


def _reference_rows():
    return [
        {"group": group, "code": code, "text": text}
        for group, codes in reference_codes.load_store().items()
        for code, text in codes.items()
    ]
def parse_case_steps(form_data):
    steps = []
    for index in range(1, runbook.MAX_STEPS + 1):
        note = form_text(form_data, f"step_note_{index}")
        source = form_text(form_data, f"step_source_{index}")
        if not note and not source:
            continue
        steps.append({"source": source or None, "note": note})
    return steps


def runbook_step_views(case, ticket_text, window):
    """Шаги кейса: ссылки строятся по данным заявки, без заявки — подсказка."""
    ctx = None
    parse_error = None
    if ticket_text:
        parsed = run_ticket(
            ticket_text,
            open_arg="",
            window=window,
        )
        if parsed.errors:
            parse_error = parsed.errors[0]
        else:
            ctx = parsed.ctx
    try:
        sources = {source["id"]: source for source in list_sources()}
    except (OSError, ValueError):
        sources = {}

    steps = []
    for index, step in enumerate(case["steps"], start=1):
        view = {
            "index": index,
            "note": step["note"],
            "source_name": None,
            "links": [],
            "hint": None,
        }
        source = sources.get(step["source"]) if step["source"] else None
        if step["source"]:
            if source is None:
                view["hint"] = "Блок источника не найден в настройках — шаг без ссылки"
            else:
                view["source_name"] = source["name"]
                if parse_error:
                    view["hint"] = parse_error
                elif ctx is None:
                    view["hint"] = "Сначала разберите заявку — ссылка построится по её данным"
                else:
                    try:
                        view["links"] = build_source_links(source, ctx)
                    except (KeyError, TypeError, ValueError) as error:
                        view["hint"] = str(error)
        steps.append(view)
    return steps


def render_runbook(request, *, status_code=200, case=None, steps=None, error=None):
    return templates.TemplateResponse(
        request=request,
        name="runbook.html",
        context={
            "request": request,
            "csrf_token": app.state.csrf_token,
            "case": case,
            "steps": steps or [],
            "error": error,
        },
        status_code=status_code,
    )


@app.post("/runbook")
async def runbook_page(request: Request):
    if runbook_feature_disabled():
        raise HTTPException(status_code=404, detail="Ранбук выключен")
    form_data = await request.form()
    validate_csrf(form_data)
    case_id = form_text(form_data, "case_id")
    ticket_text = form_text(form_data, "effective_ticket_text") or form_text(
        form_data, "ticket_text"
    )
    if len(ticket_text) > MAX_TICKET_LENGTH:
        return render_runbook(
            request,
            status_code=400,
            error="Текст заявки отсутствует или слишком велик",
        )
    case = runbook.find_case(case_id)
    if case is None:
        return render_runbook(
            request,
            status_code=404,
            error="Кейс ранбука не найден — возможно, он был удалён",
        )
    try:
        window = parse_window(form_data)
    except ValueError as error:
        return render_runbook(request, status_code=400, case=case, error=str(error))
    return render_runbook(
        request,
        case=case,
        steps=runbook_step_views(case, ticket_text, window),
    )


@app.post("/settings/runbook")
async def settings_save_runbook_case(request: Request):
    if runbook_feature_disabled():
        raise HTTPException(status_code=404, detail="Ранбук выключен")
    form_data = await request.form()
    validate_csrf(form_data)
    case_id = form_text(form_data, "case_id") or None
    values = {
        "id": form_text(form_data, "case_key") or case_id,
        "symptom": form_text(form_data, "symptom"),
        "steps": parse_case_steps(form_data),
    }
    try:
        runbook.save_case(values, case_id=case_id)
    except (OSError, ValueError) as error:
        return render_settings(
            request,
            error=str(error),
            status_code=400,
            runbook_draft=values,
        )
    return RedirectResponse("/settings?runbook_saved=1", status_code=303)


@app.post("/settings/runbook/delete")
async def settings_delete_runbook_case(request: Request):
    if runbook_feature_disabled():
        raise HTTPException(status_code=404, detail="Ранбук выключен")
    form_data = await request.form()
    validate_csrf(form_data)
    try:
        runbook.delete_case(form_text(form_data, "case_id"))
    except (OSError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    return RedirectResponse("/settings?runbook_deleted=1", status_code=303)


@app.post("/settings/runbook/import")
async def settings_import_runbook(request: Request):
    if runbook_feature_disabled():
        raise HTTPException(status_code=404, detail="Ранбук выключен")
    form_data = await request.form()
    validate_csrf(form_data)
    upload = form_data.get("runbook_file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return render_settings(request, error="Выберите JSON-файл ранбука", status_code=400)
    try:
        if Path(upload.filename).suffix.lower() != ".json":
            raise ValueError("Поддерживается файл runbook.json")
        content = await upload.read(runbook.MAX_FILE_SIZE + 1)
        if len(content) > runbook.MAX_FILE_SIZE:
            raise ValueError("Файл ранбука превышает 256 КБ")
        count = runbook.import_store(content.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return render_settings(request, error=str(error), status_code=400)
    finally:
        await upload.close()
    return RedirectResponse(f"/settings?runbook_imported={count}", status_code=303)


@app.get("/settings/runbook/export")
async def settings_export_runbook():
    if runbook_feature_disabled():
        raise HTTPException(status_code=404, detail="Ранбук выключен")
    return Response(
        content=runbook.export_store(),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="runbook.json"'},
    )


@app.post("/analyze")
async def analyze(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    partial = wants_fragment(request)

    product = form_text(form_data, "product", "recording")
    ticket_text = form_text(form_data, "ticket_text")
    corrections = {
        field_name: form_text(form_data, f"override_{field_name}")
        for field_name, _label in CORRECTION_FIELDS
    }
    picker_value = form_text(form_data, "override_event_datetime_picker")
    corrections["event_datetime_picker"] = picker_value
    form = {
        "product": product,
        "window": form_text(form_data, "window", "60"),
        "ticket_text": ticket_text,
        "corrections": corrections,
    }

    try:
        if not ticket_text:
            raise ValueError("Вставьте текст заявки")
        if len(ticket_text) > MAX_TICKET_LENGTH:
            raise ValueError("Текст заявки превышает 200 000 символов")
        window = parse_window(form_data)
        modules = validate_product(product)
        form["dynamic_product"] = is_managed(product)
        if picker_value:
            corrections["event_datetime"] = normalize_datetime_picker(picker_value)
        effective_text = build_corrected_text(ticket_text, corrections)
        if is_managed(product):
            result = run_dynamic_ticket(
                ticket_text,
                product,
                "number",
                window,
                parse_text=effective_text,
            )
        else:
            result = run_ticket(
                ticket_text,
                open_arg=",".join(modules),
                window=window,
                parse_text=effective_text,
            )
    except (OSError, ValueError) as error:
        return render_index(
            request,
            form=form,
            error=str(error),
            incident_key=form_text(form_data, "incident_key"),
            operation_id=form_text(form_data, "operation_id"),
            status_code=400,
            partial=partial,
        )

    return await _show_diagnosis(
        request, form_data, result.ctx,
        form=form,
        result=result_view(result, "Первичная диагностика", product=product),
        effective_ticket_text=effective_text,
        reference_hints=reference_codes.find_codes(effective_text),
        has_uuid_level=has_uuid_sources(product) or product == "recording",
        partial=partial,
    )


@app.post("/secondary")
async def secondary(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    partial = wants_fragment(request)

    product = form_text(form_data, "product", "recording")
    effective_text = form_text(form_data, "effective_ticket_text")
    call_uuid = form_text(form_data, "call_uuid")
    mode = form_text(form_data, "secondary_mode", "mgw")
    form = {
        "product": product,
        "window": form_text(form_data, "window", "60"),
        "ticket_text": form_text(form_data, "original_ticket") or effective_text,
        "corrections": {
            name: form_text(form_data, f"override_{name}") for name, _ in CORRECTION_FIELDS
        },
        "dynamic_product": False,
    }

    if form_text(form_data, "original_ticket"):
        effective_text = build_corrected_text(form["ticket_text"], form["corrections"])
    primary_result = None
    try:
        if not effective_text or len(effective_text) > MAX_TICKET_LENGTH:
            raise ValueError("Текст заявки отсутствует или слишком велик")
        window = parse_window(form_data)
        primary_modules = validate_product(product)
        form["dynamic_product"] = is_managed(product)
        if is_managed(product):
            if not has_uuid_sources(product):
                raise ValueError("Для этого продукта не настроен поиск по UUID")
            primary_result = run_dynamic_ticket(
                effective_text,
                product,
                "number",
                window,
            )
            secondary_result = run_dynamic_ticket(
                effective_text,
                product,
                "uuid",
                window,
                call_uuid=call_uuid,
            )
        else:
            if product != "recording":
                raise ValueError("Вторичная UUID-диагностика доступна только для продукта «Запись»")
            if mode not in SECONDARY_MODULES:
                raise ValueError("Неизвестный режим вторичной диагностики")
            primary_result = run_ticket(
                effective_text,
                open_arg=",".join(primary_modules),
                window=window,
            )
            secondary_result = run_ticket(
                effective_text,
                open_arg=",".join(SECONDARY_MODULES[mode]),
                window=window,
                call_uuid=call_uuid,
            )
    except (OSError, ValueError) as error:
        return render_index(
            request,
            form=form,
            result=(
                result_view(primary_result, "Первичная диагностика", product=product)
                if primary_result
                else None
            ),
            error=str(error),
            effective_ticket_text=effective_text,
            secondary_form={"call_uuid": call_uuid, "mode": mode},
            has_uuid_level=has_uuid_sources(product) or product == "recording",
            incident_key=form_text(form_data, "incident_key"),
            operation_id=form_text(form_data, "operation_id"),
            status_code=400,
            partial=partial,
        )

    return await _show_diagnosis(
        request, form_data, primary_result.ctx,
        form=form,
        result=result_view(primary_result, "Первичная диагностика", product=product),
        secondary_result=result_view(
            secondary_result, "Вторичная диагностика по UUID", product=product
        ),
        effective_ticket_text=effective_text,
        reference_hints=reference_codes.find_codes(effective_text),
        secondary_form={"call_uuid": call_uuid, "mode": mode},
        has_uuid_level=has_uuid_sources(product) or product == "recording",
        partial=partial,
    )


def history_open_arg(product):
    """Сервисы продукта для истории звонков: динамические блоки или статика."""
    if product not in available_products():
        raise ValueError("Неизвестный продукт")
    if is_managed(product):
        blocks = list_sources(product=product, level="number", enabled_only=True)
        return ",".join(source["id"] for source in blocks)
    return ",".join(resolve_product_modules(product))


CALL_HISTORY_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
CALL_HISTORY_WEEKDAYS = (
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
)


def _call_day_label(started_at):
    return (
        f"{started_at.day} {CALL_HISTORY_MONTHS[started_at.month - 1]} "
        f"{started_at.year} · {CALL_HISTORY_WEEKDAYS[started_at.weekday()]}"
    )


def calls_result_view(result):
    """Вид результата истории звонков: сводка и ссылки по каждому звонку."""
    platforms = service_platforms()
    titles = {
        key: service["title"] for key, service in available_services().items()
    }
    warnings = []
    for warning in result.warnings:
        if warning not in warnings:
            warnings.append(warning)

    calls_view = []
    for entry in result.entries:
        calls_view.append(
            {
                "day": _call_day_label(entry.call.started_at),
                "time": f"{entry.call.started_at:%d.%m.%Y %H:%M:%S}",
                "direction": entry.call.direction,
                "title": call_history.call_title(entry.call),
                "badges": call_history.call_badges(entry.call),
                "services": [
                    {
                        "key": module_name,
                        "title": titles.get(
                            module_name, MODULE_TITLES.get(module_name, module_name)
                        ),
                        "platform": platforms.get(module_name),
                        "links": links,
                    }
                    for module_name, links in entry.links_by_module.items()
                ],
                "warnings": entry.errors,
            }
        )

    return {
        "title": "История звонков из баланса",
        "status": result.status,
        "status_title": {
            "success": "Готово",
            "failed": "Нужна проверка",
        }.get(result.status, result.status),
        "msisdn": result.msisdn,
        "total_calls": result.total_calls,
        "shown": len(result.entries),
        "truncated": result.truncated,
        "calls": calls_view,
        "warnings": warnings,
    }


@app.post("/call-history")
async def call_history_route(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    partial = wants_fragment(request)

    calls_form = {
        "product": form_text(form_data, "product", "calls"),
        "window": form_text(form_data, "window", "60"),
        "msisdn": form_text(form_data, "msisdn"),
        "history_text": form_text(form_data, "history_text"),
    }

    try:
        if not calls_form["history_text"]:
            raise ValueError("Вставьте историю звонков из истории баланса")
        if len(calls_form["history_text"]) > MAX_TICKET_LENGTH:
            raise ValueError("История звонков превышает 200 000 символов")
        window = parse_window(form_data)
        open_arg = history_open_arg(calls_form["product"])
        if not open_arg:
            raise ValueError(
                f"Для продукта «{product_title(calls_form['product'])}» "
                "пока нет настроенных сервисов"
            )
        result = run_call_history(
            calls_form["history_text"],
            msisdn=calls_form["msisdn"] or None,
            open_arg=open_arg,
            window=window,
            max_calls=configured_call_history_max_calls(),
        )
    except (OSError, ValueError) as error:
        return render_index(
            request,
            calls_form=calls_form,
            error=str(error),
            status_code=400,
            partial=partial,
        )

    return render_index(
        request,
        calls_form=calls_form,
        calls_result=calls_result_view(result),
        partial=partial,
    )


@app.post("/batch")
async def batch(request: Request):
    form_data = await request.form()
    validate_csrf(form_data)
    upload = form_data.get("table_file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return render_index(request, error="Выберите таблицу для обработки", status_code=400)

    suffix = Path(upload.filename).suffix.lower()
    if suffix not in ALLOWED_TABLE_SUFFIXES:
        await upload.close()
        return render_index(
            request,
            error="Поддерживаются файлы XLSX, XLSM, CSV и TSV",
            status_code=400,
        )

    temp_dir = Path(tempfile.mkdtemp(prefix="l2tool-web-"))
    input_path = temp_dir / f"input{suffix}"
    output_path = temp_dir / "result.cleaned.xlsx"

    try:
        content = await upload.read(MAX_UPLOAD_SIZE + 1)
        if len(content) > MAX_UPLOAD_SIZE:
            raise ValueError("Файл превышает допустимый размер 25 МБ")
        file_descriptor = os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(file_descriptor, "wb") as destination:
            destination.write(content)
        process_table(input_path, output_path)
    except (OSError, TableFormatError, ValueError) as error:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return render_index(request, error=str(error), status_code=400)
    finally:
        await upload.close()

    download_stem = Path(upload.filename).stem[:80] or "lost-calls"
    return FileResponse(
        output_path,
        filename=f"{download_stem}.cleaned.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True),
    )


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


def main():
    parser = argparse.ArgumentParser(description="Локальный веб-интерфейс l2tool")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if not 1 <= args.port <= 65535:
        parser.error("--port должен быть в диапазоне 1..65535")

    url = f"http://127.0.0.1:{args.port}"
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


register_case_calls(
    app, db_path=lambda: INCIDENT_DB, render_case=render_case, validate_csrf=validate_csrf,
    history_open_arg=history_open_arg, products=product_options, sign_preview=_draft_signature,
)
app.include_router(case_material_routes.make_router(
    get_db=lambda: INCIDENT_DB, validate_csrf=validate_csrf, render_case=render_case,
))
app.include_router(case_log_routes.make_router(
    get_db=lambda: INCIDENT_DB, validate_csrf=validate_csrf, render_case=render_case,
))

if __name__ == "__main__":
    main()

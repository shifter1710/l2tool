"""Case-scoped call import, diagnostic links, and legacy original download."""

import json
import secrets
import sqlite3
from urllib.parse import parse_qs

from fastapi import HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from core import call_history, case_call_history, case_materials, case_rtp, incident_store, runner
from core.url_guard import find_url_secrets, validate_external_url
from modules import find_call_in_logs


def register_case_calls(
    app, *, db_path, render_case, validate_csrf, history_open_arg, sign_preview, products=None
):
    def get_context(case):
        return case_call_history.context(case["runs"], products() if products else None)

    def get_case(key):
        try:
            case = incident_store.details(db_path(), key)
        except (OSError, sqlite3.Error, ValueError) as error:
            raise HTTPException(503, "Не удалось открыть инцидент.") from error
        if not case:
            raise HTTPException(404, "Инцидент не найден.")
        return case

    def redirect(case):
        return RedirectResponse(f"/?case={case['id']}#case-call-history", status_code=303)

    def preview_token(case_id, ctx, text):
        return sign_preview(json.dumps([
            "call-history", case_id, ctx.product, ctx.client, ctx.window,
            [[a.isoformat(), b.isoformat()] for a, b in ctx.periods],
            case_call_history.normalize(text),
        ]))

    @app.post("/incidents/call-history")
    async def import_case_calls(request: Request):
        async with request.form(
            max_files=1, max_fields=8, max_part_size=case_call_history.MAX_BYTES
        ) as form:
            validate_csrf(form)
            case = await run_in_threadpool(get_case, str(form.get("inc", "")))
            pasted = form.get("history")
            pasted = pasted if isinstance(pasted, str) else ""
            file = form.get("file")
            try:
                if isinstance(file, UploadFile) and file.filename:
                    if pasted.strip():
                        raise ValueError(
                            "Вставьте текст или выберите файл, затем повторите импорт."
                        )
                    data = await file.read(case_call_history.MAX_BYTES + 1)
                    if len(data) > case_call_history.MAX_BYTES:
                        raise ValueError("Файл больше 1 МиБ.")
                    try:
                        pasted = data.decode("utf-8-sig")
                    except UnicodeError as error:
                        raise ValueError("Выберите текстовый файл в UTF-8.") from error
                ctx = await run_in_threadpool(get_context, case)
                mode = form.get("mode")
                if mode == "preview":
                    preview = await run_in_threadpool(
                        case_call_history.preview, db_path(), case["id"], pasted, ctx
                    )
                    return await run_in_threadpool(
                        render_case, request, case,
                        calls_input=pasted, calls_preview=preview,
                        calls_preview_token=preview_token(case["id"], ctx, pasted),
                    )
                if mode == "commit":
                    token = form.get("preview_token")
                    expected = preview_token(case["id"], ctx, pasted)
                    if not isinstance(token, str) or not secrets.compare_digest(
                        token.encode(), expected.encode()
                    ):
                        raise case_call_history.ChangedContext(
                            "Контекст или текст изменился. Разберите звонки заново."
                        )
                imported = await run_in_threadpool(
                    case_call_history.add, db_path(), case["id"], pasted, ctx,
                    check_context=mode == "commit", products=products() if products else None,
                )
            except case_call_history.ChangedContext as error:
                return await run_in_threadpool(
                    render_case, request, case["id"], status_code=409,
                    calls_error=str(error), calls_input=pasted,
                )
            except ValueError as error:
                return await run_in_threadpool(
                    render_case,
                    request,
                    case,
                    status_code=400,
                    calls_error=str(error),
                    calls_input=pasted,
                )
            except (OSError, sqlite3.Error):
                return await run_in_threadpool(
                    render_case,
                    request,
                    case,
                    status_code=503,
                    calls_error="Не удалось обработать историю звонков. Повторите импорт.",
                    calls_input=pasted,
                )
        if not imported:
            return await run_in_threadpool(
                render_case, request, case["id"], calls_notice="Эта выгрузка уже есть в кейсе."
            )
        return redirect(case)

    @app.get("/incidents/call-history/{import_id}/calls/{index}")
    def case_call_links(request: Request, import_id: int, index: int, inc: str = ""):
        case = get_case(inc)
        call = case_call_history.read_call(db_path(), case["id"], import_id, index)
        if call is None:
            raise HTTPException(404, "Звонок не найден в инциденте.")
        rtp_available, rtp_report = False, None
        if case_call_history.rtp_eligible(call):
            rtp_available = case_rtp.analyzer_root() is not None
            try:
                rtp_report = case_rtp.read_report(db_path(), case["id"], import_id, index)
            except (OSError, sqlite3.Error, ValueError) as error:
                raise HTTPException(503, "Не удалось открыть RTP-отчёт.") from error
        context = get_context(case)
        warnings, links = [], []
        if context.missing:
            warnings.append(f"Уточните данные кейса: {', '.join(context.missing)}.")
        else:
            ctx = call_history.call_context(call, context.client, context.window)
            services = runner.available_services()
            result = {}
            try:
                selected = runner.resolve_modules(
                    history_open_arg(context.product), services=services
                )
                result, warnings = runner.build_links(ctx, selected, services=services)
            except ValueError as error:
                warnings.append(str(error))
            warnings.extend(runner.format_loki_retention_warning(ctx))
            if "zapis" not in result:
                try:
                    result = {"zapis": find_call_in_logs.build(ctx), **result}
                except ValueError as error:
                    warnings.append(str(error))
            for source, urls in result.items():
                title = (
                    "FindCallInLogs"
                    if source == "zapis"
                    else services.get(source, {}).get("title", source)
                )
                for url in urls:
                    try:
                        if validate_external_url(url) and not find_url_secrets(url):
                            links.append(
                                {
                                    "title": title,
                                    "url": url,
                                    "window": case_materials.search_window(url),
                                }
                            )
                    except ValueError:
                        continue
        response = render_case(
            request,
            case,
            call_selected={
                "title": f"{call.started_at:%d.%m.%Y %H:%M:%S} · {call_history.call_title(call)}",
                "links": links,
                "warnings": warnings,
                "import_id": import_id,
                "call_index": index,
                "rtp_available": rtp_available,
                "rtp_report": rtp_report,
            },
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/incidents/call-history/{import_id}/calls/{index}/rtp")
    async def case_call_rtp(request: Request, import_id: int, index: int, inc: str = ""):
        case = await run_in_threadpool(get_case, inc)
        try:
            call = await run_in_threadpool(
                case_call_history.read_call, db_path(), case["id"], import_id, index,
            )
        except (OSError, sqlite3.Error, ValueError) as error:
            raise HTTPException(503, "Не удалось открыть звонок.") from error
        if call is None:
            raise HTTPException(404, "Звонок не найден в инциденте.")
        if not case_call_history.rtp_eligible(call):
            raise HTTPException(403, "Звонок не допущен к RTP-анализу.")
        content_type = request.headers.get("content-type", "").split(";", 1)[0]
        if content_type != "application/x-www-form-urlencoded":
            raise HTTPException(415, "Ожидается форма RTP-анализа.")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > case_rtp.MAX_INPUT * 3 + 1024:
                raise HTTPException(413, "Размер JSON превышает 1 МиБ.")
            body.extend(chunk)
        try:
            fields = parse_qs(
                body.decode("ascii"), strict_parsing=True, errors="strict", max_num_fields=4,
            )
            if set(fields) != {"rtp_json", "csrf_token"} or any(
                len(values) != 1 for values in fields.values()
            ):
                raise ValueError
            raw = fields["rtp_json"][0].encode("utf-8")
        except (UnicodeError, ValueError) as error:
            raise HTTPException(400, "Проверьте форму RTP-анализа.") from error
        validate_csrf({"csrf_token": fields["csrf_token"][0]})
        if len(raw) > case_rtp.MAX_INPUT:
            raise HTTPException(413, "Размер JSON превышает 1 МиБ.")
        try:
            report = await run_in_threadpool(case_rtp.analyze, raw)
            await run_in_threadpool(
                case_rtp.save_report, db_path(), case["id"], import_id, index, call, report,
            )
        except case_rtp.InvalidInput as error:
            raise HTTPException(
                400, "Укажите корректный JSON-объект со статистикой RTPengine.",
            ) from error
        except case_rtp.CallChanged as error:
            raise HTTPException(409, "Звонок изменился. Откройте его заново.") from error
        except (case_rtp.NotAvailable, OSError, sqlite3.Error, ValueError) as error:
            raise HTTPException(503, "RTP-анализатор недоступен.") from error
        return RedirectResponse(
            f"/incidents/call-history/{import_id}/calls/{index}?inc={case['id']}#case-rtp",
            status_code=303, headers={"Cache-Control": "no-store"},
        )

    @app.get("/incidents/call-history/{import_id}")
    def case_call_original(import_id: int, inc: str = ""):
        case = get_case(inc)
        original = case_call_history.read_original(db_path(), case["id"], import_id)
        if original is None:
            raise HTTPException(404, "Исходная выгрузка не найдена в инциденте.")
        return PlainTextResponse(
            original,
            headers={
                "Content-Disposition": 'attachment; filename="calls.txt"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/incidents/call-history/{import_id}/delete")
    async def delete_case_calls(request: Request, import_id: int):
        form = await request.form()
        validate_csrf(form)
        case = await run_in_threadpool(get_case, str(form.get("inc", "")))
        try:
            deleted = await run_in_threadpool(
                case_call_history.remove, db_path(), case["id"], import_id
            )
        except ValueError as error:
            return await run_in_threadpool(
                render_case, request, case, status_code=409, calls_error=str(error)
            )
        except (OSError, sqlite3.Error) as error:
            raise HTTPException(503, "Не удалось удалить выгрузку.") from error
        if not deleted:
            raise HTTPException(404, "Выгрузка не найдена в инциденте.")
        return redirect(case)

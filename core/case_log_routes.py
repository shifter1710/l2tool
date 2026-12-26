"""Case-scoped upload, reassignment, and plain-text access to stored logs."""

import asyncio
import re
import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from core import case_hints, case_logs, case_materials, case_privacy

_MAX_REQUEST = (case_logs.MAX_FILES + 1) * case_logs.MAX_BYTES + 128 * 1024
_FIELDS = ("source", "source_link", "call_ref", "note")


def _text(form, name):
    value = form.get(name, "")
    return value if isinstance(value, str) else ""


def _limited_request(request):
    """Stop oversized multipart streams before spooling their entire bodies."""
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > _MAX_REQUEST:
            raise MultiPartException("Суммарный размер запроса превышает лимит загрузки.")
        return message

    return Request(request.scope, receive=receive)


def make_router(get_db, validate_csrf, render_case):
    router = APIRouter()

    def redirect(case_id, fields, anchor="case-logs"):
        call_ref = fields.get("call_ref", "")
        if fields.get("view_ref") and call_ref:
            # Successful writes have already checked both parts against this case.
            import_id, call_index = map(int, call_ref.split(":"))
            url = f"/incidents/call-history/{import_id}/calls/{call_index}?inc={case_id}"
        else:
            url = f"/?case={case_id}"
        return RedirectResponse(f"{url}#{anchor}", status_code=303)

    def rejected(request, case_id, errors, inputs, status_code=400):
        return render_case(
            request, case_id, log_errors=errors, log_input=inputs, status_code=status_code,
        )

    @router.post("/incidents/{case_id}/logs")
    async def upload(request: Request, case_id: str):
        limited = _limited_request(request)
        errors, logs = [], []
        fields, excerpt = {}, ""
        try:
            async with limited.form(
                max_files=case_logs.MAX_FILES, max_fields=12, max_part_size=_MAX_REQUEST,
            ) as form:
                validate_csrf(form)
                fields = {name: _text(form, name) for name in (*_FIELDS, "view_ref")}
                excerpt = _text(form, "excerpt")
                if excerpt.strip():
                    try:
                        logs.append(case_logs.from_paste(excerpt))
                    except ValueError as exc:
                        errors.append({"name": "Вставленный текст", "message": str(exc)})
                for file in form.getlist("files"):
                    if not isinstance(file, UploadFile) or not file.filename:
                        continue
                    data = await file.read(case_logs.MAX_BYTES + 1)
                    try:
                        logs.append(case_logs.from_upload(file.filename, data))
                    except ValueError as exc:
                        errors.append({
                            "name": case_logs.filename_label(file.filename) or "Файл",
                            "message": str(exc),
                        })
        except StarletteHTTPException as exc:
            is_multipart = "multipart" in request.headers.get("content-type", "").lower()
            if not is_multipart or exc.status_code != 400:
                raise
            return await run_in_threadpool(
                rejected, request, case_id,
                [{"name": "Загрузка", "message": "Проверьте размер и число файлов."}], {},
            )
        if not logs and not errors:
            errors.append({"name": "Лог", "message": "Вставьте текст или выберите файлы."})
        if logs:
            try:
                await run_in_threadpool(case_logs.add, get_db(), case_id, fields, logs)
            except case_materials.MissingResource as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                errors.append({"name": "Привязка", "message": str(exc)})
            except (OSError, sqlite3.Error):
                errors.append({"name": "Лог", "message": "Не удалось сохранить логи. Повторите."})
                return await run_in_threadpool(
                    rejected, request, case_id, errors, {**fields, "excerpt": excerpt}, 503,
                )
            else:
                if errors and any(item[0] == "" for item in logs):
                    excerpt = ""
        if errors:
            return await run_in_threadpool(
                rejected, request, case_id, errors, {**fields, "excerpt": excerpt},
            )
        return redirect(case_id, fields)

    @router.post("/incidents/{case_id}/logs/{log_id}/binding")
    async def rebind(request: Request, case_id: str, log_id: int):
        async with _limited_request(request).form(max_fields=12, max_part_size=32768) as form:
            validate_csrf(form)
            fields = {name: _text(form, name) for name in (*_FIELDS, "view_ref")}
        try:
            await run_in_threadpool(case_logs.rebind, get_db(), case_id, log_id, fields)
        except case_materials.MissingResource as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            return await run_in_threadpool(
                rejected, request, case_id,
                [{"name": "Привязка", "message": str(exc)}], {**fields, "binding_id": log_id},
            )
        except (OSError, sqlite3.Error):
            return await run_in_threadpool(
                rejected, request, case_id,
                [{"name": "Привязка", "message": "Не удалось сохранить привязку. Повторите."}],
                {**fields, "binding_id": log_id}, 503,
            )
        anchor = f"case-log-{log_id}" if fields["view_ref"] else "case-logs"
        return redirect(case_id, fields, anchor)

    @router.get("/incidents/{case_id}/logs/{log_id}/original")
    def original(case_id: str, log_id: int):
        try:
            item = case_materials.read_material(get_db(), case_id, log_id)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HTTPException(503, "Не удалось открыть лог.") from exc
        if not item or item["kind"] != "log":
            raise HTTPException(404, "Лог не найден.")
        return PlainTextResponse(item["excerpt"], headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        })

    @router.get("/incidents/{case_id}/logs/{log_id}/sanitized")
    def sanitized(case_id: str, log_id: int):
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        try:
            text = case_privacy.sanitized_log(get_db(), case_id, log_id)
            return PlainTextResponse(text, headers={**headers, "X-L2Tool-Privacy": "verified"})
        except case_materials.MissingResource:
            return PlainTextResponse("Лог не найден.", status_code=404, headers=headers)
        except Exception:
            # Never include scanner diagnostics, paths, or exception data in responses.
            return PlainTextResponse("Проверка не пройдена.", status_code=503, headers=headers)

    @router.post("/incidents/{case_id}/logs/{log_id}/hint")
    async def hint(request: Request, case_id: str, log_id: int):
        async with request.form() as form:
            validate_csrf(form)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        config = case_hints.settings()
        if not config:
            return PlainTextResponse("Локальная модель не настроена.", 503, headers)
        try:
            text = await run_in_threadpool(case_privacy.sanitized_log, get_db(), case_id, log_id)
        except case_materials.MissingResource:
            return PlainTextResponse("Лог не найден.", 404, headers)
        except Exception:
            return PlainTextResponse(
                "Проверка обезличивания не пройдена. Запрос модели не отправлен.", 503, headers,
            )
        try:
            result = await asyncio.wait_for(
                run_in_threadpool(case_hints.recommend, config, text), case_hints.TIMEOUT_SECONDS,
            )
            return PlainTextResponse(result, 200, headers)
        except (TimeoutError, asyncio.TimeoutError):
            return PlainTextResponse(
                "Истекло время ожидания локальной модели. Попробуйте ещё раз.", 504, headers,
            )
        except Exception:
            return PlainTextResponse(
                "Локальная модель недоступна или вернула ошибку. Проверьте сервер и модель.",
                502, headers,
            )

    @router.get("/incidents/{case_id}/export")
    def export(request: Request, case_id: str, revision: str | None = None,
               format: str | None = None):
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        params = request.query_params
        logs = params.getlist("log")
        mode = params.get("mode", "full")
        if (set(params) - {"mode", "log", "format", "revision"}
                or any(len(params.getlist(k)) > 1 for k in ("mode", "format", "revision"))
                or mode not in {"full", "partial"} or bool(logs) != (mode == "partial")
                or len(set(logs)) != len(logs)
                or any(not re.fullmatch(r"[1-9][0-9]{0,18}", item) for item in logs)
                or (revision is not None and not re.fullmatch(r"[a-f0-9]{64}", revision))
                or (format is not None and (format not in {"md", "txt"} or revision is None))):
            return PlainTextResponse("Некорректный запрос.", status_code=400, headers=headers)
        try:
            result = case_privacy.export_history(
                get_db(), case_id, revision, selected=set(map(int, logs)) if logs else None,
            )
        except case_privacy.StaleExport:
            return PlainTextResponse(
                "Сформируйте предпросмотр заново.", status_code=409, headers=headers,
            )
        except case_materials.MissingResource:
            return PlainTextResponse("Инцидент не найден.", status_code=404, headers=headers)
        except Exception:
            return PlainTextResponse("Проверка не пройдена.", status_code=503, headers=headers)
        headers["X-L2Tool-Privacy"] = "verified"
        if format:
            name = "incident-partial" if logs else "incident"
            headers["Content-Disposition"] = f'attachment; filename="{name}.{format}"'
            return Response(result["text"], media_type="text/plain", headers=headers)
        return JSONResponse(result, headers=headers)

    return router

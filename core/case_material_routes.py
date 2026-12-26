"""Case-scoped HTTP operations for checks and materials."""

import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from core import case_materials as materials
from core import incident_store


def _text(form, name):
    value = form.get(name, "")
    return value if isinstance(value, str) else ""


def _id(form, name):
    value = _text(form, name)
    if not value:
        return None
    if (
        not value.isascii() or not value.isdecimal() or len(value) > 19
        or not 1 <= int(value) <= (1 << 63) - 1
    ):
        raise ValueError("Неверный номер записи.")
    return int(value)


def make_router(get_db, validate_csrf, render_case):
    router = APIRouter()

    def save(request, case_id, action, values, function, *args, **kwargs):
        try:
            function(get_db(), case_id, *args, **kwargs)
        except materials.MissingResource as exc:
            raise HTTPException(404, str(exc)) from exc
        except incident_store.DuplicateIncident as exc:
            return render_case(
                request, case_id, materials_error=str(exc), materials_candidates=exc.cases,
                materials_input={"action": action, **values}, status_code=409,
            )
        except (ValueError, sqlite3.Error, OSError) as exc:
            invalid = isinstance(exc, ValueError)
            return render_case(
                request, case_id,
                materials_error=str(exc) if invalid else "Не удалось выполнить запись. Повторите.",
                materials_input={"action": action, **values}, status_code=400 if invalid else 503,
            )
        return RedirectResponse(f"/?case={case_id}#case-materials", status_code=303)

    @router.post("/incidents/{case_id}/inc")
    async def bind(request: Request, case_id: str):
        form = await request.form()
        validate_csrf(form)
        inc = _text(form, "inc")
        return await run_in_threadpool(
            save, request, case_id, "inc", {"inc": inc},
            materials.bind_inc, inc, separate=_text(form, "separate") == "1",
        )

    @router.post("/incidents/{case_id}/check")
    async def check(request: Request, case_id: str):
        form = await request.form()
        validate_csrf(form)
        names = ("source", "source_link", "search_window", "status", "note", "uuid", "import_id")
        fields = {name: _text(form, name) for name in names}
        try:
            import_id = _id(form, "import_id")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return await run_in_threadpool(
            save, request, case_id, "check", fields, materials.add_check, fields, import_id,
        )

    @router.post("/incidents/{case_id}/material")
    async def material(request: Request, case_id: str):
        async with request.form() as form:
            validate_csrf(form)
            try:
                check_id = _id(form, "check_id")
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            caption = _text(form, "caption")
            excerpt = _text(form, "excerpt")
            image = form.get("image")
            data = (
                await image.read(materials.MAX_IMAGE_BYTES + 1)
                if isinstance(image, UploadFile) and image.filename else None
            )
        return await run_in_threadpool(
            save, request, case_id, "material",
            {"caption": caption, "excerpt": excerpt, "check_id": check_id},
            materials.add_material, check_id, caption=caption, excerpt=excerpt, data=data,
        )

    def deliver(case_id, attachment_id, *, check_id=None, kind=None):
        try:
            item = materials.read_material(get_db(), case_id, attachment_id)
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise HTTPException(503, "Не удалось открыть вложение.") from exc
        if (
            not item or (check_id is not None and item["check_id"] != check_id)
            or (kind and item["kind"] != kind)
        ):
            raise HTTPException(404, "Материал не найден.")
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if item["kind"] == "image":
            return Response(item["image"], media_type="image/webp", headers=headers)
        return PlainTextResponse(item["excerpt"], headers=headers)

    @router.get("/incidents/{case_id}/materials/{attachment_id}")
    def resource(case_id: str, attachment_id: int):
        return deliver(case_id, attachment_id)

    def legacy_case(inc):
        try:
            incident = incident_store.details(get_db(), inc)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise HTTPException(503, "Не удалось открыть вложение.") from exc
        if not incident:
            raise HTTPException(404, "Материал не найден.")
        return incident["id"]

    @router.get("/incidents/log/{attachment_id}")
    def legacy_log(attachment_id: int, inc: str = ""):
        return deliver(legacy_case(inc), attachment_id, kind="log")

    @router.get("/incidents/check/{check_id}/attachment/{attachment_id}/image")
    def legacy_image(check_id: int, attachment_id: int, inc: str = ""):
        return deliver(legacy_case(inc), attachment_id, check_id=check_id, kind="image")

    return router

"""One read-only incident snapshot and one isolated, in-memory privacy check."""

import csv
import hmac
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from core import case_call_history, case_logs, case_materials, incident_store, privacy_worker

_MAX_BYTES = 16 * 1024 * 1024
_SLOTS = threading.BoundedSemaphore(2)
_REVISION_KEY = secrets.token_bytes(32)


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _without_links(value):
    if isinstance(value, dict):
        return {
            key: _without_links(item) for key, item in value.items()
            if key.casefold() not in {"links", "link", "source_link", "url", "filename"}
        }
    if isinstance(value, list):
        return [_without_links(item) for item in value]
    return value


def _csv_as_json(text):
    # Preserve the association between each column name and its sensitive values.
    dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
    rows = csv.reader(io.StringIO(text, newline=""), dialect, strict=True)
    keys = [key.strip() for key in next(rows, [])]
    if not 2 <= len(keys) <= 256 or not all(keys) or len(set(keys)) != len(keys):
        raise ValueError
    if not all(_COLUMN.fullmatch(key) for key in keys):
        raise ValueError
    records = []
    size = 0
    for row in rows:
        if not row:
            continue
        record = _json(dict(zip(keys, row, strict=True)))
        size += len(record.encode()) + 1
        if size > _MAX_BYTES:
            raise ValueError
        records.append(record)
    if not records:
        raise ValueError
    return "[" + ",".join(records) + "]"


# A pasted table may be stored as text or as a legacy check excerpt. Never
# scan credential values independently of their column headers. Reject mixed
# log/table fragments and ambiguous headers rather than guessing a delimiter.
_COLUMN = re.compile(r"[\w .-]+|@timestamp")
_SENSITIVE_COLUMN = re.compile(
    r"(?i)password|passwd|pwd|token|secret|credential|cookie|jwt|auth|key|пароль|токен"
)


# These headers can make an otherwise harmless-looking column sensitive.
_PROSE_SENSITIVE_COLUMN = re.compile(
    r"(?i)(?:password|passwd|pwd|token|secret|credential|cookie|jwt|auth(?:orization)?|key"
    r"|(?:api|access|id|client|session|refresh|auth|private)[ _.-]?(?:key|token|secret|id)"
    r"|phone(?:[ _.-]?number)?|msisdn|caller|callee|(?:remote|service|mobile|home)[ _.-]?phone"
    r"|(?:call|record(?:ing)?|request|trace|span)[ _.-]?id|imsi|uuid"
    r"|(?:first|last|full|middle|remote)[ _.-]?name|name|surname|fio|email|address"
    r"|имя|фио|отчество|фамилия|адрес|телефон|номер|пароль|токен|секрет|ключ)"
)


def _looks_like_table(text, *, prose=False):
    first = True
    table = False
    for line in text.splitlines():
        if not line.strip():
            continue
        if any(delimiter in line for delimiter in ",;\t|"):
            cells = [part.strip(" \ufeff\"'") for part in re.split(r"[,;\t|]", line)]
            if prose:
                if any(_PROSE_SENSITIVE_COLUMN.fullmatch(cell) for cell in cells):
                    # Narrative fields are not a supported channel for sensitive tables.
                    raise ValueError
            elif first and all(_COLUMN.fullmatch(cell) for cell in cells):
                table = True
            elif any(_SENSITIVE_COLUMN.search(cell) and ":" not in cell and "=" not in cell
                     for cell in cells):
                raise ValueError
        first = False
    return table


def _body(text, kind, *, prose=False):
    text = text.removeprefix("\ufeff")
    if not text.strip() or "\0" in text:
        raise ValueError
    if kind == "csv":
        return _csv_as_json(text)
    if kind == "json":
        return _json(json.loads(text, object_pairs_hook=_unique))
    if kind not in {"text", "log"}:
        raise ValueError
    if ("\n" in text or "\r" in text) and _looks_like_table(text, prose=prose):
        return _csv_as_json(text.lstrip("\r\n"))
    return text


def _time(value):
    """Only offset-aware timestamps are eligible for chronological sorting."""
    if not isinstance(value, str):
        return ""
    try:
        dt = datetime.fromisoformat(value)
        if dt.utcoffset() is None:
            return ""
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        return ""


def _entries(conn, case_id):
    """Yield section, label, sort time, owning log ID, body flag and text."""
    tables = incident_store._tables(conn)

    def rows(table, query):
        return conn.execute(query, (case_id,)) if table in tables else ()

    for table, query in (
        ("diagnostic_cases", "SELECT external_inc FROM diagnostic_cases WHERE id=?"),
        ("case_additional_inc", "SELECT inc FROM case_additional_inc WHERE case_id=?"),
    ):
        for (value,) in rows(table, query):
            if value:
                yield "Контекст", "Номер инцидента", "", None, False, value

    for idx, (payload, recorded) in enumerate(rows(
        "diagnostic_runs",
        "SELECT payload,recorded_at FROM diagnostic_runs WHERE case_id=? ORDER BY id",
    ), 1):
        data = json.loads(payload, object_pairs_hook=_unique)
        if not isinstance(data, dict):
            raise ValueError
        data = _without_links(data)
        form = data.get("form") or {}
        description = form.get("ticket_text", "")
        label = f"Сохранённая версия {idx}"
        if description:
            body = _body(description, "text", prose=True)
            yield "Описание", label, _time(recorded), None, False, body
        if "ticket_text" in form:
            data["form"] = {key: value for key, value in form.items() if key != "ticket_text"}
        result = {key: data.pop(key) for key in ("facts", "status", "status_code") if key in data}
        yield "Контекст", label, _time(recorded), None, False, _json(data)
        if result:
            yield "Итог", label, _time(recorded), None, False, _json(result)

    batches = {}
    rtp_reports = {}
    for import_id, call_index, recorded, report in rows(
        "case_rtp_reports",
        "SELECT import_id,call_index,recorded_at,report FROM case_rtp_reports WHERE case_id=?",
    ):
        rtp_reports[import_id, call_index] = recorded, report
    for batch, (import_id, payload, imported) in enumerate(rows(
        "case_call_imports",
        "SELECT id,parsed,imported_at FROM case_call_imports WHERE case_id=? ORDER BY id",
    ), 1):
        calls = json.loads(payload, object_pairs_hook=_unique)
        if not isinstance(calls, list):
            raise ValueError
        batches[import_id] = batch
        for index, call in enumerate(calls, 1):
            if not isinstance(call, dict):
                raise ValueError
            label = f"Импорт {batch}, звонок {index}"
            if _time(imported):
                label += f" · импорт {_time(imported)}"
            body = _json(_without_links(call))
            yield "Звонки", label, _time(call.get("timestamp")), None, False, body
            rtp = rtp_reports.get((import_id, index - 1))
            if rtp and case_call_history.rtp_eligible(case_call_history._deserialize(call)):
                recorded, report = rtp
                rtp_label = f"Сохранённый анализ · импорт {batch}, звонок {index}"
                yield "RTP", rtp_label, _time(recorded), None, False, report


    if "incident_checks" not in tables:
        return
    check_join, import_column = "", "NULL"
    if "case_import_checks" in tables:
        check_join = "LEFT JOIN case_import_checks b ON b.check_id=c.id AND b.case_id=c.incident"
        import_column = "b.import_id"
    checks = {}
    for idx, row in enumerate(conn.execute(
        f"""SELECT c.id,c.uuid,c.source,c.search_window,c.status,c.note,c.recorded_at,
        {import_column}
        FROM incident_checks c {check_join} WHERE c.incident=? ORDER BY c.id""", (case_id,),
    ), 1):
        check_id, uuid, source, window, status, note, recorded, import_id = row
        checks[check_id] = (idx, source)
        label = f"Сохранённая проверка {idx}"
        if import_id in batches:
            label += f" · импорт {batches[import_id]}"
        for title, value in (
            ("Идентификатор", f"callId={uuid}" if uuid else ""),
            ("Источник", source), ("Окно поиска", window), ("Статус", status), ("Заметка", note),
        ):
            if value:
                body = _body(value, "text", prose=True)
                yield "Проверки", f"{label} · {title}", _time(recorded), None, False, body

    if "incident_attachments" not in tables:
        return
    metadata, join = "'','','','text',NULL,NULL", ""
    if "case_log_details" in tables:
        metadata = "d.source,d.note,d.filename,coalesce(d.format,'text'),d.import_id,d.call_index"
        join = case_logs._METADATA_JOIN
    query = f"""SELECT a.id,c.id,a.caption,a.excerpt,{metadata}
                FROM incident_attachments a JOIN incident_checks c ON c.id=a.check_id
                {join} WHERE c.incident=? AND a.kind='log' ORDER BY a.id"""
    for idx, row in enumerate(conn.execute(query, (case_id,)), 1):
        key, check, caption, text, source, note, filename, kind, import_id, call_index = row
        check_num, legacy_source = checks[check]
        label = f"Лог {idx} · проверка {check_num}"
        if import_id in batches and call_index is not None:
            label += f" · импорт {batches[import_id]}, звонок {call_index + 1}"
        for title, value in (
            ("Источник", source or legacy_source), ("Заметка", note),
            ("Подпись", caption if caption != filename else ""),
        ):
            if value:
                yield "Логи", f"{label} · {title}", "", key, False, _body(value, "text", prose=True)
        body_kind = "text" if kind == "json" and not filename else kind
        yield "Логи", label, "", key, True, _body(text, body_kind)


def _fields(conn, case_id):
    for _, _, _, owner, is_body, value in _entries(conn, case_id):
        yield owner if is_body else None, value


def _run_worker(payload):
    root = Path(os.environ.get("L2TOOL_SLP_ROOT", ""))
    if not root.is_absolute() or not (root / "src" / "leak_scanner.py").is_file():
        raise ValueError
    worker = Path(__file__).resolve().with_name("privacy_worker.py")
    run = subprocess.run(
        [sys.executable, "-I", "-B", str(worker), str(root)],
        input=_json(payload).encode(), stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=30, check=True,
    )
    return json.loads(run.stdout.decode())


def _verify(fields):
    result = _run_worker(fields)
    if not isinstance(result, list) or len(result) != len(fields):
        raise ValueError
    if any(not isinstance(item, str) or not item.strip() for item in result):
        raise ValueError
    privacy_worker.require_no_client_ids(fields, result)
    return result


def sanitized_log(path, case_id, log_id):
    if not _SLOTS.acquire(blocking=False):
        raise ValueError
    try:
        with incident_store._connect(path) as conn:
            version = conn.execute("PRAGMA data_version").fetchone()[0]
            fields, index, size = [], None, 0
            for key, text in _fields(conn, case_id):
                if key == log_id:
                    index = len(fields)
                size += len(text.encode()) + 1
                if size > _MAX_BYTES:
                    raise ValueError
                fields.append(text)
            if index is None:
                raise case_materials.MissingResource
            # Release the read lock during processing. data_version is comparable
            # only on this same connection and changes after any external commit.
            conn.commit()
            checked = _verify(fields)
            if version != conn.execute("PRAGMA data_version").fetchone()[0]:
                raise ValueError
            return checked[index]
    finally:
        _SLOTS.release()


class StaleExport(ValueError):
    pass


def _raw_revision(conn, case_id, signature):
    """Cover edits to excluded material fields without passing them to the worker."""
    tables = incident_store._tables(conn)
    reads = (
        ({"diagnostic_runs"},
         "SELECT id,payload FROM diagnostic_runs WHERE case_id=? ORDER BY id"),
        ({"case_call_imports"},
         "SELECT id,digest FROM case_call_imports WHERE case_id=? ORDER BY id"),
        ({"incident_checks"},
         "SELECT id,source_link FROM incident_checks WHERE incident=? ORDER BY id"),
        ({"case_log_details"},
         "SELECT * FROM case_log_details WHERE case_id=? ORDER BY attachment_id"),
        ({"incident_attachments", "incident_checks"},
         """SELECT a.id,a.kind,a.caption,a.excerpt,length(a.image) FROM incident_attachments a
            JOIN incident_checks c ON c.id=a.check_id WHERE c.incident=? ORDER BY a.id"""),
    )
    images = 0
    for required, sql in reads:
        if required <= tables:
            signature.update(sql.encode())
            for row in conn.execute(sql, (case_id,)):
                if "kind" in row.keys() and row["kind"] == "image":
                    images += 1
                signature.update(_json(tuple(row)).encode())
    return images


def export_history(path, case_id, expected=None, *, selected=None):
    if not Path(path).exists():
        raise case_materials.MissingResource
    if not _SLOTS.acquire(blocking=False):
        raise ValueError
    try:
        with incident_store._connect(path) as conn:
            version = conn.execute("PRAGMA data_version").fetchone()[0]
            case_materials._case(conn, case_id)
            records, size = [], 0
            log_ids = set()
            included = []
            for section, label, time, owner, is_body, value in _entries(conn, case_id):
                size += len(value.encode()) + len(label.encode()) + len(time) + 32
                if size > _MAX_BYTES:
                    raise ValueError
                records.append([section, label, time, value])
                if is_body:
                    log_ids.add(owner)
                if selected is not None:
                    included.append(owner in selected)
            if selected is not None and (not selected or not selected <= log_ids):
                raise case_materials.MissingResource
            signature = hmac.new(_REVISION_KEY, _json(case_id).encode(), "sha256")
            images = _raw_revision(conn, case_id, signature)
            logs = len(log_ids if selected is None else selected)
            payload = {"records": records, "logs": logs, "images": images}
            if selected is not None:
                signature.update(_json(["partial", sorted(selected)]).encode())
                payload["included"] = included
                payload["excluded"] = len(log_ids) - logs
            conn.commit()
            checked = _run_worker(payload)
            if not isinstance(checked, str) or not checked.strip():
                raise ValueError
            privacy_worker.require_no_client_ids((record[3] for record in records), [checked])
            if version != conn.execute("PRAGMA data_version").fetchone()[0]:
                raise StaleExport
            signature.update(_json([payload, checked]).encode())
            revision = signature.hexdigest()
            if expected is not None and not hmac.compare_digest(expected, revision):
                raise StaleExport
            return {"text": checked, "revision": revision, "bytes": len(checked.encode()),
                    "logs": logs, "images": images, "partial": selected is not None,
                    "excluded": len(log_ids) - logs}
    finally:
        _SLOTS.release()

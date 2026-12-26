"""Log metadata layered on the existing case evidence store."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from core import call_history, case_call_history, case_materials, incident_store

MAX_BYTES = case_materials.MAX_LOG_BYTES
MAX_FILES = 8
_FORMATS = {".txt": "text", ".log": "log", ".json": "json", ".csv": "csv"}
_SCHEMA = """CREATE TABLE IF NOT EXISTS case_log_details (
    attachment_id INTEGER PRIMARY KEY REFERENCES incident_attachments(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    source TEXT NOT NULL, source_link TEXT NOT NULL, note TEXT NOT NULL,
    import_id INTEGER, call_index INTEGER, filename TEXT NOT NULL, format TEXT NOT NULL
)"""
_METADATA_JOIN = "LEFT JOIN case_log_details d ON d.attachment_id=a.id AND d.case_id=c.incident"
_MAX_ID = (1 << 63) - 1


@dataclass(frozen=True)
class Binding:
    source: str
    source_link: str
    note: str
    import_id: int | None
    call_index: int | None


def filename_label(filename):
    name = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"[\x00-\x1f\x7f]", "", name).strip()[:240]


def _excerpt(text):
    if not text.strip("\ufeff \t\r\n"):
        raise ValueError("Лог пуст.")
    if "\0" in text:
        raise ValueError("Файл содержит двоичные данные.")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("Допустимый размер лога — до 1 МиБ.")
    return text


def from_paste(text):
    text = _excerpt(text)
    format_name = "json" if text.lstrip("\ufeff \t\r\n").startswith(("{", "[")) else "text"
    return "", format_name, text


def from_upload(filename, data):
    safe_name = filename_label(filename)
    format_name = _FORMATS.get(Path(safe_name).suffix.lower())
    if not format_name:
        raise ValueError("Поддерживаются только TXT, LOG, JSON и CSV.")
    if len(data) > MAX_BYTES:
        raise ValueError("Размер файла превышает 1 МиБ.")
    try:
        text = data.decode("utf-8")
    except UnicodeError as error:
        raise ValueError("Файл должен быть в UTF-8.") from error
    return safe_name, format_name, _excerpt(text)


def _binding(conn, case_id, fields):
    source = case_materials._field(fields.get("source", ""), "Источник", 120)
    link = case_materials._field(fields.get("source_link", ""), "Ссылка", 16000)
    if link and not case_materials.safe_link(link):
        raise ValueError("Нужна ссылка HTTP(S) без данных доступа.")
    note = case_materials._field(fields.get("note", ""), "Заметка", 4000)
    ref = fields.get("call_ref", "")
    if not ref:
        return Binding(source, link, note, None, None)
    if not re.fullmatch(r"[0-9]{1,19}:[0-9]{1,12}", ref):
        raise ValueError("Выберите звонок в этом инциденте.")
    import_id, call_index = map(int, ref.split(":"))
    row = None
    if import_id <= _MAX_ID and "case_call_imports" in incident_store._tables(conn):
        row = conn.execute(
            "SELECT parsed FROM case_call_imports WHERE case_id=? AND id=?",
            (case_id, import_id),
        ).fetchone()
    if not row or call_index >= len(json.loads(row["parsed"])):
        raise ValueError("Выберите звонок в этом инциденте.")
    return Binding(source, link, note, import_id, call_index)


def _set_details(conn, case_id, attachment_id, binding, filename="", format_name="text"):
    conn.execute(
        """INSERT INTO case_log_details
           (attachment_id,case_id,source,source_link,note,import_id,call_index,filename,format)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(attachment_id) DO UPDATE SET
               source=excluded.source,source_link=excluded.source_link,note=excluded.note,
               import_id=excluded.import_id,call_index=excluded.call_index""",
        (
            attachment_id, case_id, binding.source, binding.source_link, binding.note,
            binding.import_id, binding.call_index, filename, format_name,
        ),
    )


def add(path, case_id, fields, logs):
    """Write all valid items together. Bodies live only in incident_attachments."""
    if not logs:
        return
    with incident_store._connect(path, write=True) as conn:
        case_materials._case(conn, case_id)
        binding = _binding(conn, case_id, fields)
        conn.execute(case_materials._ATTACHMENTS)
        conn.execute(_SCHEMA)
        # Reuse the common material check, leaving named diagnostic checks unchanged.
        row = conn.execute(
            """SELECT a.check_id FROM case_log_details d JOIN incident_attachments a
               ON a.id=d.attachment_id JOIN incident_checks c ON c.id=a.check_id
               WHERE d.case_id=? AND c.incident=? AND c.source=? ORDER BY a.id LIMIT 1""",
            (case_id, case_id, case_materials.GENERAL),
        ).fetchone() if "incident_checks" in incident_store._tables(conn) else None
        check_id = row[0] if row else case_materials._insert_check(conn, case_id, {
            "source": case_materials.GENERAL, "uuid": "", "search_window": "",
            "status": "needs_check", "note": "", "source_link": "",
        })
        for filename, format_name, excerpt in logs:
            attachment = conn.execute(
                """INSERT INTO incident_attachments(check_id,kind,caption,excerpt,image)
                   VALUES (?,'log',?,?,X'')""",
                (check_id, filename, excerpt),
            ).lastrowid
            _set_details(conn, case_id, attachment, binding, filename, format_name)


def rebind(path, case_id, log_id, fields):
    if not 0 < log_id <= _MAX_ID or not Path(path).exists():
        raise case_materials.MissingResource("Лог не найден.")
    with incident_store._connect(path, write=True) as conn:
        tables = incident_store._tables(conn)
        if not {"incident_checks", "incident_attachments"} <= tables or not conn.execute(
            """SELECT 1 FROM incident_attachments a JOIN incident_checks c ON a.check_id=c.id
               WHERE a.id=? AND c.incident=? AND a.kind='log'""",
            (log_id, case_id),
        ).fetchone():
            raise case_materials.MissingResource("Лог не найден.")
        binding = _binding(conn, case_id, fields)
        conn.execute(_SCHEMA)
        _set_details(conn, case_id, log_id, binding)


def _call_options(conn, case_id, tables):
    if "case_call_imports" not in tables:
        return {}
    calls = {}
    for import_id, parsed in conn.execute(
        "SELECT id,parsed FROM case_call_imports WHERE case_id=? ORDER BY imported_at DESC,id DESC",
        (case_id,),
    ):
        for index, data in enumerate(json.loads(parsed)):
            call = case_call_history._deserialize(data)
            calls[f"{import_id}:{index}"] = (
                f"{call.started_at:%d.%m.%Y %H:%M:%S} МСК · "
                f"{call_history.call_title(call)}"
            )
    return calls


def workspace(path, case_id):
    if not Path(path).exists():
        return {"logs": [], "calls": []}
    with incident_store._connect(path) as conn:
        tables = incident_store._tables(conn)
        calls = _call_options(conn, case_id, tables)
        result = {"logs": [], "calls": [
            {"ref": ref, "label": label} for ref, label in calls.items()
        ]}
        if not {"incident_checks", "incident_attachments"} <= tables:
            return result
        has_details = "case_log_details" in tables
        metadata = (
            ", d.attachment_id AS has_details,d.source AS log_source,d.source_link AS log_link,"
            "d.note,d.import_id,d.call_index,d.filename,d.format" if has_details else ""
        )
        check_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(incident_checks)")
        }
        check_link = "c.source_link" if "source_link" in check_columns else "''"
        rows = conn.execute(
            f"""SELECT a.id,a.caption,length(CAST(a.excerpt AS BLOB)) AS byte_length,
                    c.source,{check_link} AS check_link {metadata}
                FROM incident_attachments a JOIN incident_checks c ON c.id=a.check_id
                {_METADATA_JOIN if has_details else ""}
                WHERE c.incident=? AND a.kind='log' ORDER BY a.id DESC""",
            (case_id,),
        )
        for row in rows:
            data = dict(row)
            detailed = data.get("has_details") is not None
            ref = f"{data['import_id']}:{data['call_index']}" if (
                detailed and data["import_id"] is not None
            ) else ""
            result["logs"].append({
                "id": data["id"], "caption": data["caption"], "byte_length": data["byte_length"],
                "source": data["log_source"] if detailed else data["source"],
                "source_link": case_materials.safe_link(
                    data["log_link"] if detailed else data["check_link"]
                ),
                "call_ref": ref, "call_label": calls.get(ref, ""),
                "note": data.get("note") or "", "filename": data.get("filename") or "",
                "format": data.get("format") or "text",
            })
        return result

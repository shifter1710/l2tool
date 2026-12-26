"""Checks and evidence attached to a local incident."""

import io
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

from PIL import Image, ImageOps

from core import incident_store
from core.url_guard import find_url_secrets, validate_external_url

STATUSES = {"found": "Найдено", "not_found": "Не найдено", "needs_check": "Нужна проверка"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_LOG_BYTES = 1024 * 1024
GENERAL = "Материалы инцидента"
_CHECKS = """CREATE TABLE IF NOT EXISTS incident_checks (
    id INTEGER PRIMARY KEY, incident TEXT NOT NULL, uuid TEXT NOT NULL, source TEXT NOT NULL,
    search_window TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('found','not_found','needs_check')),
    note TEXT NOT NULL, source_link TEXT NOT NULL DEFAULT '', recorded_at TEXT NOT NULL)"""
_ATTACHMENTS = """CREATE TABLE IF NOT EXISTS incident_attachments (
    id INTEGER PRIMARY KEY,
    check_id INTEGER NOT NULL REFERENCES incident_checks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('log','image')), caption TEXT NOT NULL,
    excerpt TEXT NOT NULL, image BLOB NOT NULL)"""
_IMPORT_CHECKS = """CREATE TABLE IF NOT EXISTS case_import_checks (
    check_id INTEGER PRIMARY KEY REFERENCES incident_checks(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL, import_id INTEGER NOT NULL
)"""
_RISON_TIME = re.compile(r"time:\(from:(?:'([^']*)'|([^,)]+)),to:(?:'([^']*)'|([^,)]+))\)")


class MissingResource(ValueError):
    pass


def _case(conn, case_id):
    if case_id not in incident_store._catalog(conn):
        raise MissingResource("Инцидент не найден.")


def bind_inc(path, case_id, value, *, separate=False):
    inc = incident_store.incident_number(value)
    if not inc:
        raise ValueError("Укажите номер INC.")
    with incident_store._connect(path, write=True) as conn:
        entries = incident_store._catalog(conn)
        if case_id not in entries:
            raise MissingResource("Инцидент не найден.")
        existing = entries[case_id]["inc"]
        if existing == inc:
            return
        if existing:
            raise ValueError("Этот инцидент уже привязан к номеру INC.")
        matches = [item for item in entries.values() if item["inc"] == inc]
        if matches and not separate:
            raise incident_store.DuplicateIncident(matches)
        if matches:
            conn.execute(
                "INSERT INTO case_additional_inc(case_id, inc) VALUES (?, ?)", (case_id, inc),
            )
        else:
            conn.execute("UPDATE diagnostic_cases SET external_inc=? WHERE id=?", (inc, case_id))


def _field(value, label, limit, *, required=False):
    value = value.strip()
    if "\0" in value or len(value) > limit or (required and not value):
        raise ValueError(f"Проверьте поле «{label}». Допустимо до {limit} символов.")
    return value


def safe_link(link):
    try:
        if link and not find_url_secrets(link):
            return validate_external_url(link)
    except ValueError:
        pass
    return ""


def _period(value):
    if not isinstance(value, dict):
        return None
    start, end = value.get("from"), value.get("to")
    if all(type(item) in (str, int) for item in (start, end)):
        return str(start), str(end)
    return None


def _time_label(value):
    if value.isascii() and value.isdecimal() and len(value) in (10, 13):
        seconds = int(value) / (1000 if len(value) == 13 else 1)
        return datetime.fromtimestamp(seconds, timezone.utc).strftime("%d.%m.%Y %H:%M:%S UTC")
    return value


def search_window(link):
    parsed = urlsplit(link)
    params = parse_qs(parsed.query)
    period = _period({k: params[k][0] for k in ("from", "to") if k in params})
    for key in ("panes", "left"):
        if period or key not in params:
            continue
        try:
            state = json.loads(params[key][0])
        except (ValueError, RecursionError):
            continue
        if isinstance(state, dict):
            panes = [state] if key == "left" else state.values()
            periods = {
                item for pane in panes if isinstance(pane, dict)
                if (item := _period(pane.get("range"))) is not None
            }
            if len(periods) == 1:
                period = periods.pop()
    if not period and (match := _RISON_TIME.search(unquote(parsed.fragment or parsed.query))):
        a, b, c, d = match.groups()
        period = (a or b, c or d) if (a or b) and (c or d) else None
    return " → ".join(_time_label(v) for v in period)[:160] if period else ""


def _insert_check(conn, case_id, values):
    conn.execute(_CHECKS)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(incident_checks)")}
    if "source_link" not in columns:
        conn.execute("ALTER TABLE incident_checks ADD COLUMN source_link TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS incident_checks_incident_id ON incident_checks(incident,id)"
    )
    return conn.execute(
        """INSERT INTO incident_checks
           (incident,uuid,source,search_window,status,note,source_link,recorded_at)
           VALUES
           (:incident,:uuid,:source,:search_window,:status,:note,:source_link,:recorded_at)""",
        {
            **values, "incident": case_id,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
    ).lastrowid


def add_check(path, case_id, fields, import_id=None):
    status = fields.get("status", "")
    if status not in STATUSES:
        raise ValueError("Выберите результат проверки.")
    link = _field(fields.get("source_link", ""), "Ссылка", 16000)
    if link and not safe_link(link):
        raise ValueError("Нужна ссылка HTTP(S) без данных доступа.")
    uuid = fields.get("uuid", "").strip()
    if uuid:
        try:
            uuid = str(UUID(uuid))
        except ValueError as exc:
            raise ValueError("Укажите корректный UUID звонка.") from exc
    values = {
        "source": _field(fields.get("source", ""), "Источник", 120, required=True),
        "status": status,
        "search_window": search_window(link)
        or _field(fields.get("search_window", ""), "Окно", 160),
        "note": _field(fields.get("note", ""), "Заметка", 4000),
        "source_link": link,
        "uuid": uuid,
    }
    with incident_store._connect(path, write=True) as conn:
        _case(conn, case_id)
        if import_id is not None:
            if "case_call_imports" not in incident_store._tables(conn) or not conn.execute(
                "SELECT 1 FROM case_call_imports WHERE case_id=? AND id=?", (case_id, import_id),
            ).fetchone():
                raise MissingResource("Импорт звонков в инциденте не найден.")
        check_id = _insert_check(conn, case_id, values)
        if import_id is not None:
            conn.execute(_IMPORT_CHECKS)
            conn.execute(
                "INSERT INTO case_import_checks(check_id,case_id,import_id) VALUES (?,?,?)",
                (check_id, case_id, import_id),
            )
        return check_id


def normalized_image(data):
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Выберите скрин размером до 5 МиБ.")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as source:
            if source.width * source.height > 12_000_000:
                raise ValueError("Размер скрина должен быть до 12 мегапикселей.")
            clean = ImageOps.exif_transpose(source).convert("RGB")
            clean.thumbnail((1920, 1920))
            clean.info.clear()
            output = io.BytesIO()
            clean.save(output, format="WEBP", quality=88, method=3)
            return output.getvalue()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Выберите корректный скрин в PNG, JPEG или WebP.") from exc


def add_material(path, case_id, check_id, *, caption="", excerpt="", data=None):
    caption = _field(caption, "Подпись", 240)
    if "\0" in excerpt or len(excerpt.encode()) > MAX_LOG_BYTES:
        raise ValueError("Добавьте текстовый фрагмент размером до 1 МиБ.")
    if bool(excerpt.strip()) == (data is not None):
        raise ValueError("Добавьте один фрагмент лога или один скрин.")
    kind = "image" if data is not None else "log"
    image = normalized_image(data) if data is not None else b""
    with incident_store._connect(path, write=True) as conn:
        _case(conn, case_id)
        if check_id is None:
            check_id = _insert_check(conn, case_id, {
                "source": GENERAL, "uuid": "", "search_window": "",
                "status": "needs_check", "note": "", "source_link": "",
            })
        elif "incident_checks" not in incident_store._tables(conn) or not conn.execute(
            "SELECT 1 FROM incident_checks WHERE id=? AND incident=?", (check_id, case_id),
        ).fetchone():
            raise MissingResource("Проверка в инциденте не найдена.")
        conn.execute(_ATTACHMENTS)
        if conn.execute(
            "SELECT COUNT(*) FROM incident_attachments WHERE check_id=?", (check_id,),
        ).fetchone()[0] >= 12:
            raise ValueError("В проверке может быть до 12 вложений.")
        return conn.execute(
            """INSERT INTO incident_attachments(check_id,kind,caption,excerpt,image)
               VALUES (?,?,?,?,?)""",
            (check_id, kind, caption, excerpt if kind == "log" else "", image),
        ).lastrowid


def read_material(path, case_id, attachment_id):
    if not 0 < attachment_id <= (1 << 63) - 1 or not path.exists():
        return None
    with incident_store._connect(path) as conn:
        if not {"incident_checks", "incident_attachments"} <= incident_store._tables(conn):
            return None
        row = conn.execute(
            """SELECT a.check_id,a.kind,a.excerpt,a.image FROM incident_attachments a
               JOIN incident_checks c ON c.id=a.check_id WHERE c.incident=? AND a.id=?""",
            (case_id, attachment_id),
        ).fetchone()
        return dict(row) if row else None


def call_uuid_candidates(path, case_id):
    """Extract only explicit call identifiers from the beginning of each saved log."""
    if not path.exists():
        return {}
    with incident_store._connect(path) as conn:
        if not {"incident_checks", "incident_attachments"} <= incident_store._tables(conn):
            return {}
        uuid_text = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
        pattern = re.compile(
            rf"""(?<![\w-])call[_-]?(?:id|uuid)["']?\s*[:=]\s*["']?({uuid_text})(?![\w-])""",
            re.IGNORECASE,
        )
        rows = conn.execute(
            """SELECT a.id, substr(a.excerpt,1,65536) FROM incident_attachments a
               JOIN incident_checks c ON c.id=a.check_id
               WHERE c.incident=? AND a.kind='log'""", (case_id,),
        )
        candidates = {}
        for attachment_id, excerpt in rows:
            matches = pattern.findall(excerpt.lower())
            if matches:
                candidates[attachment_id] = list(dict.fromkeys(matches))[:8]
        return candidates

"""Explicitly recorded, local-only checks. No ticket text is submitted to this store."""

import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from core.url_guard import find_url_secrets, validate_external_url

LOCAL_KEY = re.compile(r"L2-[A-F0-9]{16}")

STATUSES = {
    "found": "Найдено",
    "not_found": "Не найдено",
    "needs_check": "Нужна проверка",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS incident_checks (
    id INTEGER PRIMARY KEY,
    incident TEXT NOT NULL,
    uuid TEXT NOT NULL,
    source TEXT NOT NULL,
    search_window TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('found', 'not_found', 'needs_check')),
    note TEXT NOT NULL,
    source_link TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS incident_checks_incident_id
    ON incident_checks (incident, id);
"""


def incident_number(value):
    value = value.strip().upper()
    if not re.fullmatch(r"(?:INC[ -]?)?[0-9]{1,20}", value):
        raise ValueError("Укажите номер инцидента: INC и цифры или только цифры.")
    return "INC" + value.removeprefix("INC").lstrip(" -")



def case_key(value):
    value = value.strip().upper()
    return value if LOCAL_KEY.fullmatch(value) else incident_number(value)

def _field(value, limit, title, *, required=False):
    value = value.strip()
    if required and not value:
        raise ValueError(f"Заполните поле «{title}».")
    if len(value) > limit:
        raise ValueError(f"Поле «{title}» должно быть не длиннее {limit} символов.")
    return value


def check_fields(form):
    uuid = form.get("uuid", "").strip()
    if uuid:
        try:
            uuid = str(UUID(uuid))
        except ValueError as exc:
            raise ValueError("Укажите корректный UUID звонка или оставьте поле пустым.") from exc

    status = form.get("status", "")
    if status not in STATUSES:
        raise ValueError("Выберите результат проверки.")

    link = _field(form.get("source_link", ""), 16000, "Ссылка на источник")
    if link:
        validate_external_url(link)
        if find_url_secrets(link):
            raise ValueError("Ссылка содержит данные доступа и не будет сохранена.")
    return {
        "uuid": uuid,
        "source": _field(form.get("source", ""), 120, "Источник", required=True),
        "search_window": _field(form.get("search_window", ""), 160, "Диапазон поиска"),
        "status": status,
        "note": _field(form.get("note", ""), 1000, "Заметка"),
        "source_link": link,
    }


@contextmanager
def _connect(path, *, create=False):
    path = Path(path)
    if create:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)

    # mode=rw prevents reads/deletes from silently creating a new file.
    address = path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(address, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if create:
            conn.executescript(SCHEMA)
        with conn:
            yield conn


def add_check(path, incident, form):
    incident = case_key(incident)
    values = check_fields(form)
    with _connect(path, create=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_source_column(conn)
        pending = _pending_link_check(conn, incident, values)
        if pending is not None:
            conn.execute(
                """UPDATE incident_checks SET status = :status, note = :note,
                       search_window = :search_window WHERE id = :id""",
                {**values, "id": pending},
            )
            return pending
        return _insert(conn, incident, values)


def _pending_link_check(conn, incident, values):
    if not values["source_link"] or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'incident_attachments'"
    ).fetchone():
        return None
    row = conn.execute(
        """SELECT c.id FROM incident_checks AS c
           WHERE incident = :incident AND source = :source AND source_link = :source_link
             AND uuid = :uuid AND status = 'needs_check' AND note = ''
             AND EXISTS (SELECT 1 FROM incident_attachments WHERE check_id = c.id AND kind = 'log')
           ORDER BY id DESC LIMIT 1""",
        {**values, "incident": incident},
    ).fetchone()
    return row["id"] if row else None


def _ensure_source_column(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(incident_checks)")}
    if "source_link" not in columns:
        conn.execute(
            "ALTER TABLE incident_checks ADD COLUMN source_link TEXT NOT NULL DEFAULT ''"
        )


def _insert(conn, incident, values):
    _ensure_source_column(conn)
    if LOCAL_KEY.fullmatch(incident):
        has_cases = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'diagnostic_cases'"
        ).fetchone()
        if not has_cases or not conn.execute(
            "SELECT 1 FROM diagnostic_cases WHERE id = ?", (incident,)
        ).fetchone():
            raise ValueError("Локальный кейс больше не существует.")
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return conn.execute(
        """INSERT INTO incident_checks
            (incident, uuid, source, search_window, status, note, source_link, recorded_at)
            VALUES (:incident, :uuid, :source, :search_window, :status, :note,
                    :source_link, :recorded_at)""",
        {**values, "incident": incident, "recorded_at": timestamp},
    ).lastrowid


def recent_incidents(path):
    if not Path(path).exists():
        return []
    with _connect(path) as conn:
        return conn.execute(
            """SELECT incident, count(*) AS checks FROM incident_checks
               GROUP BY incident ORDER BY max(id) DESC LIMIT 20"""
        ).fetchall()


def get_checks(path, incident):
    if not Path(path).exists():
        return []
    with _connect(path) as conn:
        return conn.execute(
            "SELECT * FROM incident_checks WHERE incident = ? ORDER BY id", (incident,)
        ).fetchall()


def remove_check(path, incident, check_id):
    if Path(path).exists():
        with _connect(path) as conn:
            conn.execute(
                "DELETE FROM incident_checks WHERE incident = ? AND id = ?", (incident, check_id)
            )


def summary(incident, checks):
    lines = [incident]
    for check in checks:
        line = f"- {check['source']}: {STATUSES[check['status']]}"
        if check["search_window"]:
            line += f" | окно: {check['search_window']}"
        if check["uuid"]:
            line += f" | UUID: {check['uuid']}"
        lines.append(line)
        if check["note"]:
            lines.extend(f"  {part}" for part in check["note"].splitlines())
    return "\n".join(lines)

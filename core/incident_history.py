"""Explicitly recorded, local-only checks. No ticket text is submitted to this store."""

import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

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

    return {
        "uuid": uuid,
        "source": _field(form.get("source", ""), 120, "Источник", required=True),
        "search_window": _field(form.get("search_window", ""), 160, "Диапазон поиска"),
        "status": status,
        "note": _field(form.get("note", ""), 1000, "Заметка"),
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
    incident = incident_number(incident)
    values = check_fields(form)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect(path, create=True) as conn:
        conn.execute(
            """INSERT INTO incident_checks
                (incident, uuid, source, search_window, status, note, recorded_at)
                VALUES (:incident, :uuid, :source, :search_window, :status, :note, :recorded_at)""",
            {**values, "incident": incident, "recorded_at": timestamp},
        )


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

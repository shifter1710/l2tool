"""Local diagnostic snapshots. Reads leave the database and legacy schema untouched."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

VERSION = 1
# Keep the original unique external_inc for old readers. Only additional cases
# deliberately sharing a ticket need a separate association.
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS diagnostic_cases (
        id TEXT PRIMARY KEY, input_key TEXT NOT NULL, external_inc TEXT UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS diagnostic_runs (
        id INTEGER PRIMARY KEY,
        case_id TEXT NOT NULL REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
        payload TEXT NOT NULL, recorded_at TEXT NOT NULL, UNIQUE (case_id, payload)
    )""",
    """CREATE TABLE IF NOT EXISTS case_additional_inc (
        case_id TEXT PRIMARY KEY REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
        inc TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS case_save_requests (
        request_id TEXT PRIMARY KEY,
        case_id TEXT NOT NULL REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
        signature TEXT NOT NULL
    )""",
)


class DuplicateIncident(ValueError):
    def __init__(self, cases):
        super().__init__("Выберите существующий инцидент или создайте отдельный.")
        self.cases = cases


def incident_number(value):
    value = (value or "").strip().upper()
    if not value:
        return ""
    match = re.fullmatch(r"(?:INC[ -]?)?([0-9]{1,20})", value)
    if not match:
        raise ValueError("Укажите INC и цифры или только цифры.")
    return "INC" + match[1]


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


@contextmanager
def _connect(path, *, write=False):
    path = Path(path)
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
    uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > VERSION:
            raise ValueError("Эта история создана более новой версией L2Tool.")
        if write and version < VERSION:
            # executescript would commit the transaction before executing DDL.
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {VERSION}")
        yield conn


def migrate(path):
    """Run the same transactional upgrade as the first explicit save."""
    with _connect(path, write=True):
        pass


def _catalog(conn):
    tables = _tables(conn)
    entries = {}
    if "diagnostic_cases" in tables:
        query = """SELECT c.id, c.external_inc, r.payload, r.recorded_at
                   FROM diagnostic_cases c LEFT JOIN diagnostic_runs r
                   ON r.id = (SELECT MAX(id) FROM diagnostic_runs WHERE case_id = c.id)"""
        for row in conn.execute(query):
            data = json.loads(row["payload"] or "{}")
            entries[row["id"]] = {
                "id": row["id"],
                "inc": row["external_inc"] or (row["id"] if row["id"].startswith("INC") else ""),
                "title": data.get("title", ""),
                "recorded_at": row["recorded_at"] or "",
            }
    if "case_additional_inc" in tables:
        for key, inc in conn.execute("SELECT case_id, inc FROM case_additional_inc"):
            entries[key]["inc"] = inc
    if "incident_checks" in tables:
        for key, timestamp in conn.execute(
            "SELECT incident, MAX(recorded_at) FROM incident_checks GROUP BY incident"
        ):
            entry = entries.setdefault(
                key,
                {
                    "id": key,
                    "inc": key if key.startswith("INC") else "",
                    "title": "Сохранённые проверки",
                    "recorded_at": "",
                },
            )
            entry["recorded_at"] = max(entry["recorded_at"], timestamp)
    return entries


def _archive_contexts(conn, entries, products):
    from core import case_call_history

    if "diagnostic_runs" not in _tables(conn):
        return
    seen = set()
    for key, payload in conn.execute(
        "SELECT case_id,payload FROM diagnostic_runs ORDER BY id DESC"
    ):
        if key in seen or key not in entries:
            continue
        run = json.loads(payload)
        if run.get("kind", "diagnostic") != "diagnostic":
            continue
        seen.add(key)
        ctx = case_call_history.context([run], products)
        entries[key].update(client=ctx.client, product=ctx.product)


def search(path, query="", *, archive=False, products=None):
    if not Path(path).exists():
        return []
    with _connect(path) as conn:
        entries = _catalog(conn)
        if archive:
            _archive_contexts(conn, entries, products)
    term = query.strip().casefold()
    phone = re.sub(r"\D", "", term) if re.fullmatch(r"[+0-9() .-]+", term) else ""
    if len(phone) == 11 and phone.startswith("8"):
        phone = "7" + phone[1:]
    matches = [
        item
        for item in entries.values()
        if any(term in item[field].casefold() for field in ("id", "inc", "title"))
        or (phone and phone in item.get("client", ""))
    ]
    return sorted(matches, key=lambda item: item["recorded_at"], reverse=True)


def details(path, key):
    if not Path(path).exists():
        return None
    with _connect(path) as conn:
        entries = _catalog(conn)
        key = key.strip().upper()
        if key not in entries:
            candidates = [entry["id"] for entry in entries.values() if entry["inc"] == key]
            if not key or len(candidates) != 1:
                return None
            key = candidates[0]
        tables = _tables(conn)
        result = dict(entries[key], runs=[], checks=[], imports=[], attachments=[])
        if "diagnostic_runs" in tables:
            rows = conn.execute(
                "SELECT payload, recorded_at FROM diagnostic_runs WHERE case_id=? ORDER BY id",
                (key,),
            )
            result["runs"] = [
                {**json.loads(payload), "recorded_at": timestamp} for payload, timestamp in rows
            ]
        if "incident_checks" in tables:
            checks = conn.execute(
                "SELECT * FROM incident_checks WHERE incident=? ORDER BY id", (key,)
            )
            result["checks"] = [dict(row) for row in checks]
        if "incident_attachments" in tables:
            rows = conn.execute(
                """SELECT a.id, a.check_id, a.kind, a.caption FROM incident_attachments a
                   JOIN incident_checks c ON c.id=a.check_id WHERE c.incident=? ORDER BY a.id""",
                (key,),
            )
            result["attachments"] = [dict(row) for row in rows]
        if "case_call_imports" in tables:
            rows = conn.execute(
                "SELECT id, imported_at FROM case_call_imports WHERE case_id=? ORDER BY id", (key,)
            )
            result["imports"] = [dict(row) for row in rows]
        return result


def save(path, *, request_id, case_id, inc, separate, snapshot):
    """One idempotency key per submitted operation, including retries after response loss."""
    inc = incident_number(inc)
    case_id = (case_id or "").strip().upper()
    if not request_id or len(request_id) > 128:
        raise ValueError("Повторите разбор перед сохранением.")
    payload = json.dumps({**snapshot, "request_id": request_id}, ensure_ascii=False, sort_keys=True)
    identity = json.dumps(
        [case_id, inc, snapshot.get("form", snapshot), snapshot.get("secondary_form")],
        sort_keys=True,
    )
    signature = hashlib.sha256(identity.encode()).hexdigest()
    with _connect(path, write=True) as conn:
        prior = conn.execute(
            "SELECT case_id, signature FROM case_save_requests WHERE request_id=?", (request_id,)
        ).fetchone()
        if prior:
            if signature != prior["signature"]:
                raise ValueError("Сохранение уже завершено с другими данными. Обновите страницу.")
            return prior["case_id"]

        entries = _catalog(conn)
        if case_id and case_id not in entries:
            raise ValueError("Инцидент не найден. Проверьте историю.")
        existing_inc = entries[case_id]["inc"] if case_id else ""
        if existing_inc and inc and existing_inc != inc:
            raise ValueError("Инцидент уже привязан к другому номеру.")
        key = case_id or f"L2-{uuid4().hex[:16].upper()}"
        matches = [item for item in entries.values() if item["inc"] == inc] if inc else []
        if matches and not existing_inc and not separate:
            raise DuplicateIncident(matches)
        # A check-only legacy incident may have no parent row yet.
        conn.execute(
            """INSERT INTO diagnostic_cases(id,input_key) VALUES (?,?)
               ON CONFLICT(id) DO NOTHING""",
            (key, signature),
        )
        if inc and not existing_inc:
            if matches:
                conn.execute(
                    "INSERT INTO case_additional_inc(case_id, inc) VALUES (?,?)", (key, inc)
                )
            else:
                conn.execute("UPDATE diagnostic_cases SET external_inc=? WHERE id=?", (inc, key))
        timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        conn.execute(
            "INSERT INTO diagnostic_runs(case_id, payload, recorded_at) VALUES (?,?,?)",
            (key, payload, timestamp),
        )
        conn.execute(
            "INSERT INTO case_save_requests(request_id, case_id, signature) VALUES (?,?,?)",
            (request_id, key, signature),
        )
        return key

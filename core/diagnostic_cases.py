"""Local diagnostic snapshots, independent of Siebel ticket identifiers."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from core import incident_history
from core.incident_history import LOCAL_KEY, _connect, case_key, incident_number
from core.url_guard import find_url_secrets, validate_external_url

RISON_TIME = re.compile(
    r"time:\(from:(?:'([^']*)'|([^,)]+)),to:(?:'([^']*)'|([^,)]+))\)"
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS diagnostic_cases (
    id TEXT PRIMARY KEY,
    input_key TEXT NOT NULL,
    external_inc TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS diagnostic_case_input_key ON diagnostic_cases(input_key);
CREATE TABLE IF NOT EXISTS diagnostic_runs (
    id INTEGER PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
    payload TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (case_id, payload)
);
"""


class MatchingDescriptions(Exception):
    """The application must ask whether to continue an existing case."""

    def __init__(self, cases):
        super().__init__("Найдены кейсы с таким же описанием.")
        self.cases = cases


def lookup(path, value):
    key = case_key(value)
    if not Path(path).exists():
        return key
    with _connect(path) as conn:
        if not _has_cases(conn):
            return key
        row = conn.execute("SELECT id FROM diagnostic_cases WHERE external_inc = ?", (key,))
        match = row.fetchone()
        return match["id"] if match else key


def _has_cases(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'diagnostic_cases'"
    ).fetchone() is not None


def _input_key(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _description_keys(text):
    normalized = "\n".join(line.rstrip() for line in text.splitlines())
    return _input_key(normalized), _input_key(text)


def _matches(conn, keys):
    return conn.execute(
        """SELECT c.id, c.external_inc,
                  (SELECT max(recorded_at) FROM diagnostic_runs WHERE case_id = c.id) AS last_run,
                  (SELECT count(*) FROM incident_checks WHERE incident = c.id) AS checks
           FROM diagnostic_cases AS c WHERE c.input_key IN (?, ?)
           ORDER BY last_run DESC, c.id DESC LIMIT 10""",
        keys,
    ).fetchall()


def remember(path, case_hint, text, views, *, continuation=False, decision=""):
    """Save parsed results only; the original description is not stored."""
    if decision == "new":
        case_hint = ""
    elif decision:
        case_hint = decision
    candidate = case_key(case_hint) if case_hint else None
    keys = _description_keys(text)
    with _connect(path, create=True) as conn:
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, input_key FROM diagnostic_cases WHERE id = ?", (candidate,)
        ).fetchone()
        if continuation and candidate and row is None:
            raise ValueError("Этот локальный кейс больше не существует. Начните новый разбор.")
        if row and (continuation or row["input_key"] in keys):
            key = row["id"]
            if not continuation and row["input_key"] != keys[0]:
                conn.execute(
                    "UPDATE diagnostic_cases SET input_key = ? WHERE id = ?", (keys[0], key)
                )
        else:
            if not continuation and decision != "new":
                matches = _matches(conn, keys)
                if matches:
                    raise MatchingDescriptions(matches)
                if decision:
                    raise ValueError("Выбранный кейс больше не совпадает. Запустите разбор заново.")
            key = f"L2-{uuid4().hex[:16].upper()}"
            conn.execute(
                "INSERT INTO diagnostic_cases (id, input_key) VALUES (?, ?)", (key, keys[0])
            )

        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for view in views:
            payload = json.dumps(
                {
                    "title": view["title"],
                    "status": view["status_title"],
                    "facts": view["case_summary_text"],
                    "call_uuid": view["call_uuid"],
                    "loki_event_bounds": view["loki_event_bounds"],
                    "services": _persistable_services(view["services"]),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            conn.execute(
                """INSERT INTO diagnostic_runs (case_id, payload, recorded_at) VALUES (?, ?, ?)
                   ON CONFLICT(case_id, payload) DO NOTHING""",
                (key, payload, timestamp),
            )
        return key


def details(path, key):
    if not Path(path).exists():
        return None, []
    with _connect(path) as conn:
        if not _has_cases(conn):
            return None, []
        case = conn.execute("SELECT * FROM diagnostic_cases WHERE id = ?", (key,)).fetchone()
        if case is None:
            return None, []
        runs = conn.execute(
            "SELECT payload, recorded_at FROM diagnostic_runs WHERE case_id = ? ORDER BY id",
            (key,),
        ).fetchall()
        return case, [
            {**json.loads(row["payload"]), "recorded_at": row["recorded_at"]} for row in runs
        ]


def recent(path):
    if not Path(path).exists():
        return None
    with _connect(path) as conn:
        if not _has_cases(conn):
            return None
        return conn.execute(
            """WITH keys AS (
                 SELECT id AS incident, external_inc FROM diagnostic_cases
                 UNION ALL
                 SELECT DISTINCT incident, NULL FROM incident_checks
                 WHERE incident NOT IN (SELECT id FROM diagnostic_cases)
               )
               SELECT keys.incident, keys.external_inc, count(c.id) AS checks
               FROM keys LEFT JOIN incident_checks AS c ON c.incident = keys.incident
               GROUP BY keys.incident, keys.external_inc
               ORDER BY max(coalesce(
                   (SELECT max(recorded_at) FROM diagnostic_runs WHERE case_id = keys.incident), ''
               ), coalesce(max(c.recorded_at), '')) DESC, keys.incident
               LIMIT 20"""
        ).fetchall()


def attach_inc(path, key, inc):
    inc = incident_number(inc)
    if not Path(path).exists():
        raise ValueError("Локальный кейс не найден.")
    with _connect(path) as conn:
        if not _has_cases(conn):
            raise ValueError("Локальный кейс не найден.")
        conn.execute("BEGIN IMMEDIATE")
        other = conn.execute(
            "SELECT 1 FROM diagnostic_cases WHERE external_inc = ? AND id != ?", (inc, key)
        ).fetchone()
        legacy = conn.execute("SELECT 1 FROM incident_checks WHERE incident = ?", (inc,)).fetchone()
        if other or legacy:
            raise ValueError("Этот INC уже привязан к другой записи. Кейсы не объединены.")
        changed = conn.execute(
            "UPDATE diagnostic_cases SET external_inc = ? WHERE id = ?", (inc, key)
        )
        if not changed.rowcount:
            raise ValueError("Локальный кейс не найден.")


def delete(path, key):
    if not Path(path).exists():
        return
    with _connect(path) as conn:
        if not _has_cases(conn) or not LOCAL_KEY.fullmatch(key):
            return
        conn.execute("DELETE FROM incident_checks WHERE incident = ?", (key,))
        conn.execute("DELETE FROM diagnostic_cases WHERE id = ?", (key,))


def _period(value):
    if not isinstance(value, dict):
        return None
    start, end = value.get("from"), value.get("to")
    if all(isinstance(item, (str, int)) and not isinstance(item, bool) for item in (start, end)):
        return str(start), str(end)
    return None


def _time_label(value):
    if value.isascii() and value.isdecimal() and len(value) in (10, 13):
        seconds = int(value) / (1000 if len(value) == 13 else 1)
        return datetime.fromtimestamp(seconds, timezone.utc).strftime("%d.%m.%Y %H:%M:%S UTC")
    return value


def _persistable_services(services):
    saved = []
    for service in services:
        links = []
        for i, url in enumerate(service["links"]):
            if not safe_source_link(url):
                continue
            links.append({"url": url, "window": service["link_windows"][i]})
        if links:
            saved.append({"title": service["title"], "links": links})
    return saved


def safe_source_link(url):
    try:
        if len(url) <= 16000 and validate_external_url(url) and not find_url_secrets(url):
            return url
    except ValueError:
        pass
    return ""


def search_window(link):
    """Use actual URL bounds, never the default window from the incident form."""
    try:
        if not validate_external_url(link):
            return ""
        parsed = urlsplit(link)
    except ValueError:
        return ""
    params = parse_qs(parsed.query)
    period = _period({k: params[k][0] for k in ("from", "to") if k in params})
    if not period:
        for key in ("panes", "left"):
            if key not in params:
                continue
            try:
                state = json.loads(params[key][0])
            except (ValueError, RecursionError):
                continue
            if not isinstance(state, dict):
                continue
            panes = [state] if key == "left" else state.values()
            periods = {
                item for pane in panes if isinstance(pane, dict)
                if (item := _period(pane.get("range"))) is not None
            }
            if len(periods) == 1:
                period = periods.pop()
                break
    if not period:
        state = unquote(parsed.fragment or parsed.query)
        match = RISON_TIME.search(state)
        if match:
            a, b, c, d = match.groups()
            period = (a or b, c or d) if (a or b) and (c or d) else None
    return " → ".join(_time_label(v) for v in period)[:160] if period else ""


def summary(key, case, runs, checks):
    if not runs:
        return incident_history.summary(key, checks) if checks else ""
    header = key
    if case and case["external_inc"]:
        header += " · " + case["external_inc"]
    sections = [header]
    used = set()
    for run in runs:
        content = (run["title"], run["facts"])
        if content in used:
            continue
        used.add(content)
        sections.append(f"{run['title']}:\n{run['facts']}")
    if checks:
        sections.append("Проверки:\n" + incident_history.summary(key, checks).split("\n", 1)[1])
    return "\n\n".join(sections)

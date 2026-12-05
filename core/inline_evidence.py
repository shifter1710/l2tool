"""Log excerpts attached to the exact saved diagnostic link."""

import json
import re
from pathlib import Path

from core import diagnostic_cases, incident_attachments, incident_history, loki_retention

_UUID_TEXT = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
UUID_TOKEN = re.compile(rf"(?<![0-9a-f]){_UUID_TEXT}(?![0-9a-f])", re.IGNORECASE)
CALL_UUID_FIELD = re.compile(
    rf"""(?<![\w-])call[_-]?(?:id|uuid)["']?\s*[:=]\s*["']?({_UUID_TEXT})(?![\w-])""",
    re.IGNORECASE,
)


def call_candidates(excerpt):
    """Distinguish a labeled call identifier from unrelated request or profile UUIDs."""
    return list(dict.fromkeys(match.lower() for match in CALL_UUID_FIELD.findall(excerpt)))[:8]


def mask_unverified_uuids(response, candidates):
    return UUID_TOKEN.sub(
        lambda match: match.group() if match.group().lower() in candidates
        else "[UUID не подтверждён фрагментом]",
        response,
    )


def _sources(conn, incident, source, link, call_uuid):
    if not diagnostic_cases._has_cases(conn) or not diagnostic_cases.safe_source_link(link):
        raise ValueError("Ссылка не найдена в этом кейсе.")
    runs = conn.execute(
        "SELECT payload FROM diagnostic_runs WHERE case_id = ? ORDER BY id DESC", (incident,)
    ).fetchall()
    for row in runs:
        run = json.loads(row["payload"])
        if (run.get("call_uuid") or "") != call_uuid:
            continue
        for service in run["services"]:
            if service["title"] != source:
                continue
            for item in service["links"]:
                if item["url"] == link:
                    yield item["window"], loki_retention.saved_bounds(run)


def _source(conn, incident, source, link, call_uuid):
    matched = next(_sources(conn, incident, source, link, call_uuid), None)
    if matched is None:
        raise ValueError("Ссылка не найдена в этом кейсе.")
    return matched


def add(path, incident, source, link, call_uuid, excerpt):
    excerpt = incident_history._field(excerpt, 4000, "Фрагмент лога", required=True)
    if not Path(path).exists():
        raise ValueError("Сначала сохраните диагностику.")
    with incident_history._connect(path) as conn:
        conn.executescript(incident_attachments.SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        window, _ = _source(conn, incident, source, link, call_uuid)
        incident_history._ensure_source_column(conn)
        check = conn.execute(
            """SELECT id FROM incident_checks
               WHERE incident = ? AND source = ? AND source_link = ? AND uuid = ?
               ORDER BY id DESC LIMIT 1""",
            (incident, source, link, call_uuid),
        ).fetchone()
        if check:
            check_id = check["id"]
        else:
            fields = incident_history.check_fields({
                "source": source, "source_link": link, "search_window": window,
                "uuid": call_uuid, "status": "needs_check",
            })
            check_id = incident_history._insert(conn, incident, fields)
        count = conn.execute(
            "SELECT count(*) FROM incident_attachments WHERE check_id = ?", (check_id,)
        ).fetchone()[0]
        if count >= incident_attachments.ATTACHMENTS_PER_CHECK:
            raise ValueError("Достигнут лимит вложений. Удалите ненужное в карточке кейса.")
        conn.execute(
            """INSERT INTO incident_attachments (check_id, kind, caption, excerpt, image)
               VALUES (?, 'log', '', ?, X'')""",
            (check_id, excerpt),
        )


def retention(path, incident, source, link, call_uuid):
    with incident_history._connect(path) as conn:
        matches = list(_sources(conn, incident, source, link, call_uuid))
    if not matches:
        raise ValueError("Ссылка не найдена в этом кейсе.")
    windows = [bounds for _, bounds in matches]
    bounds = []
    if all(len(window) == 2 for window in windows):
        bounds = [min(window[0] for window in windows), max(window[1] for window in windows)]
    return loki_retention.assess(bounds)


def grouped(path, incident):
    if not incident or not Path(path).exists():
        return {}
    with incident_history._connect(path) as conn:
        if not incident_attachments._has_table(conn):
            return {}
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(incident_checks)")}
        if "source_link" not in columns:
            return {}
        rows = conn.execute(
            """SELECT a.id, a.check_id, a.excerpt, a.caption, c.source, c.source_link, c.uuid
               FROM incident_attachments AS a
               JOIN incident_checks AS c ON c.id = a.check_id
               WHERE c.incident = ? AND c.source_link != '' AND a.kind = 'log'
               ORDER BY a.id DESC""",
            (incident,),
        ).fetchall()
    result = {}
    for row in rows:
        key = (row["source"], row["source_link"], row["uuid"])
        result.setdefault(key, []).append(row)
    return result

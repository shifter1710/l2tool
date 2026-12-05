"""Read-only local triage of call history and diagnostic text."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from core import (
    call_history,
    diagnostic_cases,
    incident_attachments,
    incident_history,
    inline_evidence,
    loki_retention,
)

MAX_LOG_BYTES = incident_attachments.MAX_LOG_BYTES
MAX_SHOW = 60
MAX_CASE_RUNS = 3000
MAX_PAIR_GAP_SECONDS = 120
MSK = ZoneInfo(call_history.MSK_TIMEZONE)
ISO_TIME = re.compile(
    r"(?<!\d)\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)"
)
PHONE_FIELD = re.compile(
    r"""(?<![\w-])(?:caller|callee|phone_a|phone_b|msisdn|from_phone|to_phone)["']?"""
    r"""\s*[:=]\s*["']?(\+?\d{10,11})(?!\d)""",
    re.IGNORECASE,
)
FACT_PHONES = re.compile(r"^(?:Номер А|Номер Б|Номер клиента): (.+)$", re.MULTILINE)
PHONE = re.compile(r"(?<![0-9a-f])\+?(?:7|8)\d{10}(?![0-9a-f])", re.IGNORECASE)
LEVEL = re.compile(r"\b(error|warn(?:ing)?|fatal|timeout)\b", re.IGNORECASE)
HTTP_STATUS = re.compile(
    r"""\b(?:http(?:_status)?|status(?:_code)?)["']?\s*[:= ]\s*([45]\d\d)\b""", re.I
)


@dataclass(frozen=True)
class Event:
    line: int
    timestamp: datetime | None
    phones: tuple[str, ...] = ()
    uuids: tuple[str, ...] = ()
    signal: str = ""


def validate_text(text, *, required=True):
    if required and not text.strip():
        raise ValueError("Добавьте текст лога или загрузите файл.")
    if "\0" in text:
        raise ValueError("Поддерживается только текст UTF-8.")
    if len(text.encode("utf-8")) > MAX_LOG_BYTES:
        raise ValueError("Файл больше 1 МиБ. Разделите его на части.")
    return text


def _phones(values):
    phones = (call_history.normalize_remote_phone(value) for value in values if value)
    return tuple(sorted({value for value in phones if re.fullmatch(r"7\d{10}", value)}))


def _time(line):
    match = ISO_TIME.search(line)
    if match:
        try:
            return datetime.fromisoformat(match[0].removesuffix("Z") +
                                          ("+00:00" if match[0].endswith("Z") else ""))
        except ValueError:
            pass
    return None


def _records(text):
    # JSON exports often wrap the records; this preserves an ordinal without keeping a raw copy.
    if text.lstrip().startswith(("[", "{")):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        queue = [data] if isinstance(data, dict) else []
        if isinstance(data, list):
            queue.append({"items": data})
        while queue:
            node = queue.pop(0)
            for key, value in node.items():
                if key in {"logs", "hits", "items", "records", "events", "data"}:
                    if isinstance(value, list):
                        for index, item in enumerate(value, 1):
                            yield index, json.dumps(item, ensure_ascii=False)
                        return
                    if isinstance(value, dict):
                        queue.append(value)
        if isinstance(data, dict):
            yield 1, json.dumps(data, ensure_ascii=False)
            return
    yield from enumerate(text.splitlines(), 1)


def events(text):
    pending = None
    entries = []
    for line_number, row in _records(text):
        row = row.strip()
        if not row or row.startswith("<"):
            continue  # Never read href query strings as evidence.
        if found := call_history.RANGE_HEADER_PATTERN.fullmatch(row):
            try:
                dt = datetime.strptime(
                    f"{found['day']}.{found['month']}.{found['year']} {found['start']}",
                    "%d.%m.%Y %H:%M:%S",
                ).replace(tzinfo=MSK)
                pending = (line_number, dt)
            except ValueError:
                pending = None
            continue
        if pending and (parties := call_history.RANGE_PARTICIPANTS_PATTERN.fullmatch(row)):
            line, dt = pending
            phones = _phones(parties[key] for key in ("caller", "callee", "forwarded_to"))
            if phones:
                entries.append(Event(line, dt, phones))
            pending = None
            continue
        pending = None
        uuids = tuple(inline_evidence.call_candidates(row))
        phones = _phones(PHONE_FIELD.findall(row))
        timestamp = _time(row)
        level, status = LEVEL.search(row), HTTP_STATUS.search(row)
        signal = " ".join(
            value for value in (level[0].upper() if level else "", status[1] if status else "")
            if value
        )
        if uuids or (timestamp and (phones or signal)):
            entries.append(Event(line_number, timestamp, phones, uuids, signal))
    return entries


def _indices(path):
    uuid_cases, phone_cases, labels = {}, {}, {}
    truncated = False
    if not Path(path).exists():
        return uuid_cases, phone_cases, labels, truncated
    with incident_history._connect(path) as conn:
        if diagnostic_cases._has_cases(conn):
            records = conn.execute(
                """SELECT c.id, c.external_inc, r.payload
                   FROM diagnostic_runs AS r JOIN diagnostic_cases AS c ON c.id = r.case_id
                   ORDER BY r.id DESC LIMIT ?""",
                (MAX_CASE_RUNS + 1,),
            ).fetchall()
            truncated = len(records) > MAX_CASE_RUNS
            for record in records[:MAX_CASE_RUNS]:
                key = record["id"]
                run = json.loads(record["payload"])
                labels[key] = record["external_inc"] or key
                if ident := run.get("call_uuid"):
                    uuid_cases.setdefault(ident.lower(), set()).add(key)
                facts = run.get("facts", "")
                phones = _phones(
                    phone for line in FACT_PHONES.findall(facts) for phone in PHONE.findall(line)
                )
                bounds = loki_retention.saved_bounds(run)
                if len(phones) == 2 and len(bounds) == 2 and bounds[0] == bounds[1]:
                    try:
                        timestamp = datetime.fromisoformat(bounds[0])
                    except ValueError:
                        continue
                    if timestamp.tzinfo:
                        phone_cases.setdefault(phones, set()).add((key, timestamp))
        for check in conn.execute(
            "SELECT DISTINCT incident, uuid FROM incident_checks WHERE uuid != ''"
        ):
            uuid_cases.setdefault(check["uuid"].lower(), set()).add(check["incident"])
    return uuid_cases, phone_cases, labels, truncated


def report(path, text):
    validate_text(text)
    uuid_cases, phone_cases, labels, truncated = _indices(path)
    rows = []
    for item in events(text):
        exact = set().union(*(uuid_cases.get(uuid, set()) for uuid in item.uuids))
        paired = {
            key for key, at in phone_cases.get(item.phones, ())
            if item.timestamp and abs((item.timestamp - at).total_seconds()) <= MAX_PAIR_GAP_SECONDS
        }
        matches = [
            {"id": key, "label": labels.get(key, key),
             "reason": "UUID совпал" if key in exact else "Участники и время (±2 мин)"}
            for key in sorted(exact | paired, key=lambda value: (value not in exact, value))
        ]
        bounds = [item.timestamp.isoformat()] * 2 if item.timestamp else []
        policy = loki_retention.assess(bounds)
        rows.append({
            "line": item.line,
            "utc": item.timestamp.astimezone(loki_retention.UTC).isoformat(timespec="seconds")
            if item.timestamp else "",
            "phones": ["••••" + p[-4:] for p in item.phones],
            "uuids": item.uuids,
            "level": item.signal,
            "matches": matches[:10],
            "loki_state": policy["state"],
        })
    rows.sort(key=lambda row: (
        not bool(row["matches"]), not bool(row["level"]), not bool(row["uuids"]), row["line"]
    ))
    return {
        "rows": rows[:MAX_SHOW], "total": len(rows),
        "matched": sum(bool(row["matches"]) for row in rows),
        "truncated_cases": truncated,
        "retention_days": loki_retention.retention_days(),
    }


def chunks(text, *, max_chars=5200, max_chunks=3, priority_lines=()):
    """Offer the model bounded groups of highest-signal lines; report coverage explicitly."""
    lines = text.splitlines()
    pieces, size, start = [], 0, 0
    for index, line in enumerate(lines):
        length = len(line) + 1
        if size and size + length > max_chars:
            pieces.append((start, index, "\n".join(lines[start:index])))
            start, size = index, 0
        size += min(length, max_chars)
    if lines:
        pieces.append((start, len(lines), "\n".join(lines[start:])))
    priorities = set(priority_lines)

    def score(piece):
        left, right, value = piece
        signals = sum(
            bool(LEVEL.search(line)) * 2 + bool(HTTP_STATUS.search(line)) * 2
            + bool(inline_evidence.CALL_UUID_FIELD.search(line))
            for line in value.splitlines()
        )
        return any(left < line <= right for line in priorities), signals

    selected = sorted(sorted(pieces, key=score, reverse=True)[:max_chunks])
    return [(left + 1, right, value[:max_chars]) for left, right, value in selected], len(lines)


def anonymize(text):
    """Remove copied links, phone numbers and conventional secret fields before triage."""
    def clean(line):
        if line.lstrip().startswith("<"):
            return "[HTML-строка исключена]"
        line = re.sub(r"""https?://[^\s<>"']+""", "[ссылка]", line, flags=re.I)
        line = PHONE.sub(lambda match: "••••" + match[0][-4:], line)
        return re.sub(
            r"""\b(token|authorization|password|api[_-]?key)["']?\s*[:=]\s*"""
            r"""(?:"[^"]*"|'[^']*'|(?:Bearer\s+)?[^,\s]+)""",
            lambda match: match[1] + "=[скрыто]",
            line,
            flags=re.I,
        )

    return "\n".join(clean(line) for line in text.splitlines())

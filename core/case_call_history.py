"""Call exports attached to a saved diagnostic case."""

import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from core import call_history, incident_store, time_windows
from core.products import available_products, product_title

MAX_BYTES = 1024 * 1024
MAX_IMPORTS = 12
MAX_IMPORT_ID = 2**63 - 1
PREVIEW = 40
_MSK = ZoneInfo(call_history.MSK_TIMEZONE)
_CLIENT = re.compile(
    r"^(?:Номер клиента(?: \(msisdn\))?|Номер [АБ] \(Клиент\)): "
    r"(7[0-9]{10})(?: · [0-9a-f]{16})?$",
    re.MULTILINE,
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS case_call_imports (
    id INTEGER PRIMARY KEY,
    case_id TEXT NOT NULL REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
    digest TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    original TEXT NOT NULL,
    parsed TEXT NOT NULL,
    UNIQUE (case_id, digest)
)
"""
_CALL_FIELDS = {field.name for field in fields(call_history.HistoryCall)} - {"started_at"}


@dataclass(frozen=True)
class CaseContext:
    product: str = ""
    client: str = ""
    window: int | None = None
    periods: tuple = ()

    @property
    def missing(self):
        required = (
            (self.product, "продукт"),
            (self.client, "номер клиента"),
            (self.window is not None, "окно поиска"),
            (self.periods, "время события"),
        )
        return [label for value, label in required if not value]


def event_bounds(ctx):
    """The same absolute windows used by the diagnostics, including multiple times."""
    if not ctx.get("tz") or ctx.get("event_date_source") in {
        "fallback_yesterday",
        "ticket_submitted_at",
    }:
        return []
    return time_windows.utc_search_windows(ctx)


def _windows(raw):
    def parse_bound(value):
        # Python 3.10 requires an explicit offset for the UTC suffix.
        if isinstance(value, str) and value.endswith("Z"):
            value = value[:-1] + "+00:00"
        return datetime.fromisoformat(value)

    try:
        periods = tuple((parse_bound(a), parse_bound(b)) for a, b in raw)
        if all(a.tzinfo and b.tzinfo and a <= b for a, b in periods):
            return periods
    except (TypeError, ValueError):
        pass
    return ()


def _legacy_windows(facts, window):
    event = re.search(r"^Дата и время: (.+)$", facts, re.MULTILINE)
    offset = re.search(
        r"^(?:Регион|Часовой пояс): .+\(UTC([+−-])([0-9]{1,2})(?::([0-9]{2}))?\)$",
        facts,
        re.MULTILINE,
    )
    if not event or not offset or window is None:
        return ()
    minutes = (int(offset[2]) * 60 + int(offset[3] or 0)) * (1 if offset[1] == "+" else -1)
    try:
        tz = timezone(timedelta(minutes=minutes))

        def instant(value):
            return datetime.strptime(value, "%d.%m.%Y %H:%M:%S").replace(tzinfo=tz)

        text = event[1]
        if " — " in text:
            start, end = map(instant, text.split(" — "))
            return ((start, end),) if start <= end else ()
        if len(text) == 10:
            day = datetime.strptime(text, "%d.%m.%Y").replace(tzinfo=tz)
            return ((day.replace(hour=8), day.replace(hour=20)),)
        delta = timedelta(minutes=window)
        return tuple((dt - delta, dt + delta) for dt in map(instant, text.split(", ")))
    except ValueError:
        return ()


def context(runs, products=None):
    run = next((r for r in reversed(runs) if r.get("kind", "diagnostic") == "diagnostic"), {})
    saved = run.get("context") or {}
    facts = run.get("facts") or ""
    if saved.get("msisdn") is not None:
        client = saved["msisdn"]
    else:
        matches = set(_CLIENT.findall(facts))
        client = next(iter(matches)) if len(matches) == 1 else ""
    if not re.fullmatch(r"7[0-9]{10}", str(client)):
        client = ""
    product = saved.get("product") or run.get("product") or ""
    if not product and (match := re.search(r"^Продукт: (.+)$", facts, re.MULTILINE)):
        candidates = (
            [p["key"] for p in products if p["title"] == match[1]]
            if products is not None
            else [key for key in available_products() if product_title(key) == match[1]]
        )
        if len(candidates) == 1:
            product = candidates[0]
    window = saved.get("window")
    if window is None and (match := re.search(r"^Окно поиска: ([0-9]+) мин$", facts, re.MULTILINE)):
        window = int(match[1])
    if type(window) is not int or not 0 <= window <= 1440:
        window = None
    if "event_bounds" in saved:
        periods = _windows(saved["event_bounds"])
    elif re.search(r"^Общая проблема: да$", facts, re.MULTILINE):
        periods = ()
    else:
        periods = _legacy_windows(facts, window)
        if not periods and len(run.get("loki_event_bounds") or []) == 2:
            periods = _windows([run["loki_event_bounds"]])
    return CaseContext(product, client, window, periods)


def normalize(text):
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ValueError("Вставьте историю звонков или выберите текстовый файл.")
    if "\0" in text or len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("Нужен текст UTF-8 до 1 МиБ. Большую выгрузку разделите между звонками.")
    return text


def _exists(conn):
    return "case_call_imports" in incident_store._tables(conn)


def _parse_import(text, ctx):
    text = normalize(text)
    if ctx.missing:
        raise ValueError(f"Уточните данные кейса перед импортом: {', '.join(ctx.missing)}.")
    try:
        calls = call_history.parse_call_history(text, msisdn=ctx.client)
    except ValueError as error:
        raise ValueError("В выгрузке есть некорректная дата или время звонка.") from error
    if not calls:
        raise ValueError("Не удалось распознать звонки. Проверьте формат истории из баланса.")
    parsed = []
    for call in calls:
        data = asdict(call)
        data["timestamp"] = data.pop("started_at").isoformat()
        # Legacy Preview reads 'phone'. Keep it for backups opened in that version.
        data["phone"] = data.pop("remote_phone")
        parsed.append(data)
    headers = sum(
        bool(
            call_history.RANGE_HEADER_PATTERN.fullmatch(line.strip())
            or call_history.TIMESTAMP_PATTERN.fullmatch(line.strip())
        )
        for line in text.splitlines()
    )
    records = call_history._parse_range_records(text)
    events = call_history._parse_events(text)
    unrecognized = max(0, headers - len(records) - len(events))
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return digest, parsed, unrecognized


def _known_calls(conn, case_id):
    return {
        _identity(data)
        for (parsed,) in conn.execute(
            "SELECT parsed FROM case_call_imports WHERE case_id=?", (case_id,)
        )
        for data in json.loads(parsed)
    }


def _identity(data):
    call = _deserialize(data)
    call.started_at = call.started_at.astimezone(timezone.utc)
    return tuple(asdict(call).values())


def _new_calls(parsed, known):
    fresh = []
    for data in parsed:
        key = _identity(data)
        if key not in known:
            known.add(key)
            fresh.append(data)
    return fresh


def _latest_context(conn, case_id, products):
    runs = [
        json.loads(payload)
        for (payload,) in conn.execute(
            "SELECT payload FROM diagnostic_runs WHERE case_id=? ORDER BY id", (case_id,)
        )
    ]
    return context(runs, products)


class ChangedContext(ValueError):
    """The preview used a different persisted diagnostic context."""


def preview(path, case_id, text, ctx):
    digest, parsed, unrecognized = _parse_import(text, ctx)
    with incident_store._connect(path) as conn:
        has_imports = _exists(conn)
        same_export = has_imports and conn.execute(
            "SELECT 1 FROM case_call_imports WHERE case_id=? AND digest=?", (case_id, digest)
        ).fetchone()
        known = _known_calls(conn, case_id) if has_imports and not same_export else set()
    fresh = [] if same_export else _new_calls(parsed, known)
    return {
        **_summarize(fresh, ctx),
        "duplicates": len(parsed) - len(fresh),
        "unrecognized": unrecognized,
    }


def add(path, case_id, text, ctx, *, check_context=False, products=None):
    digest, parsed, unrecognized = _parse_import(text, ctx)
    with incident_store._connect(path, write=True) as conn:
        conn.execute(_SCHEMA)
        if not conn.execute("SELECT 1 FROM diagnostic_cases WHERE id=?", (case_id,)).fetchone():
            raise ValueError("Сохраните диагностику в этом кейсе перед импортом.")
        if check_context and ctx != _latest_context(conn, case_id, products):
            raise ChangedContext("Контекст инцидента изменился. Разберите звонки заново.")
        if conn.execute(
            "SELECT 1 FROM case_call_imports WHERE case_id=? AND digest=?", (case_id, digest)
        ).fetchone():
            return False
        parsed = _new_calls(parsed, _known_calls(conn, case_id))
        if not parsed:
            return False
        parsed[0]["unrecognized"] = unrecognized
        count = conn.execute(
            "SELECT count(*) FROM case_call_imports WHERE case_id=?", (case_id,)
        ).fetchone()[0]
        if count >= MAX_IMPORTS:
            raise ValueError(f"В кейсе можно хранить до {MAX_IMPORTS} выгрузок.")
        conn.execute(
            """INSERT INTO case_call_imports(id,case_id,digest,imported_at,original,parsed)
               VALUES(?,?,?,?,?,?)""",
            (
                secrets.randbits(52),
                case_id,
                digest,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "",
                json.dumps(parsed, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        return True


def _deserialize(data):
    instant = datetime.fromisoformat(data["timestamp"])
    local = instant.astimezone(_MSK) if instant.tzinfo else instant.replace(tzinfo=_MSK)
    kw = {field: data[field] for field in _CALL_FIELDS if field in data}
    # Legacy rows without a leg count cannot prove a single media call.
    kw.setdefault("legs", 0)
    return call_history.HistoryCall(local, remote_phone=data.get("phone"), **kw)


def _groups(rows):
    groups = {}
    for row in rows:
        day = row["call"].started_at.strftime("%d.%m.%Y")
        groups.setdefault(day, []).append(row)
    return list(groups.items())


def rtp_eligible(call):
    """Only an explicit digital label on a single, non-forwarded call qualifies."""
    return bool(
        call and call.digital and not call.forwarded and type(call.legs) is int and call.legs == 1
    )


def _summarize(raw, ctx, *, limit=PREVIEW):
    inside, outside = [], []
    for index, data in enumerate(raw):
        call = _deserialize(data)
        end = call.started_at + timedelta(seconds=call.duration or 0)
        matches = any(call.started_at <= b and end >= a for a, b in ctx.periods)
        (inside if matches else outside).append(
            {
                "call": call,
                "rtp_eligible": rtp_eligible(call),
                "index": index,
                "title": call_history.call_title(call),
                "badges": call_history.call_badges(call),
            }
        )
    shown_inside, shown_outside = inside[:limit], outside[:limit]
    return {
        "total": len(raw),
        "inside": len(inside),
        "outside": len(outside),
        "days": _groups(shown_inside),
        "other_days": _groups(shown_outside),
        "hidden": len(raw) - len(shown_inside) - len(shown_outside),
    }


def list_imports(path, case_id, ctx):
    if not Path(path).exists():
        return []
    with incident_store._connect(path) as conn:
        if not _exists(conn):
            return []
        rows = conn.execute(
            """SELECT id, imported_at, parsed, original <> '' AS has_original
               FROM case_call_imports WHERE case_id=? ORDER BY imported_at DESC,id DESC""",
            (case_id,),
        ).fetchall()
        linked = {}
        if "case_import_checks" in incident_store._tables(conn):
            linked = dict(
                conn.execute(
                    """SELECT import_id,count(*) FROM case_import_checks
                   WHERE case_id=? GROUP BY import_id""",
                    (case_id,),
                )
            )
        linked_logs = {}
        if "case_log_details" in incident_store._tables(conn):
            linked_logs = dict(conn.execute(
                """SELECT import_id,count(*) FROM case_log_details
                   WHERE case_id=? AND import_id IS NOT NULL GROUP BY import_id""", (case_id,),
            ))
    imports = []
    for record in rows:
        raw = json.loads(record["parsed"])
        result = dict(record)
        result.pop("parsed")
        imports.append(
            {
                **result,
                **_summarize(raw, ctx, limit=None),
                "unrecognized": raw[0].get("unrecognized", 0) if raw else 0,
                "linked_checks": linked.get(record["id"], 0),
                "linked_logs": linked_logs.get(record["id"], 0),
            }
        )
    return imports


def _lookup(path, case_id, import_id, column):
    if not 0 <= import_id <= MAX_IMPORT_ID or not Path(path).exists():
        return None
    with incident_store._connect(path) as conn:
        if not _exists(conn):
            return None
        row = conn.execute(
            f"SELECT {column} FROM case_call_imports WHERE case_id=? AND id=?",
            (case_id, import_id),
        ).fetchone()
        return row[0] if row else None


def read_call_from(conn, case_id, import_id, index):
    if not 0 <= import_id <= MAX_IMPORT_ID or index < 0 or not _exists(conn):
        return None
    row = conn.execute(
        "SELECT parsed FROM case_call_imports WHERE case_id=? AND id=?", (case_id, import_id),
    ).fetchone()
    calls = json.loads(row[0]) if row else []
    return _deserialize(calls[index]) if index < len(calls) else None


def read_call(path, case_id, import_id, index):
    if not Path(path).exists():
        return None
    with incident_store._connect(path) as conn:
        return read_call_from(conn, case_id, import_id, index)


def read_original(path, case_id, import_id):
    return _lookup(path, case_id, import_id, "original") or None


def remove(path, case_id, import_id):
    if not 0 <= import_id <= MAX_IMPORT_ID or not Path(path).exists():
        return False
    with incident_store._connect(path, write=True) as conn:
        if not _exists(conn):
            return False
        if (
            "case_import_checks" in incident_store._tables(conn)
            and conn.execute(
                "SELECT 1 FROM case_import_checks WHERE case_id=? AND import_id=?",
                (case_id, import_id),
            ).fetchone()
        ):
            raise ValueError("У выгрузки есть связанные проверки и материалы. Удаление недоступно.")
        if (
            "case_log_details" in incident_store._tables(conn)
            and conn.execute(
                "SELECT 1 FROM case_log_details WHERE case_id=? AND import_id=?",
                (case_id, import_id),
            ).fetchone()
        ):
            raise ValueError(
                "У выгрузки есть связанные логи. Измените их привязку перед удалением."
            )
        if (
            "case_rtp_reports" in incident_store._tables(conn)
            and conn.execute(
                "SELECT 1 FROM case_rtp_reports WHERE case_id=? AND import_id=?",
                (case_id, import_id),
            ).fetchone()
        ):
            raise ValueError("У выгрузки есть связанный RTP-отчёт. Удаление недоступно.")
        return bool(
            conn.execute(
                "DELETE FROM case_call_imports WHERE case_id=? AND id=?", (case_id, import_id)
            ).rowcount
        )

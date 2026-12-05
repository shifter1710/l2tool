"""Loki retention policy shared by diagnostics and model recommendations."""

import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.config import optional_value

DEFAULT_DAYS = 5
UTC = timezone.utc
DATE_LINE = re.compile(r"^Дата и время: (.+)$", re.MULTILINE)
OFFSET = re.compile(r"^(?:Регион|Часовой пояс): .+ \(UTC([+−-])(\d{1,2})(?::(\d{2}))?\)$",
                    re.MULTILINE)


def retention_days():
    try:
        days = int(optional_value("defaults.loki_retention_days", DEFAULT_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return days if 0 < days <= 36500 else DEFAULT_DAYS


def days_label(days):
    unit = "дней"
    if days % 100 not in range(11, 15):
        if days % 10 == 1:
            unit = "день"
        elif days % 10 in (2, 3, 4):
            unit = "дня"
    return f"{days} {unit}"


def _utc(value, tz):
    return (value if value.tzinfo else value.replace(tzinfo=tz)).astimezone(UTC)


def _bounds(points, tz):
    points = [_utc(point, tz) for point in points]
    return [min(points).isoformat(), max(points).isoformat()] if points else []


def event_bounds(ctx):
    """Use event time, not the current time or the relative dashboard search window."""
    if ctx.get("event_date_source") == "fallback_yesterday":
        return []
    try:
        tz = ZoneInfo(ctx.get("tz") or "Europe/Moscow")
    except (ValueError, ZoneInfoNotFoundError):
        return []
    values = ctx.get("event_time_range") or ctx.get("event_datetimes")
    if not values and ctx.get("event_time"):
        values = [ctx["event_time"]]
    if values:
        return _bounds(values, tz)
    if day := ctx.get("event_date"):
        start = datetime.combine(day, time.min)
        return _bounds([start, start + timedelta(days=1, microseconds=-1)], tz)
    return []


def saved_bounds(run):
    """New runs store UTC bounds; legacy runs may have an explicit offset in their facts."""
    if "loki_event_bounds" in run:
        return run["loki_event_bounds"]
    facts = run.get("facts", "")
    matched_date = DATE_LINE.search(facts)
    matched_offset = OFFSET.search(facts)
    if not matched_date or not matched_offset or "Общая проблема: да" in facts:
        return []
    try:
        sign, hours, minutes = matched_offset.groups()
        offset = timedelta(hours=int(hours), minutes=int(minutes or "0"))
        tz = timezone(offset if sign == "+" else -offset)
        points = []
        for value in re.split(r" — |, ", matched_date[1]):
            if len(value) == 10:
                start = datetime.strptime(value, "%d.%m.%Y")
                points.extend([start, start + timedelta(days=1, microseconds=-1)])
            else:
                points.append(datetime.strptime(value, "%d.%m.%Y %H:%M:%S"))
        return _bounds(points, tz)
    except ValueError:
        return []


def assess(bounds, now=None):
    days = retention_days()
    now = _utc(now, UTC) if now else datetime.now(UTC)
    cutoff = now - timedelta(days=days)
    state = "unknown"
    if len(bounds) == 2:
        try:
            first, last = (datetime.fromisoformat(value) for value in bounds)
            if first.tzinfo is not None and last.tzinfo is not None and first <= last:
                if last < cutoff:
                    state = "expired"
                elif first < cutoff:
                    state = "partial"
                else:
                    state = "within_window"
        except (TypeError, ValueError):
            pass
    return {"days": days, "state": state, "cutoff": cutoff.isoformat(timespec="seconds")}


def recommendation_rule(policy):
    prefix = f"Loki хранит логи {days_label(policy['days'])} по настройкам этого приложения. "
    condition = {
        "expired": "Всё событие старше срока хранения: искать его в Loki не нужно.",
        "partial": "Часть события старше срока хранения: искать можно только часть после отсечки.",
        "within_window": "Событие в пределах срока, но это не гарантирует наличие логов.",
        "unknown": "Время события не подтверждено: сначала сверить дату и часовой пояс.",
    }
    return prefix + condition[policy["state"]]

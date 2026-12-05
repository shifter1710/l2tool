from datetime import date, datetime, timedelta, timezone

from core import loki_retention

UTC = timezone.utc


def test_retention_uses_exact_time_and_config(monkeypatch):
    monkeypatch.setattr(loki_retention, "optional_value", lambda key, default: 5)
    now = datetime.now(UTC)
    age = timedelta(days=5, minutes=1)
    bounds = loki_retention.event_bounds({"event_time": now - age})
    assert loki_retention.assess(bounds, now)["state"] == "expired"
    before, after = now - age, now - timedelta(days=4)
    bounds = loki_retention.event_bounds({"event_time_range": (before, after)})
    assert loki_retention.assess(bounds, now)["state"] == "partial"
    monkeypatch.setattr(loki_retention, "optional_value", lambda key, default: 6)
    assert loki_retention.assess(bounds, now)["state"] == "within_window"


def test_date_without_time_is_conservative_at_cutoff():
    now = datetime(2026, 1, 6, 12, tzinfo=UTC)
    ctx = {"event_date": date(2026, 1, 1), "tz": "UTC"}
    assert loki_retention.assess(loki_retention.event_bounds(ctx), now)["state"] == "partial"
    ctx["event_date_source"] = "fallback_yesterday"
    assert loki_retention.assess(loki_retention.event_bounds(ctx), now)["state"] == "unknown"


def test_old_snapshots_only_use_explicit_case_time_and_offset():
    stamp = "Дата и время: 01.01.2026 14:30:00"
    assert loki_retention.saved_bounds({"facts": stamp}) == []
    facts = stamp + "\nЧасовой пояс: Etc/UTC (UTC+0)"
    bounds = loki_retention.saved_bounds({"facts": facts})
    assert bounds == ["2026-01-01T14:30:00+00:00"] * 2

import json
from urllib.parse import urlencode

from core import diagnostic_cases


def test_search_window_uses_bounds_from_the_exact_link():
    graph = "https://grafana.example/d/id?from=1796461200000&to=1796464800000"
    assert diagnostic_cases.search_window(graph) == (
        "05.12.2026 09:00:00 UTC → 05.12.2026 10:00:00 UTC"
    )
    panes = {"a": {"range": {"from": "now-2h", "to": "now"}}}
    explore = "https://grafana.example/explore?" + urlencode({"panes": json.dumps(panes)})
    assert diagnostic_cases.search_window(explore) == "now-2h → now"
    opensearch = "https://search.example/app/#?_g=(time:(from:'now-1h',to:'now'))"
    assert diagnostic_cases.search_window(opensearch) == "now-1h → now"
    assert not diagnostic_cases.search_window("https://grafana.example/d/no-time")
    assert not diagnostic_cases.safe_source_link("https://grafana.example/d/id?api_token=private")


def test_saving_new_check_migrates_existing_incident_history(tmp_path):
    import sqlite3

    from core import incident_history

    path = tmp_path / "history.sqlite3"
    with sqlite3.connect(path) as conn:
        old_schema = incident_history.SCHEMA.replace(
            "    source_link TEXT NOT NULL DEFAULT '',\n", ""
        )
        conn.executescript(old_schema)
        conn.execute(
            "INSERT INTO incident_checks VALUES (1, 'INC0001', '', 'Old', '', 'found', '', ?)",
            ("2026-12-01T10:00:00+00:00",),
        )
    incident_history.add_check(path, "INC0001", {
        "source": "New", "status": "found", "source_link": "https://grafana.example/d/id",
    })
    old, new = incident_history.get_checks(path, "INC0001")
    assert old["source_link"] == ""
    assert new["source_link"] == "https://grafana.example/d/id"
